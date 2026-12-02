import json
import os
import re
import shutil
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

import javbus_path
import qb_quiet_hours

# 回填游标的日期格式：严格的 YYYY-MM-DD（时间戳等脏数据不算）
_BACKFILL_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class MaintenanceService:
    DAILY_MAINTENANCE_RUN_HOUR = 2
    DAILY_MAINTENANCE_CHECKPOINT_KEY = "daily_maintenance_last_success_date"
    DISK_PAUSED_HASHES_KEY = "disk_guard_paused_hashes"
    # 磁盘熔断闸门落库：进程内 GLOBAL_SUBSCRIPTION_PAUSED 重启即丢，
    # 且 dispatcher / 闸门根本读不到它 —— 熔断必须落成 config 键才能全链路生效。
    DISK_GUARD_ACTIVE_KEY = "disk_guard_active"
    # 磁盘余量读取路径（宿主机挂载点）。取不到时回退 qB 上报值。
    DISK_MONITOR_PATH_KEY = "disk_monitor_path"
    DEFAULT_DISK_MONITOR_PATH = "/hp"
    BACKFILL_CURSOR_KEY = "translation_backfill_cursor"
    # 回填游标起点：从最新发行日期往回扫
    BACKFILL_CURSOR_START = "9999-12-31"
    # 翻译队列上限：排到这个数还没翻完，就先停止喂料（模型跟不上或不可用）
    TRANSLATION_QUEUE_MAX = 2000

    def __init__(
        self,
        *,
        db: Any,
        qb_api: Any,
        config: Any,
        task_registry: Any,
        scraper: Any,
        logger: Any,
        stop_event: Any,
        cover_cache_dir: str,
        cache_cleanup_image_suffixes: set,
        pending_scan_interval_seconds: int,
        information_flow_preload_pages: int,
        get_qb_session: Callable[[], Any],
        get_disk_threshold_bytes: Callable[[], float],
        get_subscription_paused: Callable[[], bool],
        set_subscription_paused: Callable[[bool], None],
        safe_number: Callable[..., float],
        safe_exception_label: Callable[[Exception], str],
        display_path_for_log: Callable[[Any], str],
        normalize_magnet_url: Callable[[Any], Optional[str]],
        evaluate_download_permission: Callable[..., Dict[str, Any]],
        queue_download_if_absent: Callable[[str, str, str, Optional[str]], Dict[str, Any]],
        select_due_pending_downloads: Callable[..., list],
        summarize_pending_downloads: Callable[[Any], Dict[str, Any]],
        is_pending_exhausted: Callable[[Any], bool],
        no_magnet_max_attempts: int,
        preload_information_flow_cache: Callable[..., Any],
        is_safe_cache_file: Callable[..., bool],
    ):
        self.db = db
        self.qb_api = qb_api
        self.config = config
        self.task_registry = task_registry
        self.scraper = scraper
        self.logger = logger
        self.stop_event = stop_event
        self.cover_cache_dir = cover_cache_dir
        self.cache_cleanup_image_suffixes = cache_cleanup_image_suffixes
        self.pending_scan_interval_seconds = pending_scan_interval_seconds
        self.information_flow_preload_pages = information_flow_preload_pages
        self.get_qb_session = get_qb_session
        self.get_disk_threshold_bytes = get_disk_threshold_bytes
        self.get_subscription_paused = get_subscription_paused
        self.set_subscription_paused = set_subscription_paused
        self.safe_number = safe_number
        self.safe_exception_label = safe_exception_label
        self.display_path_for_log = display_path_for_log
        self.normalize_magnet_url = normalize_magnet_url
        self.evaluate_download_permission = evaluate_download_permission
        self.queue_download_if_absent = queue_download_if_absent
        self.select_due_pending_downloads = select_due_pending_downloads
        self.summarize_pending_downloads = summarize_pending_downloads
        self.is_pending_exhausted = is_pending_exhausted
        self.no_magnet_max_attempts = no_magnet_max_attempts
        self.preload_information_flow_cache = preload_information_flow_cache
        self.is_safe_cache_file = is_safe_cache_file
        self.cache_size_limit_provider: Optional[Callable[[], float]] = None
        self.cache_cleanup_lock = threading.Lock()
        self.last_cache_cleanup_summary: Optional[Dict[str, Any]] = None
        # 可选：空间告急时触发的已看片自动删除回调（由 main.py 注入，避免循环依赖）
        self.auto_delete_watched_provider: Optional[Callable[[str], Dict[str, Any]]] = None
        self._auto_delete_space_cooldown_until: float = 0.0

    def _space_emergency_auto_delete(self) -> None:
        """磁盘空间告急时，若开启自动删除且模式含 space，触发一次紧急清理。"""
        provider = self.auto_delete_watched_provider
        if not provider:
            return
        try:
            enabled = str(self.db.get_config("jellyfin_auto_delete_enabled") or "").lower() in ("1", "true", "yes", "on")
            if not enabled:
                return
            mode = str(self.db.get_config("auto_delete_mode") or "both").strip().lower()
            if mode not in ("space", "both"):
                return
            now = time.time()
            if now < self._auto_delete_space_cooldown_until:
                return
            self.logger.warning("Disk space low: triggering watched-movie auto-delete (space_emergency)")
            self._auto_delete_space_cooldown_until = now + 3600  # 1 小时冷却
            provider("space_emergency")
        except Exception as exc:
            self.logger.error("Space-emergency auto-delete failed: %s", self.safe_exception_label(exc))

    def _load_disk_paused_hashes(self) -> List[str]:
        try:
            raw = self.db.get_config(self.DISK_PAUSED_HASHES_KEY)
        except Exception:
            return []
        if isinstance(raw, str) and raw.strip():
            try:
                raw = json.loads(raw)
            except Exception:
                return []
        if not isinstance(raw, list):
            return []
        return [str(h).strip() for h in raw if str(h or "").strip()]

    def _save_disk_paused_hashes(self, hashes: List[str]) -> None:
        try:
            self.db.set_config(self.DISK_PAUSED_HASHES_KEY, list(hashes))
        except Exception as exc:
            self.logger.warning(
                "Failed to persist disk paused hashes: %s",
                self.safe_exception_label(exc),
            )

    def _list_jav_torrents(self, session: Any, base_url: str) -> Optional[List[Dict[str, Any]]]:
        """读取带 jav 标签的种子；若注入桩未实现 get_torrents 返回 None。"""
        getter = getattr(self.qb_api, "get_torrents", None)
        if not callable(getter):
            return None
        try:
            items = getter(session, base_url, tag="jav")
        except TypeError:
            items = getter(session, base_url)
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict)]

    def _pause_jav_torrents_for_disk(self, session: Any, base_url: str) -> List[str]:
        """仅暂停带 jav 标签的活跃种子并记录快照，避免误伤 MoviePilot 与手动暂停项。"""
        torrents = self._list_jav_torrents(session, base_url)
        if torrents is None:
            return []
        active_hashes = [
            str(t.get("hash") or "").strip()
            for t in torrents
            if str(t.get("hash") or "").strip()
            and str(t.get("state") or "").strip().lower() not in qb_quiet_hours.IDLE_STATES
        ]
        if not active_hashes:
            self._save_disk_paused_hashes([])
            return []
        if self.qb_api.pause_torrents(session, base_url, hashes=active_hashes):
            self._save_disk_paused_hashes(active_hashes)
            return active_hashes
        return []

    def _resume_jav_torrents_for_disk(self, session: Any, base_url: str) -> List[str]:
        """磁盘恢复时只恢复自己暂停的 jav 种子（无快照则仅限 jav 种子），绝不 resume('all')。"""
        saved_hashes = self._load_disk_paused_hashes()
        torrents = self._list_jav_torrents(session, base_url)
        if saved_hashes:
            if torrents is not None:
                alive = {str(t.get("hash") or "").strip() for t in torrents if t.get("hash")}
                targets = [h for h in saved_hashes if h in alive]
            else:
                targets = saved_hashes
        elif torrents is not None:
            targets = [
                str(t.get("hash") or "").strip()
                for t in torrents
                if str(t.get("hash") or "").strip()
            ]
        else:
            targets = []

        if targets:
            if self.qb_api.resume_torrents(session, base_url, hashes=targets):
                self._save_disk_paused_hashes([])
                return targets
            return []

        if saved_hashes:
            self._save_disk_paused_hashes([])
        return []

    @staticmethod
    def _is_mount_point(path: str) -> bool:
        """只把真正的挂载点当作磁盘余量来源（避免测试机同路径误判）。"""
        try:
            resolved = os.path.realpath(path)
            with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if len(line.split()) >= 2 and os.path.realpath(line.split()[1]) == resolved:
                        return True
        except Exception:
            pass
        return False

    def _read_free_space(self, session: Any, base_url: str) -> Optional[float]:
        """读真实磁盘余量（字节）。

        qB 的 sync/maindata 增量根本不推 free_space_on_disk —— 进程一启动缓存
        住首次值就再也不更新，且磁盘写满时上报 0。这里优先读宿主机挂载点，
        读不到再回退 qB 上报值；两者都拿不到返回 None（此时不熔断，避免误停）。
        """
        # 读本地挂载点前先确认它真的是挂载点：测试机上 /hp 可能恰好存在但只是
        # 当前盘的普通目录，读到的余量与 qB 下载盘无关，会误判。生产的 /hp 是
        # 独立挂载（storage = qB 的 save_path 所在盘），/proc/mounts 可确认。
        raw_path = self.db.get_config(self.DISK_MONITOR_PATH_KEY)
        path = str(raw_path).strip() if raw_path else self.DEFAULT_DISK_MONITOR_PATH
        if path and self._is_mount_point(path):
            try:
                return float(shutil.disk_usage(path).free)
            except Exception:
                pass

        try:
            state = self.qb_api.get_server_state(session, base_url)
            raw = state.get("free_space_on_disk")
            if raw is not None:
                return self.safe_number(raw, -1)
        except Exception:
            pass
        return None

    def read_free_space_now(self) -> Optional[float]:
        """实时读一次磁盘余量（字节），供 dispatcher 提交前预判 preallocate 占位。

        与 60 秒一次的熔断检查解耦：qB 加种即按完整体积占位，两次检查之间
        可能连发多个种把空间打穿，所以提交前必须现读现判。
        """
        try:
            session, base_url = self.get_qb_session()
            return self._read_free_space(session, base_url)
        except Exception:
            return None

    def is_disk_guard_active(self) -> bool:
        """磁盘熔断是否生效（落库，重启不丢；闸门与 dispatcher 读这里）。"""
        try:
            value = self.db.get_config(self.DISK_GUARD_ACTIVE_KEY)
        except Exception:
            return False
        return str(value).lower() in ("1", "true", "yes", "on")

    def check_disk_space_logic(self, trigger_source: str = "auto") -> None:
        try:
            session, base_url = self.get_qb_session()
            if not session:
                # qB 反代抖动（502）很常见，但磁盘仍可能已满 —— 本地挂载点能读到
                # 就照常熔断，绝不能因为 qB 暂时不可达就放行新下载。
                local_free = None
                if self._is_mount_point(self.DEFAULT_DISK_MONITOR_PATH):
                    try:
                        local_free = float(shutil.disk_usage(self.DEFAULT_DISK_MONITOR_PATH).free)
                    except Exception:
                        pass
                paused = self.get_subscription_paused()
                threshold_bytes = self.get_disk_threshold_bytes()
                if local_free is not None and local_free < threshold_bytes:
                    self.set_subscription_paused(True)
                elif paused and local_free is not None:
                    # 空间已恢复但 qB 不在，先解熔；种子 resume 留给 qB 恢复后的下一轮
                    self.set_subscription_paused(False)
                if trigger_source == "auto":
                    self.task_registry.mark_heartbeat(
                        "disk_space_monitor_task",
                        summary={
                            "qb_connected": False,
                            "paused": self.get_subscription_paused(),
                            "free_space_gb": round(local_free / (1024**3), 2) if local_free is not None else None,
                        },
                    )
                return

            free_space = self._read_free_space(session, base_url)
            threshold_bytes = self.get_disk_threshold_bytes()
            if free_space is None:
                if trigger_source == "auto":
                    self.task_registry.mark_success(
                        "disk_space_monitor_task",
                        summary={"qb_connected": bool(session), "free_space_gb": None, "threshold_gb": round(threshold_bytes / (1024**3), 2)},
                    )
                return

            self.logger.debug(
                "[%s] Disk check: available %.2fGB / threshold %.2fGB",
                trigger_source,
                free_space / (1024**3),
                threshold_bytes / (1024**3),
            )

            paused = self.get_subscription_paused()
            if free_space < threshold_bytes:
                # 优先尝试自动删除已看片腾出空间，再决定是否暂停下载
                self._space_emergency_auto_delete()
                # 重新读取空间（删除后可能已恢复）
                retried = self._read_free_space(session, base_url)
                if retried is not None:
                    free_space = retried

                if free_space < threshold_bytes:
                    # 每轮都补暂停：新进队列的种子、qB 重启后自行恢复的种子都要重新按住。
                    # 只有真的拿到空间不足的数值才熔断（free_space=0 也算，磁盘真满）。
                    newly_paused = self._pause_jav_torrents_for_disk(session, base_url)
                    if not paused or newly_paused:
                        self.logger.warning(
                            "Disk space is low (%.2f GB < %.0f GB); pausing jav download tasks.",
                            free_space / (1024**3),
                            threshold_bytes / (1024**3),
                        )
                    self.set_subscription_paused(True)
            else:
                quiet_active = qb_quiet_hours.is_active_now(self.db)
                if paused:
                    self.set_subscription_paused(False)
                    if quiet_active:
                        # 静默窗口内只解除订阅熔断、不恢复种子，避免与 qb_quiet_hours 打架
                        self._save_disk_paused_hashes([])
                        self.logger.info(
                            "Disk space recovered (%.2f GB >= %.0f GB) during quiet hours; "
                            "cleared pause state without resuming torrents.",
                            free_space / (1024**3),
                            threshold_bytes / (1024**3),
                        )
                    else:
                        self.logger.info(
                            "Disk space recovered (%.2f GB >= %.0f GB); resuming jav downloads.",
                            free_space / (1024**3),
                            threshold_bytes / (1024**3),
                        )
                        self._resume_jav_torrents_for_disk(session, base_url)
                elif trigger_source == "manual":
                    if quiet_active:
                        self.logger.info("Manual disk check during quiet hours; skipping torrent resume.")
                    else:
                        self._resume_jav_torrents_for_disk(session, base_url)

            if trigger_source == "auto":
                self.task_registry.mark_success(
                    "disk_space_monitor_task",
                    summary={
                        "free_space_gb": round(free_space / (1024**3), 2),
                        "threshold_gb": round(threshold_bytes / (1024**3), 2),
                        "paused": self.get_subscription_paused(),
                    },
                )

        except Exception as e:
            self.logger.error("Disk space check failed: %s", self.safe_exception_label(e))
            if trigger_source == "auto":
                self.task_registry.mark_error("disk_space_monitor_task", e)

    def disk_space_monitor_task(self) -> None:
        while not self.stop_event.is_set():
            self.check_disk_space_logic(trigger_source="auto")
            self.stop_event.wait(self.config.DISK_MONITOR_INTERVAL)

    def get_cache_size_limit_gb(self) -> float:
        if self.cache_size_limit_provider:
            return self.cache_size_limit_provider()
        fallback = self.safe_number(getattr(self.config, "CACHE_SIZE_LIMIT_GB", 10.0), 10.0)
        limit_gb = self.safe_number(self.db.get_config("cache_size_limit_gb"), fallback)
        return limit_gb if 0.1 <= limit_gb <= 1000 else fallback

    def run_cache_cleanup_once(self) -> Dict[str, Any]:
        if not self.cache_cleanup_lock.acquire(blocking=False):
            return {
                "status": "already_running",
                "limit_gb": self.get_cache_size_limit_gb(),
                "deleted_count": 0,
                "freed_mb": 0,
            }

        try:
            summary = self._run_cache_cleanup_locked()
            self.last_cache_cleanup_summary = summary
            return summary
        finally:
            self.cache_cleanup_lock.release()

    def _run_cache_cleanup_locked(self) -> Dict[str, Any]:
        deleted_count = 0
        freed_bytes = 0
        total_size = 0
        limit_gb = self.get_cache_size_limit_gb()
        limit_bytes = limit_gb * (1024 ** 3)
        trigger_bytes = limit_bytes * 0.9
        target_bytes = limit_bytes * 0.8
        files = []

        if os.path.exists(self.cover_cache_dir):
            for root, _dirs, filenames in os.walk(self.cover_cache_dir):
                for filename in filenames:
                    path = os.path.join(root, filename)
                    allowed_suffixes = self._cache_cleanup_allowed_suffixes(path)
                    if not self.is_safe_cache_file(path, self.cover_cache_dir, allowed_suffixes):
                        continue
                    try:
                        stat = os.stat(path)
                    except OSError:
                        continue
                    total_size += stat.st_size
                    files.append((path, stat.st_mtime, stat.st_size))

        size_before = total_size
        if total_size >= trigger_bytes:
            self.logger.info("Cover cache reached cleanup watermark %.2fGB / %.2fGB; pruning oldest files", total_size / (1024**3), limit_gb)
            files.sort(key=lambda item: item[1])

            for path, _mtime, size in files:
                if total_size <= target_bytes:
                    break
                try:
                    allowed_suffixes = self._cache_cleanup_allowed_suffixes(path)
                    if not self.is_safe_cache_file(path, self.cover_cache_dir, allowed_suffixes):
                        continue
                    os.remove(path)
                    total_size -= size
                    freed_bytes += size
                    deleted_count += 1
                except Exception as ignored:
                    self.logger.debug("Failed to delete cache file %s: %s", self.display_path_for_log(path), self.safe_exception_label(ignored))

            self.logger.info("Cover cache cleanup removed %s files and freed %.2fMB", deleted_count, freed_bytes / (1024**2))

        return {
            "status": "cleaned" if deleted_count else "within_limit",
            "cache_size_before_gb": round(size_before / (1024**3), 3),
            "cache_size_gb": round(total_size / (1024**3), 3),
            "limit_gb": limit_gb,
            "trigger_ratio": 0.9,
            "target_ratio": 0.8,
            "scanned_count": len(files),
            "deleted_count": deleted_count,
            "freed_mb": round(freed_bytes / (1024**2), 2),
            "completed_at": time.time(),
        }

    def _cache_cleanup_allowed_suffixes(self, path: str) -> set:
        if (
            os.path.basename(os.path.dirname(path)) == "proxy_failures"
            and os.path.splitext(path)[1].lower() == ".json"
        ):
            return {".json"}
        return self.cache_cleanup_image_suffixes

    def cache_cleanup_task(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.task_registry.mark_success(
                    "cache_cleanup_task",
                    summary=self.run_cache_cleanup_once(),
                )
            except Exception as e:
                self.logger.error("Cache cleanup task failed: %s", self.safe_exception_label(e))
                self.task_registry.mark_error("cache_cleanup_task", e)

            self.stop_event.wait(3600)

    def pending_download_refresh_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                # 取全量 pending，且「最早加入优先」：等得最久的条目该先重试，
                # 不能只盯着最新加入的那批（老条目会永远轮不到）。
                pending_rows = self.db.get_pending_downloads_list(
                    limit=5000, order_by_added=False
                )
                due_list = self.select_due_pending_downloads(pending_rows, limit=50)
                if not due_list:
                    self.task_registry.mark_success(
                        "pending_download_refresh_loop",
                        summary=self.summarize_pending_downloads(pending_rows),
                    )
                    self.stop_event.wait(self.pending_scan_interval_seconds)
                    continue

                self.logger.info("Refreshing %s due pending downloads", len(due_list))
                current_best = self.scraper.find_best_domain()
                self.scraper.base_url = current_best

                success_count = 0
                fail_count = 0
                exhausted_count = 0

                for item in due_list:
                    if self.stop_event.is_set():
                        break

                    m_id = item["movie_id"]
                    m_title = item.get("title", "Unknown")

                    # 「源站没磁力」重试够多次：不再自动打源站（省请求也省带宽）。
                    # 保留在 pending 里，等源站新增磁力或人工在页面上重试。
                    if self.is_pending_exhausted(item):
                        self.db.update_pending_download_status(
                            m_id,
                            "pending",
                            note="No magnet on source; gave up after %s attempts"
                            % self.no_magnet_max_attempts,
                        )
                        exhausted_count += 1
                        continue

                    if self.db.is_movie_downloaded(m_id):
                        self.db.update_pending_download_status(m_id, "downloaded")
                        success_count += 1
                        continue

                    if self.db.get_local_file(m_id):
                        self.db.update_pending_download_status(m_id, "downloaded")
                        self.db.record_download(m_id)
                        success_count += 1
                        continue

                    try:
                        self.logger.info("Searching magnet links for pending movie %s", m_id)
                        # 番号要换成 JavBus 的路径形态：库里 id 有 amane 的 0 填充写法
                        # （jur00696 / gma00090），直接拼进 URL 必然 404
                        # （2026-11-07 实测：gma00090 → 404，GMA-090 → 200 且有 gid）。
                        detail_url = javbus_path.build_detail_url(self.scraper.base_url, m_id)
                        detail = self.scraper.get_movie_detail(detail_url, perform_translate=False)

                        if detail and detail.get("magnets"):
                            best_magnet = self.scraper.select_alive_magnet(detail["magnets"], preference="1080P")
                            if best_magnet:
                                selected_magnet = self.normalize_magnet_url(best_magnet.get("magnet"))
                                if selected_magnet and self.db.get_active_queue_entry(movie_id=m_id, magnet=selected_magnet):
                                    self.db.update_pending_download_status(m_id, "submitted", magnet=selected_magnet, note="active queue already exists")
                                    success_count += 1
                                    continue
                                permission = self.evaluate_download_permission(
                                    m_id,
                                    selected_magnet,
                                    f"{m_title} ({best_magnet['resolution']})",
                                    "pending_download_refresh",
                                    automated=True,
                                )
                                if not permission["allowed"]:
                                    self.db.update_pending_download_status(m_id, "pending", note=f"blocked: {', '.join(permission['reasons'])}")
                                    fail_count += 1
                                    continue
                                self.queue_download_if_absent(
                                    selected_magnet,
                                    m_id,
                                    f"{m_title} ({best_magnet['resolution']})",
                                    "pending_download_refresh",
                                )
                                self.db.update_pending_download_status(m_id, "submitted", magnet=selected_magnet)
                                success_count += 1
                                self.logger.info("Pending movie %s submitted to download queue", m_id)
                            else:
                                self.db.update_pending_download_status(m_id, "pending", note="No suitable magnet found")
                                fail_count += 1
                        else:
                            self.db.update_pending_download_status(m_id, "pending", note="No magnet on source; retry later")
                            fail_count += 1
                    except Exception as e:
                        error_label = self.safe_exception_label(e)
                        self.logger.error("Failed to refresh pending movie %s magnets: %s", m_id, error_label)
                        self.db.update_pending_download_status(m_id, "error", note=error_label)
                        fail_count += 1

                summary = self.summarize_pending_downloads(
                    self.db.get_pending_downloads_list(limit=5000)
                )
                summary.update({
                    "success": success_count,
                    "failed": fail_count,
                    "exhausted": exhausted_count,
                })
                self.task_registry.mark_success("pending_download_refresh_loop", summary=summary)
                self.logger.info("Pending download refresh finished: success=%s, failed=%s", success_count, fail_count)

            except Exception as e:
                self.logger.error("Pending download refresh loop failed: %s", self.safe_exception_label(e))
                self.task_registry.mark_error("pending_download_refresh_loop", e)

            self.stop_event.wait(self.pending_scan_interval_seconds)

    def run_translation_backfill_once(self, batch_size: int) -> Dict[str, Any]:
        """从积压里按发行日期从新到旧取片子排进翻译队列（一次一批，由队列线程慢慢翻）。"""
        if not getattr(self.scraper, "ollama_translator", None):
            return {"skipped": "local_llm_not_configured"}

        # 队列积压太多说明翻不过来（模型慢/不可用），先不推进游标，避免把积压游标空推过去
        if self.scraper.pending_translation_queue_size() >= self.TRANSLATION_QUEUE_MAX:
            return {"skipped": "queue_full"}

        cursor = self.db.get_config(self.BACKFILL_CURSOR_KEY)
        cursor_date, cursor_title = self.parse_backfill_cursor(cursor)

        rows = self.db.get_translation_backfill_batch(cursor_date, batch_size, cursor_title)
        if not rows:
            # 从新到旧整轮扫完：回到最新发行日期重扫，捞漏翻/翻失败的
            self.db.set_config(self.BACKFILL_CURSOR_KEY, self.BACKFILL_CURSOR_START)
            return {"sweep": "restart", "queued": 0}

        titles = [row["original_title"] for row in rows]
        queued = self.scraper.queue_title_translations(titles, priority=False)
        # 游标推到本批**最后一条**（按 release_date DESC, original_title ASC 排序）。
        # 带上标题才能在同一天内继续往后翻 —— 只按日期推进会卡在这一天上，
        # 后面 122 万条永远翻不到（2026-11-09 实测：2026-01-22 有 213 条待翻）。
        oldest_date = min(str(row["release_date"]) for row in rows)
        oldest_title = ""
        for row in rows:
            if str(row["release_date"]) == oldest_date:
                oldest_title = str(row["original_title"])
        next_cursor = self.format_backfill_cursor(oldest_date, oldest_title)
        self.db.set_config(self.BACKFILL_CURSOR_KEY, next_cursor)
        return {"queued": queued, "cursor": next_cursor}

    @staticmethod
    def parse_backfill_cursor(raw: Any) -> tuple:
        """解析游标 → (日期, 标题)。兼容旧的纯日期游标（没有标题部分）。

        旧游标只有日期时，标题留空 → 取数会带上当天的全部待翻条目，
        第一轮就能把当天翻完并把游标推进到当天最后一条标题。

        ⚠️ 日期必须严格是 `YYYY-MM-DD`：历史遗留的**时间戳**游标
        （`2026-01-22T10:00:00`）不能当日期用 —— 它会被塞进 SQL 的
        `release_date <= cursor` 里比较，既匹配不到任何一天，游标也会卡死。
        """
        text = str(raw or "").strip()
        if not text:
            return MaintenanceService.BACKFILL_CURSOR_START, ""
        if "|" in text:
            date_part, _, title_part = text.partition("|")
            date_part = date_part.strip()
            if _BACKFILL_DATE_RE.match(date_part):
                return date_part, title_part.strip()
            return MaintenanceService.BACKFILL_CURSOR_START, ""
        if _BACKFILL_DATE_RE.match(text):
            return text, ""
        # 时间戳等历史脏数据一律从头重来
        return MaintenanceService.BACKFILL_CURSOR_START, ""

    @staticmethod
    def format_backfill_cursor(date_str: str, title: str) -> str:
        """日期|标题 的游标格式。"""
        title = str(title or "").strip()
        return f"{date_str}|{title}" if title else str(date_str)

    def translation_backfill_loop(self) -> None:
        """历史标题翻译回填喂料：连续把片子排进翻译队列，队列满了就等着，重启后按游标续跑。"""
        batch_size = max(int(getattr(self.config, "TRANSLATION_BACKFILL_BATCH", 8)), 1)
        interval = max(int(getattr(self.config, "TRANSLATION_BACKFILL_INTERVAL_SECONDS", 0)), 0)
        while not self.stop_event.is_set():
            summary = {}
            try:
                summary = self.run_translation_backfill_once(batch_size)
                self.task_registry.mark_success("translation_backfill_loop", summary=summary)
            except Exception as e:
                self.logger.error("Translation backfill failed: %s", self.safe_exception_label(e))
                self.task_registry.mark_error("translation_backfill_loop", e)

            # 队列满 / 本轮报错：退避几秒再看，别空转刷日志；正常则按配置间隔（0 = 连续喂）
            if summary.get("skipped") or not summary:
                self.stop_event.wait(max(interval, 5))
            else:
                self.stop_event.wait(interval)

    def daily_maintenance_task(self) -> None:
        last_run_date = str(self.db.get_config(self.DAILY_MAINTENANCE_CHECKPOINT_KEY) or "")
        while not self.stop_event.is_set():
            now = datetime.now()
            today = now.date()
            today_key = today.isoformat()
            should_run = self.should_run_daily_maintenance(now, last_run_date)

            if should_run:
                try:
                    self.logger.info("Starting daily maintenance task")
                    self.preload_information_flow_cache(
                        max_pages=self.information_flow_preload_pages,
                        force_refresh=True,
                    )
                    last_run_date = today_key
                    self.db.set_config(self.DAILY_MAINTENANCE_CHECKPOINT_KEY, today_key)
                    self.task_registry.mark_success(
                        "daily_maintenance_task",
                        summary={"completed_date": today.isoformat()},
                    )
                    self.logger.info("Daily maintenance task completed")
                except Exception as e:
                    self.logger.error("Daily maintenance task failed: %s", self.safe_exception_label(e))
                    self.task_registry.mark_error("daily_maintenance_task", e)

            self.stop_event.wait(60)

    @classmethod
    def should_run_daily_maintenance(cls, now: datetime, last_run_date: Any) -> bool:
        return now.hour >= cls.DAILY_MAINTENANCE_RUN_HOUR and str(last_run_date or "") != now.date().isoformat()
