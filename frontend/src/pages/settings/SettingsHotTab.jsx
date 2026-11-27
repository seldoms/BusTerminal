import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
    AlertTriangle,
    CheckCircle2,
    Clock,
    Download,
    Flame,
    MinusCircle,
    Plus,
    RefreshCw,
    Save,
    ShieldCheck,
    X,
} from 'lucide-react';
import { getHotPipeline, saveScrapeSchedule } from '../../api';
import { useToast } from '../../components/Toast';

const PERIOD_LABELS = [
    ['today', '日榜'],
    ['week', '周榜'],
    ['month', '月榜'],
];

const RESOLUTION_HINTS = {
    '1080P': '优先 1080P，找不到才往下退',
    '4K': '优先 4K，体积和做种压力都更大',
    '720P': '优先 720P，最省空间',
};

const MODE_LABELS = {
    off: '关闭',
    suggest: '只给建议',
    auto_approve_low_risk: '自动放行低风险',
    full_auto: '全自动',
};

// 闸门行点击直接去能改它的地方，省得用户自己找。
const TAB_TITLES = {
    hot: '热榜下载',
    engine: '下载客户端',
    integrate: 'Jellyfin 媒体',
    schedule: '抓取节奏',
};

const formatStamp = (value) => {
    const text = String(value || '').trim();
    if (!text) return '未跑过';
    return text.replace('T', ' ').slice(0, 16);
};

