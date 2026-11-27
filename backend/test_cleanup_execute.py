"""清理候选一键删除（方案 A）回归测试。

覆盖：四重护栏、状态/收藏二次校验、安全删除闭环、deleted 标记防复活、审计与脱敏。
所有外部写入（Jellyfin/qB/磁盘）均替换为测试替身，绝不触碰真实数据。
"""

import os


def _make_candidate(main_module, *, suffix, favorite=False, status="candidate", jellyfin_id=None):
    return main_module.db.upsert_cleanup_candidate(
        jellyfin_id=jellyfin_id or f"jf-clean-exec-{suffix}",
        movie_id=f"MOV-CLEAN-EXEC-{suffix}",
        title=f"Cleanup Execute {suffix}",
        file_path="",  # 不指定真实文件，避免删除托管文件
        progress=99,
        is_favorite=favorite,
        reason="watched_not_favorite",
        source="jellyfin_cleanup_scan",
    )


def _guard_payload(main_module, *, confirm=None, reason="人工确认删除已看片"):
    return {
        "confirm": confirm if confirm is not None else main_module.JELLYFIN_DELETE_CONFIRMATION,
        "reason": reason,
    }


def test_cleanup_execute_requires_ids_or_status(main_module):
    from fastapi.testclient import TestClient

    client = TestClient(main_module.app)
    resp = client.post("/api/cleanup/candidates/execute", json=_guard_payload(main_module))
    assert resp.status_code == 200
    assert resp.json() == {"success": False, "message": "cleanup_execute_ids_or_status_required"}


def test_cleanup_execute_rejects_ids_and_status_conflict(main_module):
    from fastapi.testclient import TestClient

    client = TestClient(main_module.app)
    resp = client.post(
        "/api/cleanup/candidates/execute",
        json={**_guard_payload(main_module), "ids": ["some-id"], "status": "candidate"},
    )
    assert resp.json() == {"success": False, "message": "cleanup_execute_ids_and_status_conflict"}


def test_cleanup_execute_guard_blocks_when_disabled(main_module):
    from fastapi.testclient import TestClient

    main_module.db.set_config("jellyfin_delete_enabled", "false")
    candidate_id = _make_candidate(main_module, suffix="guard-disabled")
    try:
        client = TestClient(main_module.app)
        resp = client.post(
            "/api/cleanup/candidates/execute",
            json={**_guard_payload(main_module, confirm=None), "ids": [candidate_id]},
        )
        body = resp.json()
        assert body["success"] is False
        assert body["message"] == "jellyfin_delete_disabled"
        assert body["requires_confirmation"] is True
    finally:
        main_module.db.set_config("jellyfin_delete_enabled", "false")


def test_cleanup_execute_guard_blocks_wrong_confirmation(main_module):
    from fastapi.testclient import TestClient

    main_module.db.set_config("jellyfin_delete_enabled", "true")
    candidate_id = _make_candidate(main_module, suffix="guard-confirm")
    try:
        client = TestClient(main_module.app)
        resp = client.post(
            "/api/cleanup/candidates/execute",
            json={**_guard_payload(main_module, confirm="WRONG"), "ids": [candidate_id]},
        )
        body = resp.json()
        assert body["success"] is False
        assert body["message"].startswith("missing_confirmation_phrase:")
    finally:
        main_module.db.set_config("jellyfin_delete_enabled", "false")


def test_cleanup_execute_guard_blocks_short_reason(main_module):
    from fastapi.testclient import TestClient

    main_module.db.set_config("jellyfin_delete_enabled", "true")
    candidate_id = _make_candidate(main_module, suffix="guard-reason")
    try:
        client = TestClient(main_module.app)
        resp = client.post(
            "/api/cleanup/candidates/execute",
            json={**_guard_payload(main_module, reason="x"), "ids": [candidate_id]},
        )
        assert resp.json()["message"] == "delete_reason_too_short"
    finally:
        main_module.db.set_config("jellyfin_delete_enabled", "false")


def test_cleanup_execute_skips_favorite_and_wrong_status(main_module):
    from fastapi.testclient import TestClient

    main_module.db.set_config("jellyfin_delete_enabled", "true")
    fav_id = _make_candidate(main_module, suffix="fav", favorite=True)
    rejected_id = _make_candidate(main_module, suffix="rejected")
    main_module.db.decide_cleanup_candidate(rejected_id, "rejected", "tester", "reject for test")

    delete_calls = []
    orig_delete = main_module.jellyfin_client.delete_item
    orig_reload = main_module.jellyfin_client.reload_config
    main_module.jellyfin_client.delete_item = lambda jid: delete_calls.append(jid) or True
    main_module.jellyfin_client.reload_config = lambda: None
    try:
        client = TestClient(main_module.app)
        resp = client.post(
            "/api/cleanup/candidates/execute",
            json={**_guard_payload(main_module), "ids": [fav_id, rejected_id]},
        )
        body = resp.json()
        assert body["success"] is True
        assert body["data"]["executed"] == 0
        assert body["data"]["deleted_jellyfin"] == 0
        reasons = {item["reason"] for item in body["data"]["skipped"]}
        assert "cleanup_candidate_is_favorite" in reasons
        assert "cleanup_candidate_state_conflict" in reasons
        assert delete_calls == []
    finally:
        main_module.jellyfin_client.delete_item = orig_delete
        main_module.jellyfin_client.reload_config = orig_reload
        main_module.db.set_config("jellyfin_delete_enabled", "false")


