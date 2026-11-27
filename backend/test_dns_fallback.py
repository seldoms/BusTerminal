"""dns_fallback 与 scrapling_adapter 日志副作用回归测试。

重点覆盖两件生产事故：
1. 系统 DNS 假死时，出网请求能自动切到设置页配置的备用 DNS；
2. scrapling 抓取异常后，不能把进程级 logging.disable 留在非 0 值
   （2026-11-16 生产日志静默 17 小时的根因）。
"""
import logging
import socket
import struct

import pytest

import dns_fallback
import config
import scrapling_adapter
from system_config_service import SystemConfigService, valid_dns_servers


class _EmptyDB:
    def get_config(self, key):
        return None


def _service():
    return SystemConfigService(
        db=_EmptyDB(),
        config=config,
        normalize_qb_root_path=lambda value: value,
        default_jellyfin_library_name="黄片",
    )


def test_system_config_payload_exposes_dns_keys():
    payload = _service().payload()
    assert payload["dns_fallback_enabled"] is True
    assert payload["dns_servers"] == dns_fallback.DEFAULT_DNS_SERVERS_TEXT


@pytest.mark.parametrize("raw,valid", [
    (None, True), ("", True), ("1.1.1.1", True),
    ("1.1.1.1, 8.8.8.8", True), ("1.1.1.1;8.8.8.8 9.9.9.9", True),
    ("not-an-ip", False), ("1.1.1.1, 2001:4860::8888", False),
    (", ".join(f"10.0.0.{i}" for i in range(1, 12)), False),
])
def test_valid_dns_servers(raw, valid):
    assert valid_dns_servers(raw) is valid


def test_validate_payload_rejects_bad_dns_servers():
    assert "dns_servers_invalid" in _service().validate_payload({"dns_servers": "abc"})
    assert "dns_servers_invalid" not in _service().validate_payload({"dns_servers": "1.1.1.1"})


def _dns_response(hostname, ips, tid=1234):
    question = b""
    for label in hostname.split("."):
        question += bytes([len(label)]) + label.encode()
    question += b"\x00" + struct.pack(">HH", 1, 1)
    header = struct.pack(">HHHHHH", tid, 0x8180, 1, len(ips), 0, 0)
    answers = b""
    for ip in ips:
        answers += b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 300, 4) + socket.inet_aton(ip)
    return header + question + answers


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    dns_fallback.clear_cache()
    monkeypatch.setattr(dns_fallback, "_db_get", lambda key: None)
    monkeypatch.setattr(dns_fallback, "_stats", {
        "fallback_count": 0,
        "last_fallback_at": None,
        "last_server": None,
        "last_error": None,
    })
    monkeypatch.setattr(dns_fallback, "_last_log_at", 0.0)
    yield
    dns_fallback.uninstall()
    dns_fallback.clear_cache()


@pytest.mark.parametrize("raw,expected", [
    (None, list(dns_fallback.DEFAULT_DNS_SERVERS)),
    ("", list(dns_fallback.DEFAULT_DNS_SERVERS)),
    ("1.1.1.1, 8.8.8.8", ["1.1.1.1", "8.8.8.8"]),
    ("1.1.1.1;8.8.8.8 9.9.9.9", ["1.1.1.1", "8.8.8.8", "9.9.9.9"]),
    (["1.1.1.1", "1.1.1.1"], ["1.1.1.1"]),
    ("not-an-ip", list(dns_fallback.DEFAULT_DNS_SERVERS)),
    ("1.1.1.1, 2001:4860:4860::8888", ["1.1.1.1"]),
])
def test_parse_servers(raw, expected):
    # 非法项全被丢弃时应回落到默认列表，保证永远有可用 DNS
    assert dns_fallback.parse_servers(raw) == expected


def test_parse_servers_limit():
    raw = ", ".join(f"10.0.0.{i}" for i in range(1, 15))
    assert len(dns_fallback.parse_servers(raw)) == dns_fallback.MAX_SERVERS


def test_parse_a_records():
    data = _dns_response("example.com", ["1.2.3.4", "5.6.7.8"], tid=4242)
    assert dns_fallback._parse_a_records(data, 4242) == ["1.2.3.4", "5.6.7.8"]


