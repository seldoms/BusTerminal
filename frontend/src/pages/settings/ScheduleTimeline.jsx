import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { AlertTriangle, CheckCircle2, Clock, MinusCircle, Moon, RefreshCw } from 'lucide-react';
import { getScheduleOverview } from '../../api';

// 时间轴只画「定点」任务：有明确 HH:MM 的那些。周期任务放在下方清单里，
// 因为它们没有钟点，硬挤到 24 小时刻度上只会变成一片噪点。
const HOUR_TICKS = [0, 3, 6, 9, 12, 15, 18, 21, 24];
const MINUTES_IN_DAY = 24 * 60;

const STATUS_META = {
    ok: { label: '正常', Icon: CheckCircle2 },
    waiting: { label: '待触发', Icon: Clock },
    error: { label: '上次失败', Icon: AlertTriangle },
    disabled: { label: '已停用', Icon: MinusCircle },
};

// 任务行点击跳转的目标 tab 名（与 SettingsPage 的 CATEGORIES 保持一致）。
const TAB_TITLES = {
    hot: '热榜下载',
    engine: '下载客户端',
    integrate: 'Jellyfin 媒体',
    schedule: '抓取节奏',
    cache: '缓存与性能',
    mediastack: '媒体栈自检',
};

const formatClock = (minutes) => {
    const total = Number(minutes) || 0;
    const hh = String(Math.floor(total / 60) % 24).padStart(2, '0');
    const mm = String(total % 60).padStart(2, '0');
    return `${hh}:${mm}`;
};

const pct = (minutes) => (Math.max(0, Math.min(MINUTES_IN_DAY, minutes)) / MINUTES_IN_DAY) * 100;

