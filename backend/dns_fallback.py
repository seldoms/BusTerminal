"""出网 DNS 自动降级：系统 resolver 挂了就用备用 DNS，不改容器配置。

背景（2026-11-17 生产实测）：Container Station 给 host 网络容器生成的
/etc/resolv.conf 只指向容器默认 DNS 转发器（如 10.0.0.1）；这个 Docker DNS 转发器假死后，所有外网域名
（含 qB 反代域名）都解析不了，但容器、宿主机外网、其它上游 DNS 全是好的。
以前只能改容器 resolv.conf（运维层、重启易丢），这里改成应用层兜底：

    socket.getaddrinfo 先按系统解析；抛 gaierror 时，用设置页里配的备用 DNS
    发一个纯 UDP A 查询，成功就缓存 5 分钟并返回结果。

覆盖范围：requests / urllib / httpx 等所有走 Python socket 的出网请求
（抓取主链路、qB 反代、封面、翻译、amane/Jellyfin 均在内）。
scrapling/curl_cffi 走 libcurl 的 C 层 resolver，不受本模块影响 —— 但
discovery_scraper / jable_scraper 本来就有 requests 兜底，不会因此断链。

配置（DB config 表，设置页 06「网络与代理」可改，改完立即生效）：
    dns_fallback_enabled  默认 true
    dns_servers           逗号分隔的 IPv4，默认 223.5.5.5 / 119.29.29.29 / 8.8.8.8
"""
from __future__ import annotations

import ipaddress
import logging
import random
import socket
import struct
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

CONFIG_ENABLED_KEY = "dns_fallback_enabled"
CONFIG_SERVERS_KEY = "dns_servers"

DEFAULT_DNS_SERVERS: Tuple[str, ...] = ("223.5.5.5", "119.29.29.29", "8.8.8.8")
DEFAULT_DNS_SERVERS_TEXT = ", ".join(DEFAULT_DNS_SERVERS)

CACHE_TTL_SECONDS = 300.0
QUERY_TIMEOUT_SECONDS = 2.0
MAX_SERVERS = 8
_ACTIVE_WINDOW_SECONDS = 300.0
_LOG_COOLDOWN_SECONDS = 60.0

_TRUE_VALUES = {"1", "true", "yes", "on"}

_lock = threading.Lock()
_cache: Dict[str, Tuple[float, List[str]]] = {}
_stats: Dict[str, Any] = {
    "fallback_count": 0,
    "last_fallback_at": None,
    "last_server": None,
    "last_error": None,
}
_original_getaddrinfo = None
_installed = False
_last_log_at = 0.0


def _db_get(key: str) -> Any:
    """延迟导入避免与 database 循环依赖；库不可用时当作未配置。"""
    try:
        from database import db

        return db.get_config(key)
    except Exception:  # noqa: BLE001 - 配置读取失败不应阻断解析
        return None


def _as_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUE_VALUES


def enabled() -> bool:
    return _as_bool(_db_get(CONFIG_ENABLED_KEY))


def parse_servers(raw: Any) -> List[str]:
    """把设置页里的字符串/list 洗成合法 IPv4 列表；脏项直接丢掉。"""
    if raw is None or raw == "":
        items = list(DEFAULT_DNS_SERVERS)
    elif isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw]
    else:
        items = [x.strip() for x in str(raw).replace(";", ",").replace(" ", ",").split(",")]
    servers: List[str] = []
    for item in items:
        if not item or item in servers:
            continue
        try:
            parsed = ipaddress.ip_address(item)
        except ValueError:
            continue
        if parsed.version == 4:
            servers.append(item)
        if len(servers) >= MAX_SERVERS:
            break
    # 库里存了脏值（全是非法 IP）时不能让兜底整体失效，回落到默认服务器。
    return servers or list(DEFAULT_DNS_SERVERS)


def servers_text(raw: Any = None) -> str:
    if raw is None:
        raw = _db_get(CONFIG_SERVERS_KEY)
    return ", ".join(parse_servers(raw))


def active() -> bool:
    """最近 5 分钟内发生过兜底 —— 说明系统 resolver 当前仍不可信。"""
    with _lock:
        last_at = _stats["last_fallback_at"]
    if not last_at:
        return False
    try:
        return (time.time() - datetime.fromisoformat(last_at).timestamp()) < _ACTIVE_WINDOW_SECONDS
    except Exception:
        return False


def status() -> Dict[str, Any]:
    """只读状态，给设置页展示。"""
    with _lock:
        count = _stats["fallback_count"]
        last_at = _stats["last_fallback_at"]
        server = _stats["last_server"]
        last_error = _stats["last_error"]
    return {
        "enabled": enabled(),
        "servers": parse_servers(_db_get(CONFIG_SERVERS_KEY)),
        "active": active(),
        "fallback_count": count,
        "last_fallback_at": last_at,
        "last_server": server,
        "last_error": last_error,
    }


def _build_query(hostname: str, tid: int) -> bytes:
    packet = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    for label in hostname.rstrip(".").split("."):
        encoded = label.encode("idna")
        if not encoded or len(encoded) > 63:
            raise ValueError("invalid_label")
        packet += bytes([len(encoded)]) + encoded
    return packet + b"\x00" + struct.pack(">HH", 1, 1)