def test_parse_a_records_rejects_wrong_id_and_rcode():
    data = _dns_response("example.com", ["1.2.3.4"], tid=1)
    assert dns_fallback._parse_a_records(data, 2) == []
    broken = bytearray(data)
    broken[3] = 0x83  # NXDOMAIN
    assert dns_fallback._parse_a_records(bytes(broken), 1) == []


def _failing_getaddrinfo(*args, **kwargs):
    raise socket.gaierror("system dns down")


def test_system_resolver_success_is_untouched():
    marker = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("9.9.9.9", 443))]
    result = dns_fallback._patched_getaddrinfo(
        "example.com", 443, _orig=lambda *a, **kw: marker
    )
    assert result == marker


def test_fallback_on_system_dns_failure(monkeypatch):
    monkeypatch.setattr(dns_fallback, "query_a", lambda server, host, timeout=2.0: ["1.2.3.4"])
    result = dns_fallback._patched_getaddrinfo(
        "qb.example.com", 16601, _orig=_failing_getaddrinfo
    )
    assert result == [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", 16601))]
    assert dns_fallback.status()["fallback_count"] == 1
    assert dns_fallback.status()["active"] is True


def test_fallback_keeps_keyword_arguments(monkeypatch):
    monkeypatch.setattr(dns_fallback, "query_a", lambda server, host, timeout=2.0: ["1.2.3.4"])
    result = dns_fallback._patched_getaddrinfo(
        "qb.example.com", "443", family=0, type=socket.SOCK_STREAM, proto=6,
        _orig=lambda *a, **kw: (_ for _ in ()).throw(socket.gaierror("down")),
    )
    assert result[0][4] == ("1.2.3.4", 443)
    assert result[0][1] == socket.SOCK_STREAM
    assert result[0][2] == 6


def test_fallback_tries_next_server(monkeypatch):
    calls = []

    def fake_query(server, host, timeout=2.0):
        calls.append(server)
        return [] if server == "223.5.5.5" else ["1.2.3.4"]

    monkeypatch.setattr(dns_fallback, "query_a", fake_query)
    result = dns_fallback._patched_getaddrinfo("example.com", 80, _orig=_failing_getaddrinfo)
    assert result[0][4][0] == "1.2.3.4"
    assert calls[0] == "223.5.5.5"
    assert dns_fallback.status()["last_server"] == calls[-1]


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "bus_postgres", "foo.local"])
def test_internal_and_ip_hosts_are_not_fallback(host, monkeypatch):
    monkeypatch.setattr(dns_fallback, "query_a", lambda *a, **kw: pytest.fail("should not query DNS"))
    with pytest.raises(socket.gaierror):
        dns_fallback._patched_getaddrinfo(host, 80, _orig=_failing_getaddrinfo)


def test_ipv6_family_not_fallback(monkeypatch):
    monkeypatch.setattr(dns_fallback, "query_a", lambda *a, **kw: pytest.fail("should not query DNS"))
    with pytest.raises(socket.gaierror):
        dns_fallback._patched_getaddrinfo(
            "example.com", 443, socket.AF_INET6, _orig=_failing_getaddrinfo
        )


def test_disabled_switch_falls_through(monkeypatch):
    monkeypatch.setattr(dns_fallback, "_db_get", lambda key: "false" if key == "dns_fallback_enabled" else None)
    monkeypatch.setattr(dns_fallback, "query_a", lambda *a, **kw: pytest.fail("should not query DNS"))
    assert dns_fallback.enabled() is False
    with pytest.raises(socket.gaierror):
        dns_fallback._patched_getaddrinfo("example.com", 443, _orig=_failing_getaddrinfo)


def test_custom_servers_from_config(monkeypatch):
    monkeypatch.setattr(
        dns_fallback, "_db_get",
        lambda key: "192.0.2.10, 9.9.9.9" if key == "dns_servers" else None,
    )
    seen = []
    monkeypatch.setattr(
        dns_fallback, "query_a",
        lambda server, host, timeout=2.0: (seen.append(server), ["1.2.3.4"])[1],
    )
    dns_fallback._patched_getaddrinfo("example.com", 443, _orig=_failing_getaddrinfo)
    assert seen == ["192.0.2.10"]


