"""水位线实时闸门（2026-12-02 二次事故）。

熔断标志每 60s 才更新一次，而 qB preallocate_all=True 加种瞬间按完整体积
占位 —— 这个窗口里 dispatcher 每 5s 一轮、一轮 5 个种，可以把空间打穿。
真实修复必须在每个种提交前现读现判，水位线到顶就停，任务留 pending 清单。

测试全部用假 qB / 假 DB，不触碰真实 qB 与磁盘。
"""
import logging
import threading
from types import SimpleNamespace

from download_service import DownloadService
from task_registry import TaskRegistry

GB = 1024 ** 3


class QueueDB:
    """记录 pending 任务是否被动过（defer / 状态改写都算失败）。"""

    def __init__(self, pending, free_config=None):
        self.pending = pending
        self.config = dict(free_config or {})
        self.deferred = []
        self.status_changes = []

    def get_config(self, key):
        return self.config.get(key)

    def get_pending_downloads(self, limit=5):
        return self.pending[:limit]

    def get_downloaded_movie_ids(self, movie_ids):
        return set()

    def get_local_file_movie_ids(self, movie_ids):
        return set()

    def defer_download_for_external_service(self, task_id, error, **kwargs):
        self.deferred.append((task_id, error))

    def update_download_status(self, task_id, status, *args, **kwargs):
        self.status_changes.append((task_id, status))

    def get_active_queue_entry(self, **kwargs):
        return None

    def record_lifecycle_event(self, *args, **kwargs):
        pass


class HeadroomQB:
    """任何加种动作都算失败：水位线到顶时不该碰 qB。"""

    def __getattr__(self, name):
        raise AssertionError("qB touched when watermark reached: " + name)


class SuccessRegistry:
    def __init__(self):
        self.summaries = []

    def mark_success(self, name, **kwargs):
        self.summaries.append((name, kwargs.get("summary")))

    def mark_error(self, name, exc):
        raise AssertionError("unexpected task error: " + name)


class OneRoundStop:
    """dispatcher 跑一轮就退出。"""

    def __init__(self):
        self.done = False

    def is_set(self):
        return self.done

    def wait(self, seconds):
        self.done = True
        return True


def make_service(db, *, free_bytes, qb=None, threshold=720 * GB):
    return DownloadService(
        db=db,
        qb_api=qb if qb is not None else HeadroomQB(),
        config=SimpleNamespace(DOWNLOAD_DISPATCHER_INTERVAL=1),
        task_registry=SuccessRegistry(),
        logger=logging.getLogger("test_disk_headroom"),
        stop_event=OneRoundStop(),
        normalize_magnet_url=lambda url: url,
        get_bool_config=lambda key, fallback: fallback,
        get_automation_mode=lambda: "auto_approve_low_risk",
        get_auto_download_daily_limit=lambda: 10,
        get_today_start_ts=lambda: 0,
        get_qb_session=lambda: (object(), "http://qb.local"),
        get_disk_threshold_bytes=lambda: threshold,
        safe_exception_label=lambda exc: type(exc).__name__,
        display_value_for_log=str,
        display_path_for_log=str,
        safe_number=lambda value, default=0: float(value) if value is not None else default,
        parse_int_value=lambda value, default=0, minimum=None: int(value or default),
        extract_movie_id_from_text=lambda text: None,
        get_qb_delivery_folder=lambda: "/hp/_incoming",
        is_quiet_now=lambda: False,
        is_disk_guard_active=lambda: False,
        get_free_space_bytes=lambda: free_bytes,
    )


PENDING = [
    {
        "id": "task-1",
        "movie_id": "mid-1",
        "title": "TEST-001",
        "magnet": "magnet:?xt=urn:btih:" + "a" * 40,
    },
    {
        "id": "task-2",
        "movie_id": "mid-2",
        "title": "TEST-002",
        "magnet": "magnet:?xt=urn:btih:" + "b" * 40,
    },
]


def test_watermark_reached_keeps_tasks_pending_without_touching_qb():
    """水位线到顶：不提交、不 defer、不改状态，任务原样留暂存清单。"""
    db = QueueDB(PENDING)
    # 余量 700GB < 阈值 720GB + 预留 50GB
    service = make_service(db, free_bytes=700 * GB)
    service.download_dispatcher_task()

    assert db.deferred == []
    assert db.status_changes == []
    assert db.get_pending_downloads(limit=5) == PENDING
    summary = dict(service.task_registry.summaries).get("download_dispatcher_task")
    assert summary is not None
    assert summary["headroom_blocked"] is True
    assert summary["submitted_count"] == 0
    assert summary["pending_count"] == 2


def test_headroom_includes_prealloc_reserve():
    """余量虽高于阈值，但扣不掉一个大种的 preallocate，也必须停。"""
    db = QueueDB(PENDING, {"disk_prealloc_reserve_gb": 50})
    # 730GB > 720GB 阈值，但 < 720+50=770GB，含预留后不许提交
    service = make_service(db, free_bytes=730 * GB)
    service.download_dispatcher_task()

    assert db.deferred == []
    assert db.status_changes == []
    summary = dict(service.task_registry.summaries).get("download_dispatcher_task")
    assert summary["headroom_blocked"] is True
    assert summary["submitted_count"] == 0


def test_headroom_ok_allows_dispatch():
    """余量充足时正常放行（确认闸门没把正常路径也堵死）。"""
    class RecordingQB:
        def __init__(self):
            self.added = []

        def add_magnet(self, session, base_url, **kwargs):
            self.added.append(kwargs)
            return True

    db = QueueDB(PENDING)
    qb = RecordingQB()
    # 900GB > 720+50=770GB，放行
    service = make_service(db, free_bytes=900 * GB, qb=qb)
    # 选片策略会再查 qB，给个最小实现避免 AttributeError
    service.apply_post_add_file_policy = lambda *a, **kw: {"filtered": False, "reason": "test"}
    service.magnet_infohash = lambda magnet: "abc123"
    service.download_dispatcher_task()

    assert len(qb.added) == 2
    assert db.status_changes == [("task-1", "submitted"), ("task-2", "submitted")]
