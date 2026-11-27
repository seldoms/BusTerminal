"""后端核心审计修复（B1~B4 与 Batch 3 数据库/安全边角）针对性单元测试。"""

import logging
import sys
import time
from pathlib import Path
from types import SimpleNamespace

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import config
import database as database_module
import jellyfin_api
import lifecycle_manager as lifecycle_module
from amane_client import AmaneUnavailable
from amane_heal_service import (
    AmaneHealService,
    EXHAUSTED_ORGANIZE_STATUS,
    MAX_MEDIA_NOT_FOUND_ATTEMPTS,
)
from amane_service import AmaneService
from junk_sweep_service import JunkSweepService

MB = 1024 * 1024


def _fresh_db(tmp_path, monkeypatch, name="audit_core.db"):
    db_path = tmp_path / name
    monkeypatch.setattr(config, "DATABASE_URL", f"sqlite:///{db_path.as_posix()}")
    return database_module.Database()


# ============================================================================
# B1: junk_sweep_service.py
# ============================================================================


class _ScopedJellyfinClient:
    def __init__(self, libraries, items_by_library, delete_responses=None):
        self.libraries = libraries
        self.items_by_library = items_by_library
        self.delete_responses = delete_responses or {}
        self.list_calls = []
        self.delete_calls = []

    def get_libraries(self):
        return list(self.libraries)

    def list_library_items_raw(self, library_id=None, fields=None):
        self.list_calls.append({"library_id": library_id, "fields": fields})
        return list(self.items_by_library.get(library_id, []))

    def delete_items(self, item_ids):
        self.delete_calls.append(list(item_ids))
        results = []
        for item_id in item_ids:
            if item_id in self.delete_responses:
                results.append(self.delete_responses[item_id])
            else:
                results.append({"id": item_id, "success": True})
        # 复现真实 JellyfinClient.delete_items() 行为：只要配置非空，外层永远 success=True
        return {"success": True, "results": results}


def test_b1_sweep_jellyfin_scopes_to_configured_library_and_requests_media_sources(tmp_path, monkeypatch):
    db = _fresh_db(tmp_path, monkeypatch, "b1_scope.db")
    db.set_config("jellyfin_library_name", "目标库")
    client = _ScopedJellyfinClient(
        libraries=[
            {"id": "lib-movies", "name": "电影"},
            {"id": "lib-target", "name": "目标库"},
        ],
        items_by_library={
            "lib-movies": [{"Id": "other" + "0" * 27, "Path": "/movies/short.mp4", "Size": 10 * MB}],
            "lib-target": [
                # Size=0，体积仅在 MediaSources[0].Size 中
                {
                    "Id": "a" * 32,
                    "Name": "ad-clip",
                    "Path": "/hp/ABC-001/ad.mp4",
                    "Size": 0,
                    "MediaSources": [{"Size": 15 * MB}],
                },
                {
                    "Id": "b" * 32,
                    "Name": "feature",
                    "Path": "/hp/ABC-001/movie.mp4",
                    "Size": 0,
                    "MediaSources": [{"Size": 1200 * MB}],
                },
            ],
        },
    )

    report = JunkSweepService(
        jellyfin_client=client, db=db, logger=logging.getLogger("test_b1")
    ).sweep_jellyfin(dry_run=False)

    assert len(client.list_calls) == 1
    assert client.list_calls[0]["library_id"] == "lib-target"
    assert "MediaSources" in (client.list_calls[0]["fields"] or "")
    assert report["scanned"] == 2
    assert report["matched"] == 1
    assert report["deleted"] == 1
    assert report["failed"] == 0
    assert client.delete_calls == [["a" * 32]]


