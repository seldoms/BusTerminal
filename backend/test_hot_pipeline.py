"""热榜下载链路快照（/api/jable/hot/pipeline 的数据层，2026-11-15）。

面板要回答的是「为什么这一轮没下来片」，所以每一道闸门都必须反映真实配置，
而不是前端自己猜。这里用 fake db + 打桩的自动化/静默读取锁死这几个判断。
"""
from types import SimpleNamespace

import main


class _FakeDB:
    def __init__(self, values=None, stats=None, queued_today=0):
        self.values = dict(values or {})
        self._stats = stats or {"total": 0, "by_status": {}, "last_added_at": None}
        self.queued_today = queued_today
        self.queue_calls = []

    def get_config(self, key):
        return self.values.get(key)

    def get_jable_hot_stats(self, since_ts=None):
        return dict(self._stats)

    def count_download_queue_since(self, since_ts, automated_only=True):
        self.queue_calls.append((since_ts, automated_only))
        return self.queued_today


def _patch(monkeypatch, db, *, automation=None, quiet=False, quiet_cfg=None):
    monkeypatch.setattr(main, "db", db)
    settings = automation if automation is not None else {
        "automation_mode": "auto_approve_low_risk",
        "auto_download_enabled": True,
    }
    monkeypatch.setattr(
        main, "get_automation_service", lambda: SimpleNamespace(get_settings=lambda: settings)
    )
    monkeypatch.setattr(main.qb_quiet_hours, "is_active_now", lambda _db, _now=None: quiet)
    monkeypatch.setattr(
        main.qb_quiet_hours,
        "load_config",
        lambda _db: dict(quiet_cfg or {"enabled": False, "windows": []}),
    )


def _gate(payload, key):
    for item in payload["gates"]:
        if item["key"] == key:
            return item
    raise AssertionError("missing gate: %s" % key)


def test_pipeline_reports_policy_and_slots(monkeypatch):
    db = _FakeDB(
        {
            "jable_hot_auto_download": True,
            "jable_hot_periods": ["month", "today"],
            "jable_hot_items_per_period": 12,
            "auto_download_daily_limit": 5,
            "jable_hot_last_slot": "2026-11-15 08:00",
        }
    )
    _patch(monkeypatch, db)
    payload = main.build_hot_pipeline_payload()

    assert payload["enabled"] is True
    assert payload["policy"]["periods"] == ["today", "month"]    # 归一化后按固定顺序
    assert payload["policy"]["items_per_period"] == 12
    assert payload["policy"]["daily_limit"] == 5
    assert payload["policy"]["preferred_resolution"] == "1080P"
    assert payload["slots"] == ["08:00", "18:00"]
    assert payload["last_slot"] == "2026-11-15 08:00"
    assert payload["next_slot_at"] and payload["next_slot_at"].startswith("20")
    assert db.queue_calls and db.queue_calls[0][1] is True


def test_gates_reflect_real_config(monkeypatch):
    db = _FakeDB({"auto_download_daily_limit": -1}, queued_today=9)
    _patch(
        monkeypatch,
        db,
        automation={"automation_mode": "suggest", "auto_download_enabled": False},
        quiet=True,
        quiet_cfg={"enabled": True, "windows": [{"start": "00:00", "end": "00:00", "days": [6, 7], "all_day": True}]},
    )
    payload = main.build_hot_pipeline_payload()

    assert _gate(payload, "auto_download_enabled")["ok"] is False
    assert _gate(payload, "automation_mode")["ok"] is False
    assert _gate(payload, "automation_mode")["value"] == "suggest"
    assert _gate(payload, "qb_quiet_hours")["ok"] is False
    assert _gate(payload, "qb_quiet_hours")["value"] == "静默中"
    # -1 = 不限制，即使今日已入队 9 条也算通过
    assert _gate(payload, "daily_limit")["ok"] is True
    assert _gate(payload, "daily_limit")["value"] == "不限"
    assert payload["quiet"]["active"] is True
    assert payload["quiet"]["windows"][0]["label"] == "全天"


def test_daily_limit_gate_blocks_when_reached(monkeypatch):
    db = _FakeDB({"auto_download_daily_limit": 3}, queued_today=3)
    _patch(monkeypatch, db)
    payload = main.build_hot_pipeline_payload()
    gate = _gate(payload, "daily_limit")
    assert gate["ok"] is False
    assert gate["value"] == "3 / 3"


def test_stats_rows_are_stable_and_labelled(monkeypatch):
    db = _FakeDB(
        {"jable_hot_auto_download": True},
        stats={
            "total": 7,
            "by_status": {"blocked": 4, "submitted": 2, "pending": 1, "weird_new": 0},
            "last_added_at": 1794700810.66,
        },
    )
    _patch(monkeypatch, db)
    payload = main.build_hot_pipeline_payload()

    rows = payload["stats"]["all_time"]["rows"]
    keys = [row["key"] for row in rows]
    # 已知状态按固定顺序在前，未知状态补在后面
    assert keys[:3] == ["pending", "submitted", "downloaded"]
    assert keys[-1] == "weird_new"
    assert {row["key"]: row["count"] for row in rows}["blocked"] == 4
    assert payload["stats"]["all_time"]["total"] == 7
    # epoch → 本地 ISO 时间串
    assert payload["stats"]["last_added_at"].startswith("20")


def test_status_rows_helper_order_and_labels():
    rows = main._hot_status_rows({"submitted": 2, "pending": 1})
    assert [row["key"] for row in rows][:3] == ["pending", "submitted", "downloaded"]
    assert all("label" in row for row in rows)
    assert {row["key"]: row["count"] for row in rows}["downloaded"] == 0
