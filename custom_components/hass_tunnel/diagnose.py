"""Diagnose why a login attempt failed, so the notification can say something specific.

Returns (reason_key, detail) where reason_key is one of:
  network   - could not reach the website at all (DNS / connection / TLS / timeout)
  http      - website responded with a non-2xx status (server-side problem)
  auth      - website reachable, credentials rejected by the server
  unknown   - anything else
"""

import socket
from urllib.parse import urlparse


def diagnose_login_failure(url, exception=None, probe_reachable=None):
    """Classify a failed login request into a user-actionable reason.

    probe_reachable: None = unknown; True/False = result of an active GET
    probe against the site root (distinguishes 'host unreachable' from
    'TLS handshake broken on this machine').
    """
    if exception is None:
        # Server answered but rejected the credentials.
        return "auth", ""

    host = urlparse(url).hostname or ""
    exc_name = type(exception).__name__

    # DNS resolution failure — most common real-world cause when the
    # plugin's retries never reach the server at all.
    try:
        socket.getaddrinfo(host, None)
    except socket.gaierror:
        return "network", f"无法解析域名 {host}（DNS 解析失败）"

    # requests exception hierarchy: Timeout -> RequestException;
    # ConnectionError -> RequestException.
    if "Timeout" in exc_name:
        return "network", f"连接 {host} 超时"
    if "SSL" in exc_name or "Certificate" in exc_name:
        if probe_reachable is True:
            return (
                "tls",
                f"本机与 {host} 的 TLS 握手失败，但服务器本身正常"
                f"（主动探测可达）。多为 HA 所在机器的 CA 证书库过旧或"
                f"系统时间不对。",
            )
        return "network", f"与 {host} 的 TLS/证书握手失败"
    if "Connection" in exc_name or "HTTPError" not in exc_name:
        if probe_reachable is False:
            return "network", f"无法连接到 {host}（主机不可达）"
        return "network", f"无法连接到 {host}"

    # HTTPError: server responded with a non-2xx status.
    status = None
    resp = getattr(exception, "response", None)
    if resp is not None:
        status = getattr(resp, "status_code", None)
    if status == 401:
        return "auth", "网站拒绝了账号或密码（凭据错误）"
    if status is not None and status >= 500:
        return "http", f"服务器返回错误 {status}"
    return "unknown", ""
