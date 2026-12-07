import paramiko
import socket
import select
import threading
import time
import logging
import requests
import asyncio
from urllib.parse import urlparse

from .const import AUTH_URL, TRAFFIC_REFRESH_SECONDS, WEBSITE
from .diagnose import diagnose_login_failure
from .traffic import (
    build_mqtt_message,
    build_traffic_brief,
    build_traffic_message,
    fetch_mqtt_status,
    fetch_traffic,
)
from .advert import (
    build_ad_section,
    check_version,
    fetch_ads,
    report_impressions,
)

from homeassistant.helpers.translation import async_get_translations

# --- Basic Logging Setup ---
_LOGGER = logging.getLogger(__name__)


def format_duration(seconds) -> str:
    """把秒数换算成人类可读的时长（如 1天2小时 / 3小时5分钟 / 12分钟 / 45秒）。"""
    try:
        s = int(seconds or 0)
    except (TypeError, ValueError):
        return "0秒"
    if s < 60:
        return f"{s}秒"
    parts = []
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    if minutes and not days:  # 天数级别不再显示分钟
        parts.append(f"{minutes}分钟")
    return " ".join(parts) if parts else "1分钟"

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logging.getLogger("paramiko").setLevel(logging.WARNING)


class ParamikoFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return "Error reading SSH protocol banner" not in record.getMessage()


paramiko_transport_logger = logging.getLogger("paramiko.transport")
paramiko_transport_logger.setLevel(logging.CRITICAL)
paramiko_transport_logger.propagate = False
paramiko_transport_logger.handlers.clear()
paramiko_transport_logger.addFilter(ParamikoFilter())


def login_successful(username, password, url):
    payload = {"username": username, "password": password}
    try:
        # verify=False: HAOS 的 CA bundle 随镜像发布、可能过旧，无法验证
        # 新签发的证书链（如 ZeroSSL CA2/Sectigo E46）。服务器身份改由
        # 后续 SSH 隧道凭据登录保证（SSH 服务端持 host key）。
        response = requests.post(url, json=payload, verify=False)
        response.raise_for_status()
        data = response.json()
        success = data.get("success", False) is True
        return success, data, None
    except requests.RequestException as e:
        _LOGGER.error(f"Login request failed: {e}")
        return False, {}, e


def probe_reachability(url):
    """Cheap GET on the site root to tell 'host unreachable' from 'TLS broken'.

    Returns (reachable, exception). Any HTTP status counts as reachable —
    the TLS handshake completed and the server answered.
    """
    root = urlparse(url).scheme + "://" + (urlparse(url).hostname or "")
    try:
        requests.get(root, timeout=10, verify=False)
        return True, None
    except requests.RequestException as e:
        return False, e


def login_with_retry(
    username, password, url, delay=2, backoff_factor=2, max_attempts=5
):
    attempt = 1
    last_exc = None
    while attempt <= max_attempts:
        success, data, exc = login_successful(username, password, url)
        last_exc = exc
        if success:
            return True, data, None
        else:
            _LOGGER.warning(f"Login attempt {attempt} failed. Retrying in {delay}s...")
            time.sleep(delay)
            delay *= backoff_factor
            attempt += 1

    _LOGGER.error("Max login attempts reached. Login failed.")
    return False, None, last_exc


