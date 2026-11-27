"""qB API 超时与 sync/maindata 增量缓存回归（KI-085）。

生产 2026-11-17：groom / 磁盘监控每轮报 ReadTimeout，根因是
get_server_state 不带 rid 拉 26MB 全量，而超时硬编码 5s。
"""
import sys
from types import SimpleNamespace

import pytest

import qb_api

# test_lifecycle_scenario 在模块加载时把 qb_api.get_server_state 全局替换成
# 固定 10TB 的 lambda 且不还原（跨用例共享状态）。取它保存的原函数引用，
# 否则本文件的增量缓存断言会拿到假值。
try:
    import main as _main

    _REAL_GET_SERVER_STATE = getattr(
        _main, "_real_qb_get_server_state_for_tests", qb_api.get_server_state
    )
except Exception:  # noqa: BLE001
    _REAL_GET_SERVER_STATE = qb_api.get_server_state


class FakeResp:
    def __init__(self, payload, ok=True):
        self.payload = payload
        self.ok = ok
        self.status_code = 200 if ok else 500

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params, timeout))
        return FakeResp(self.responses.pop(0))


@pytest.fixture(autouse=True)
def _clean_state_cache(monkeypatch):
    qb_api._maindata_cache.clear()
    monkeypatch.setattr(qb_api, "get_server_state", _REAL_GET_SERVER_STATE)
    yield
    qb_api._maindata_cache.clear()


def test_api_timeout_reads_db_override(monkeypatch):
    class FakeDB:
        def get_config(self, key):
            assert key == "qb_api_timeout_seconds"
            return "37.5"

    monkeypatch.setitem(sys.modules, "database", SimpleNamespace(db=FakeDB()))
    assert qb_api.api_timeout() == 37.5


def test_api_timeout_ignores_out_of_range_and_bad_values(monkeypatch):
    for raw in ("3", "121", "abc", ""):
        class FakeDB:
            def get_config(self, key, value=raw):
                return value

        monkeypatch.setitem(sys.modules, "database", SimpleNamespace(db=FakeDB()))
        assert qb_api.api_timeout() == 20.0


def test_server_state_uses_incremental_rid_and_keeps_free_space(monkeypatch):
    monkeypatch.setattr(qb_api, "api_timeout", lambda: 20.0)
    session = FakeSession([
        {
            "rid": 1,
            "full_update": True,
            "server_state": {"free_space_on_disk": 100, "dl_info_speed": 5},
            "torrents": {"a": {}},
        },
        {"rid": 2, "server_state": {"dl_info_speed": 9}, "torrents": {"b": {}}},
    ])

    first = qb_api.get_server_state(session, "http://qb:8086")
    second = qb_api.get_server_state(session, "http://qb:8086")

    assert first["free_space_on_disk"] == 100
    # 增量响应里没有 free_space_on_disk —— 合并后必须保留，否则磁盘监控会误判为 0 而暂停下载
    assert second["free_space_on_disk"] == 100
    assert second["dl_info_speed"] == 9
    assert session.calls[0][1] == {"rid": 0}
    assert session.calls[1][1] == {"rid": 1}
    assert all(call[2] == 20.0 for call in session.calls)


def test_server_state_full_update_replaces_cache(monkeypatch):
    monkeypatch.setattr(qb_api, "api_timeout", lambda: 20.0)
    session = FakeSession([
        {"rid": 7, "full_update": True, "server_state": {"free_space_on_disk": 500}},
        {"rid": 8, "full_update": True, "server_state": {"free_space_on_disk": 250}},
    ])
    assert qb_api.get_server_state(session, "http://qb:8086")["free_space_on_disk"] == 500
    assert qb_api.get_server_state(session, "http://qb:8086")["free_space_on_disk"] == 250
    assert session.calls[1][1] == {"rid": 7}


def test_get_torrents_uses_configured_timeout(monkeypatch):
    monkeypatch.setattr(qb_api, "api_timeout", lambda: 33.0)
    session = FakeSession([{"rid": 1, "full_update": True, "server_state": {}}])
    monkeypatch.setattr(qb_api, "_raise_if_auth_failed", lambda resp: None)
    qb_api.get_torrents(session, "http://qb:8086")
    assert session.calls[0][2] == 33.0