def test_b1_sweep_jellyfin_skips_safely_when_target_library_missing(tmp_path, monkeypatch, caplog):
    db = _fresh_db(tmp_path, monkeypatch, "b1_missing.db")
    db.set_config("jellyfin_library_name", "不存在的库")
    client = _ScopedJellyfinClient(
        libraries=[{"id": "lib-movies", "name": "电影"}],
        items_by_library={"lib-movies": [{"Id": "x" * 32, "Path": "/m/a.mp4", "Size": 5 * MB}]},
    )

    logger = logging.getLogger("test_b1_missing")
    with caplog.at_level(logging.WARNING, logger="test_b1_missing"):
        report = JunkSweepService(jellyfin_client=client, db=db, logger=logger).sweep_jellyfin(dry_run=False)

    assert report["skipped"] == "jellyfin_library_not_found"
    assert report["scanned"] == 0
    assert report["deleted"] == 0
    assert client.list_calls == []
    assert client.delete_calls == []
    assert any("not found" in rec.message for rec in caplog.records)


def test_b1_sweep_jellyfin_checks_inner_delete_results_instead_of_outer_success(tmp_path, monkeypatch):
    db = _fresh_db(tmp_path, monkeypatch, "b1_inner.db")
    db.set_config("jellyfin_library_name", "黄片")
    fail_id = "f" * 32
    ok_id = "c" * 32
    client = _ScopedJellyfinClient(
        libraries=[{"id": "lib-jav", "name": "黄片"}],
        items_by_library={
            "lib-jav": [
                {"Id": fail_id, "Path": "/hp/A/ad1.mp4", "Size": 10 * MB},
                {"Id": ok_id, "Path": "/hp/B/ad2.mp4", "Size": 20 * MB},
            ]
        },
        delete_responses={
            fail_id: {"id": fail_id, "success": False, "error": "http_500"},
            ok_id: {"id": ok_id, "success": True},
        },
    )

    report = JunkSweepService(
        jellyfin_client=client, db=db, logger=logging.getLogger("test_b1_inner")
    ).sweep_jellyfin(dry_run=False)

    assert report["matched"] == 2
    assert report["deleted"] == 1
    assert report["failed"] == 1
    assert any(fail_id in err for err in report["errors"])


# ============================================================================
# B2: amane_heal_service.py + database.py
# ============================================================================


def _seed_lifecycle_row(db, movie_id, *, download_status, organize_status, updated_at):
    db.record_lifecycle_event(
        movie_id=movie_id,
        event_type="seed",
        title=f"title-{movie_id}",
        download_status=download_status,
        organize_status=organize_status,
    )
    conn = db.get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE movie_lifecycle SET updated_at = ? WHERE movie_id = ?",
            (updated_at, movie_id),
        )
        conn.commit()
    finally:
        db._release_connection(conn)


def test_b2_get_movie_lifecycle_updated_before_and_order_asc(tmp_path, monkeypatch):
    db = _fresh_db(tmp_path, monkeypatch, "b2_sql.db")
    now = time.time()
    _seed_lifecycle_row(db, "OLD-1", download_status="delivered", organize_status="pending", updated_at=now - 20000)
    _seed_lifecycle_row(db, "OLD-2", download_status="delivered", organize_status="pending", updated_at=now - 10000)
    _seed_lifecycle_row(db, "NEW-1", download_status="delivered", organize_status="pending", updated_at=now - 60)

    rows = db.get_movie_lifecycle(
        download_status="delivered",
        organize_status="pending",
        updated_before=now - 7200,
        order_asc=True,
        limit=2,
    )
    assert [r["movie_id"] for r in rows] == ["OLD-1", "OLD-2"]


