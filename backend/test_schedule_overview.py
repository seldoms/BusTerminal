"""一天中的定时任务总览：契约与回落（2026-11-15）。

回归背景：设置页要「可视化一天中的定时任务」，而任务定义散在
`scrape_schedule`（可配置频率）、`config.py`（env 常量）、`main.py` 的
`hour == N` 每日任务、`task_registry`（运行时状态）四处。
一旦前端自己维护一份清单就会漂移（生产实测过「28 项无入口」这种数字对不上）。
这里锁死 `build_overview()` 的字段契约，以及「读不到配置也不许抛异常」的底线。
"""
import datetime as dt

import pytest

import bi_dashboard_service
import config
import schedule_overview as so


class _FakeDB:
    """按契约：dict 存配置，取不到返回 None；也可以配置成抛异常。"""

    def __init__(self, values=None, exc=None):
        self.values = dict(values or {})
        self.exc = exc
        self.written = {}

    def get_config(self, key):
        if self.exc is not None:
            raise self.exc
        return self.values.get(key)

    def set_config(self, key, value):
        self.written[key] = value


NOW = dt.datetime(2026, 11, 15, 21, 40)  # 周日 21:40


def _overview(values=None, *, now=NOW, registry=None, exc=None):
    return so.build_overview(_FakeDB(values, exc=exc), now=now, registry=registry or {})


def _event(payload, event_id):
    for item in payload["clock"]:
        if item["id"] == event_id:
            return item
    raise AssertionError("missing clock event: %s" % event_id)


def _task(payload, task_id):
    for item in payload["interval"]:
        if item["id"] == task_id:
            return item
    raise AssertionError("missing interval task: %s" % task_id)


# ------------------------------------------------------------------ 人话格式化

@pytest.mark.parametrize(
    "seconds,expected",
    [
        (0, "不限间隔"),
        (30, "每 30 秒"),
        (60, "每 1 分钟"),
        (180, "每 3 分钟"),
        (3600, "每 1 小时"),
        (14400, "每 4 小时"),
        (86400, "每天"),
        (7 * 86400, "每 7 天"),
    ],
)
def test_human_period(seconds, expected):
    assert so.human_period(seconds) == expected


def test_human_period_random_reads_naturally():
    assert so.human_period(180, random=True) == "每轮 0~3 分钟随机"
    assert so.human_period(0, random=True) == "不限间隔"


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (30, "不到 1 分钟"),
        (1800, "30 分"),
        (3600, "1 小时"),
        (19200, "5 小时 20 分"),
        (86400, "1 天"),
        (90000, "1 天 1 小时"),
    ],
)
def test_human_gap(seconds, expected):
    assert so.human_gap(seconds) == expected


# ------------------------------------------------------------------ 时刻解析

@pytest.mark.parametrize(
    "text,expected",
    [("00:00", 0), ("08:30", 510), ("23:59", 1439), ("24:00", -1), ("8:30", -1), ("", -1), ("aa:bb", -1)],
)
def test_minutes_of_day(text, expected):
    assert so.minutes_of_day(text) == expected


# ------------------------------------------------------------------ 定点任务

def test_clock_events_times_follow_schedule_and_config():
    payload = _overview(
        {
            "jable_hot_auto_download": True,
            "jable_hot_periods": ["today", "month"],
            "jable_hot_items_per_period": 12,
            "jellyfin_host": "http://jf.local:8096",
            "auto_delete_run_hour": 5,
            "cleanup_run_hour": 4,
            "cleanup_enabled": True,
        }
    )
    hot = _event(payload, "jable_hot")
    assert hot["times"] == ["08:00", "18:00"]
    assert hot["minutes"] == [480, 1080]
    assert hot["enabled"] is True
    assert hot["detail"] == "日榜 / 月榜 × 每榜 12 条"
    assert hot["tab"] == "hot"

    assert _event(payload, "auto_delete_watched")["times"] == ["05:00"]
    assert _event(payload, "cleanup_candidate_scan")["times"] == ["04:00"]
    assert _event(payload, "jellyfin_automation_sync")["enabled"] is True


def test_jable_hot_times_come_from_scrape_schedule_override():
    payload = _overview({"scrape_schedule_v1": {"jable_hot": {"times": ["06:15", "19:45"]}}})
    assert _event(payload, "jable_hot")["times"] == ["06:15", "19:45"]


def test_disabled_clock_tasks_say_why():
    payload = _overview({})
    assert _event(payload, "auto_delete_watched")["enabled"] is False
    assert _event(payload, "bi_snapshot")["enabled"] is False
    assert _event(payload, "jellyfin_automation_sync")["enabled"] is False
    assert _event(payload, "jellyfin_automation_sync")["gate"]


