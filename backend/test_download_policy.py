"""自动下载策略：DB 配置读取 + 系统配置 payload / 校验（2026-11-15）。

回归背景：热门自动下载的三榜 / 条数 / 分辨率原先写死在 discovery 与 subscription，
运营在设置页改了不生效；/api/config/system 的 Pydantic 模型还是硬白名单，
不声明的键会被静默丢弃。这里用 fake db 覆盖读取回落与校验边界。
"""
from types import SimpleNamespace

import pytest

import download_policy
from system_config_service import SystemConfigService


DEFAULT_PERIODS = list(download_policy.DEFAULT_HOT_PERIODS)
DEFAULT_SORT_BYS = ["video_viewed_today", "video_viewed_week", "video_viewed_month"]


class _FakeDB:
    """按契约：内部用 dict 存配置，取不到返回 None；也能配置成抛异常。"""

    def __init__(self, values=None, exc=None):
        self.values = dict(values or {})
        self.exc = exc

    def get_config(self, key):
        if self.exc is not None:
            raise self.exc
        return self.values.get(key)


def _make_service(values=None):
    config_stub = SimpleNamespace(
        TRANSLATION_PROVIDER="google_free",
        BAIDU_APP_ID="",
        BAIDU_SECRET="",
        OLLAMA_BASE_URL="",
        OLLAMA_MODEL="",
        SYSTEM_PROXY="",
        CACHE_SIZE_LIMIT_GB=10,
        INTERNAL_PROXY_ENABLED=False,
        DELIVERY_FOLDER="",
    )
    return SystemConfigService(
        db=_FakeDB(values),
        config=config_stub,
        normalize_qb_root_path=lambda value: value,
        default_jellyfin_library_name="\u9ec4\u7247",
    )


# ------------------------------------------------------------------ 常量契约

def test_constants_match_contract():
    assert download_policy.HOT_PERIODS == ("today", "week", "month")
    assert download_policy.PERIOD_TO_SORT == {
        "today": "video_viewed_today",
        "week": "video_viewed_week",
        "month": "video_viewed_month",
    }
    assert download_policy.DEFAULT_HOT_PERIODS == ["today", "week", "month"]
    assert download_policy.DEFAULT_HOT_ITEMS_PER_PERIOD == 30
    assert download_policy.DEFAULT_HOT_PENDING_LIMIT == 40
    assert download_policy.DEFAULT_HOT_FILL_SECOND_PAGE is False
    assert download_policy.DEFAULT_PREFERRED_RESOLUTION == "1080P"
    assert download_policy.RESOLUTIONS == ("1080P", "4K", "720P")


# ------------------------------------------------------------------ 默认回落

def test_empty_db_falls_back_to_defaults():
    db = _FakeDB()
    assert download_policy.hot_periods(db) == DEFAULT_PERIODS
    assert download_policy.hot_sort_bys(db) == DEFAULT_SORT_BYS
    assert download_policy.hot_items_limit(db) == 30
    assert download_policy.hot_pending_limit(db) == 40
    assert download_policy.hot_fill_second_page(db) is False
    assert download_policy.preferred_resolution(db) == "1080P"


# ------------------------------------------------- 合法周期：过滤 / 去重 / 顺序

@pytest.mark.parametrize(
    "raw,expected",
    [
        (["today"], ["today"]),
        (["month", "today", "today", "bogus"], ["today", "month"]),
        (["week", "today"], ["today", "week"]),
        ("week, today", ["today", "week"]),
        ("today,today,month", ["today", "month"]),
        (("month", "week"), ["week", "month"]),
    ],
)
def test_hot_periods_filters_dedupes_and_keeps_order(raw, expected):
    assert download_policy.hot_periods(_FakeDB({"jable_hot_periods": raw})) == expected


# ------------------------------------------- 非法 / 空值一律回落，避免误关下载

@pytest.mark.parametrize(
    "raw",
    [None, [], "", "bogus,year", 123, {"today": True}, ["all-invalid"], " , , "],
)
def test_hot_periods_invalid_or_empty_falls_back(raw):
    assert download_policy.hot_periods(_FakeDB({"jable_hot_periods": raw})) == DEFAULT_PERIODS


# ------------------------------------------------- 条数：上下限裁剪 + 非法回落

@pytest.mark.parametrize(
    "raw,expected",
    [
        (0, 1), (-5, 1), (1, 1), (100, 100), (101, 100), (9999, 100),
        (50, 50), ("30", 30), (30.9, 30), (None, 30), ("abc", 30),
    ],
)
def test_hot_items_limit_clamps_and_falls_back(raw, expected):
    assert download_policy.hot_items_limit(_FakeDB({"jable_hot_items_per_period": raw})) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        (0, 1), (-5, 1), (1, 1), (40, 40), (200, 200), (201, 200),
        ("60", 60), ("abc", 40), (None, 40),
    ],
)
def test_hot_pending_limit_clamps_and_falls_back(raw, expected):
    assert download_policy.hot_pending_limit(_FakeDB({"jable_hot_pending_limit": raw})) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        (False, False), (True, True), ("true", True), ("1", True), ("yes", True),
        ("false", False), ("0", False), ("", False), (None, False), (42, True),
    ],
)
def test_hot_fill_second_page_parses_bool(raw, expected):
    assert download_policy.hot_fill_second_page(
        _FakeDB({"jable_hot_fill_second_page": raw})
    ) is expected