def test_b2_detect_stuck_not_blinded_by_recent_updates(tmp_path, monkeypatch):
    db = _fresh_db(tmp_path, monkeypatch, "b2_stuck.db")
    now = time.time()
    # 写入 15 条最近刚更新的条目（旧实现 DESC LIMIT 5 会全部截断）
    for i in range(15):
        _seed_lifecycle_row(
            db, f"RECENT-{i:02d}", download_status="delivered", organize_status="pending", updated_at=now - 60 - i
        )
    # 写入 2 条真正老滞留条目
    _seed_lifecycle_row(db, "STUCK-OLDER", download_status="delivered", organize_status="pending", updated_at=now - 30000)
    _seed_lifecycle_row(db, "STUCK-OLD", download_status="delivered", organize_status="pending", updated_at=now - 12000)

    service = AmaneHealService(
        db=db,
        amane_service=None,
        amane_client=None,
        logger=logging.getLogger("test_b2"),
        safe_exception_label=lambda exc: type(exc).__name__,
        display_value_for_log=str,
    )
    stuck = service.detect_stuck(limit=5, older_than_seconds=7200)
    assert [item["movie_id"] for item in stuck] == ["STUCK-OLDER", "STUCK-OLD"]


def test_b2_heal_one_media_not_found_reaches_cap_and_exits_pending_queue(tmp_path, monkeypatch):
    db = _fresh_db(tmp_path, monkeypatch, "b2_retry.db")
    now = time.time()
    _seed_lifecycle_row(db, "MISS-001", download_status="delivered", organize_status="pending", updated_at=now - 20000)

    class _EmptyMediaClient:
        def list_media(self, *, search=None, limit=20):
            return {"items": [], "total": 0}

    service = AmaneHealService(
        db=db,
        amane_service=None,
        amane_client=_EmptyMediaClient(),
        logger=logging.getLogger("test_b2_retry"),
        safe_exception_label=lambda exc: type(exc).__name__,
        display_value_for_log=str,
        config=SimpleNamespace(AMANE_HEAL_MAX_NOT_FOUND_ATTEMPTS=3),
    )

    assert MAX_MEDIA_NOT_FOUND_ATTEMPTS == 3
    for attempt in (1, 2):
        res = service.heal_one("MISS-001", title="Missing Movie")
        assert res["healed"] is False
        assert res["reason"] == "media_not_found"
        assert res["not_found_attempts"] == attempt
        assert not res.get("exhausted")
        row = db.get_movie_lifecycle(movie_id="MISS-001")[0]
        assert row["organize_status"] == "pending"

    # 第 3 次达到阈值：转为待人工处理态并退出自愈队列
    res3 = service.heal_one("MISS-001", title="Missing Movie")
    assert res3["healed"] is False
    assert res3["reason"] == "media_not_found"
    assert res3["not_found_attempts"] == 3
    assert res3["exhausted"] is True

    row = db.get_movie_lifecycle(movie_id="MISS-001")[0]
    assert row["organize_status"] == EXHAUSTED_ORGANIZE_STATUS

    # 即使将 updated_at 拨回很久以前，detect_stuck 也不再捞出它
    conn = db.get_connection()
    try:
        conn.execute("UPDATE movie_lifecycle SET updated_at = ? WHERE movie_id = ?", (now - 86400, "MISS-001"))
        conn.commit()
    finally:
        db._release_connection(conn)

    assert service.detect_stuck(limit=20, older_than_seconds=7200) == []


# ============================================================================
# B3: lifecycle_manager.py + database.py
# ============================================================================


def test_b3_paths_match_rejects_shared_roots_and_allows_exact_or_subdir(tmp_path, monkeypatch):
    managed_root = tmp_path / "hp" / "_incoming"
    monkeypatch.setenv("BUS_TERMINAL_MANAGED_MEDIA_ROOTS", str(managed_root))

    movie_file = str(managed_root / "ABC-123" / "ABC-123.mp4")
    movie_dir = str(managed_root / "ABC-123")
    sibling_file = str(managed_root / "ABC-1234" / "ABC-1234.mp4")

    lm = lifecycle_module.LifecycleManager
    # 共享根 / 浅层根 / 托管根及其祖先绝不允许前缀匹配
    assert lm._paths_match_for_qb_torrent(movie_file, str(managed_root)) is False
    assert lm._paths_match_for_qb_torrent(movie_file, str(tmp_path / "hp")) is False
    assert lm._paths_match_for_qb_torrent("/hp/_incoming/ABC-123/ABC-123.mp4", "/hp") is False
    assert lm._paths_match_for_qb_torrent("/downloads/jav/ABC-123/ABC-123.mp4", "/downloads") is False
    assert lm._paths_match_for_qb_torrent("/media/jav/ABC-123/ABC-123.mp4", "/media") is False
    # allow_prefix=False 时，即使专属子目录也不允许前缀匹配（仅精确匹配）
    assert lm._paths_match_for_qb_torrent(movie_file, movie_dir, allow_prefix=False) is False
    assert lm._paths_match_for_qb_torrent(movie_file, movie_file, allow_prefix=False) is True
    # 正常精确匹配与专属影片子目录匹配
    assert lm._paths_match_for_qb_torrent(movie_file, movie_file) is True
    assert lm._paths_match_for_qb_torrent(movie_file, movie_dir) is True
    assert lm._paths_match_for_qb_torrent(movie_file, sibling_file) is False


