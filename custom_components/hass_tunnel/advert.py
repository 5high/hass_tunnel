"""
广告 + 客户端版本模块

供 HA 插件在隧道通知里渲染广告区、上报曝光、校验版本。

认证方式：使用用户自己的 5high.top 账号密码（插件配置里本来就有），
调用 POST {WEBSITE}/api/v1/advert/list / impression / version/check，
与流量查询同口径，不需要服务器级 token。

广告区渲染规则（与后台约定）：
- 多行同显：当前生效广告全部列出，一条一行
- 0 条 → 返回空串（通知底部不出现广告区）
- 排序按权重（服务端已排好），展示上限由服务端截断
"""

import logging

import requests

from .const import ADVERT_LIST_URL, ADVERT_IMPRESSION_URL, VERSION_CHECK_URL

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = 10


def fetch_ads(username: str, password: str) -> list:
    """拉取当前生效广告列表；失败返回空列表（广告是附加信息，绝不影响通知）。"""
    if not username or not password:
        return []
    try:
        response = requests.post(
            ADVERT_LIST_URL,
            json={"username": username, "password": password},
            timeout=REQUEST_TIMEOUT,
            verify=False,  # 见 tunnel.py 注释：HAOS CA bundle 可能过旧
        )
    except requests.RequestException as e:
        _LOGGER.warning("拉取广告失败: %s", e)
        return []
    if response.status_code != 200:
        _LOGGER.warning("拉取广告返回 HTTP %s", response.status_code)
        return []
    try:
        data = response.json()
    except ValueError:
        return []
    if not data.get("success"):
        return []
    return data.get("ads") or []


def report_impressions(username: str, password: str, ad_ids: list) -> None:
    """上报广告曝光（服务端按 设备+广告+日 去重）；失败静默。"""
    if not username or not password or not ad_ids:
        return
    try:
        requests.post(
            ADVERT_IMPRESSION_URL,
            json={"username": username, "password": password, "ad_ids": ad_ids},
            timeout=REQUEST_TIMEOUT,
            verify=False,
        )
    except requests.RequestException as e:
        _LOGGER.warning("上报广告曝光失败: %s", e)


def build_ad_section(ads: list) -> str:
    """把广告列表拼成通知底部广告区 Markdown；空列表返回空串。"""
    if not ads:
        return ""
    lines = ["", "---", "", "**📢 广告**", ""]
    for ad in ads:
        content = (ad.get("content") or "").strip()
        if not content:
            continue
        track = ad.get("track")
        if track:
            lines.append(f"- {content} → [查看]({track})")
        else:
            lines.append(f"- {content}")
    return "\n".join(lines)


def check_version(username: str, password: str, client_version: str) -> dict:
    """
    校验客户端版本。

    返回 {"action": "ok"|"remind"|"reject", "message": str, ...}；
    查询失败时返回 {"action": "ok", "message": ""}（版本校验失败不阻塞隧道）。
    """
    if not username or not password or not client_version:
        return {"action": "ok", "message": ""}
    try:
        response = requests.post(
            VERSION_CHECK_URL,
            json={"username": username, "password": password, "version": client_version},
            timeout=REQUEST_TIMEOUT,
            verify=False,
        )
    except requests.RequestException as e:
        _LOGGER.warning("版本校验请求失败: %s", e)
        return {"action": "ok", "message": ""}
    if response.status_code != 200:
        _LOGGER.warning("版本校验返回 HTTP %s", response.status_code)
        return {"action": "ok", "message": ""}
    try:
        data = response.json()
    except ValueError:
        return {"action": "ok", "message": ""}
    return {
        "action": data.get("action", "ok"),
        "message": data.get("message", ""),
        "min_version": data.get("min_version", ""),
    }
