"""补全知乎回答页 HTML 拿不到、接口还能拿到的元数据。

钩子处理两种缺数据的场景，都以 ``answers/<id>?include=question,author``
这一支接口为数据源：

1. **作者被遮蔽**：开启了「隐私保护」的账号，回答页把作者写成字面量
   ``知乎用户``——``og:title`` 变成 "<问题> - 知乎用户 的回答"，
   ``meta[itemprop=name]``、``data-zop`` 和答案接口的 ``author.name`` 全都一样，
   只靠 head 选择器存不下真名。账号 id 没被遮蔽，``/api/v4/members/<id>``
   仍能换回真名，于是这里读出 id 再问成员接口。

2. **整页没抓到**：风控页（403）连 ``og:title``/``og:description`` 都不存在，
   解析器只能产出空白。此时若只补作者，书签会落成"有作者、没标题"的半截
   状态，看起来像抓取成功、实际整页都丢了。接口里的 ``question.title`` 是
   完整的，可以按 ``<问题> - <作者> 的回答`` 的既有形态还原标题；还原不出来
   就整体保持空白，让失败暴露出来，而不是只补半边。
"""

import json
import logging
import re
import time

logger = logging.getLogger(__name__)

PLACEHOLDER = "知乎用户"

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)

_ANSWER_RE = re.compile(r"(?:question/\d+/)?answer/(\d+)")
# og:title 的固定形态「<问题> - <作者> 的回答」，只在结尾匹配，避免误改问题标题。
_MASKED_TITLE_RE = re.compile(r" - 知乎用户 的回答$")


def _answer_id(url):
    match = _ANSWER_RE.search(url or "")
    return match.group(1) if match else None


def _headers(config, referer):
    headers = {"Referer": referer or "https://www.zhihu.com/"}
    for key, value in (config.get("headers") or {}).items():
        if key.lower() == "user-agent":
            headers["User-Agent"] = value
            break
    else:
        headers["User-Agent"] = DEFAULT_UA
    cookie = config.get("user_cookie") or config.get("_user_cookie")
    if cookie:
        headers["Cookie"] = cookie
    return headers


def _get_json(url, config, referer):
    """Fetch ``url`` as JSON, preferring the Chrome fingerprint zhihu expects."""
    timeout = min(int(config.get("timeout") or 20), 20)
    headers = _headers(config, referer)
    response = None
    # 刚刷新出的 __zse_ck 首次调 API 可能被风控拒绝（新令牌有数十秒的观察期），
    # 退避重试直至通过；正常令牌首击即 200，无额外开销。
    for attempt, backoff in ((1, 0), (2, 5), (3, 10)):
        if backoff:
            time.sleep(backoff)
        try:
            from curl_cffi import requests as chttp

            response = chttp.get(
                url, headers=headers, impersonate="chrome", timeout=timeout
            )
        except ImportError:
            import requests

            response = requests.get(url, headers=headers, timeout=timeout)
        if response.status_code != 403 or attempt == 3:
            break
    if response is None or response.status_code != 200:
        logger.debug(
            "zhihu_author: %s returned %s",
            url,
            response.status_code if response is not None else "no response",
        )
        return None
    try:
        return json.loads(response.text)
    except ValueError:
        return None


def _answer_payload(answer_id, config, referer):
    """Read the answer together with the question and author it belongs to."""
    return (
        _get_json(
            f"https://www.zhihu.com/api/v4/answers/{answer_id}"
            "?include=question,author",
            config,
            referer,
        )
        or {}
    )


def _member_name(member_id, config, referer):
    payload = _get_json(
        f"https://www.zhihu.com/api/v4/members/{member_id}", config, referer
    )
    name = (payload or {}).get("name")
    return name.strip() if isinstance(name, str) else None


def _real_name(payload, config, referer):
    """Resolve the true nickname, falling back to the member endpoint."""
    author = payload.get("author") or {}
    name = author.get("name")
    name = name.strip() if isinstance(name, str) else ""
    if name and name != PLACEHOLDER:
        return name
    member_id = author.get("id")
    if not member_id:
        return None
    resolved = _member_name(member_id, config, referer)
    return resolved if resolved and resolved != PLACEHOLDER else None


def _title_from_question(payload, name):
    """Rebuild the "og:title" shape「<问题> - <作者> 的回答」from the API."""
    question = payload.get("question") or {}
    question_title = question.get("title")
    if not isinstance(question_title, str) or not question_title.strip():
        return None
    return f"{question_title.strip()} - {name} 的回答"


def _description_from_excerpt(payload):
    excerpt = payload.get("excerpt")
    return excerpt.strip() if isinstance(excerpt, str) and excerpt.strip() else None


def after(result, url, config):
    """Fill the fields the page could not deliver, using the answer API."""
    if not isinstance(result, dict):
        return
    author = (result.get("author") or "").strip()
    title = result.get("title")
    if author and author != PLACEHOLDER:
        return

    answer_id = _answer_id(url) or _answer_id(config.get("request_url"))
    if not answer_id:
        return

    payload = _answer_payload(answer_id, config, url)
    if not payload:
        return

    name = _real_name(payload, config, url)
    if not name:
        return

    if not title:
        # 整页没抓到（403 风控页）：标题为空就是失败的信号，只补作者会留下
        # 「有作者、没标题」的半截结果，掩盖抓取失败。用接口还原完整标题；
        # 还原不出来就整体保持空白。
        rebuilt = _title_from_question(payload, name)
        if not rebuilt:
            logger.info(
                "zhihu_author: page failed and no question title for answer %s",
                answer_id,
            )
            return
        result["title"] = rebuilt
        if not result.get("description"):
            description = _description_from_excerpt(payload)
            if description:
                result["description"] = description
        result["author"] = name
        logger.info(
            "zhihu_author: page unavailable, rebuilt metadata for answer %s: %s",
            answer_id,
            name,
        )
        return

    result["author"] = name
    if isinstance(title, str):
        result["title"] = _MASKED_TITLE_RE.sub(f" - {name} 的回答", title)
    logger.info(
        "zhihu_author: resolved masked author for answer %s: %s", answer_id, name
    )
