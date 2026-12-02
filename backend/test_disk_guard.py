"""磁盘熔断闸门（2026-12-02 事故）。

三个真实失效点，每个都要有用例锁死：
  1. free_space_on_disk 上报 0（磁盘真写满）时旧代码 `free_space > 0` 不成立 → 不熔断；
  2. subscription_paused 只在进程内存，重启即丢，dispatcher / 闸门读不到 → 新下载继续落盘；
  3. 只在首次低于阈值时暂停一次，后续新进的种子不补暂停。

测试全部用假 qB / 假 DB，绝不触碰真实 qB 与磁盘。
"""
import json
import logging
import threading
from types import SimpleNamespace

import qb_quiet_hours
from download_service import DownloadService
from maintenance_service import MaintenanceService
from task_registry import TaskRegistry


class MemDB:
    def __init__(self, initial=None):
        self.store = dict(initial or {})
        self.events = []

    def get_config(self, key):
        return self.store.get(key)

    def set_config(self, key, value):
        self.store[key] = value

    def record_lifecycle_event(self, *args, **kwargs):
        self.events.append((args, kwargs))


class FakeDB:
    """给 DownloadService 用：只读熔断状态，其余闸门返回放行。"""

    def __init__(self, guard_store):
        self.guard_store = guard_store
        self.events = []

    def get_config(self, key):
        return self.guard_store.get(key)

    def get_active_queue_entry(self, **kwargs):
        return None

    def is_movie_downloaded(self, movie_id):
        return False

    def get_local_file(self, movie_id):
        return None

    def is_movie_pending(self, movie_id):
        return False

    def count_download_queue_since(self, *args, **kwargs):
        return 0

    def record_lifecycle_event(self, *args, **kwargs):
        self.events.append((args, kwargs))


class FakeQB:
    def __init__(self, free_bytes, torrents=None):
        self.free_bytes = free_bytes
        self.torrents = torrents or []
        self.pause_calls = []
        self.resume_calls = []

    def get_server_state(self, session, base_url):
        return {"free_space_on_disk": self.free_bytes}

    def get_torrents(self, session, base_url, tag=None):
        return self.torrents

    def pause_torrents(self, session, base_url, hashes="all"):
        self.pause_calls.append(hashes)
        return True

    def resume_torrents(self, session, base_url, hashes="all"):
        self.resume_calls.append(hashes)
        return True


def make_maintenance(db, qb, *, box=None, threshold=100 * 1024**3, registry=None):
    box = box if box is not None else {"paused": False}

    def get_paused():
        value = db.get_config(MaintenanceService.DISK_GUARD_ACTIVE_KEY)
        if value is not None:
            return str(value).lower() in ("1", "true", "yes", "on")
        return box["paused"]

    def set_paused(value):
        box["paused"] = bool(value)
        db.set_config(MaintenanceService.DISK_GUARD_ACTIVE_KEY, bool(value))

    # 禁用本地挂载点读取，强制走假 qB 的可控数值
    db.set_config(MaintenanceService.DISK_MONITOR_PATH_KEY, "")
    return MaintenanceService(
        db=db,
        qb_api=qb,
        config=SimpleNamespace(DISK_MONITOR_INTERVAL=60, CACHE_SIZE_LIMIT_GB=10.0),
        task_registry=registry or TaskRegistry(),
        scraper=SimpleNamespace(),
        logger=logging.getLogger("test_disk_guard"),
        stop_event=threading.Event(),
        cover_cache_dir=".",
        cache_cleanup_image_suffixes={".jpg"},
        pending_scan_interval_seconds=60,
        information_flow_preload_pages=1,
        get_qb_session=lambda: (object(), "http://qb.local"),
        get_disk_threshold_bytes=lambda: threshold,
        get_subscription_paused=get_paused,
        set_subscription_paused=set_paused,
        safe_number=lambda value, default=0.0: float(value) if value is not None else default,
        safe_exception_label=lambda exc: type(exc).__name__,
        display_path_for_log=lambda path: str(path),
        normalize_magnet_url=lambda magnet: magnet,
        evaluate_download_permission=lambda *a, **kw: {"allowed": True, "reasons": []},
        queue_download_if_absent=lambda *a, **kw: {"queued": True},
        select_due_pending_downloads=lambda rows, limit=50: [],
        summarize_pending_downloads=lambda rows: {},
        is_pending_exhausted=lambda item: False,
        no_magnet_max_attempts=5,
        preload_information_flow_cache=lambda **kw: None,
        is_safe_cache_file=lambda *a, **kw: True,
    )


