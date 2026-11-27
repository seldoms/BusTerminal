"""一天中的定时任务总览：设置页「任务时间轴」与「热榜下载」的唯一数据源。

## 为什么要有这个模块

后台任务的定义散在四个地方，各说各的：

| 位置 | 管什么 |
|---|---|
| `scrape_schedule.SPECS` | 可配置频率（首页预热 / 订阅整轮 / 字幕 / 元数据 / 头像 / 热榜时刻） |
| `config.py` 的常量 | env 控制的周期（groom / 磁盘监控 / 垃圾巡检 / amane 修复 …） |
| `main.py` 里几个 `hour == N` | 每日固定时刻任务（Jellyfin 同步 / 自动删除 / 清理候选） |
| `task_registry` | 运行时的真实状态（上次成功、连续失败、心跳） |

设置页要「可视化一天中的定时任务」，如果前端硬编码一份清单，改代码时必然漂移
（2026-11-15 审计就发现设置页写着「28 项无入口」而实际是另一个数）。
所以这里只做**汇总与解释**：数值一律向源头要，启用状态一律读真实配置键，
前端只负责画。新增任务时只需在这个文件里加一行，页面自动出现。

## 契约

`build_overview()` 返回的字段是前端渲染的唯一依据，改字段要同步
`frontend/src/pages/settings/SettingsTimelineTab.jsx` 与
`backend/test_schedule_overview.py`（后者锁死了关键契约）。
"""

import logging
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

import bi_dashboard_service
import config
import qb_quiet_hours
import scrape_schedule

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

CATEGORY_LABELS = {
    "download": "下载",
    "crawler": "抓取",
    "maintenance": "维护",
    "automation": "自动化",
    "media": "媒体栈",
    "cache": "缓存",
}

DAY_LABELS = {1: "周一", 2: "周二", 3: "周三", 4: "周四", 5: "周五", 6: "周六", 7: "周日"}

# Jellyfin 收藏/已看同步的固定小时。与 `main.JELLYFIN_AUTOMATION_SYNC_HOUR` 同一口径，
# `main.py` 现在直接引用这里的常量，避免两处各写一个 3。
JELLYFIN_SYNC_HOUR = 3

# 自动删除 / 清理候选的默认小时（config 表里没写时的兜底，与历史行为一致）
DEFAULT_AUTO_DELETE_HOUR = 3
DEFAULT_CLEANUP_HOUR = 3

# 注册表里「一次性的」任务不算定时任务，时间轴上不出现。
STARTUP_ONCE = "startup-once"


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _cfg(db: Any, key: str) -> Any:
    try:
        return db.get_config(key)
    except Exception as exc:  # 读配置失败不能让整张时间轴塌掉
        logger.warning("schedule overview: read %s failed: %s", key, type(exc).__name__)
        return None


def _truthy(value: Any, default: bool = False) -> bool:
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on", "开")


def _as_int(value: Any, default: int) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    return number


def _hour_slot(hour: int) -> str:
    return "%02d:00" % (max(0, min(int(hour), 23)))


def minutes_of_day(hhmm: str) -> int:
    """'08:30' → 510；非法返回 -1。"""
    text = str(hhmm or "").strip()
    if len(text) != 5 or text[2] != ":":
        return -1
    try:
        hour, minute = int(text[:2]), int(text[3:])
    except ValueError:
        return -1
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return -1
    return hour * 60 + minute