# ------------------------------------------------------------ 分辨率枚举

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1080P", "1080P"), ("4K", "4K"), ("720P", "720P"),
        ("8K", "1080P"), ("1080p", "1080P"), (None, "1080P"), (42, "1080P"),
    ],
)
def test_preferred_resolution_only_accepts_enum(raw, expected):
    assert download_policy.preferred_resolution(_FakeDB({"preferred_resolution": raw})) == expected


# ------------------------------------------- DB 抛异常：全部回落，不让下游崩

def test_db_exception_falls_back_to_defaults():
    db = _FakeDB(
        {"jable_hot_periods": ["week"], "jable_hot_items_per_period": 5,
         "preferred_resolution": "4K"},
        exc=RuntimeError("db down"),
    )
    assert download_policy.hot_periods(db) == DEFAULT_PERIODS
    assert download_policy.hot_sort_bys(db) == DEFAULT_SORT_BYS
    assert download_policy.hot_items_limit(db) == 30
    assert download_policy.hot_pending_limit(db) == 40
    assert download_policy.hot_fill_second_page(db) is False
    assert download_policy.preferred_resolution(db) == "1080P"


# ------------------------------------------------------- hot_sort_bys 映射

def test_hot_sort_bys_maps_selected_periods():
    db = _FakeDB({"jable_hot_periods": ["week"]})
    assert download_policy.hot_sort_bys(db) == ["video_viewed_week"]


# ------------------------------------------- /api/config/system 的 payload

NEW_KEYS = {
    "jable_hot_periods": DEFAULT_PERIODS,
    "jable_hot_items_per_period": 30,
    "jable_hot_pending_limit": 40,
    "jable_hot_fill_second_page": False,
    "preferred_resolution": "1080P",
    "ollama_batch_size": 10,
}

DEAD_KEYS = [
    "jellyfin_auto_delete_enabled",
    "auto_delete_mode",
    "auto_delete_run_hour",
    "auto_delete_watch_count_max",
    "auto_delete_keep_favorite",
    "auto_delete_batch_limit",
    "auto_delete_retention_days",
]


def test_payload_contains_new_keys_and_drops_dead_keys():
    payload = _make_service().payload()
    for key, expected in NEW_KEYS.items():
        assert payload.get(key) == expected, f"新增键缺失或默认值不对: {key}"
    for key in DEAD_KEYS:
        assert key not in payload, f"死配置仍出现在 GET: {key}"
    # 任何以 auto_delete 开头的键都不该再出现在通用配置里
    assert not [key for key in payload if key.startswith("auto_delete")]


def test_payload_prefers_db_values():
    payload = _make_service({
        "jable_hot_periods": ["week"],
        "jable_hot_items_per_period": 12,
        "jable_hot_pending_limit": 60,
        "jable_hot_fill_second_page": True,
        "preferred_resolution": "4K",
        "ollama_batch_size": 6,
    }).payload()
    assert payload["jable_hot_periods"] == ["week"]
    assert payload["jable_hot_items_per_period"] == 12
    assert payload["jable_hot_pending_limit"] == 60
    assert payload["jable_hot_fill_second_page"] is True
    assert payload["preferred_resolution"] == "4K"
    assert payload["ollama_batch_size"] == 6


# ------------------------------------------------------------ 校验

def test_validate_payload_accepts_valid_new_fields():
    errors = _make_service().validate_payload({
        "jable_hot_periods": ["today", "week"],
        "preferred_resolution": "4K",
        "jable_hot_items_per_period": 30,
        "jable_hot_pending_limit": 60,
        "jable_hot_fill_second_page": True,
        "ollama_batch_size": 10,
    })
    assert errors == []


@pytest.mark.parametrize("periods", [["year"], "today", None, ["today", 1]])
def test_validate_payload_rejects_invalid_periods(periods):
    errors = _make_service().validate_payload({"jable_hot_periods": periods})
    assert "jable_hot_periods_invalid" in errors


@pytest.mark.parametrize("resolution", ["8K", "1080p", "", None])
def test_validate_payload_rejects_invalid_resolution(resolution):
    errors = _make_service().validate_payload({"preferred_resolution": resolution})
    assert "preferred_resolution_invalid" in errors


@pytest.mark.parametrize(
    "data,error_code",
    [
        ({"jable_hot_items_per_period": 0}, "jable_hot_items_per_period_below_min"),
        ({"jable_hot_items_per_period": 101}, "jable_hot_items_per_period_above_max"),
        ({"jable_hot_items_per_period": "abc"}, "jable_hot_items_per_period_invalid_number"),
        ({"ollama_batch_size": 0}, "ollama_batch_size_below_min"),
        ({"ollama_batch_size": 31}, "ollama_batch_size_above_max"),
        ({"ollama_batch_size": "x"}, "ollama_batch_size_invalid_number"),
    ],
)
def test_validate_payload_rejects_bad_numbers(data, error_code):
    assert error_code in _make_service().validate_payload(data)