def _skip_name(data: bytes, offset: int) -> int:
    """跳过 DNS 报文里的 name 字段（支持压缩指针）。"""
    while offset < len(data):
        length = data[offset]
        if length & 0xC0 == 0xC0:
            return offset + 2
        if length == 0:
            return offset + 1
        offset += length + 1
    return offset


def _parse_a_records(data: bytes, tid: int) -> List[str]:
    if len(data) < 12 or struct.unpack(">H", data[0:2])[0] != tid:
        return []
    if data[3] & 0x0F:
        return []
    qdcount, ancount = struct.unpack(">HH", data[4:8])
    offset = 12
    for _ in range(qdcount):
        offset = _skip_name(data, offset) + 4
    ips: List[str] = []
    for _ in range(ancount):
        offset = _skip_name(data, offset)
        if offset + 10 > len(data):
            break
        rtype, _rclass, _ttl, rdlength = struct.unpack(">HHIH", data[offset:offset + 10])
        offset += 10
        if rtype == 1 and rdlength == 4 and offset + 4 <= len(data):
            ip = socket.inet_ntoa(data[offset:offset + 4])
            if ip not in ips:
                ips.append(ip)
        offset += rdlength
    return ips


def query_a(server: str, hostname: str, timeout: float = QUERY_TIMEOUT_SECONDS) -> List[str]:
    """直接向指定 DNS 服务器发一个 A 查询（不经过系统 resolver）。"""
    tid = random.randint(0, 65535)
    packet = _build_query(hostname, tid)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(timeout)
        sock.sendto(packet, (server, 53))
        data, _ = sock.recvfrom(4096)
    finally:
        sock.close()
    return _parse_a_records(data, tid)


def _fallback_resolve(hostname: str) -> List[str]:
    now = time.time()
    with _lock:
        cached = _cache.get(hostname)
        if cached and cached[0] > now:
            return list(cached[1])

    servers = parse_servers(_db_get(CONFIG_SERVERS_KEY))
    last_error: Optional[str] = None
    for server in servers:
        try:
            ips = query_a(server, hostname)
        except Exception as exc:  # noqa: BLE001 - 单台 DNS 失败继续下一台
            last_error = f"{server}: {type(exc).__name__}"
            continue
        if not ips:
            last_error = f"{server}: no_answer"
            continue
        with _lock:
            _cache[hostname] = (now + CACHE_TTL_SECONDS, list(ips))
            _stats["fallback_count"] += 1
            _stats["last_fallback_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            _stats["last_server"] = server
            _stats["last_error"] = None
        _log_fallback(hostname, server, len(ips))
        return ips

    with _lock:
        _stats["last_error"] = last_error or "no_server"
    return []


def _log_fallback(hostname: str, server: str, ip_count: int) -> None:
    global _last_log_at
    now = time.time()
    with _lock:
        if now - _last_log_at < _LOG_COOLDOWN_SECONDS:
            return
        _last_log_at = now
        count = _stats["fallback_count"]
    logger.warning(
        "System DNS unavailable, resolved %s via fallback DNS %s (%d A records), total fallbacks=%d",
        hostname, server, ip_count, count,
    )


def _patched_getaddrinfo(host, port, *args, _orig=None, **kwargs):
    """兼容位置参数与 getaddrinfo 的 family/type/proto/flags 关键字写法。"""
    orig = _orig or _original_getaddrinfo
    try:
        return orig(host, port, *args, **kwargs)
    except socket.gaierror as exc:
        # 只兜底「像外网域名」的名字：IP 字面量、localhost、容器名都交给系统 resolver 报错。
        family = args[0] if args else kwargs.get("family", 0)
        if not enabled() or not isinstance(host, str) or family not in (0, socket.AF_INET):
            raise
        if "." not in host or host.endswith(".local") or host == "localhost":
            raise
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise exc
        ips = _fallback_resolve(host)
        if not ips:
            raise
        stype = args[1] if len(args) > 1 else kwargs.get("type", 0)
        proto = args[2] if len(args) > 2 else kwargs.get("proto", 0)
        numeric_port = port if isinstance(port, int) else (int(port) if str(port).isdigit() else 0)
        stype = stype or socket.SOCK_STREAM
        sproto = proto or socket.IPPROTO_TCP
        return [
            (socket.AF_INET, stype, sproto, "", (ip, numeric_port))
            for ip in ips
        ]


def install() -> bool:
    """进程启动时调用一次；幂等，重复调用不会叠加 patch。"""
    global _original_getaddrinfo, _installed
    if _installed:
        return False
    _original_getaddrinfo = socket.getaddrinfo
    socket.getaddrinfo = _patched_getaddrinfo  # type: ignore[assignment]
    _installed = True
    logger.info("DNS fallback installed (servers=%s)", DEFAULT_DNS_SERVERS_TEXT)
    return True


def uninstall() -> None:
    """仅供测试：恢复原始 getaddrinfo。"""
    global _original_getaddrinfo, _installed
    if _installed and _original_getaddrinfo is not None:
        socket.getaddrinfo = _original_getaddrinfo  # type: ignore[assignment]
    _installed = False
    _original_getaddrinfo = None


def clear_cache() -> None:
    with _lock:
        _cache.clear()