def _span(seconds: float) -> str:
    """秒数 → 「4 小时」「7 天」这种跨度说法（不带「每」）。"""
    total = int(seconds or 0)
    if total <= 0:
        return "不限"
    if total % 86400 == 0:
        days = total // 86400
        return "1 天" if days == 1 else "%d 天" % days
    if total % 3600 == 0:
        return "%d 小时" % (total // 3600)
    if total % 60 == 0:
        return "%d 分钟" % (total // 60)
    return "%d 秒" % total


def human_period(seconds: float, *, random: bool = False) -> str:
    """把秒数说成人话。随机间隔表达为「每轮 0~N 随机」。"""
    total = int(seconds or 0)
    if total <= 0:
        return "不限间隔"
    span = _span(total)
    if random:
        return "每轮 0~%s随机" % span
    if span == "1 天":
        return "每天"
    return "每 %s" % span


def human_gap(seconds: float) -> str:
    """距离现在多久 → 「5 小时 20 分」。用于时间轴上的「还有多久」。"""
    total = int(seconds or 0)
    if total < 60:
        return "不到 1 分钟"
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts: List[str] = []
    if days:
        parts.append("%d 天" % days)
    if hours:
        parts.append("%d 小时" % hours)
    if minutes and not days:
        parts.append("%d 分" % minutes)
    return " ".join(parts) or "不到 1 分钟"


def _status_of(entry: Dict[str, Any], enabled: bool, registry: Dict[str, Any]) -> str:
    if not enabled:
        return "disabled"
    if not registry:
        return "waiting"
    if registry.get("last_error_at") and (
        not registry.get("last_success_at")
        or str(registry.get("last_error_at")) > str(registry.get("last_success_at"))
    ):
        return "error"
    if registry.get("last_success_at"):
        return "ok"
    return "waiting"


def _pick(registry: Dict[str, Any], name: Optional[str]) -> Dict[str, Any]:
    if not name:
        return {}
    return registry.get(name) or {}


# --------------------------------------------------------------------------- #
# 固定时刻任务
# --------------------------------------------------------------------------- #
def _hot_detail(db: Any) -> str:
    periods = _cfg(db, "jable_hot_periods")
    if not isinstance(periods, (list, tuple)) or not periods:
        periods = ["today", "week", "month"]
    names = {"today": "日榜", "week": "周榜", "month": "月榜"}
    labels = [names.get(str(p), str(p)) for p in periods]
    items = _as_int(_cfg(db, "jable_hot_items_per_period"), 30)
    items = max(1, min(items, 100))
    return "%s × 每榜 %d 条" % (" / ".join(labels), items)


def clock_events(db: Any) -> List[Dict[str, Any]]:
    """有固定钟点的任务。`times` 一律是本地时间 HH:MM。"""
    events: List[Dict[str, Any]] = []

    # 1. Jable 热榜投递（时刻可配，见抓取节奏 / 热榜下载 tab）
    hot_times = list(scrape_schedule.time_slots("jable_hot", db))
    events.append(
        {
            "id": "jable_hot",
            "label": "热榜投递",
            "category": "download",
            "tab": "hot",
            "times": hot_times,
            "enabled": _truthy(_cfg(db, "jable_hot_auto_download"), config.JABLE_HOT_AUTO_DOWNLOAD),
            "gate_key": "jable_hot_auto_download",
            "gate": "热榜自动下载已关闭",
            "detail": _hot_detail(db),
            "registry_name": "jable_hot_auto_task_loop",
            "slot_key": "jable_hot_last_slot",
            "note": "命中时刻后 30 分钟内触发一次；每个时刻只跑一次（靠 %s 去重）"
            % "jable_hot_last_slot",
        }
    )

    # 2. Jellyfin 收藏 / 已看同步（03:00 之后当天第一次唤醒即入队）
    jellyfin_host = _cfg(db, "jellyfin_host")
    events.append(
        {
            "id": "jellyfin_automation_sync",
            "label": "Jellyfin 收藏 / 已看同步",
            "category": "automation",
            "tab": "integrate",
            "times": [_hour_slot(JELLYFIN_SYNC_HOUR)],
            "enabled": bool(str(jellyfin_host or "").strip()),
            "gate_key": "jellyfin_host",
            "gate": "未配置 Jellyfin 服务器地址",
            "detail": "回写收藏与已看状态，顺带处理待审批候选",
            "registry_name": "jellyfin_automation_sync_task",
            "slot_key": "jellyfin_automation_sync_last_date",
            "slot_granularity": "date",
            "note": "只要求「到点之后当天跑过一次」，容器重启不会错过整轮",
        }
    )

    # 3. 已看片自动删除
    auto_delete_hour = _as_int(_cfg(db, "auto_delete_run_hour"), DEFAULT_AUTO_DELETE_HOUR)
    events.append(
        {
            "id": "auto_delete_watched",
            "label": "已看片自动删除",
            "category": "maintenance",
            "tab": "integrate",
            "times": [_hour_slot(auto_delete_hour)],
            "enabled": _truthy(_cfg(db, "jellyfin_auto_delete_enabled"), False),
            "gate_key": "jellyfin_auto_delete_enabled",
            "gate": "已看片自动删除未开启",
            "detail": "删除已看一遍且未收藏的影片（Jellyfin + 文件 + 种子，保留数据库记录）",
            "registry_name": "auto_delete_watched_daily",
            "note": "每小时唤醒一次，命中该小时且当天未跑才执行",
        }
    )

    # 4. Jellyfin 清理候选扫描
    cleanup_hour = _as_int(_cfg(db, "cleanup_run_hour"), DEFAULT_CLEANUP_HOUR)
    events.append(
        {
            "id": "cleanup_candidate_scan",
            "label": "清理候选扫描",
            "category": "maintenance",
            "tab": "integrate",
            "times": [_hour_slot(cleanup_hour)],
            "enabled": _truthy(_cfg(db, "cleanup_enabled"), False),
            "gate_key": "cleanup_enabled",
            "gate": "清理候选扫描未开启",
            "detail": "按观看进度阈值挑出候选，只登记不删除",
            "registry_name": "jellyfin_cleanup_candidate_scan",
            "note": "每小时唤醒一次，命中该小时且当天未跑才执行",
        }
    )

    # 5. BI 看板快照（时刻由 bi_refresh_mode 决定）
    bi_mode = _cfg(db, "bi_refresh_mode")
    bi_slots = bi_dashboard_service.resolve_refresh_slots(bi_mode)
    events.append(
        {
            "id": "bi_snapshot",
            "label": "BI 看板快照",
            "category": "maintenance",
            "tab": None,
            "times": ["%02d:%02d" % (hour, minute) for hour, minute in bi_slots],
            "enabled": _truthy(_cfg(db, "bi_dashboard_enabled"), False),
            "gate_key": "bi_dashboard_enabled",
            "gate": "BI 快照默认关闭，看板按需现算",
            "detail": "全量扫库 + 分页读 Jellyfin，结果落快照供页面秒开",
            "registry_name": "bi_snapshot_task",
            "note": "刷新时刻跟随 BI 刷新模式：每天一次 / 两次 / 实时",
        }
    )

    for event in events:
        event["category_label"] = CATEGORY_LABELS.get(event["category"], event["category"])
        event["minutes"] = [minutes_of_day(slot) for slot in event["times"]]
    return events


# --------------------------------------------------------------------------- #
# 周期任务
# --------------------------------------------------------------------------- #
_INTERVAL_SPECS: Tuple[Dict[str, Any], ...] = (
    {
        "id": "feed_preload",
        "label": "首页 / 榜单预热",
        "category": "crawler",
        "tab": "schedule",
        "detail": "首页、字幕、高清、发现榜单周期性重抓，只写本地缓存",
        "registry_name": "feed_preload_refresh_loop",
        "schedule_key": "feed_preload",
    },
    {
        "id": "subscription_cycle",
        "label": "订阅整轮",
        "category": "crawler",
        "tab": "schedule",
        "detail": "把所有订阅轮一遍；每条检索与详情之间带随机间隔",
        "registry_name": "auto_crawl_subscriptions",
        "schedule_key": "subscription_cycle",
        "note_key": "subscription_list_gap",
    },
    {
        "id": "subtitle_backfill",
        "label": "外挂字幕补抓",
        "category": "maintenance",
        "tab": "schedule",
        "detail": "给还没字幕的本地片补抓",
        "registry_name": "subtitle_backfill_loop",
        "schedule_key": "subtitle_backfill",
        "random": True,
    },
    {
        "id": "actress_metadata",
        "label": "女优元数据回填",
        "category": "crawler",
        "tab": "schedule",
        "detail": "netflav 补生日 / 三围等资料，候选本身带重试冷却",
        "registry_name": "actress_metadata_backfill_loop",
        "schedule_key": "actress_metadata",
    },
    {
        "id": "actress_avatar",
        "label": "演员头像同步",
        "category": "maintenance",
        "tab": "schedule",
        "detail": "gfriends 头像库回填，补完自然空转",
        "registry_name": "gfriends_avatar_sync_loop",
        "schedule_key": "actress_avatar",
        # 这个任务没有 config 表开关，只在启动时看部署环境变量
        # （main.py 里 `if config.GFRIENDS_AVATAR_SYNC_ENABLED:` 才注册）。
        "enabled_fn": lambda db: bool(getattr(config, "GFRIENDS_AVATAR_SYNC_ENABLED", False)),
        "gate": "需在部署环境变量开启 GFRIENDS_AVATAR_SYNC_ENABLED",
    },
    {
        "id": "pending_download_refresh",
        "label": "待下载补抓",
        "category": "download",
        "tab": "hot",
        "detail": "重试没有磁力链接的待下载项，退避 30m → 2h → 6h → 24h",
        "registry_name": "pending_download_refresh_loop",
        "seconds": lambda db: 600,
    },
    {
        "id": "download_dispatcher",
        "label": "下载派发",
        "category": "download",
        "tab": "engine",
        "detail": "把排队中的下载投给 qB",
        "registry_name": "download_dispatcher_task",
        "seconds": lambda db: 5,
    },
    {
        "id": "groom_torrents",
        "label": "种子整理",
        "category": "download",
        "tab": "engine",
        "detail": "做种达标就投递入库通知，每轮最多投一个",
        "registry_name": "groom_torrents_task",
        "seconds": lambda db: getattr(config, "GROOM_TASK_INTERVAL", 60),
    },
    {
        "id": "qb_quiet_hours",
        "label": "静默窗口判定",
        "category": "download",
        "tab": "engine",
        "detail": "每 30 秒判一次是否处于静默期，状态翻转时批量暂停 / 恢复种子",
        "registry_name": "qb_quiet_hours_loop",
        "seconds": lambda db: 30,
    },
    {
        "id": "disk_monitor",
        "label": "磁盘余量监控",
        "category": "maintenance",
        "tab": "engine",
        "detail": "低于熔断阈值就暂停新下载",
        "registry_name": "disk_space_monitor_task",
        "seconds": lambda db: getattr(config, "DISK_MONITOR_INTERVAL", 60),
    },
    {
        "id": "junk_sweep",
        "label": "碎片巡检 / 索引对账",
        "category": "media",
        "tab": "mediastack",
        "detail": "qB 补扫碎片按分钟级跑，amane 与 Jellyfin 的索引对账按整轮跑",
        "registry_name": "junk_sweep_loop",
        "seconds": lambda db: getattr(config, "JUNK_SWEEP_INTERVAL_SECONDS", 6 * 3600),
        "note": "同一循环里还含 qB 碎片补扫，节奏更快",
    },
    {
        "id": "amane_heal",
        "label": "amane 索引修复",
        "category": "media",
        "tab": "mediastack",
        "detail": "补齐 media_files 与 Jellyfin 条目的缺口",
        "registry_name": "amane_heal_loop",
        "seconds": lambda db: getattr(config, "AMANE_HEAL_INTERVAL_SECONDS", 3600),
    },
    {
        "id": "cache_cleanup",
        "label": "图片缓存清理",
        "category": "cache",
        "tab": "cache",
        "detail": "按配置的容量上限清理本地图片缓存",
        "registry_name": "cache_cleanup_task",
        "seconds": lambda db: 3600,
    },
    {
        "id": "active_image_downloader",
        "label": "封面主动缓存",
        "category": "cache",
        "tab": "cache",
        "detail": "提前把封面与头像抓进本地缓存",
        "registry_name": "active_image_downloader_task",
        "seconds": lambda db: 1800,
    },
    {
        "id": "health_deps",
        "label": "依赖健康巡检",
        "category": "maintenance",
        "tab": "notify",
        "detail": "检查数据库 / qB / Jellyfin / amane 连通性，异常发通知",
        "registry_name": "health_deps_alert_loop",
        "seconds": lambda db: getattr(config, "HEALTH_DEPS_CHECK_SECONDS", 300),
    },
    {
        "id": "translation_snapshot",
        "label": "翻译进度快照",
        "category": "maintenance",
        "tab": "translate",
        "detail": "定期把翻译进度落库，供设置页与仪表盘读取",
        "registry_name": "translation_progress_snapshot_loop",
        "seconds": lambda db: 1800,
    },
)


def interval_tasks(db: Any) -> List[Dict[str, Any]]:
    """周期任务（没有固定钟点、只是「每 N 秒来一次」）。"""
    tasks: List[Dict[str, Any]] = []
    for spec in _INTERVAL_SPECS:
        schedule_key = spec.get("schedule_key")
        if schedule_key:
            seconds = float(scrape_schedule.interval_seconds(schedule_key, db))
        else:
            seconds = float(spec["seconds"](db))
        random = bool(spec.get("random"))
        enabled_key = spec.get("enabled_key")
        enabled = True
        gate = None
        if enabled_key:
            enabled = _truthy(_cfg(db, enabled_key), spec.get("enabled_default", False))
            if not enabled:
                gate = "%s 未开启" % enabled_key
        elif spec.get("enabled_fn"):
            enabled = bool(spec["enabled_fn"](db))
            if not enabled:
                gate = spec.get("gate")
        task = {
            "id": spec["id"],
            "label": spec["label"],
            "category": spec["category"],
            "category_label": CATEGORY_LABELS.get(spec["category"], spec["category"]),
            "tab": spec["tab"],
            "detail": spec["detail"],
            "registry_name": spec["registry_name"],
            "seconds": int(seconds),
            "period_label": human_period(seconds, random=random),
            "random": random,
            "enabled": enabled,
            "gate": gate,
            "gate_key": enabled_key,
        }
        if spec.get("note"):
            task["note"] = spec["note"]
        if spec.get("note_key"):
            extra = float(scrape_schedule.interval_seconds(spec["note_key"], db))
            task["note"] = "每条订阅之间 0~%s随机" % _span(extra)
        tasks.append(task)
    return tasks


# --------------------------------------------------------------------------- #
# 静默窗口（时间轴上的底色带）
# --------------------------------------------------------------------------- #
def quiet_windows(db: Any, now: Optional[datetime] = None) -> Dict[str, Any]:
    """返回静默配置与「今天会覆盖哪些时段」，供时间轴画底色。"""
    now = now or qb_quiet_hours.local_now()
    try:
        data = qb_quiet_hours.load_config(db)
    except Exception:
        data = {"enabled": False, "windows": []}
    today = now.isoweekday()
    windows: List[Dict[str, Any]] = []
    for window in data.get("windows") or []:
        days = window.get("days") or [1, 2, 3, 4, 5, 6, 7]
        all_day = bool(window.get("all_day"))
        if all_day:
            start_min, end_min = 0, 24 * 60
            label = "全天"
        else:
            start_min = minutes_of_day(window.get("start"))
            end_min = minutes_of_day(window.get("end"))
            if start_min < 0 or end_min < 0 or start_min == end_min:
                continue
            label = "%s–%s" % (window.get("start"), window.get("end"))
        windows.append(
            {
                "start": window.get("start"),
                "end": window.get("end"),
                "start_minutes": start_min,
                "end_minutes": end_min,
                "all_day": all_day,
                "overnight": (not all_day) and end_min < start_min,
                "days": days,
                "day_labels": [DAY_LABELS[d] for d in days if d in DAY_LABELS],
                "label": label,
                "covers_today": today in days,
            }
        )
    try:
        active = qb_quiet_hours.is_active_now(db, now)
    except Exception:
        active = False
    return {
        "enabled": bool(data.get("enabled")),
        "active_now": active,
        "today": DAY_LABELS.get(today, ""),
        "windows": windows,
    }


# --------------------------------------------------------------------------- #
# 组装
# --------------------------------------------------------------------------- #
def _next_occurrences(events: List[Dict[str, Any]], now: datetime) -> List[Dict[str, Any]]:
    """接下来 4 个「将要发生」的定点事件（跨天回绕）。"""
    upcoming: List[Dict[str, Any]] = []
    for event in events:
        if not event.get("enabled"):
            continue
        for slot, minutes in zip(event["times"], event["minutes"]):
            if minutes < 0:
                continue
            at = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=minutes)
            if at <= now:
                at += timedelta(days=1)
            delta = at - now
            upcoming.append(
                {
                    "id": event["id"],
                    "label": event["label"],
                    "category": event["category"],
                    "category_label": event["category_label"],
                    "at": at.isoformat(timespec="seconds"),
                    "slot": slot,
                    "in_seconds": int(delta.total_seconds()),
                    "in_label": human_gap(delta.total_seconds()) + "后",
                }
            )
    upcoming.sort(key=lambda item: item["at"])
    return upcoming[:4]


def _parse_slot_datetime(raw: str) -> Optional[datetime]:
    """解析 `2026-11-15 18:00` 这种「日期 时刻」记录，非法返回 None。"""
    text = str(raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _naive_local(now: Optional[datetime]) -> datetime:
    """统一成「北京墙钟的 naive datetime」。

    `qb_quiet_hours.local_now()` 返回 aware，而 config 里存的
    `2026-11-15 08:00` 被 `strptime` 解出来是 naive。两者直接比较会抛
    `TypeError: can't compare offset-naive and offset-aware datetimes` ——
    生产上有 `jable_hot_last_slot` 时整张时间轴就 500。所有运算按墙钟走，
    所以入口就归一，出口再附时区。
    """
    if now is None:
        now = qb_quiet_hours.local_now()
    if now.tzinfo is None:
        return now
    return now.astimezone(qb_quiet_hours.LOCAL_TZ).replace(tzinfo=None)


def build_overview(
    db: Any = None,
    *,
    now: Optional[datetime] = None,
    registry: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """组装整张时间轴。`registry` 传 {任务名: 注册表条目}，缺省时按空处理。"""
    if db is None:
        from database import db as default_db  # noqa: WPS433  延迟导入，单测可不碰真库

        db = default_db
    now = _naive_local(now)
    registry = registry or {}

    clock = clock_events(db)
    intervals = interval_tasks(db)

    for event in clock:
        info = _pick(registry, event.get("registry_name"))
        event["status"] = _status_of(event, event["enabled"], info)
        event["last_run_at"] = info.get("last_success_at")
        event["last_error_at"] = info.get("last_error_at")
        slot_key = event.get("slot_key")
        # slot_key 两种写法：热榜存「2026-11-15 18:00」精确到时刻，
        # Jellyfin 同步只存日期「2026-11-15」。判定要分别对待，否则永远算「漏跑」。
        slot_granularity = event.get("slot_granularity", "datetime")
        now_minutes = now.hour * 60 + now.minute
        if not event["enabled"]:
            # 停用的任务不报「漏跑」：它本来就该不跑，标成漏跑只是噪音。
            event["last_slot"] = str(_cfg(db, slot_key) or "") if slot_key else None
            event["missed_slots"] = []
            continue
        if slot_key and slot_granularity == "datetime":
            last_slot = str(_cfg(db, slot_key) or "")
            event["last_slot"] = last_slot
            last_dt = _parse_slot_datetime(last_slot)
            missed: List[str] = []
            for slot in event["times"]:
                minutes = minutes_of_day(slot)
                if minutes < 0 or minutes > now_minutes:
                    continue
                at = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=minutes)
                # 只把「比上次跑过的那一轮更晚、且今天已经过点」的时刻算漏跑。
                # 之前的时刻要么跑过，要么被更晚的 last_slot 覆盖，不能重复报。
                if last_dt is None or at > last_dt:
                    missed.append(slot)
            event["missed_slots"] = missed
        elif slot_key:
            last_date = str(_cfg(db, slot_key) or "")
            event["last_slot"] = last_date
            passed = [slot for slot in event["times"] if 0 <= minutes_of_day(slot) <= now_minutes]
            event["missed_slots"] = [] if last_date == now.date().isoformat() else passed
        else:
            event["last_slot"] = None
            event["missed_slots"] = []

    for task in intervals:
        info = _pick(registry, task.get("registry_name"))
        task["status"] = _status_of(task, task["enabled"], info)
        task["last_run_at"] = info.get("last_success_at")
        task["last_error_at"] = info.get("last_error_at")

    clocks_sorted = sorted(
        clock, key=lambda item: (item["minutes"][0] if item["minutes"] else 24 * 60, item["id"])
    )
    upcoming = _next_occurrences(clocks_sorted, now)

    enabled_clock = [item for item in clocks_sorted if item["enabled"]]
    return {
        "schema": SCHEMA_VERSION,
        "now": now.isoformat(timespec="seconds"),
        "timezone": "Asia/Shanghai",
        "now_minutes": now.hour * 60 + now.minute,
        "day_label": DAY_LABELS.get(now.isoweekday(), ""),
        "day_index": now.isoweekday(),
        "clock": clocks_sorted,
        "interval": intervals,
        "windows": quiet_windows(db, now),
        "next": upcoming,
        "counts": {
            "clock": len(clocks_sorted),
            "clock_enabled": len(enabled_clock),
            "interval": len(intervals),
            "running": sum(1 for item in clock + intervals if item["status"] in ("ok", "waiting")),
            "failed": sum(1 for item in clock + intervals if item["status"] == "error"),
            "disabled": sum(1 for item in clock + intervals if not item["enabled"]),
        },
    }