def test_b3_auto_delete_qb_fallback_uses_jav_tag_and_blocks_root_save_path(tmp_path, monkeypatch):
    db = _fresh_db(tmp_path, monkeypatch, "b3_qb.db")
    monkeypatch.setattr(lifecycle_module, "db", db)

    root_dir = tmp_path / "hp"
    movie_dir = root_dir / "jav" / "ABC-123"
    movie_file = movie_dir / "ABC-123.mp4"
    movie_dir.mkdir(parents=True)
    movie_file.write_bytes(b"video")
    monkeypatch.setenv("BUS_TERMINAL_MANAGED_MEDIA_ROOTS", str(root_dir / "jav"))

    # 种入候选
    now = time.time()
    conn = db.get_connection()
    try:
        conn.execute(
            "INSERT INTO movies (id, title, is_watched, watch_count, is_liked, last_watched_at) VALUES (?, ?, 1, 1, 0, ?)",
            ("ABC-123", "Test Movie", now - 40 * 86400),
        )
        conn.execute(
            "INSERT INTO local_files (movie_id, file_path, symlink_path) VALUES (?, ?, ?)",
            ("ABC-123", str(movie_file), ""),
        )
        conn.commit()
    finally:
        db._release_connection(conn)

    db.upsert_cleanup_candidate(
        jellyfin_id="jf-abc-123",
        movie_id="ABC-123",
        title="Test Movie",
        file_path=str(movie_file),
        reason="expired",
        source="test",
    )

    get_torrents_tags = []
    deleted_hashes = []

    def fake_get_torrents(session, base_url, tag=None, **kwargs):
        get_torrents_tags.append(tag)
        # 模拟：一条 content_path 为空退化到共享目录的种子 + 一条真正匹配本片的种子
        return [
            {"hash": "shared-root-empty-content", "content_path": "", "save_path": str(movie_dir)},
            {"hash": "root-dir-torrent", "content_path": str(root_dir / "jav"), "save_path": str(root_dir)},
            {"hash": "exact-jav-torrent", "content_path": str(movie_file), "save_path": str(root_dir / "jav")},
        ]

    def fake_delete_torrents(session, base_url, hashes, delete_files=False):
        deleted_hashes.append((list(hashes), delete_files))
        return True

    monkeypatch.setattr(lifecycle_module.qb_api, "get_torrents", fake_get_torrents)
    monkeypatch.setattr(lifecycle_module.qb_api, "delete_torrents", fake_delete_torrents)

    summary = lifecycle_module.LifecycleManager.run_auto_delete_watched(
        object(),
        "http://qb.local",
        lambda jf_id: jf_id == "jf-abc-123",
        watch_count_max=1,
        retention_days=30,
        batch_limit=50,
        keep_favorite=True,
    )

    assert get_torrents_tags == ["jav"]
    assert deleted_hashes == [(["exact-jav-torrent"], True)]
    assert summary["deleted_jellyfin"] == 1
    assert summary["deleted_torrents"] == 1

    # 已删除的条目在 movie_lifecycle 标记 cleanup_status='deleted'，次日不会再被捞出
    lifecycle_row = db.get_movie_lifecycle(movie_id="ABC-123")[0]
    assert lifecycle_row["cleanup_status"] == "deleted"
    assert db.get_auto_delete_targets(watch_count_max=1, retention_days=30, limit=50, keep_favorite=True) == []


