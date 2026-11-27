"""热榜三处修复的回归测试（2026-11-18 生产实测）。

1. 热榜轮次必须 force_refresh —— 原逻辑读 4 小时前的 stale 缓存，榜单新鲜度打折；
2. pending 每轮处理量走 download_policy.hot_pending_limit —— 原硬编码 20 消化不过来；
3. 站点每页只给 24 条，不足「每榜条数」时抓第 2 页补齐 —— 生产实测两页番号零重叠。
"""
from datetime import datetime
from unittest.mock import MagicMock

from discovery_service import DiscoveryService


class _FakeDB:
    def __init__(self, values=None):
        self.values = dict(values or {})
        self.pending_calls = []
        self.saved = []

    def get_config(self, key):
        return self.values.get(key)

    def get_pending_jable_hot_items(self, limit=20):
        self.pending_calls.append(limit)
        return []

    def save_jable_hot_item(self, video_id, sort_by, title):
        self.saved.append((video_id, sort_by))

    def get_jable_hot_stats(self, since_ts=None):
        return {"total": 0, "by_status": {}, "last_added_at": None}

    def set_config(self, *args, **kwargs):
        pass


def _build_service(db=None, jable=None):
    db = db or _FakeDB()
    jable = jable or MagicMock()
    service = DiscoveryService(
        db=db,
        scraper=MagicMock(),
        jable_scraper=jable,
        discovery_scraper=MagicMock(),
        config=MagicMock(),
        logger=MagicMock(),
        stop_event=MagicMock(),
        cache_ttl_seconds=1800,
        safe_number=float,
        safe_exception_label=lambda exc: type(exc).__name__,
        display_value_for_log=str,
        normalize_magnet_url=lambda value: value,
        evaluate_download_permission=lambda *args, **kwargs: {"allowed": False},
        queue_download_if_absent=lambda *args, **kwargs: {},
        schedule_image_cache_warmup=lambda *args: None,
        task_registry=None,
    )
    service.stop_event.is_set.return_value = False
    service.scrape_budget = MagicMock()
    service.scrape_budget.try_acquire.return_value = True
    return service, db


def _page(prefix, count, start=0):
    return [{"id": f"{prefix}{i}", "title": f"t{i}"} for i in range(start, start + count)]


def test_fill_disabled_by_default_does_not_fetch_second_page():
    service, _ = _build_service()
    service.jable_scraper.get_hot_movies.return_value = _page("A", 24)

    result = service._fetch_jable_hot_list("video_viewed_today", 30)

    assert len(result) == 24
    assert service.jable_scraper.get_hot_movies.call_count == 1
    assert service.jable_scraper.get_hot_movies.call_args.kwargs["force_refresh"] is True


def test_second_page_fills_up_to_limit_with_force_refresh():
    jable = MagicMock()
    jable.get_hot_movies.side_effect = (
        lambda page, limit, sort_by, force_refresh, translate: (
            _page("A", 24) if page == 1 else _page("B", 24)
        )
    )
    service, _ = _build_service(jable=jable)

    result = service._fetch_jable_hot_list("video_viewed_today", 30, fill_second_page=True)

    assert len(result) == 30
    assert [m["id"] for m in result[:2]] == ["A0", "A1"]
    assert result[-1]["id"] == "B5"
    calls = jable.get_hot_movies.call_args_list
    assert [c.kwargs["page"] for c in calls] == [1, 2]
    assert all(c.kwargs["force_refresh"] is True for c in calls)
    assert all(c.kwargs["sort_by"] == "video_viewed_today" for c in calls)


def test_overlapping_second_page_is_deduped():
    jable = MagicMock()
    jable.get_hot_movies.side_effect = (
        lambda page, limit, sort_by, force_refresh, translate: (
            _page("A", 24) if page == 1 else _page("A", 10) + _page("B", 14)
        )
    )
    service, _ = _build_service(jable=jable)

    result = service._fetch_jable_hot_list("video_viewed_week", 30, fill_second_page=True)

    ids = [m["id"] for m in result]
    assert len(ids) == 30
    assert len(set(ids)) == 30
    assert ids[-1] == "B5"  # 24 个 A + 6 个去重后的 B 就凑满 30


def test_second_page_failure_keeps_first_page_results():
    jable = MagicMock()
    jable.get_hot_movies.side_effect = (
        lambda page, limit, sort_by, force_refresh, translate: (
            _page("A", 24) if page == 1 else (_ for _ in ()).throw(RuntimeError("site down"))
        )
    )
    service, _ = _build_service(jable=jable)

    result = service._fetch_jable_hot_list("video_viewed_month", 30, fill_second_page=True)

    assert len(result) == 24
    service.logger.warning.assert_called_once()


def test_cycle_uses_configured_pending_limit_and_realtime_list():
    db = _FakeDB({"jable_hot_periods": ["today"], "jable_hot_pending_limit": 55})
    jable = MagicMock()
    jable.get_hot_movies.side_effect = (
        lambda page, limit, sort_by, force_refresh, translate: (
            _page("A", 24) if page == 1 else _page("B", 24)
        )
    )
    service, db = _build_service(db=db, jable=jable)

    summary = service._run_jable_hot_discovery_cycle(datetime(2026, 11, 18, 8, 0))

    assert summary["fetched"] == 24
    assert summary["lists"] == 1
    assert summary["pending_limit"] == 55
    assert summary["fill_second_page"] is False
    assert db.pending_calls == [55]
    assert len(db.saved) == 24
    assert len(jable.get_hot_movies.call_args_list) == 1  # 默认不硬凑，不抓第 2 页
    assert all(c.kwargs["force_refresh"] is True for c in jable.get_hot_movies.call_args_list)


def test_cycle_defaults_pending_limit_to_40():
    service, db = _build_service()
    service.jable_scraper.get_hot_movies.return_value = _page("A", 24)

    summary = service._run_jable_hot_discovery_cycle(datetime(2026, 11, 18, 18, 0))

    assert summary["pending_limit"] == 40
    assert db.pending_calls == [40]


def test_cycle_passes_fill_second_page_switch_to_fetcher():
    db = _FakeDB({
        "jable_hot_periods": ["today"],
        "jable_hot_fill_second_page": True,
    })
    jable = MagicMock()
    jable.get_hot_movies.side_effect = (
        lambda page, limit, sort_by, force_refresh, translate: (
            _page("A", 24) if page == 1 else _page("B", 24)
        )
    )
    service, _ = _build_service(db=db, jable=jable)

    summary = service._run_jable_hot_discovery_cycle(datetime(2026, 11, 18, 8, 0))

    assert summary["fill_second_page"] is True
    assert summary["fetched"] == 30
    assert len(jable.get_hot_movies.call_args_list) == 2