def test_bi_slots_follow_refresh_mode():
    daily = _event(_overview({"bi_dashboard_enabled": True}), "bi_snapshot")
    assert daily["times"] == ["11:30"]
    twice = _event(
        _overview({"bi_dashboard_enabled": True, "bi_refresh_mode": "twice"}), "bi_snapshot"
    )
    assert twice["times"] == ["11:30", "18:00"]
    # 常量契约：与 bi_dashboard_service 的源头保持一致
    assert tuple(tuple(int(part) for part in slot.split(":")) for slot in twice["times"]) == (
        bi_dashboard_service.BI_REFRESH_SLOTS
    )


def test_missed_slot_detected_for_precise_slot_key():
    # now = 21:40，热榜两个时刻都过了，31 天记录里只有 08:00 → 18:00 那轮漏了
    payload = _overview({"jable_hot_auto_download": True, "jable_hot_last_slot": "2026-11-15 08:00"})
    assert _event(payload, "jable_hot")["missed_slots"] == ["18:00"]

    payload = _overview({"jable_hot_auto_download": True, "jable_hot_last_slot": "2026-11-15 18:00"})
    assert _event(payload, "jable_hot")["missed_slots"] == []


def test_aware_now_does_not_crash_when_last_slot_present():
    """生产回归：`local_now()` 是 aware，config 里的 slot 是 naive。

    直接比较会抛 `TypeError: can't compare offset-naive and offset-aware
    datetimes`，表现为设置页整张时间轴 500 —— 而本地 sqlite 里
    `jable_hot_last_slot` 为空（走 None 短路）恰好掩盖了这个问题。
    """
    aware = dt.datetime(2026, 11, 15, 21, 40, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    payload = _overview(
        {"jable_hot_auto_download": True, "jable_hot_last_slot": "2026-11-15 08:00"}, now=aware
    )
    assert payload["now_minutes"] == 21 * 60 + 40
    assert _event(payload, "jable_hot")["missed_slots"] == ["18:00"]
    # 输出统一成墙钟 naive，前端按 timezone 字段解释
    assert payload["now"] == "2026-11-15T21:40:00"
    assert payload["timezone"] == "Asia/Shanghai"


def test_aware_now_is_normalized_across_midnight_zone():
    """非 +08:00 的 aware 时间要换算到北京墙钟，而不是直接截断时区。"""
    utc = dt.datetime(2026, 11, 15, 13, 40, tzinfo=dt.timezone.utc)  # 北京 21:40
    payload = _overview({"jable_hot_auto_download": True}, now=utc)
    assert payload["now_minutes"] == 21 * 60 + 40
    assert payload["day_label"] == "周日"


def test_disabled_clock_task_never_reports_missed_slot():
    """停用的定点任务不该报漏跑：它本来就该不跑，标红只是噪音。"""
    payload = _overview({"jable_hot_auto_download": False, "jable_hot_last_slot": "2026-11-15 08:00"})
    event = _event(payload, "jable_hot")
    assert event["enabled"] is False
    assert event["missed_slots"] == []
    assert event["status"] == "disabled"


def test_missed_slot_for_date_granularity():
    # Jellyfin 同步只记日期：当天记过就不算漏
    payload = _overview(
        {"jellyfin_host": "http://jf", "jellyfin_automation_sync_last_date": "2026-11-15"}
    )
    assert _event(payload, "jellyfin_automation_sync")["missed_slots"] == []
    payload = _overview(
        {"jellyfin_host": "http://jf", "jellyfin_automation_sync_last_date": "2026-11-14"}
    )
    assert _event(payload, "jellyfin_automation_sync")["missed_slots"] == ["03:00"]


# ------------------------------------------------------------------ 周期任务

def test_interval_tasks_read_live_schedule():
    payload = _overview()
    assert _task(payload, "feed_preload")["period_label"] == "每 4 小时"
    assert _task(payload, "subscription_cycle")["period_label"] == "每天"
    assert _task(payload, "subtitle_backfill")["random"] is True
    assert _task(payload, "subtitle_backfill")["period_label"] == "每轮 0~3 分钟随机"
    assert _task(payload, "actress_metadata")["period_label"] == "每 7 天"

    # 改成 2 小时 → 立刻反映（唯一入口是 scrape_schedule）
    payload = _overview({"scrape_schedule_v1": {"feed_preload": {"value": 2, "unit": "hour"}}})
    assert _task(payload, "feed_preload")["seconds"] == 7200
    assert _task(payload, "feed_preload")["period_label"] == "每 2 小时"


def test_interval_tasks_env_backed_values_come_from_config():
    payload = _overview()
    assert _task(payload, "groom_torrents")["seconds"] == config.GROOM_TASK_INTERVAL
    assert _task(payload, "disk_monitor")["seconds"] == config.DISK_MONITOR_INTERVAL
    assert _task(payload, "junk_sweep")["seconds"] == config.JUNK_SWEEP_INTERVAL_SECONDS
    assert _task(payload, "amane_heal")["seconds"] == config.AMANE_HEAL_INTERVAL_SECONDS


def test_avatar_sync_is_env_gated():
    task = _task(_overview(), "actress_avatar")
    assert task["enabled"] is bool(config.GFRIENDS_AVATAR_SYNC_ENABLED)
    if not task["enabled"]:
        assert "GFRIENDS_AVATAR_SYNC_ENABLED" in task["gate"]


# ------------------------------------------------------------------ 状态 / 下一次

def test_status_derived_from_registry():
    registry = {
        "jable_hot_auto_task_loop": {"last_success_at": "2026-11-15T08:00:41", "last_error_at": None},
        "feed_preload_refresh_loop": {
            "last_success_at": "2026-11-15T20:00:00",
            "last_error_at": "2026-11-15T21:00:00",
        },
    }
    payload = _overview({"jable_hot_auto_download": True}, registry=registry)
    assert _event(payload, "jable_hot")["status"] == "ok"
    assert _event(payload, "jable_hot")["last_run_at"] == "2026-11-15T08:00:41"
    # 错误晚于成功 → 报错态
    assert _task(payload, "feed_preload")["status"] == "error"
    # 没进注册表 → waiting，不是 error
    assert _task(payload, "health_deps")["status"] == "waiting"
    assert _event(payload, "bi_snapshot")["status"] == "disabled"


def test_next_events_wrap_to_tomorrow():
    payload = _overview({"jable_hot_auto_download": True, "jellyfin_host": "http://jf"})
    upcoming = payload["next"]
    assert upcoming, "至少要有一个待发生事件"
    assert all(item["in_seconds"] > 0 for item in upcoming)
    assert upcoming == sorted(upcoming, key=lambda item: item["at"])
    assert len(upcoming) <= 4
    # 21:40 之后最近的是次日 03:00 的 Jellyfin 同步
    assert upcoming[0]["slot"] == "03:00"
    assert upcoming[0]["in_label"].endswith("后")


# ------------------------------------------------------------------ 静默窗口

def test_quiet_windows_cover_today():
    payload = _overview(
        {
            "qb_quiet_hours": {
                "enabled": True,
                "windows": [{"start": "00:00", "end": "00:00", "days": [6, 7], "all_day": True}],
            }
        }
    )
    windows = payload["windows"]
    assert windows["enabled"] is True
    assert windows["active_now"] is True
    assert windows["today"] == "周日"
    assert windows["windows"][0]["all_day"] is True
    assert windows["windows"][0]["covers_today"] is True
    assert windows["windows"][0]["day_labels"] == ["周六", "周日"]


def test_overnight_window_flagged():
    payload = _overview(
        {
            "qb_quiet_hours": {
                "enabled": True,
                "windows": [{"start": "23:30", "end": "07:00", "days": [1, 2, 3, 4, 5]}],
            }
        }
    )
    window = payload["windows"]["windows"][0]
    assert window["overnight"] is True
    assert window["covers_today"] is False   # 周日晚 21:40，工作日窗口不覆盖今天
    assert window["start_minutes"] == 1410 and window["end_minutes"] == 420


# ------------------------------------------------------------------ 契约 / 韧性

def test_overview_contract_keys():
    payload = _overview({"jable_hot_auto_download": True})
    assert payload["schema"] == so.SCHEMA_VERSION
    for key in ("now", "timezone", "now_minutes", "day_label", "clock", "interval", "windows", "next", "counts"):
        assert key in payload
    assert payload["timezone"] == "Asia/Shanghai"
    assert payload["now_minutes"] == 21 * 60 + 40
    counts = payload["counts"]
    assert counts["clock"] == len(payload["clock"])
    assert counts["interval"] == len(payload["interval"])
    assert counts["clock_enabled"] == sum(1 for item in payload["clock"] if item["enabled"])
    assert counts["failed"] == 0

    for item in payload["clock"]:
        for key in ("id", "label", "category", "category_label", "tab", "times", "minutes", "enabled", "status", "detail"):
            assert key in item, (item["id"], key)
        assert item["minutes"] and all(minute >= 0 for minute in item["minutes"])
        assert item["times"] == sorted(item["times"])

    for task in payload["interval"]:
        for key in ("id", "label", "category", "period_label", "seconds", "enabled", "status"):
            assert key in task, (task["id"], key)
        assert task["seconds"] >= 0


def test_overview_survives_broken_config():
    payload = _overview(exc=RuntimeError("db down"))
    assert payload["clock"] and payload["interval"]
    # 读不到配置就当默认：热榜时刻回落到出厂 08:00 / 18:00
    assert _event(payload, "jable_hot")["times"] == ["08:00", "18:00"]
    assert payload["windows"]["enabled"] is False


def test_categories_are_known():
    payload = _overview()
    known = set(so.CATEGORY_LABELS)
    assert {item["category"] for item in payload["clock"]} <= known
    assert {item["category"] for item in payload["interval"]} <= known