export default function SettingsHotTab({ sysConfig, handleSysChange, onNavigate }) {
    const { showToast } = useToast();
    const [pipeline, setPipeline] = useState(null);
    const [loading, setLoading] = useState(true);
    const [timesDraft, setTimesDraft] = useState([]);
    const [savingTimes, setSavingTimes] = useState(false);

    const load = useCallback(async () => {
        setLoading(true);
        try {
            const data = await getHotPipeline();
            setPipeline(data || null);
            setTimesDraft(Array.isArray(data?.slots) ? [...data.slots] : []);
        } catch (err) {
            console.error('加载热榜链路失败:', err);
            showToast('加载热榜运行态失败', 'error');
        } finally {
            setLoading(false);
        }
    }, [showToast]);

    useEffect(() => {
        load();
    }, [load]);

    const periods = useMemo(() => {
        const raw = sysConfig.jable_hot_periods ?? pipeline?.policy?.periods;
        if (Array.isArray(raw) && raw.length) return raw;
        return ['today', 'week', 'month'];
    }, [sysConfig.jable_hot_periods, pipeline]);

    const enabled = !!sysConfig.jable_hot_auto_download;

    const togglePeriod = (value) => {
        const selected = periods.includes(value);
        if (selected && periods.length === 1) {
            showToast('至少保留一个榜单周期', 'error');
            return;
        }
        handleSysChange(
            'jable_hot_periods',
            selected ? periods.filter((item) => item !== value) : [...periods, value]
        );
    };

    const saveTimes = async () => {
        const cleaned = timesDraft
            .map((item) => String(item || '').trim())
            .filter((item) => /^([01]\d|2[0-3]):[0-5]\d$/.test(item));
        if (!cleaned.length) {
            showToast('至少要留一个触发时刻', 'error');
            return;
        }
        setSavingTimes(true);
        try {
            const res = await saveScrapeSchedule({ jable_hot: { times: cleaned } });
            if (res?.success === false) {
                const errs = Array.isArray(res.errors) && res.errors.length
                    ? res.errors.join('；')
                    : (res.message || '保存触发时刻失败');
                showToast(`保存失败：${errs}`, 'error');
                return;
            }
            showToast('触发时刻已保存，下一轮循环起生效', 'success');
            load();
        } catch (err) {
            const detail = err?.response?.data?.errors;
            showToast(
                Array.isArray(detail) && detail.length ? `保存失败：${detail.join(', ')}` : '保存触发时刻失败',
                'error'
            );
        } finally {
            setSavingTimes(false);
        }
    };

    const stats = pipeline?.stats || {};
    const todayRows = (stats.today?.rows || []).filter((row) => row.count > 0);
    const maxRow = todayRows.reduce((acc, row) => Math.max(acc, row.count), 0) || 1;
    const gates = pipeline?.gates || [];
    const blockedGates = gates.filter((gate) => !gate.ok);

    if (loading && !pipeline) {
        return (
            <div className="settings-tab-pane">
                <div className="settings-card">
                    <div className="card-body tl__placeholder">正在读取热榜运行态…</div>
                </div>
            </div>
        );
    }

    return (
        <div className="settings-tab-pane">
            {/* 运行态：一眼看清「现在跑不跑、卡在哪」 */}
            <div className="settings-card">
                <div className="card-body">
                    <div className="hot__head">
                        <div className="hot__ident">
                            <span className="hot__title">
                                <Flame size={16} strokeWidth={1.5} />
                                热榜下载
                            </span>
                            <span className="hot__sub">
                                每天 {pipeline?.slots?.join(' / ') || '08:00 / 18:00'} 抓 {periods.length} 个榜单 ·{' '}
                                {pipeline?.next_slot_label
                                    ? `下一轮 ${pipeline.next_slot_label}`
                                    : '暂无下一轮'}
                                {pipeline?.last_slot ? ` · 上轮 ${formatStamp(pipeline.last_slot)}` : ''}
                            </span>
                        </div>
                        <label className="settings-switch" title="总开关：关闭后不再自动发现与投递">
                            <input
                                type="checkbox"
                                checked={enabled}
                                onChange={(e) => handleSysChange('jable_hot_auto_download', e.target.checked)}
                            />
                            <span className="switch-slider"></span>
                        </label>
                    </div>

                    <div className="hot__figures">
                        <div className="hot__figure">
                            <span className="hot__figure-num">{stats.today?.total ?? 0}</span>
                            <span className="hot__figure-label">今日发现</span>
                        </div>
                        <div className="hot__figure">
                            <span className="hot__figure-num">
                                {(stats.today?.rows || []).find((row) => row.key === 'submitted')?.count ?? 0}
                            </span>
                            <span className="hot__figure-label">今日已投 qB</span>
                        </div>
                        <div className="hot__figure">
                            <span className="hot__figure-num">{stats.all_time?.total ?? 0}</span>
                            <span className="hot__figure-label">累计入榜</span>
                        </div>
                        <div className="hot__figure">
                            <span className="hot__figure-num hot__figure-num--text">
                                {formatStamp(stats.last_added_at)}
                            </span>
                            <span className="hot__figure-label">最近一次写榜</span>
                        </div>
                    </div>

                    <div className="policy-divider" />
                    <div className="policy-section__title">
                        投递闸门
                        {blockedGates.length > 0 ? (
                            <span className="hot__gate-flag">
                                <AlertTriangle size={12} strokeWidth={1.5} /> {blockedGates.length} 道不通
                            </span>
                        ) : (
                            <span className="hot__gate-flag hot__gate-flag--ok">
                                <ShieldCheck size={12} strokeWidth={1.5} /> 全通
                            </span>
                        )}
                    </div>

                    <div className="hot__gates">
                        {gates.map((gate) => {
                            const target = gate.tab && gate.tab !== 'hot' ? gate.tab : null;
                            return (
                                <div
                                    className={`hot__gate ${gate.ok ? 'is-ok' : 'is-blocked'} ${
                                        target ? 'is-link' : ''
                                    }`}
                                    key={gate.key}
                                    role={target ? 'button' : undefined}
                                    tabIndex={target ? 0 : undefined}
                                    title={target ? `去「${TAB_TITLES[target] || target}」调整` : undefined}
                                    onClick={() => {
                                        if (target && onNavigate) onNavigate(target);
                                    }}
                                    onKeyDown={(e) => {
                                        if (target && onNavigate && (e.key === 'Enter' || e.key === ' ')) {
                                            e.preventDefault();
                                            onNavigate(target);
                                        }
                                    }}
                                >
                                    <span className="hot__gate-dot" />
                                    <span className="hot__gate-label">
                                        {gate.label}
                                        {target && <span className="hot__gate-jump">→</span>}
                                    </span>
                                    {/* 值一栏给的是「能不能过」的判断，悬停提示补充中文说明。 */}
                                    <span
                                        className="hot__gate-value"
                                        title={
                                            gate.key === 'automation_mode'
                                                ? `当前自动化模式：${MODE_LABELS[gate.value] || '未知模式'}`
                                                : undefined
                                        }
                                    >
                                        {gate.key === 'automation_mode'
                                            ? MODE_LABELS[gate.value] || '未知模式'
                                            : gate.value}
                                    </span>
                                    <span className="hot__gate-hint">{gate.hint}</span>
                                </div>
                            );
                        })}
                    </div>

                    <p className="tl__foot">
                        闸门按「自动下载总闸 → 自动化模式 → 静默窗口 → 每日配额」顺序判，任意一道不过就只入库不投递。
                        点任意一行可直接跳到配置它的位置。
                    </p>
                </div>
            </div>

            {/* 策略：榜单周期 / 条数 / 分辨率 + 触发时刻 */}
            <div className="settings-card" style={{ marginTop: 16 }}>
                <div className="card-body">
                    <div className="policy-section__title">榜单抓取</div>

                    <div className="policy-row">
                        <span className="control-label">榜单周期</span>
                        <div className="policy-chips">
                            {PERIOD_LABELS.map(([value, label]) => {
                                const selected = periods.includes(value);
                                return (
                                    <button
                                        key={value}
                                        type="button"
                                        className={`policy-chip ${selected ? 'active' : ''}`}
                                        aria-pressed={selected}
                                        onClick={() => togglePeriod(value)}
                                    >
                                        {label}
                                    </button>
                                );
                            })}
                        </div>
                    </div>

                    <div className="policy-row policy-row--fields">
                        <label className="policy-field">
                            <span className="control-label">每榜条数</span>
                            <input
                                type="number"
                                min={1}
                                max={100}
                                className="settings-input policy-number"
                                value={sysConfig.jable_hot_items_per_period ?? 30}
                                onChange={(e) =>
                                    handleSysChange('jable_hot_items_per_period', Number(e.target.value))
                                }
                            />
                        </label>
                        <label className="policy-field">
                            <span className="control-label">每轮处理上限</span>
                            <input
                                type="number"
                                min={1}
                                max={200}
                                className="settings-input policy-number"
                                title="热榜每轮最多处理多少条待投递条目；默认 40"
                                value={sysConfig.jable_hot_pending_limit ?? 40}
                                onChange={(e) =>
                                    handleSysChange('jable_hot_pending_limit', Number(e.target.value))
                                }
                            />
                        </label>
                        <label className="policy-field" title="默认关：站点每页只给 24 条，抓到多少更新多少；打开后不足「每榜条数」时抓第 2 页补齐">
                            <span className="control-label">不足时抓第 2 页</span>
                            <input
                                type="checkbox"
                                checked={!!sysConfig.jable_hot_fill_second_page}
                                onChange={(e) =>
                                    handleSysChange('jable_hot_fill_second_page', e.target.checked)
                                }
                            />
                        </label>
                        <label className="policy-field">
                            <span className="control-label">每日自动下载上限</span>
                            <input
                                type="number"
                                min={-1}
                                className="settings-input policy-number"
                                title="-1 表示不限制"
                                value={sysConfig.auto_download_daily_limit ?? 3}
                                onChange={(e) =>
                                    handleSysChange('auto_download_daily_limit', Number(e.target.value))
                                }
                            />
                        </label>
                        <label className="policy-field">
                            <span className="control-label">清晰度偏好</span>
                            <select
                                className="settings-input policy-select"
                                value={sysConfig.preferred_resolution || '1080P'}
                                onChange={(e) => handleSysChange('preferred_resolution', e.target.value)}
                            >
                                {(pipeline?.policy?.resolutions || ['1080P', '4K', '720P']).map((item) => (
                                    <option key={item} value={item}>
                                        {item}
                                    </option>
                                ))}
                            </select>
                        </label>
                    </div>
                    <p className="policy-hint">
                        {RESOLUTION_HINTS[sysConfig.preferred_resolution || '1080P'] ||
                            '候选磁力按此分辨率优先排序'}
                        。每日上限只统计自动化来源的入队，手动下载不占额度。
                        热榜轮次强制取实时榜单；默认抓到多少更新多少，不硬凑 30。
                    </p>

                    <div className="policy-divider" />

                    <div className="policy-section__title">
                        触发时刻
                        <span className="hot__inline-note">命中时刻后 30 分钟内触发一次</span>
                    </div>
                    <div className="time-chip-list">
                        {timesDraft.map((time, index) => (
                            <span className="time-chip" key={`${index}-${timesDraft.length}`}>
                                <input
                                    type="time"
                                    step="60"
                                    className="time-chip__input"
                                    value={time}
                                    onChange={(e) => {
                                        const next = [...timesDraft];
                                        next[index] = e.target.value;
                                        setTimesDraft(next);
                                    }}
                                />
                                <button
                                    type="button"
                                    className="time-chip__remove"
                                    aria-label="删除该时刻"
                                    disabled={timesDraft.length <= 1}
                                    onClick={() => setTimesDraft(timesDraft.filter((_, i) => i !== index))}
                                >
                                    <X size={13} strokeWidth={1.5} />
                                </button>
                            </span>
                        ))}
                        <button
                            type="button"
                            className="time-chip__add"
                            onClick={() => setTimesDraft([...timesDraft, ''])}
                        >
                            <Plus size={13} strokeWidth={1.5} /> 加时刻
                        </button>
                    </div>
                    <div className="hot__times-actions">
                        <button type="button" className="btn btn-secondary" onClick={load} disabled={savingTimes}>
                            <RefreshCw size={14} />
                            <span>重新读取</span>
                        </button>
                        <button
                            type="button"
                            className="btn btn-primary"
                            onClick={saveTimes}
                            disabled={savingTimes}
                        >
                            <Save size={14} />
                            <span>{savingTimes ? '保存中…' : '保存触发时刻'}</span>
                        </button>
                    </div>
                    <p className="policy-hint">
                        时刻独立保存、立即生效。周期与条数走页面底部的「保存全部设置」。
                    </p>
                </div>
            </div>

            {/* 战绩：状态分布 */}
            <div className="settings-card" style={{ marginTop: 16 }}>
                <div className="card-body">
                    <div className="policy-section__title">
                        今日战绩
                        <span className="hot__inline-note">按状态统计热榜记录</span>
                    </div>
                    {todayRows.length === 0 ? (
                        <div className="hot__empty">
                            <Clock size={14} strokeWidth={1.5} /> 今天还没有写入记录，等下一轮触发
                        </div>
                    ) : (
                        <div className="hot__bars">
                            {todayRows.map((row) => (
                                <div className="hot__bar-row" key={row.key}>
                                    <span className="hot__bar-label">{row.label}</span>
                                    <span className="hot__bar-track">
                                        <span
                                            className={`hot__bar-fill hot__bar-fill--${row.key}`}
                                            style={{ width: `${Math.max(4, (row.count / maxRow) * 100)}%` }}
                                        />
                                    </span>
                                    <span className="hot__bar-count">{row.count}</span>
                                </div>
                            ))}
                        </div>
                    )}

                    <div className="policy-divider" />
                    <div className="policy-section__title">链路</div>
                    <div className="hot__flow">
                        <span className="hot__flow-node">
                            <Flame size={13} strokeWidth={1.5} /> 榜单发现
                        </span>
                        <span className="hot__flow-arrow">→</span>
                        <span className="hot__flow-node">
                            <ShieldCheck size={13} strokeWidth={1.5} /> 四道闸门
                        </span>
                        <span className="hot__flow-arrow">→</span>
                        <span className="hot__flow-node">
                            <Download size={13} strokeWidth={1.5} /> 投递 qB
                        </span>
                        <span className="hot__flow-note">
                            无合适磁力先进待下载，按 30 分 → 2 时 → 6 时 → 24 时退避重试，最多 6 次
                        </span>
                    </div>
                </div>
            </div>
        </div>
    );
}