def test_b3_auto_delete_targets_respects_keep_favorite_and_excludes_deleted(tmp_path, monkeypatch):
    db = _fresh_db(tmp_path, monkeypatch, "b3_fav.db")
    now = time.time()
    conn = db.get_connection()
    try:
        for mid, liked in (("NORMAL-1", 0), ("FAV-1", 1), ("ALREADY-DEL", 0)):
            conn.execute(
                "INSERT INTO movies (id, title, is_watched, watch_count, is_liked, last_watched_at) VALUES (?, ?, 1, 1, ?, ?)",
                (mid, mid, liked, now - 45 * 86400),
            )
            conn.execute(
                "INSERT INTO local_files (movie_id, file_path, symlink_path) VALUES (?, ?, ?)",
                (mid, f"/hp/{mid}/{mid}.mp4", ""),
            )
        conn.commit()
    finally:
        db._release_connection(conn)

    db.record_lifecycle_event(movie_id="ALREADY-DEL", event_type="auto_delete_watched", cleanup_status="deleted")

    kept = db.get_auto_delete_targets(watch_count_max=1, retention_days=30, limit=50, keep_favorite=True)
    assert [r["id"] for r in kept] == ["NORMAL-1"]

    all_targets = db.get_auto_delete_targets(watch_count_max=1, retention_days=30, limit=50, keep_favorite=False)
    assert {r["id"] for r in all_targets} == {"NORMAL-1", "FAV-1"}


# ============================================================================
# B4: amane_service.py
# ============================================================================


def test_b4_amane_get_status_not_reachable_when_health_fails():
    class _MemDB:
        def __init__(self, data):
            self.data = data

        def get_config(self, key):
            return self.data.get(key)

    class _DownClient:
        def health(self):
            raise AmaneUnavailable("connection_refused")

    service = AmaneService(
        db=_MemDB({"amane_base_url": "http://amane.local:8000", "amane_token": "tok-123"}),
        logger=None,
    )
    service._client = _DownClient()
    service._client_key = ("http://amane.local:8000", "tok-123")

    status = service.get_status()
    assert status["reachable"] is False
    assert status["authenticated"] is False
    assert status["version"] is None
    assert status["error"]["code"] == "amane_unavailable"

    selfcheck = service.get_selfcheck()
    reachable_check = next(c for c in selfcheck["checks"] if c["id"] == "reachable")
    assert reachable_check["status"] == "fail"
    assert selfcheck["ok"] is False


def test_b4_amane_get_status_reachable_true_after_health_succeeds():
    class _MemDB:
        def __init__(self, data):
            self.data = data

        def get_config(self, key):
            return self.data.get(key)

    class _UpClient:
        def health(self):
            return {"status": "ok", "version": "0.19.1"}

        def list_libraries(self):
            return [{"id": 1, "name": "hp"}]

    service = AmaneService(
        db=_MemDB({"amane_base_url": "http://amane.local:8000", "amane_token": "tok-123"}),
        logger=None,
    )
    service._client = _UpClient()
    service._client_key = ("http://amane.local:8000", "tok-123")

    status = service.get_status()
    assert status["reachable"] is True
    assert status["authenticated"] is True
    assert status["version"] == "0.19.1"
    assert status["library_count"] == 1


# ============================================================================
# Batch 3: database.py + jellyfin_api.py
# ============================================================================