def test_cleanup_execute_deletes_and_marks_deleted(main_module):
    from fastapi.testclient import TestClient

    main_module.db.set_config("jellyfin_delete_enabled", "true")
    candidate_id = _make_candidate(main_module, suffix="happy")
    movie_id = "MOV-CLEAN-EXEC-happy"

    delete_calls = []
    orig_delete = main_module.jellyfin_client.delete_item
    orig_reload = main_module.jellyfin_client.reload_config
    orig_get_torrents = main_module.qb_api.get_torrents
    orig_delete_torrents = main_module.qb_api.delete_torrents
    main_module.jellyfin_client.delete_item = lambda jid: delete_calls.append(jid) or True
    main_module.jellyfin_client.reload_config = lambda: None
    main_module.qb_api.get_torrents = lambda *a, **kw: []
    main_module.qb_api.delete_torrents = lambda *a, **kw: None
    try:
        client = TestClient(main_module.app)
        resp = client.post(
            "/api/cleanup/candidates/execute",
            json={**_guard_payload(main_module, reason="批量删除已看片测试"), "ids": [candidate_id]},
        )
        body = resp.json()
        assert body["success"] is True
        data = body["data"]
        assert data["executed"] == 1
        assert data["deleted_jellyfin"] == 1
        assert data["marked_deleted"] == 1
        assert data["failed"] == 0
        assert delete_calls == ["jf-clean-exec-happy"]

        # 候选已置 deleted，重复扫描不会复活
        rows = main_module.db.get_cleanup_candidates_by_ids([candidate_id])
        assert rows[0]["status"] == "deleted"
        assert rows[0]["decision_actor"] == "user"

        # 生命周期与审计已落库
        events = main_module.db.get_movie_lifecycle_events(movie_id, 20)
        assert any(e["event_type"] == "cleanup_candidate_deleted" for e in events)
        lifecycle = main_module.db.get_movie_lifecycle(movie_id=movie_id)[0]
        assert lifecycle["cleanup_status"] == "deleted"

        # 再次执行应被跳过（状态冲突）
        again = client.post(
            "/api/cleanup/candidates/execute",
            json={**_guard_payload(main_module, reason="重复执行测试"), "ids": [candidate_id]},
        )
        assert again.json()["data"]["executed"] == 0
    finally:
        main_module.jellyfin_client.delete_item = orig_delete
        main_module.jellyfin_client.reload_config = orig_reload
        main_module.qb_api.get_torrents = orig_get_torrents
        main_module.qb_api.delete_torrents = orig_delete_torrents
        main_module.db.set_config("jellyfin_delete_enabled", "false")


def test_cleanup_execute_status_batch(main_module):
    from fastapi.testclient import TestClient

    main_module.db.set_config("jellyfin_delete_enabled", "true")
    candidate_id = _make_candidate(main_module, suffix="status-batch")

    delete_calls = []
    orig_delete = main_module.jellyfin_client.delete_item
    orig_reload = main_module.jellyfin_client.reload_config
    orig_get_torrents = main_module.qb_api.get_torrents
    orig_delete_torrents = main_module.qb_api.delete_torrents
    main_module.jellyfin_client.delete_item = lambda jid: delete_calls.append(jid) or True
    main_module.jellyfin_client.reload_config = lambda: None
    main_module.qb_api.get_torrents = lambda *a, **kw: []
    main_module.qb_api.delete_torrents = lambda *a, **kw: None
    try:
        client = TestClient(main_module.app)
        resp = client.post(
            "/api/cleanup/candidates/execute",
            json={**_guard_payload(main_module, reason="按状态批量删除测试"), "status": "candidate"},
        )
        body = resp.json()
        assert body["success"] is True
        assert body["data"]["requested"] >= 1
        assert body["data"]["deleted_jellyfin"] >= 1
        assert "jf-clean-exec-status-batch" in delete_calls
    finally:
        main_module.jellyfin_client.delete_item = orig_delete
        main_module.jellyfin_client.reload_config = orig_reload
        main_module.qb_api.get_torrents = orig_get_torrents
        main_module.qb_api.delete_torrents = orig_delete_torrents
        main_module.db.set_config("jellyfin_delete_enabled", "false")
