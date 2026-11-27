"""全面体检修复回归测试（网络策略 / qB / 后台任务监控 / main.py 路由 / 开源扫描）。

覆盖：
- B5: qb_api 401/403 鉴权统一抛 QBSessionExpired、TorrentFile 去重、qb_service.build_dashboard
      去掉 get_main_data(rid=0) 全量拉取、日志脱敏、maintenance_service 磁盘恢复避让静默期与 jav 隔离
- Batch 3: scrape_monitor 消除 N×4 HTTP 风暴 + internal_session + 标准路径 + checkpoint 落库、
           ollama_translator 走 internal_session、jellyfin_service.play_item_mpv 走 internal_session、
           net_policy 线程局部与大连接池、notifier SMTP timeout=15、
           groom_torrents_task / amane_heal_loop / qb_quiet_hours_loop / junk_sweep_loop 监控上报、
           /api/download/magnet 透传 movie_id/title、/api/bi/overview stale 标记、
           webhook 在全站鉴权开启且未配 token 时告警并拒绝、translation_progress_snapshot_loop 降频
- Batch 4: dns_fallback.py 与 test_dns_fallback.py 不触发内网 IP 扫描规则
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

import net_policy
import qb_api
import qb_quiet_hours
from download_service import DownloadService
from jellyfin_service import JellyfinService
from maintenance_service import MaintenanceService
from ollama_translator import OllamaTranslator
from qb_service import QBService
from scrape_monitor import JellyfinCleanupTask
from task_registry import TaskRegistry


# ===========================================================================
# 1. B5: qb_api 鉴权与去重
# ===========================================================================


class _AuthFailResp:
    def __init__(self, status_code=403, text="Forbidden"):
        self.status_code = status_code
        self.ok = False
        self.text = text

    def json(self):
        return {}


class _AuthFailSession:
    def __init__(self, status_code=403):
        self.status_code = status_code

    def get(self, url, **kwargs):
        return _AuthFailResp(self.status_code)

    def post(self, url, **kwargs):
        return _AuthFailResp(self.status_code)


def test_qb_api_torrent_file_typeddict_has_only_file_fields():
    keys = set(qb_api.TorrentFile.__annotations__.keys())
    assert keys == {"index", "name", "size", "priority"}


def test_qb_api_get_server_state_raises_on_401_403_instead_of_returning_stale_cache(monkeypatch):
    # 使用真实函数（绕过 test_lifecycle_scenario 可能的全局桩）
    import main as _main

    real_fn = getattr(_main, "_real_qb_get_server_state_for_tests", qb_api.get_server_state)
    qb_api._maindata_cache.clear()
    base = "http://qb-auth-check.local"
    qb_api._maindata_cache[base] = {"rid": 9, "state": {"free_space_on_disk": 999}}
    try:
        for code in (401, 403):
            with pytest.raises(qb_api.QBSessionExpired) as exc_info:
                real_fn(_AuthFailSession(code), base)
            assert exc_info.value.status_code == code
    finally:
        qb_api._maindata_cache.clear()


@pytest.mark.parametrize("code", [401, 403])
def test_qb_api_write_and_file_endpoints_raise_on_auth_failure(code):
    session = _AuthFailSession(code)
    base = "http://qb-auth.local"

    with pytest.raises(qb_api.QBSessionExpired):
        qb_api.add_magnet(session, base, "magnet:?xt=urn:btih:abc")
    with pytest.raises(qb_api.QBSessionExpired):
        qb_api.get_torrent_files(session, base, "hash-1")
    with pytest.raises(qb_api.QBSessionExpired):
        qb_api.set_file_priority(session, base, "hash-1", [0], 1)
    with pytest.raises(qb_api.QBSessionExpired):
        qb_api.set_share_limits(session, base, ["hash-1"], -2, 60)
    with pytest.raises(qb_api.QBSessionExpired):
        qb_api.add_tags(session, base, ["hash-1"], "jav")
    with pytest.raises(qb_api.QBSessionExpired):
        qb_api.remove_tags(session, base, ["hash-1"], "jav")
    with pytest.raises(qb_api.QBSessionExpired):
        qb_api.pause_torrents(session, base, ["hash-1"])
    with pytest.raises(qb_api.QBSessionExpired):
        qb_api.resume_torrents(session, base, ["hash-1"])
    with pytest.raises(qb_api.QBSessionExpired):
        qb_api.delete_torrents(session, base, ["hash-1"], delete_files=False)


# ===========================================================================
# 2. B5: qb_service build_dashboard 去掉 rid=0 全量拉取 + 日志脱敏
# ===========================================================================


def _make_qb_service(fake_qb_api, *, logger=None, safe_exception_label=None):
    fake_db = SimpleNamespace(
        get_config=lambda key: None,
        set_config=lambda key, value: None,
        get_queue_stats=lambda: {"pending": 2, "submitted": 5},
    )
    fake_cfg = SimpleNamespace(QB_HOST="", QB_PORT=8080, QB_USERNAME="admin", QB_PASSWORD="", QB_VERIFY_SSL=True)
    return QBService(
        db=fake_db,
        qb_api=fake_qb_api,
        config=fake_cfg,
        logger=logger or logging.getLogger("test_qb_service"),
        safe_number=lambda v, default=0.0: float(v) if isinstance(v, (int, float)) else default,
        format_bytes=lambda b: f"{int(b)}B",
        format_speed=lambda b: f"{int(b)}B/s",
        display_value_for_log=lambda v: str(v),
        normalize_qb_root_path=lambda v: v,
        normalize_qb_hashes=lambda v: list(v or []),
        normalize_qb_category=lambda v: v,
        run_jav_file_filter_once=lambda: {"success": True},
        control_all_confirmation="CONFIRM",
        safe_exception_label=safe_exception_label or (lambda e: e.__class__.__name__),
    )


def test_qb_service_build_dashboard_uses_incremental_state_and_torrents_not_main_data():
    calls = []

    class FakeQBApi:
        QBSessionExpired = qb_api.QBSessionExpired

        @staticmethod
        def get_main_data(*args, **kwargs):
            raise AssertionError("build_dashboard must not call get_main_data (rid=0 26MB)")

        @staticmethod
        def get_server_state(session, base_url):
            calls.append("get_server_state")
            return {
                "free_space_on_disk": 700,
                "dl_info_speed": 120,
                "up_info_speed": 45,
                "alltime_dl": 9000,
            }

        @staticmethod
        def get_torrents(session, base_url):
            calls.append("get_torrents")
            return [{"total_size": 200}, {"size": 100}]

        @staticmethod
        def get_transfer_info(session, base_url):
            raise AssertionError("should reuse server_state when non-empty")

    svc = _make_qb_service(FakeQBApi)
    dashboard = svc.build_dashboard(object(), "http://qb.local")

    assert calls == ["get_server_state", "get_torrents"]
    assert dashboard["connected"] is True
    assert dashboard["configured"] is True
    assert dashboard["disk"]["free"] == 700
    assert dashboard["disk"]["used_percent"] == 30.0
    assert dashboard["transfer"]["dl_speed"] == 120
    assert dashboard["transfer"]["up_speed"] == 45
    assert dashboard["transfer"]["alltime_dl"] == 9000
    assert dashboard["torrent_count"] == 2
    assert dashboard["queue_stats"] == {"pending": 2, "submitted": 5}


def test_qb_service_logs_use_safe_exception_label_without_raw_message():
    logged = []

    class FakeLogger:
        def warning(self, msg, *args):
            logged.append(msg % args if args else msg)

        def debug(self, *args):
            pass

    class BoomQBApi:
        QBSessionExpired = qb_api.QBSessionExpired

        @staticmethod
        def get_app_version(session, base_url):
            raise requests.exceptions.ConnectionError("secret-token=12345@http://internal:8086")

    svc = _make_qb_service(
        BoomQBApi,
        logger=FakeLogger(),
        safe_exception_label=lambda exc: exc.__class__.__name__,
    )
    svc.session_provider = lambda: (object(), "http://qb.local")
    res = svc.get_status()
    assert res["success"] is False
    assert logged and "ConnectionError" in logged[0]
    assert "secret-token" not in logged[0]


# ===========================================================================
# 3. B5: maintenance_service 磁盘恢复避让静默期 + 仅操作 jav 种子 + not session 心跳
# ===========================================================================


def _make_maintenance_service(*, db, fake_qb_api, session_tuple, paused_box, registry=None):
    stop_event = threading.Event()
    return MaintenanceService(
        db=db,
        qb_api=fake_qb_api,
        config=SimpleNamespace(DISK_MONITOR_INTERVAL=60, CACHE_SIZE_LIMIT_GB=10.0),
        task_registry=registry or TaskRegistry(),
        scraper=SimpleNamespace(),
        logger=logging.getLogger("test_maintenance"),
        stop_event=stop_event,
        cover_cache_dir=".",
        cache_cleanup_image_suffixes={".jpg"},
        pending_scan_interval_seconds=60,
        information_flow_preload_pages=1,
        get_qb_session=lambda: session_tuple,
        get_disk_threshold_bytes=lambda: 100 * (1024**3),
        get_subscription_paused=lambda: paused_box["paused"],
        set_subscription_paused=lambda v: paused_box.__setitem__("paused", bool(v)),
        safe_number=lambda v, d=0.0: float(v) if v is not None else d,
        safe_exception_label=lambda e: e.__class__.__name__,
        display_path_for_log=lambda p: str(p),
        normalize_magnet_url=lambda m: m,
        evaluate_download_permission=lambda *a, **kw: {"allowed": True, "reasons": []},
        queue_download_if_absent=lambda *a, **kw: {"queued": True},
        select_due_pending_downloads=lambda rows, limit=50: [],
        summarize_pending_downloads=lambda rows: {},
        is_pending_exhausted=lambda item: False,
        no_magnet_max_attempts=5,
        preload_information_flow_cache=lambda **kw: None,
        is_safe_cache_file=lambda *a, **kw: True,
    )


class _MemDB:
    def __init__(self, initial=None):
        self.store = dict(initial or {})

    def get_config(self, key):
        return self.store.get(key)

    def set_config(self, key, value):
        self.store[key] = value


def test_disk_space_pause_and_recovery_respects_jav_tag_and_quiet_hours(monkeypatch):
    db = _MemDB()
    paused_box = {"paused": False}
    pause_calls = []
    resume_calls = []
    disk_free = {"bytes": 50 * (1024**3)}

    class FakeQBApi:
        @staticmethod
        def get_server_state(session, base_url):
            return {"free_space_on_disk": disk_free["bytes"]}

        @staticmethod
        def get_torrents(session, base_url, tag=None):
            assert tag == "jav"
            return [
                {"hash": "jav-active-1", "state": "downloading", "tags": "jav"},
                {"hash": "jav-manual-paused", "state": "pausedDL", "tags": "jav"},
            ]

        @staticmethod
        def pause_torrents(session, base_url, hashes="all"):
            pause_calls.append(hashes)
            return True

        @staticmethod
        def resume_torrents(session, base_url, hashes="all"):
            resume_calls.append(hashes)
            return True

    svc = _make_maintenance_service(
        db=db,
        fake_qb_api=FakeQBApi,
        session_tuple=(object(), "http://qb.local"),
        paused_box=paused_box,
    )

    # 1. 磁盘低于阈值：只暂停活跃的 jav 种子，绝不传 "all"，也不把用户手动暂停的计入
    svc.check_disk_space_logic(trigger_source="auto")
    assert paused_box["paused"] is True
    assert pause_calls == [["jav-active-1"]]
    assert db.get_config(MaintenanceService.DISK_PAUSED_HASHES_KEY) == ["jav-active-1"]

    # 2. 磁盘恢复但正处于静默窗口：解除订阅暂停，但绝不调用 resume_torrents
    disk_free["bytes"] = 200 * (1024**3)
    monkeypatch.setattr(qb_quiet_hours, "is_active_now", lambda _db: True)
    svc.check_disk_space_logic(trigger_source="auto")
    assert paused_box["paused"] is False
    assert resume_calls == []

    # 3. 再次进入低空间并恢复（非静默期）：只恢复自己暂停过的 jav-active-1，绝不 resume("all")
    disk_free["bytes"] = 50 * (1024**3)
    svc.check_disk_space_logic(trigger_source="auto")
    assert paused_box["paused"] is True
    disk_free["bytes"] = 200 * (1024**3)
    monkeypatch.setattr(qb_quiet_hours, "is_active_now", lambda _db: False)
    svc.check_disk_space_logic(trigger_source="auto")
    assert paused_box["paused"] is False
    assert resume_calls == [["jav-active-1"]]
    assert db.get_config(MaintenanceService.DISK_PAUSED_HASHES_KEY) == []


def test_disk_space_check_marks_heartbeat_when_qb_session_missing():
    registry = TaskRegistry()
    svc = _make_maintenance_service(
        db=_MemDB(),
        fake_qb_api=SimpleNamespace(),
        session_tuple=(None, None),
        paused_box={"paused": False},
        registry=registry,
    )
    svc.check_disk_space_logic(trigger_source="auto")
    snap = registry.snapshot()
    task = next(t for t in snap["tasks"] if t["name"] == "disk_space_monitor_task")
    assert task["last_heartbeat_at"] is not None
    assert task["last_summary"]["qb_connected"] is False


# ===========================================================================
# 4. Batch 3: scrape_monitor 消除 N×4 HTTP 风暴 + internal_session + checkpoint
# ===========================================================================


def test_scrape_monitor_consumes_userdata_in_o1_http_calls(monkeypatch):
    import scrape_monitor

    requested_urls = []
    movies = [
        {
            "Id": f"item-{i}",
            "Name": f"ABC-{i:03d} Test Movie {i}",
            "Path": f"/media/ABC-{i:03d}.mp4",
            "RunTimeTicks": 1000,
            "UserData": {
                "Played": (i % 3 == 0),
                "PlaybackPositionTicks": 900 if i % 3 == 1 else 100,
                "IsFavorite": (i % 2 == 0),
            },
        }
        for i in range(50)
    ]

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeSession:
        def get(self, url, headers=None, params=None, timeout=None):
            requested_urls.append(url)
            assert "/emby/" not in url, f"legacy /emby/ prefix must not be used: {url}"
            if url.endswith("/Library/VirtualFolders"):
                return FakeResp(200, [{"Name": "黄片", "ItemId": "lib-1"}])
            if url.endswith("/Users"):
                return FakeResp(200, [{"Id": "uid-1"}])
            if url.endswith("/Users/uid-1/Items"):
                assert params["Fields"] == "Path,UserData"
                return FakeResp(200, {"Items": movies})
            raise AssertionError(f"unexpected per-item HTTP request: {url}")

    upserted = []
    fake_db = SimpleNamespace(
        get_config=lambda key: None,
        set_config=lambda key, value: None,
        upsert_cleanup_candidate=lambda **kw: (upserted.append(kw), len(upserted))[1],
    )
    monkeypatch.setattr(scrape_monitor, "db", fake_db)
    monkeypatch.setattr(net_policy, "internal_session", lambda: FakeSession())

    task = JellyfinCleanupTask()
    task.jellyfin_url = "http://jellyfin.local:8096"
    task.jellyfin_api_key = "test-key"
    task.library_name = "黄片"
    task.progress_threshold = 80

    result = task._run_cleanup()
    assert result["status"] == "completed"
    assert result["scanned_count"] == 50
    # 50 部片只发 3 次 HTTP（VirtualFolders + Users + /Users/uid-1/Items），彻底消除 50×4=200 次风暴
    assert len(requested_urls) == 3
    # 奇数（未收藏）且 i%3 in (0, 1)（进度 100% 或 90% >= 80%）成为候选
    expected = [i for i in range(50) if (i % 2 == 1) and (i % 3 in (0, 1))]
    assert result["candidate_count"] == len(expected)
    assert len(upserted) == len(expected)


def test_scrape_monitor_daily_checkpoint_uses_gte_hour():
    assert JellyfinCleanupTask.should_run_daily(datetime(2026, 11, 26, 2, 59), 3, "") is False
    assert JellyfinCleanupTask.should_run_daily(datetime(2026, 11, 26, 3, 0), 3, "") is True
    assert JellyfinCleanupTask.should_run_daily(datetime(2026, 11, 26, 15, 0), 3, "") is True
    assert JellyfinCleanupTask.should_run_daily(datetime(2026, 11, 26, 15, 0), 3, "2026-11-26") is False
    assert JellyfinCleanupTask.should_run_daily(datetime(2026, 11, 27, 4, 0), 3, "2026-11-26") is True


# ===========================================================================
# 5. Batch 3: ollama_translator / jellyfin_service / net_policy / notifier
# ===========================================================================


def test_ollama_translator_uses_internal_session_post(monkeypatch):
    seen = {}

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "message": {"content": json.dumps(["中文标题"], ensure_ascii=False)},
                "done_reason": "stop",
                "eval_count": 10,
            }

    class FakeSession:
        def post(self, url, json=None, timeout=None):
            seen["url"] = url
            seen["json"] = json
            seen["timeout"] = timeout
            return FakeResp()

    monkeypatch.setattr(net_policy, "internal_session", lambda: FakeSession())
    tr = OllamaTranslator("http://192.168.1.10:11434", "qwen-test", timeout=42, guard=None)
    result = tr.translate_batch(["日本語タイトル"])

    assert result == {"日本語タイトル": "中文标题"}
    assert seen["url"] == "http://192.168.1.10:11434/api/chat"
    assert seen["timeout"] == 42
    assert seen["json"]["think"] is False


def test_jellyfin_play_item_mpv_uses_internal_session_and_redacts_errors(monkeypatch):
    calls = []

    class FakeResp:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeSession:
        def get(self, url, **kwargs):
            calls.append(("GET", url))
            return FakeResp(200, [{"Id": "sess-mpv-1", "Client": "Jellyfin MPV Shim"}])

        def post(self, url, **kwargs):
            calls.append(("POST", url))
            return FakeResp(204)

    monkeypatch.setattr(net_policy, "internal_session", lambda: FakeSession())
    svc = JellyfinService.__new__(JellyfinService)
    svc.jellyfin_client = SimpleNamespace(
        host="http://jf.local:8096",
        api_key="jf-key",
        reload_config=lambda: None,
    )
    svc.logger = logging.getLogger("test_jf_mpv")
    svc.safe_exception_label = lambda e: e.__class__.__name__
    svc.run_in_threadpool = lambda fn, *a, **kw: asyncio.sleep(0, result=fn(*a, **kw))

    res = asyncio.run(svc.play_item_mpv("item-123", player="mpv"))
    assert res["success"] is True
    assert res["mpv_launched"] is True
    assert calls == [
        ("GET", "http://jf.local:8096/Sessions"),
        ("POST", "http://jf.local:8096/Sessions/sess-mpv-1/Playing"),
    ]


def test_net_policy_thread_local_sessions_and_pool_maxsize(monkeypatch):
    monkeypatch.setattr(net_policy, "_db_value", lambda: "false")
    main_sess = net_policy.internal_session()
    assert main_sess.adapters["http://"]._pool_maxsize >= 32
    assert main_sess.adapters["https://"]._pool_maxsize >= 32

    worker_sessions = []

    def _worker():
        worker_sessions.append(net_policy.internal_session())

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # 不同线程拿到独立 Session（消除多线程原地改 trust_env 竞态），同线程仍复同一对象
    assert net_policy.internal_session() is main_sess
    assert all(s is not main_sess for s in worker_sessions)
    assert len({id(s) for s in worker_sessions}) == 4


def test_notifier_passes_timeout_to_smtp_ssl_and_smtp(monkeypatch):
    import notifier as notifier_mod

    seen = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            seen.append((host, port, timeout))

        def starttls(self):
            pass

        def login(self, user, pwd):
            pass

        def sendmail(self, sender, receivers, msg):
            pass

        def quit(self):
            pass

    monkeypatch.setattr(notifier_mod.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(notifier_mod.smtplib, "SMTP", FakeSMTP)

    n = notifier_mod.Notifier.__new__(notifier_mod.Notifier)
    n.enabled = True
    n.smtp_host = "smtp.example.com"
    n.smtp_user = "bot@example.com"
    n.smtp_pass = "pwd"
    n.receiver = "user@example.com"

    n.smtp_port = 465
    assert n.send_email("sub", "body") is True
    n.smtp_port = 587
    assert n.send_email("sub", "body") is True
    assert seen == [
        ("smtp.example.com", 465, 15),
        ("smtp.example.com", 587, 15),
    ]


# ===========================================================================
# 6. Batch 3: download_service & main.py 路由、监控、BI stale、webhook 安全
# ===========================================================================


def test_groom_torrents_task_marks_heartbeat_when_qb_unavailable():
    registry = TaskRegistry()
    stop_event = threading.Event()
    calls = {"wait": 0}

    class OneShotStopEvent:
        def is_set(self):
            return calls["wait"] > 0

        def wait(self, _timeout):
            calls["wait"] += 1
            return True

    svc = DownloadService.__new__(DownloadService)
    svc.stop_event = OneShotStopEvent()
    svc.config = SimpleNamespace(GROOM_TASK_INTERVAL=10)
    svc.task_registry = registry
    svc.is_quiet_now = None
    svc.get_qb_session = lambda: (None, None)
    svc.filter_jav_torrent_files = lambda *a, **kw: {}

    svc.groom_torrents_task()
    task = next(t for t in registry.snapshot()["tasks"] if t["name"] == "groom_torrents_task")
    assert task["last_heartbeat_at"] is not None
    assert task["last_summary"]["qb_connected"] is False


def test_download_magnet_passes_optional_movie_id_and_title_and_keeps_compat(main_module, monkeypatch):
    from fastapi.testclient import TestClient

    captured = []
    monkeypatch.setattr(
        main_module,
        "evaluate_download_permission",
        lambda movie_id, magnet, title, source, automated=False: (
            captured.append(("perm", movie_id, title)),
            {"allowed": True, "reasons": []},
        )[1],
    )
    monkeypatch.setattr(
        main_module,
        "queue_download_if_absent",
        lambda magnet, movie_id, title, source, save_path=None, category=None: (
            captured.append(("queue", movie_id, title)),
            {"task_id": "t-1", "queued": True, "duplicate": False, "status": "pending"},
        )[1],
    )

    client = TestClient(main_module.app)

    # 1. 新前端透传 movie_id 与 title
    resp1 = client.post(
        "/api/download/magnet",
        json={
            "magnet_url": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
            "movie_id": "SSIS-888",
            "title": "Test Title 888",
        },
    )
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1["success"] is True
    assert body1["movie_id"] == "SSIS-888"
    assert ("perm", "SSIS-888", "Test Title 888") in captured
    assert ("queue", "SSIS-888", "Test Title 888") in captured

    # 2. 旧传参（不带 movie_id/title）保持完全兼容
    captured.clear()
    resp2 = client.post(
        "/api/download/magnet",
        json={"magnet_url": "magnet:?xt=urn:btih:fedcba9876543210fedcba9876543210fedcba98"},
    )
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["success"] is True
    assert body2["movie_id"].startswith("MAGNET-")
    assert captured[0] == ("perm", None, "Manual magnet download")


def test_bi_overview_marks_stale_when_disabled_or_old_snapshot(main_module, monkeypatch):
    from fastapi.testclient import TestClient
    from insight_stats_service import DISPLAY_TZ

    now_dt = datetime.now(DISPLAY_TZ)
    fresh_at = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    old_at = (now_dt - timedelta(days=44)).strftime("%Y-%m-%d %H:%M:%S")

    snapshot_box = {"payload": {"library": {"movie_total": 10}, "stale": False, "meta": {"refreshed_at": fresh_at}}}

    class FakeBISvc:
        def get_payload(self, allow_refresh=False):
            return dict(snapshot_box["payload"])

        def refresh(self, reason="manual"):
            return {"library": {"movie_total": 10}, "stale": False, "meta": {"refreshed_at": fresh_at}}

    monkeypatch.setattr(main_module, "get_bi_snapshot_service", lambda: FakeBISvc())
    original_enabled = main_module.db.get_config("bi_dashboard_enabled")
    client = TestClient(main_module.app)
    try:
        # 1. bi_dashboard_enabled 关闭 -> 如实返回 stale=True
        main_module.db.set_config("bi_dashboard_enabled", "false")
        res_off = client.get("/api/bi/overview").json()
        assert res_off["success"] is True
        assert res_off["data"]["stale"] is True

        # 2. bi_dashboard_enabled 开启且新鲜 -> stale=False
        main_module.db.set_config("bi_dashboard_enabled", "true")
        res_fresh = client.get("/api/bi/overview").json()
        assert res_fresh["data"]["stale"] is False

        # 3. 即使开启，44 天前旧快照也必须 stale=True
        snapshot_box["payload"] = {"library": {"movie_total": 10}, "stale": False, "meta": {"refreshed_at": old_at}}
        res_old = client.get("/api/bi/overview").json()
        assert res_old["data"]["stale"] is True
    finally:
        main_module.db.set_config("bi_dashboard_enabled", original_enabled or "false")


def test_webhook_rejects_unconfigured_token_when_auth_enabled(main_module, monkeypatch, caplog):
    monkeypatch.delenv(main_module.JELLYFIN_WEBHOOK_TOKEN_ENV, raising=False)

    # 1. auth_required=False 时允许放行（兼容本地未启鉴权模式）
    monkeypatch.setattr(main_module.auth_service, "auth_required", lambda: False)
    main_module.validate_jellyfin_webhook_request(None)

    # 2. auth_required=True 且未配 token 时告警并 403 拒绝
    monkeypatch.setattr(main_module.auth_service, "auth_required", lambda: True)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(main_module.HTTPException) as exc_info:
            main_module.validate_jellyfin_webhook_request(None)
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "jellyfin_webhook_token_not_configured"
    assert any("Jellyfin webhook rejected" in rec.message for rec in caplog.records)


def test_auto_delete_daily_should_run_gte_hour(main_module):
    assert main_module.should_run_auto_delete_watched_daily(datetime(2026, 11, 26, 2, 0), 3, "") is False
    assert main_module.should_run_auto_delete_watched_daily(datetime(2026, 11, 26, 3, 0), 3, "") is True
    assert main_module.should_run_auto_delete_watched_daily(datetime(2026, 11, 26, 19, 0), 3, "") is True
    assert main_module.should_run_auto_delete_watched_daily(datetime(2026, 11, 26, 19, 0), 3, "2026-11-26") is False


def test_translation_snapshot_loop_skips_full_scan_when_backfill_disabled(main_module, monkeypatch):
    calls = {"wait": 0, "scan": 0}

    class OneShotStop:
        def is_set(self):
            return calls["wait"] > 0

        def wait(self, _t):
            calls["wait"] += 1
            return True

    registry = TaskRegistry()
    monkeypatch.setattr(main_module, "stop_event", OneShotStop())
    monkeypatch.setattr(main_module, "task_registry", registry)
    monkeypatch.setattr(main_module.config, "TRANSLATION_BACKFILL_ENABLED", False)
    monkeypatch.setattr(
        main_module.db,
        "get_translation_progress",
        lambda: (calls.__setitem__("scan", calls["scan"] + 1), {})[1],
    )
    main_module.db.set_config(
        main_module.TRANSLATION_PROGRESS_SNAPSHOT_KEY,
        {"translated_total": 100, "pending_total": 200, "computed_at": time.time()},
    )

    main_module.translation_progress_snapshot_loop()
    assert calls["scan"] == 0
    task = next(t for t in registry.snapshot()["tasks"] if t["name"] == "translation_progress_snapshot_loop")
    assert task["last_summary"]["skipped"] == "backfill_disabled"


def test_background_loops_mark_error_on_failures(main_module, monkeypatch):
    def _one_shot():
        state = {"done": False}

        class _Stop:
            def is_set(self):
                return state["done"]

            def wait(self, _t):
                state["done"] = True
                return True

        return _Stop()

    registry = TaskRegistry()
    monkeypatch.setattr(main_module, "task_registry", registry)

    # 1. amane_heal_loop 异常上报
    monkeypatch.setattr(main_module, "stop_event", _one_shot())
    monkeypatch.setattr(
        main_module,
        "get_amane_heal_service",
        lambda: SimpleNamespace(heal_batch=lambda **kw: (_ for _ in ()).throw(RuntimeError("amane_down"))),
    )
    main_module.amane_heal_loop()
    t_heal = next(t for t in registry.snapshot()["tasks"] if t["name"] == "amane_heal_loop")
    assert t_heal["consecutive_error_count"] == 1

    # 2. qb_quiet_hours_loop report["errors"] 非空时不标成功而是 mark_error
    monkeypatch.setattr(main_module, "stop_event", _one_shot())
    monkeypatch.setattr(
        main_module,
        "get_quiet_hours_controller",
        lambda: SimpleNamespace(tick=lambda: {"ok": False, "active": True, "paused": 1, "errors": ["pause_failed"]}),
    )
    main_module.qb_quiet_hours_loop()
    t_qh = next(t for t in registry.snapshot()["tasks"] if t["name"] == "qb_quiet_hours_loop")
    assert t_qh["consecutive_error_count"] == 1
    assert t_qh["last_error"] is not None

    # 3. junk_sweep_loop 异常上报
    monkeypatch.setattr(main_module, "stop_event", _one_shot())
    monkeypatch.setattr(
        main_module,
        "get_download_service",
        lambda: SimpleNamespace(
            get_qb_session=None,
            delete_junk_torrents_once=lambda **kw: {"deleted": 0},
            reconcile_download_queue_once=lambda: {},
        ),
    )
    monkeypatch.setattr(
        main_module,
        "get_junk_sweep_service",
        lambda: SimpleNamespace(sweep=lambda **kw: (_ for _ in ()).throw(RuntimeError("sweep_boom"))),
    )
    main_module.junk_sweep_loop()
    t_junk = next(t for t in registry.snapshot()["tasks"] if t["name"] == "junk_sweep_loop")
    assert t_junk["consecutive_error_count"] == 1


# ===========================================================================
# 7. Batch 4: 开源导出扫描规则自检（dns_fallback）
# ===========================================================================


def test_dns_fallback_files_pass_public_export_private_ip_scan():
    private_ip_rule = re.compile(
        r"\b(?:192\.168\.(?!1\.)\d{1,3}\.\d{1,3}"
        r"|10\.(?!0\.0\.)\d{1,3}\.\d{1,3}\.\d{1,3}"
        r"|172\.(?:1[6-9]|2\d|3[01])\.(?!0\.0\.)\d{1,3}\.\d{1,3})\b"
    )
    backend_dir = Path(__file__).resolve().parent
    for fname in ("dns_fallback.py", "test_dns_fallback.py"):
        content = (backend_dir / fname).read_text(encoding="utf-8")
        assert private_ip_rule.findall(content) == [], f"{fname} still contains blocked private IP"