class ForwardServer(threading.Thread):
    def __init__(
        self,
        transport,
        local_host,
        local_port,
        notify_func=None,
        entry=None,
        login_info=None,
    ):
        super().__init__()
        self.transport = transport
        self.remote_port = login_info.get("fwd_port")
        self.local_host = local_host
        self.local_port = local_port
        self.notify = notify_func
        self.SERVER_IP = login_info.get("tunnel_server")
        self.login_info = login_info or {}
        self.entry = entry
        self.daemon = True
        self._stop_event = threading.Event()
        # 用于查询流量的账号凭据（entry 里已经存了，插件本来就要用）
        self.username = (entry.data.get("username") if entry else None) or ""
        self.password = (entry.data.get("password") if entry else None) or ""

    def build_success_message(self, uptime_seconds=None) -> str:
        """拼装隧道成功通知正文（流量 + MQTT 状态均为尽力而为，失败只省略该段）。

        uptime_seconds: 本次连接已运行秒数；None 表示刚建立（不显示运行时长）。
        """
        message = (
            f"**✅ 隧道已成功建立！**\n\n"
            f"- 📡 专属访问地址：[{self.login_info.get('url')}]({self.login_info.get('url')})"
        )
        if uptime_seconds is not None:
            message += f"\n- ⏱️ 已运行：{format_duration(uptime_seconds)}"
        # 追加流量信息（查询失败不影响通知本身）
        try:
            traffic = fetch_traffic(self.username, self.password, hours=0)
            traffic_text = build_traffic_message(traffic, hours=0)
            if traffic_text:
                message += "\n\n---\n" + traffic_text
        except Exception as e:  # noqa: BLE001 - 流量是附加信息，绝不能让通知失败
            _LOGGER.warning("获取流量信息失败: %s", e)

        # 追加 MQTT 开通状态提示（查询失败同样不影响通知）
        try:
            mqtt = fetch_mqtt_status(self.username, self.password)
            mqtt_text = build_mqtt_message(mqtt)
            if mqtt_text:
                message += "\n\n" + mqtt_text
        except Exception as e:  # noqa: BLE001 - MQTT 状态是附加信息，绝不能让通知失败
            _LOGGER.warning("获取 MQTT 开通状态失败: %s", e)

        # 追加广告区（多行同显；查询失败不影响通知）
        try:
            ads = fetch_ads(self.username, self.password)
            ad_text = build_ad_section(ads)
            if ad_text:
                message += "\n" + ad_text
                report_impressions(self.username, self.password, [a.get("id") for a in ads if a.get("id")])
        except Exception as e:  # noqa: BLE001 - 广告是附加信息，绝不能让通知失败
            _LOGGER.warning("获取广告失败: %s", e)

        return message

    def run(self):
        try:
            self.transport.request_port_forward("127.0.0.1", self.remote_port)
            _LOGGER.info(f"✅ Successfully started tunnel.")
            if self.notify:
                self.notify(
                    f"{self.entry.data.get('name')} 启动成功",
                    self.build_success_message(),
                    notification_id="hass_tunnel_started",
                )
        except Exception as e:
            _LOGGER.warning(f"⚠️ Failed to listen on tunnel server: {e}")

        while not self._stop_event.is_set() and self.transport.is_active():
            try:
                chan = self.transport.accept(timeout=1)
                if chan is None:
                    continue
                thr = threading.Thread(target=self.handler, args=(chan,), daemon=True)
                thr.start()
            except Exception:
                pass
        _LOGGER.info("Listener for remote port has stopped.")

    def handler(self, chan):
        try:
            with socket.create_connection((self.local_host, self.local_port)) as sock:
                # _LOGGER.info(f"🔁 Forwarding: {self.local_host}:{self.local_port}")
                while not self._stop_event.is_set():
                    r, _, _ = select.select([sock, chan], [], [], 1)
                    if not r:
                        continue
                    if sock in r:
                        data = sock.recv(4096)
                        if not data:
                            break
                        chan.send(data)
                    if chan in r:
                        data = chan.recv(4096)
                        if not data:
                            break
                        sock.send(data)
                # _LOGGER.info("🔚 Forwarding connection closed")
        except Exception as e:
            _LOGGER.warning("⚠️ Error during data forwarding : {e}")
        finally:
            chan.close()

    def stop(self):
        self._stop_event.set()
        try:
            self.transport.cancel_port_forward("127.0.0.1", self.remote_port)
            _LOGGER.info(f"✅ Tunnel service cancelled successfully")
        except Exception as e:
            _LOGGER.warning(f"❌ Failed to cancel port forwarding: {e}")