export default function ScheduleTimeline({ onNavigate }) {
    const [data, setData] = useState(null);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState(null);

    const load = useCallback(async () => {
        setLoading(true);
        try {
            const payload = await getScheduleOverview();
            setData(payload || null);
            setError(null);
        } catch (err) {
            console.error('加载任务时间轴失败:', err);
            setError('读取任务时间轴失败');
        } finally {
            setLoading(false);
        }
    }, []);

    useEffect(() => {
        load();
    }, [load]);

    // 把「同一分钟」的多个事件合并成一个标记，否则 03:00 会叠四个点。
    const groups = useMemo(() => {
        const clock = Array.isArray(data?.clock) ? data.clock : [];
        const map = new Map();
        clock.forEach((event) => {
            (event.times || []).forEach((time, index) => {
                const minutes =
                    Array.isArray(event.minutes) && event.minutes[index] >= 0
                        ? event.minutes[index]
                        : Number(time.slice(0, 2)) * 60 + Number(time.slice(3, 5));
                if (!Number.isFinite(minutes) || minutes < 0) return;
                if (!map.has(minutes)) map.set(minutes, { minutes, time, items: [] });
                map.get(minutes).items.push(event);
            });
        });
        const list = [...map.values()].sort((a, b) => a.minutes - b.minutes);
        // 贪心分两行，避免相邻标签横向压字。
        const laneEnd = [-100, -100];
        list.forEach((group) => {
            const left = pct(group.minutes);
            let lane = 0;
            if (laneEnd[0] + 12 <= left) lane = 0;
            else if (laneEnd[1] + 12 <= left) lane = 1;
            else lane = left - laneEnd[1] > left - laneEnd[0] ? 0 : 1;
            laneEnd[lane] = left;
            group.lane = lane;
            group.left = left;
            // 同一时刻挤了好几个任务时，代表标签要挑「真在跑」的那个：
            // 03:00 挂着「已看片自动删除（停用）/ Jellyfin 同步（启用）」，
            // 拿停用的那个当代表会让人以为这一格没在跑。
            group.lead =
                group.items.find(
                    (item) => item.enabled && !(item.missed_slots || []).includes(group.time)
                ) ||
                group.items.find((item) => item.enabled) ||
                group.items[0];
            group.missed = group.items.some(
                (item) => item.enabled && (item.missed_slots || []).includes(group.time)
            );
            group.disabled = group.items.every((item) => !item.enabled);
        });
        return list;
    }, [data]);

    // 静默窗口 → 今天真正覆盖的分钟区间。隔夜窗口要拆成两段，
    // 且「今天 00:00–end」那段取决于昨天是否在 days 里。
    const quietBands = useMemo(() => {
        const info = data?.windows;
        if (!info || !info.enabled) return [];
        const today = Number(data?.day_index) || 0;
        const yesterday = ((today + 5) % 7) + 1;
        const bands = [];
        (info.windows || []).forEach((window) => {
            const days = window.days || [];
            if (window.all_day) {
                if (window.covers_today) bands.push({ from: 0, to: MINUTES_IN_DAY, label: '全天静默' });
                return;
            }
            const start = Number(window.start_minutes);
            const end = Number(window.end_minutes);
            if (!window.overnight) {
                if (days.includes(today)) bands.push({ from: start, to: end, label: window.label });
                return;
            }
            if (days.includes(today)) bands.push({ from: start, to: MINUTES_IN_DAY, label: window.label });
            if (days.includes(yesterday)) bands.push({ from: 0, to: end, label: window.label });
        });
        return bands;
    }, [data]);

    const nowMinutes = Number(data?.now_minutes) || 0;
    const counts = data?.counts || {};
    const clockList = Array.isArray(data?.clock) ? data.clock : [];
    const intervalList = Array.isArray(data?.interval) ? data.interval : [];
    const upcoming = Array.isArray(data?.next) ? data.next : [];
    const quietActive = !!data?.windows?.active_now;

    if (loading && !data) {
        return (
            <div className="settings-card">
                <div className="card-body tl__placeholder">正在读取今日任务表…</div>
            </div>
        );
    }

    return (
        <div className="settings-card">
            <div className="card-body">
                <div className="tl__bar">
                    <div className="tl__ident">
                        <span className="tl__title">一天中的定时任务</span>
                        <span className="tl__sub">
                            {data?.now ? String(data.now).slice(0, 10) : '--'}
                            {data?.day_label ? ` ${data.day_label}` : ''} · 北京时间 · 定点{' '}
                            {counts.clock_enabled ?? 0}/{counts.clock ?? 0} 项在跑 · 周期{' '}
                            {counts.interval ?? 0} 项
                            {quietActive ? ' · 静默中' : ''}
                        </span>
                    </div>
                    <div className="tl__tools">
                        {(counts.failed ?? 0) > 0 && (
                            <span className="tl__flag tl__flag--warn">{counts.failed} 项上次失败</span>
                        )}
                        {(counts.disabled ?? 0) > 0 && (
                            <span className="tl__flag">{counts.disabled} 项已停用</span>
                        )}
                        <button
                            type="button"
                            className="btn btn-secondary"
                            onClick={load}
                            disabled={loading}
                            title="重新读取运行态"
                        >
                            <RefreshCw size={14} className={loading ? 'spin' : undefined} />
                            <span>刷新</span>
                        </button>
                    </div>
                </div>

                {error && <div className="tl__error">{error}</div>}

                <div className="tl__board">
                    <div className="tl__axis">
                        {HOUR_TICKS.map((hour) => (
                            <span
                                key={hour}
                                className="tl__axis-tick"
                                style={{ left: `${(hour / 24) * 100}%` }}
                            >
                                {String(hour).padStart(2, '0')}
                            </span>
                        ))}
                    </div>

                    <div className="tl__track">
                        {quietBands.map((band, index) => (
                            <div
                                key={`${band.from}-${band.to}-${index}`}
                                className="tl__quiet"
                                style={{ left: `${pct(band.from)}%`, width: `${pct(band.to - band.from)}%` }}
                                title={`静默窗口 ${band.label}`}
                            />
                        ))}
                        {HOUR_TICKS.map((hour) => (
                            <span
                                key={`tick-${hour}`}
                                className="tl__tick"
                                style={{ left: `${(hour / 24) * 100}%` }}
                            />
                        ))}
                        <span className="tl__now" style={{ left: `${pct(nowMinutes)}%` }}>
                            <span className="tl__now-label">{formatClock(nowMinutes)}</span>
                        </span>

                        {groups.map((group) => {
                            const names = group.items.map((item) => item.label).join(' / ');
                            const isEdgeLeft = group.left < 4;
                            const isEdgeRight = group.left > 96;
                            const tagStyle = isEdgeLeft
                                ? { left: 0, top: group.lane === 0 ? -36 : -20, transform: 'none' }
                                : isEdgeRight
                                  ? { right: 0, top: group.lane === 0 ? -36 : -20, transform: 'none' }
                                  : { left: 0, top: group.lane === 0 ? -36 : -20, transform: 'translateX(-50%)' };
                            return (
                                <div
                                    key={group.minutes}
                                    className="tl__marker"
                                    style={{ left: `${group.left}%` }}
                                >
                                    <span
                                        className={[
                                            'tl__dot',
                                            group.disabled ? 'is-off' : '',
                                            group.missed ? 'is-missed' : '',
                                        ]
                                            .filter(Boolean)
                                            .join(' ')}
                                    />
                                    <span className="tl__tag" style={tagStyle}>
                                        {group.lead.label}
                                        {group.items.length > 1 ? ` +${group.items.length - 1}` : ''}
                                        <em>{group.time}</em>
                                    </span>
                                    <span className="tl__hit" title={`${group.time} ${names}`} />
                                </div>
                            );
                        })}
                    </div>
                </div>

                {quietBands.length > 0 && (
                    <div className="tl__legend">
                        <Moon size={12} strokeWidth={1.5} />
                        <span>底色为深夜静默窗口（{quietBands.map((b) => b.label).join('、')}），期间下载入队与做种任务同停</span>
                    </div>
                )}

                {upcoming.length > 0 && (
                    <div className="tl__upcoming">
                        <span className="tl__upcoming-title">接下来</span>
                        {upcoming.map((item) => (
                            <span className="tl__next-chip" key={`${item.at}-${item.id}`}>
                                <strong>{item.slot}</strong>
                                {item.label}
                                <em>{item.in_label}</em>
                            </span>
                        ))}
                    </div>
                )}

                <div className="tl__lists">
                    <div className="tl__list">
                        <div className="tl__list-title">定点任务</div>
                        {clockList.map((event) => {
                            const meta = STATUS_META[event.status] || STATUS_META.waiting;
                            const Icon = meta.Icon;
                            const target = event.tab && event.tab !== 'schedule' ? event.tab : null;
                            return (
                                <div
                                    className={`tl__row ${event.enabled ? '' : 'is-off'} ${
                                        target ? 'is-link' : ''
                                    }`}
                                    key={event.id}
                                    role={target ? 'button' : undefined}
                                    tabIndex={target ? 0 : undefined}
                                    title={target ? `去「${TAB_TITLES[target] || target}」调整` : undefined}
                                    onClick={() => target && onNavigate && onNavigate(target)}
                                >
                                    <span className="tl__row-time">
                                        {(event.times || []).join(' · ') || '—'}
                                    </span>
                                    <span className="tl__row-main">
                                        <span className="tl__row-label">{event.label}</span>
                                        <span className="tl__row-detail">
                                            {event.enabled ? event.detail : event.gate || '已停用'}
                                        </span>
                                    </span>
                                    <span className={`tl__state tl__state--${meta.cls || event.status}`}>
                                        <Icon size={13} strokeWidth={1.5} />
                                        {(event.missed_slots || []).length > 0
                                            ? `漏跑 ${event.missed_slots.join('/')}`
                                            : meta.label}
                                    </span>
                                </div>
                            );
                        })}
                    </div>

                    <div className="tl__list">
                        <div className="tl__list-title">周期任务</div>
                        {intervalList.map((task) => {
                            const meta = STATUS_META[task.status] || STATUS_META.waiting;
                            const Icon = meta.Icon;
                            return (
                                <div className={`tl__row ${task.enabled ? '' : 'is-off'}`} key={task.id}>
                                    <span className="tl__row-time tl__row-time--period">{task.period_label}</span>
                                    <span className="tl__row-main">
                                        <span className="tl__row-label">{task.label}</span>
                                        <span className="tl__row-detail">
                                            {task.enabled ? task.note || task.detail : task.gate || '已停用'}
                                        </span>
                                    </span>
                                    <span className={`tl__state tl__state--${task.status}`}>
                                        <Icon size={13} strokeWidth={1.5} />
                                        {meta.label}
                                    </span>
                                </div>
                            );
                        })}
                    </div>
                </div>

                <p className="tl__foot">
                    时刻取「抓取节奏」与各策略键的真实值，状态取运行时快照；改了配置这里会跟着变，不需要重启。
                </p>
            </div>
        </div>
    );
}