def test_batch3_get_movies_by_actress_id_uses_indexed_table_only(tmp_path, monkeypatch):
    db = _fresh_db(tmp_path, monkeypatch, "b3_actress.db")
    db.save_movie(
        {
            "id": "IDX-001",
            "title": "Indexed Movie",
            "date": "2026-01-01",
            "detail": {"stars": [{"id": "act-01", "name": "Test Actress"}]},
        }
    )
    # 构造一条只含 detail_json 文本但不在 movie_actresses 中的脏记录，验证不再走全表 LIKE
    conn = db.get_connection()
    try:
        conn.execute(
            "INSERT INTO movies (id, title, release_date, detail_json) VALUES (?, ?, ?, ?)",
            ("UNINDEXED-002", "Unindexed", "2026-01-02", '{"stars": [{"id": "act-01", "name": "Test Actress"}]}'),
        )
        conn.commit()
    finally:
        db._release_connection(conn)

    movies = db.get_movies_by_actress_id("act-01", limit=30, offset=0)
    assert [m["id"] for m in movies] == ["IDX-001"]
    assert movies[0]["stars"] == [{"id": "act-01", "name": "Test Actress"}]


def test_batch3_ensure_indexes_includes_idx_movies_original_title(tmp_path, monkeypatch):
    db = _fresh_db(tmp_path, monkeypatch, "b3_idx.db")
    conn = db.get_connection()
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_movies_original_title'"
        ).fetchall()
    finally:
        db._release_connection(conn)
    assert len(rows) == 1


def test_batch3_smtp_pass_encrypted_and_decrypted_quotes_preserved(tmp_path, monkeypatch):
    assert "smtp_pass" in database_module.SENSITIVE_CONFIG_KEYS
    monkeypatch.setenv(database_module.CONFIG_SECRET_ENV, "test-secret-for-batch3")
    db = _fresh_db(tmp_path, monkeypatch, "b3_secret.db")

    quoted_secret = "\"p@ss'word'\""
    db.set_config("smtp_pass", quoted_secret)
    db.set_config("amane_token", "'tok-with-quotes'")

    # 确认落库为密文
    conn = db.get_connection()
    try:
        raw_smtp = conn.execute("SELECT value FROM config WHERE key = 'smtp_pass'").fetchone()[0]
    finally:
        db._release_connection(conn)
    assert database_module._is_encrypted_config_value(raw_smtp)

    # 解密读取（单键 + 全量）都不剥离首尾引号
    assert db.get_config("smtp_pass") == quoted_secret
    assert db.get_config("amane_token") == "'tok-with-quotes'"
    all_cfg = db.get_all_config()
    assert all_cfg["smtp_pass"] == quoted_secret
    assert all_cfg["amane_token"] == "'tok-with-quotes'"

    # 兼容旧明文带引号存储场景（未加密键仍剥离外层多余引号）
    conn = db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO config (key, value, updated_at) VALUES (?, ?, ?)",
            ("legacy_plain_url", "'http://legacy.local'", time.time()),
        )
        conn.commit()
    finally:
        db._release_connection(conn)
    db._config_cache.pop("legacy_plain_url", None)
    assert db.get_config("legacy_plain_url") == "http://legacy.local"


def test_batch3_jellyfin_curation_fields_and_item_cache_lru_limit(monkeypatch):
    assert "People" not in jellyfin_api.CURATION_ITEM_FIELDS
    assert "MediaSources" in jellyfin_api.CURATION_ITEM_FIELDS

    monkeypatch.setattr(jellyfin_api, "MAX_ITEM_CACHE_SIZE", 3)
    client = jellyfin_api.JellyfinClient()
    client._cache_put("id1", {"Id": "id1"})
    client._cache_put("id2", {"Id": "id2"})
    client._cache_put("id3", {"Id": "id3"})
    # 访问 id1 刷新其 LRU 位置，淘汰时应先淘汰最久未用的 id2
    assert client._cache_get("id1") == {"Id": "id1"}
    client._cache_put("id4", {"Id": "id4"})

    assert len(client._item_cache) == 3
    assert "id2" not in client._item_cache
    assert list(client._item_cache.keys()) == ["id3", "id1", "id4"]