def test_free_space_zero_triggers_guard(monkeypatch):
    """磁盘被写满（free_space_on_disk=0）必须熔断，而不是当作读不到放行。"""
    monkeypatch.setattr(qb_quiet_hours, "is_active_now", lambda _db: False)
    db = MemDB()
    qb = FakeQB(free_bytes=0)
    svc = make_maintenance(db, qb)

    svc.check_disk_space_logic(trigger_source="auto")

    assert db.get_config(MaintenanceService.DISK_GUARD_ACTIVE_KEY) is True
    assert svc.is_disk_guard_active() is True


def test_guard_survives_restart_and_blocks_permission_gate():
    """熔断落库：新进程（新 service）仍判定为熔断，闸门拒绝新下载。"""
    db = MemDB()
    db.set_config(MaintenanceService.DISK_GUARD_ACTIVE_KEY, True)

    seen = {"guard": None}

    def guard_probe():
        seen["guard"] = db.get_config(MaintenanceService.DISK_GUARD_ACTIVE_KEY)
        return str(seen["guard"]).lower() in ("1", "true", "yes", "on")

    service = DownloadService(
        db=FakeDB(db.store),
        qb_api=FakeQB(free_bytes=10**13),  # qB 上报充足，旧代码只看这里 → 放行
        config=SimpleNamespace(DOWNLOAD_DISPATCHER_INTERVAL=1),
        task_registry=TaskRegistry(),
        logger=logging.getLogger("test_disk_guard_gate"),
        stop_event=threading.Event(),
        normalize_magnet_url=lambda url: url,
        get_bool_config=lambda key, fallback: fallback,
        get_automation_mode=lambda: "auto_approve_low_risk",
        get_auto_download_daily_limit=lambda: 10,
        get_today_start_ts=lambda: 0,
        get_qb_session=lambda: (object(), "http://qb.local"),
        get_disk_threshold_bytes=lambda: 100 * 1024**3,
        safe_exception_label=lambda exc: type(exc).__name__,
        display_value_for_log=str,
        display_path_for_log=str,
        safe_number=lambda value, default=0: float(value or default),
        parse_int_value=lambda value, default=0, minimum=None: int(value or default),
        extract_movie_id_from_text=lambda text: None,
        get_qb_delivery_folder=lambda: "/hp/_incoming",
        is_disk_guard_active=guard_probe,
    )

    result = service.evaluate_download_permission(
        "some-id", "magnet:?xt=urn:btih:" + "a" * 40, "title", "http://src"
    )
    assert result["allowed"] is False
    assert "disk_space_exhausted" in result["reasons"]
    assert seen["guard"] is True


def test_guard_triggers_when_qb_unreachable_but_local_mount_full(monkeypatch):
    """qB 反代 502 期间本地挂载点仍满 → 必须熔断，不能因为 qB 不在就放行。"""
    monkeypatch.setattr(qb_quiet_hours, "is_active_now", lambda _db: False)
    db = MemDB()
    qb = FakeQB(free_bytes=10**13)
    svc = make_maintenance(db, qb)
    svc.get_qb_session = lambda: (None, None)
    monkeypatch.setattr(MaintenanceService, "_is_mount_point", lambda self, path: True)
    monkeypatch.setattr(
        "backend.maintenance_service.shutil.disk_usage",
        lambda path: SimpleNamespace(free=0),
    )

    svc.check_disk_space_logic(trigger_source="auto")

    assert db.get_config(MaintenanceService.DISK_GUARD_ACTIVE_KEY) is True


def test_subsequent_low_space_round_repauses_new_torrents(monkeypatch):
    """连续低空间：第二轮新进的种子也要被暂停，不是只在首次触发时暂停。"""
    monkeypatch.setattr(qb_quiet_hours, "is_active_now", lambda _db: False)
    db = MemDB()
    qb = FakeQB(
        free_bytes=1 * 1024**3,
        torrents=[{"hash": "aaa111", "state": "downloading", "tags": "jav"}],
    )
    svc = make_maintenance(db, qb)

    svc.check_disk_space_logic(trigger_source="auto")
    assert qb.pause_calls == [["aaa111"]]

    # 第二轮：新种子进队列，旧种子已被暂停（不在活跃列表）
    qb.torrents = [
        {"hash": "aaa111", "state": "pausedDL", "tags": "jav"},
        {"hash": "bbb222", "state": "downloading", "tags": "jav, BusTerminal"},
    ]
    svc.check_disk_space_logic(trigger_source="auto")
    assert qb.pause_calls[-1] == ["bbb222"]
