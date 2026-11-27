"""热门自动下载策略：把原先写死的三榜 / 条数 / 分辨率改成从 DB 实时读取。

生产上这些值散落在 discovery_service 与 subscription_service 里写死，运营在
设置页改了不生效（subscription 甚至把分辨率存成实例属性，运行中改设置不刷新）。
统一收敛到这里：每个函数都容忍 DB 里是旧值/脏值/读取抛异常，一律回落默认值，
保证下游的循环不会因为一条配置坏掉就整轮崩掉。
"""
from typing import Any, List


# 榜单周期。顺序即前端与 DB 的稳定顺序，去重/过滤都按它来。
HOT_PERIODS = ("today", "week", "month")

PERIOD_TO_SORT = {
    "today": "video_viewed_today",
    "week": "video_viewed_week",
    "month": "video_viewed_month",
}

DEFAULT_HOT_PERIODS = ["today", "week", "month"]
DEFAULT_HOT_ITEMS_PER_PERIOD = 30
# 每轮消化多少 pending。一轮三榜实测新增 21+9+8=38 条，默认 40 刚好覆盖；
# 原先写死 20 导致消化速度 < 产生速度，pending 长期积压。
DEFAULT_HOT_PENDING_LIMIT = 40
# Jable 每页只给 24 条；是否抓第 2 页把「每榜条数」凑满。默认不硬凑，有多少更新多少。
DEFAULT_HOT_FILL_SECOND_PAGE = False
DEFAULT_PREFERRED_RESOLUTION = "1080P"

# 分辨率枚举：只认这三个，其余（含 None）一律回落默认，避免把脏值带进 magnet 选择。
RESOLUTIONS = ("1080P", "4K", "720P")


def _read_config(db: Any, key: str) -> Any:
    """读单个配置键；DB 抖动/表缺失时返回 None，由调用方回落默认值。"""
    try:
        return db.get_config(key)
    except Exception:  # noqa: BLE001
        return None


def hot_periods(db: Any) -> List[str]:
    """要抓的榜单周期。

    接受 list 或逗号分隔字符串；只保留 HOT_PERIODS 里的合法值、去重、
    并保持 HOT_PERIODS 顺序。空值或全非法一律回落 DEFAULT_HOT_PERIODS，
    避免一次误配置把热门下载整个关掉。
    """
    raw = _read_config(db, "jable_hot_periods")
    if isinstance(raw, str):
        candidates = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        candidates = list(raw)
    else:
        return list(DEFAULT_HOT_PERIODS)

    selected = {item for item in candidates if isinstance(item, str) and item in HOT_PERIODS}
    resolved = [period for period in HOT_PERIODS if period in selected]
    return resolved or list(DEFAULT_HOT_PERIODS)


def hot_sort_bys(db: Any) -> List[str]:
    """把周期映射成 jable 的 video_viewed_* 排序值。"""
    return [PERIOD_TO_SORT[period] for period in hot_periods(db)]


def hot_items_limit(db: Any) -> int:
    """每个榜单抓多少条：限制 1..100，无法解析则回落 30。"""
    raw = _read_config(db, "jable_hot_items_per_period")
    if raw is None:
        return DEFAULT_HOT_ITEMS_PER_PERIOD
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_HOT_ITEMS_PER_PERIOD
    return max(1, min(value, 100))


def hot_pending_limit(db: Any) -> int:
    """每轮处理多少条待投递热门条目：限制 1..200，无法解析则回落 40。"""
    raw = _read_config(db, "jable_hot_pending_limit")
    if raw is None:
        return DEFAULT_HOT_PENDING_LIMIT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_HOT_PENDING_LIMIT
    return max(1, min(value, 200))


def hot_fill_second_page(db: Any) -> bool:
    """是否在每榜条数 >24 时抓第 2 页补齐；默认 False，有多少更新多少。"""
    raw = _read_config(db, "jable_hot_fill_second_page")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(raw, (int, float)):
        return bool(raw)
    return DEFAULT_HOT_FILL_SECOND_PAGE


def preferred_resolution(db: Any) -> str:
    """magnet 选择的分辨率偏好：只认 RESOLUTIONS，其余回落 "1080P"。"""
    raw = _read_config(db, "preferred_resolution")
    if isinstance(raw, str) and raw in RESOLUTIONS:
        return raw
    return DEFAULT_PREFERRED_RESOLUTION