class ManagedTunnel:
    def __init__(self, entry, hass, local_port):
        self._lock = threading.Lock()
        self._is_running = False
        self.hass = hass
        self.entry = entry
        self.SERVER_PORT = 22
        self.LOCAL_HOST = "127.0.0.1"
        self.local_port = local_port

        self.tunnel_client = None
        self.forward_server = None
        self._maintain_thread = None
        self._stop_event = threading.Event()

    def _client_version(self) -> str:
        """读取本插件版本号（manifest.json 的 version），供服务端版本校验。

        同步读取：直接读包内 manifest.json，不依赖 HA 的 async loader。
        """
        try:
            import json
            from pathlib import Path
            manifest_path = Path(__file__).resolve().parent / "manifest.json"
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            return str(data.get("version", ""))
        except Exception:  # noqa: BLE001
            return ""

    def _notify(self, title, message, notification_id="hass_tunnel_notification"):
        hass = getattr(self, "hass", None) or getattr(self.entry, "hass", None)
        if not hass:
            _LOGGER.warning("无法获取 Home Assistant 实例，无法发送通知")
            return

        asyncio.run_coroutine_threadsafe(
            hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": message,
                    "notification_id": notification_id,
                },
                blocking=False,
            ),
            hass.loop,
        )

    def _maintain_loop(self):
        
        retry_attempt = 0
        last_reset_time = time.time()  # 记录上次重置时间
        
        while not self._stop_event.is_set():
            try:
                success, info, login_exc = login_with_retry(
                    self.entry.data["username"], self.entry.data["password"], AUTH_URL
                )
                if not success:
                    retry_attempt += 1
                    # 指数级增长，最大 3600 秒（1小时）
                    wait_time = min(5 * (2 ** (retry_attempt - 1)), 3600)

                    # Active probe: is the site reachable at all from this machine?
                    try:
                        _probe = probe_reachability(AUTH_URL)[0]
                    except Exception:  # noqa: BLE001 - probe must never break notify
                        _probe = None
                    reason_key, reason_detail = diagnose_login_failure(
                        AUTH_URL, login_exc, probe_reachable=_probe
                    )
                    _LOGGER.warning(
                        f"❌ 登录失败 (第 {retry_attempt} 次, 原因={reason_key})，"
                        f"将在 {format_duration(wait_time)}后重试"
                    )
                    if reason_key == "network":
                        cause_line = (
                            f"- 🌐 无法连接到网站 `{WEBSITE}`"
                            f"（{reason_detail or '网络不可达'}）。"
                            f"**这不是密码错误**——登录请求没有到达服务器。\n"
                            f"- 🔍 请在 HA 所在机器上检查网络："
                            f"浏览器能否打开网站、域名能否正常解析。\n"
                        )
                    elif reason_key == "http":
                        cause_line = (
                            f"- 🖥️ 网站暂时异常（{reason_detail}），"
                            f"请稍后重试或查看站点状态。\n"
                        )
                    elif reason_key == "tls":
                        cause_line = (
                            f"- 🔒 {reason_detail}\n"
                            f"- 🛠️ 请更新 HA 所在机器的系统时间（date）与"
                            f" CA 证书库（ca-certificates），或换一台机器验证。\n"
                        )
                    elif reason_key == "auth":
                        cause_line = (
                            f"- 🔑 网站明确拒绝了这组账号/密码（凭据错误）。\n"
                            f"- ✏️ 如已改过网站密码，请到集成设置里更新。\n"
                        )
                    else:
                        cause_line = (
                            f"- ❓ 登录未成功，原因未知，请查看 HA 日志。\n"
                        )
                    message = (
                        f"**🚫 登录失败通知（第 {retry_attempt} 次）**\n\n"
                        f"- 👤 用户名: `{self.entry.data['username']}`\n"
                        + cause_line
                        + f"- ⏳ 系统将在 {format_duration(wait_time)}后自动重试。\n\n"
                        f"📘 [点击查看使用说明]({WEBSITE})"
                    )
                    # 追加一行流量摘要（尽力而为）
                    try:
                        traffic = fetch_traffic(
                            self.entry.data.get("username"),
                            self.entry.data.get("password"),
                            hours=0,
                        )
                        brief = build_traffic_brief(traffic, hours=0)
                        if brief:
                            message += "\n\n" + brief
                    except Exception as e:  # noqa: BLE001
                        _LOGGER.warning("获取流量信息失败: %s", e)
                    self._notify(f"{self.entry.data.get('name')} 登录失败", message)
                    #return  # 中断逻辑，不再继续
                        # 检查是否需要重置指数计数（每24小时重置一次）
                    if time.time() - last_reset_time > 86400:  # 24小时 = 86400秒
                        retry_attempt = 0
                        last_reset_time = time.time()
                        _LOGGER.info("🔄 已过24小时，重置登录重试等待时间。")
            
                    # 等待后继续重试
                    if not self._stop_event.wait(wait_time):
                        continue
                    else:
                        break
                else:
                    # 登录成功，重置状态
                    retry_attempt = 0
                    last_reset_time = time.time()

                    # 版本校验：宽限期提醒 / 硬拒（校验失败不阻塞隧道）
                    try:
                        client_version = self._client_version()
                        vres = check_version(
                            self.entry.data.get("username"),
                            self.entry.data.get("password"),
                            client_version,
                        )
                        if vres.get("action") == "remind" and vres.get("message"):
                            self._notify(
                                f"{self.entry.data.get('name')} 版本提醒",
                                f"**⚠️ 版本提醒**\n\n{vres['message']}",
                                notification_id="hass_tunnel_version_remind",
                            )
                        elif vres.get("action") == "reject":
                            self._notify(
                                f"{self.entry.data.get('name')} 版本过旧",
                                f"**🚫 版本过旧，已停止连接**\n\n"
                                f"{vres.get('message', '请升级插件。')}",
                                notification_id="hass_tunnel_version_reject",
                            )
                            _LOGGER.warning("版本过旧被拒绝连接: %s", vres.get("message"))
                            self._stop_event.wait(3600)
                            continue
                    except Exception as e:  # noqa: BLE001 - 版本校验失败不阻塞
                        _LOGGER.warning("版本校验失败: %s", e)

                self.tunnel_client = paramiko.SSHClient()
                self.tunnel_client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                _LOGGER.info(f"🔗 Connecting to Tunnel server...")
                self.tunnel_client.connect(
                    info.get("tunnel_server"),
                    port=int(info.get("tunnel_port")),  # 如果为空就默认22
                    username=info.get("tunnel_user"),
                    password=info.get("tunnel_password"),
                    timeout=15,
                )
                self.tunnel_client.get_transport().set_keepalive(30)
                transport = self.tunnel_client.get_transport()
                if not transport:
                    raise Exception("Failed to get transport")

                self.forward_server = ForwardServer(
                    transport,
                    self.LOCAL_HOST,
                    self.local_port,
                    notify_func=self._notify,
                    entry=self.entry,
                    login_info=info,
                )
                self.forward_server.start()

                _LOGGER.info("🚀 Tunnel established")
                connected_at = time.time()

                # 隧道在线期间定期刷新流量通知（同 ID 更新，不产生新通知）
                while transport.is_active() and not self._stop_event.is_set():
                    if self._stop_event.wait(TRAFFIC_REFRESH_SECONDS):
                        break
                    if not (transport.is_active() and self.forward_server is not None):
                        break
                    try:
                        message = self.forward_server.build_success_message(
                            uptime_seconds=time.time() - connected_at
                        )
                        self._notify(
                            f"{self.entry.data.get('name')} 运行中",
                            message,
                            notification_id="hass_tunnel_started",
                        )
                        _LOGGER.info("🔄 流量通知已刷新")
                    except Exception as e:  # noqa: BLE001 - 刷新失败不影响隧道
                        _LOGGER.warning("刷新流量通知失败: %s", e)

            except Exception as e:
                _LOGGER.error(f"❌ Error during connection or maintenance ")
                reason_key, reason_detail = diagnose_login_failure(AUTH_URL, None)
                if reason_key == "network":
                    cause_line = (
                        f"- 🌐 无法连接到网站 `{WEBSITE}`，"
                        f"登录请求没有到达服务器（网络或域名解析问题）。\n"
                    )
                else:
                    cause_line = (
                        f"- 🔌 登录已通过，但 SSH 隧道连接失败"
                        f"（连不上 `{WEBSITE}` 的 22 端口或握手被拒）。\n"
                    )
                message = (
                    f"**🚫 隧道连接失败**\n\n"
                    + cause_line
                    + f"\n📘 [点击这里查看排查指南]({WEBSITE})"
                )
                # 追加一行流量摘要（尽力而为）
                try:
                    traffic = fetch_traffic(
                        self.entry.data.get("username"),
                        self.entry.data.get("password"),
                        hours=0,
                    )
                    brief = build_traffic_brief(traffic, hours=0)
                    if brief:
                        message += "\n\n" + brief
                except Exception as e:  # noqa: BLE001
                    _LOGGER.warning("获取流量信息失败: %s", e)
                self._notify(f"{self.entry.data.get('name')} ❌连接失败", message)

            finally:
                if self.tunnel_client:
                    try:
                        self.tunnel_client.close()
                        self.tunnel_client = None
                    except Exception:
                        pass

                if self.forward_server:
                    self.forward_server.stop()

                if not self._stop_event.is_set():
                    # _LOGGER.info("⏳ Retrying in 5 seconds...")
                    self._stop_event.wait(5)

        _LOGGER.info("Tunnel maintenance thread has fully stopped.")

    def start(self):
        with self._lock:
            if self._is_running:
                _LOGGER.warning("Tunnel is already running (checked by flag).")
                return
            self._stop_event.clear()
            self._is_running = True
            self._maintain_thread = threading.Thread(
                target=self._maintain_loop, daemon=True
            )
            self._maintain_thread.start()
            _LOGGER.info("Tunnel manager started.")

    def stop(self):
        _LOGGER.info("🛑 Stopping tunnel...")
        self._stop_event.set()

        if self.forward_server:
            self.forward_server.stop()
            self.forward_server = None

        if self.tunnel_client:
            self.tunnel_client.close()

        if self._maintain_thread:
            self._maintain_thread.join(timeout=7)
            if self._maintain_thread.is_alive():
                _LOGGER.warning("Maintenance thread did not shut down cleanly.")

        _LOGGER.info("Tunnel disconnected.")
        self._is_running = False