def test_install_is_idempotent():
    original = socket.getaddrinfo
    assert dns_fallback.install() is True
    patched = socket.getaddrinfo
    assert dns_fallback.install() is False
    assert socket.getaddrinfo is patched
    dns_fallback.uninstall()
    assert socket.getaddrinfo is original


def test_scrapling_failure_does_not_disable_global_logging(monkeypatch):
    """回归：logging.disable 是进程级全局开关，异常路径遗留会让所有日志消失。"""
    class FakeFetcher:
        @staticmethod
        def get(url, **kwargs):
            raise RuntimeError("curl dns failure")

    monkeypatch.setattr("scrapling.fetchers.Fetcher", FakeFetcher)
    logging.disable(0)
    before = logging.root.manager.disable
    body, status, error = scrapling_adapter.fetch_html_with_scrapling("https://example.com")
    assert body is None and status is None and error == "RuntimeError"
    assert logging.root.manager.disable == before == 0


def test_scrapling_dns_error_falls_back_to_requests(monkeypatch):
    """libcurl 不走 Python DNS 兜底，DNSError 时降级到 requests 让抓取恢复。"""
    class DNSError(Exception):
        pass

    class FakeFetcher:
        @staticmethod
        def get(url, **kwargs):
            raise DNSError("curl: (6) Could not resolve host")

    class FakeResponse:
        status_code = 200
        content = b"<html>recovered</html>"
        url = "https://example.com"

    monkeypatch.setattr("scrapling.fetchers.Fetcher", FakeFetcher)
    monkeypatch.setattr("requests.get", lambda url, **kwargs: FakeResponse())
    body, status, final_url = scrapling_adapter.fetch_html_with_scrapling("https://example.com")
    assert body == b"<html>recovered</html>"
    assert status == 200
    assert final_url == "https://example.com"


def test_scrapling_requests_fallback_failure_keeps_error(monkeypatch):
    class DNSError(Exception):
        pass

    class FakeFetcher:
        @staticmethod
        def get(url, **kwargs):
            raise DNSError("curl: (6) Could not resolve host")

    def broken_get(url, **kwargs):
        raise ConnectionError("still down")

    monkeypatch.setattr("scrapling.fetchers.Fetcher", FakeFetcher)
    monkeypatch.setattr("requests.get", broken_get)
    body, status, error = scrapling_adapter.fetch_html_with_scrapling("https://example.com")
    assert body is None and status is None and error == "ConnectionError"


def test_active_dns_fallback_skips_libcurl(monkeypatch):
    """系统 DNS 处于降级状态时直接走 requests，避免 libcurl 白重试两次刷 ERROR。"""
    class NeverCalledFetcher:
        @staticmethod
        def get(url, **kwargs):
            pytest.fail("scrapling should be skipped while DNS fallback is active")

    class FakeResponse:
        status_code = 200
        content = b"direct"
        url = "https://example.com"

    seen = {}

    def fake_get(url, **kwargs):
        seen.update(kwargs)
        return FakeResponse()

    monkeypatch.setattr(dns_fallback, "active", lambda: True)
    monkeypatch.setattr("scrapling.fetchers.Fetcher", NeverCalledFetcher)
    monkeypatch.setattr("requests.get", fake_get)
    body, status, _ = scrapling_adapter.fetch_html_with_scrapling("https://example.com", timeout=8)
    assert body == b"direct" and status == 200
    assert seen["verify"] is False and seen["timeout"] == 8
    assert "Chrome" in seen["headers"]["User-Agent"]


def test_inactive_dns_fallback_still_uses_scrapling(monkeypatch):
    class FakePage:
        body = b"browser"
        status = 200
        url = "https://example.com"

    class FakeFetcher:
        @staticmethod
        def get(url, **kwargs):
            return FakePage()

    monkeypatch.setattr(dns_fallback, "active", lambda: False)
    monkeypatch.setattr("scrapling.fetchers.Fetcher", FakeFetcher)
    monkeypatch.setattr("requests.get", lambda *a, **kw: pytest.fail("should not use requests"))
    body, status, _ = scrapling_adapter.fetch_html_with_scrapling("https://example.com")
    assert body == b"browser" and status == 200


def test_active_flag_requires_recent_fallback():
    assert dns_fallback.active() is False
    dns_fallback._stats["last_fallback_at"] = "2020-01-01T00:00:00+00:00"
    assert dns_fallback.active() is False
