import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
    AlertTriangle,
    CheckCircle2,
    Clock3,
    Database,
    HardDrive,
    PlayCircle,
    RefreshCw,
    RotateCcw,
    ServerOff,
    Trash2,
    UserCheck,
} from 'lucide-react';
import { getApiErrorMessage, logSafeError, movieApi } from '../api';
import ContentContainer from '../components/ContentContainer';
import { TASK_CATEGORY_LABELS, TASK_TYPE_LABELS, ERROR_SUMMARY_LABELS, labelOf } from '../utils/displayLabels';
import './TasksPage.css';

const STATUS_OPTIONS = [
    { value: 'all', label: '全部' },
    { value: 'waiting_external_service', label: '等待重试' },
    { value: 'needs_attention', label: '需处理' },
    { value: 'completed', label: '已完成' },
];

function TasksPage() {
    const [taskStatus, setTaskStatus] = useState({ tasks: [] });
    const [externalTasks, setExternalTasks] = useState([]);
    const [healthDeps, setHealthDeps] = useState(null);
    const [status, setStatus] = useState('all');
    const [loading, setLoading] = useState(true);
    const [errors, setErrors] = useState({});
    const requestSeqRef = useRef(0);

    const loadTasks = useCallback(async () => {
        const requestSeq = ++requestSeqRef.current;
        setLoading(true);
        setErrors({});
        const params = status === 'all' ? { limit: 100 } : { status, limit: 100 };
        const [statusResult, externalResult, depsResult] = await Promise.allSettled([
            movieApi.getTaskStatus(),
            movieApi.getExternalTasks(params),
            movieApi.getHealthDeps(),
        ]);
        if (requestSeq !== requestSeqRef.current) return;

        const nextErrors = {};
        if (statusResult.status === 'fulfilled' && statusResult.value?.success) {
            setTaskStatus(statusResult.value.data || { tasks: [] });
        } else {
            const reason = statusResult.status === 'rejected' ? statusResult.reason : statusResult.value;
            logSafeError('Task registry load failed:', reason);
            nextErrors.registry = getApiErrorMessage(reason, '后台任务状态加载失败');
        }

        if (externalResult.status === 'fulfilled' && externalResult.value?.success) {
            setExternalTasks(Array.isArray(externalResult.value.data) ? externalResult.value.data : []);
        } else {
            const reason = externalResult.status === 'rejected' ? externalResult.reason : externalResult.value;
            logSafeError('External task queue load failed:', reason);
            nextErrors.external = getApiErrorMessage(reason, '持久化任务加载失败');
        }

        if (depsResult.status === 'fulfilled' && depsResult.value?.success) {
            setHealthDeps(depsResult.value);
        } else if (depsResult.status === 'rejected') {
            logSafeError('Health deps load failed:', depsResult.reason);
        }
        setErrors(nextErrors);
        setLoading(false);
    }, [status]);

    useEffect(() => {
        loadTasks();
    }, [loadTasks]);

    const summary = useMemo(() => {
        const registryTasks = Array.isArray(taskStatus.tasks) ? taskStatus.tasks : [];
        const externalQueue = taskStatus.external_queue?.available ? taskStatus.external_queue : {};
        const metadataQueue = taskStatus.metadata_queue?.available ? taskStatus.metadata_queue : {};
        return {
            running: registryTasks.filter(task => task.status === 'running').length,
            waiting: Number(externalQueue.waiting || 0)
                + Number(metadataQueue.waiting || 0)
                + registryTasks.filter(task => Number(task.consecutive_error_count || 0) > 0).length,
            attention: Number(externalQueue.needs_attention || 0)
                + Number(metadataQueue.needs_attention || 0)
                + registryTasks.filter(task => task.status === 'failed').length,
            completed: Number(externalQueue.by_status?.completed || 0)
                + Number(metadataQueue.completed || 0),
        };
    }, [taskStatus]);

    const registryTasks = Array.isArray(taskStatus.tasks) ? taskStatus.tasks : [];
    const diskTask = registryTasks.find(task => task.name === 'disk_space_monitor_task');
    const diskSummary = diskTask?.last_summary || null;
    const isDiskPaused = Boolean(diskSummary?.paused);
    const healthAlerts = Array.isArray(healthDeps?.alerts) ? healthDeps.alerts : [];

    return (
        <div className="tasks-page">
            <ContentContainer className="tasks-container">
                <header className="tasks-header">
                    <div>
                        <h1>任务中心</h1>
                        <p>后台任务与离线服务重试状态</p>
                    </div>
                    <div className="tasks-header-actions">
                        <Link to="/candidates" className="task-link-button">
                            <UserCheck size={15} /> 关注候选
                        </Link>
                        <Link to="/cleanup" className="task-link-button">
                            <Trash2 size={15} /> 已看清理
                        </Link>
                        <button
                            type="button"
                            className="task-icon-button"
                            onClick={loadTasks}
                            disabled={loading}
                            title="刷新任务状态"
                            aria-label="刷新任务状态"
                        >
                            <RefreshCw size={17} className={loading ? 'is-spinning' : ''} />
                        </button>
                    </div>
                </header>

                {isDiskPaused && (
                    <div className="task-alert-card is-critical" role="alert">
                        <div className="task-alert-main">
                            <HardDrive size={18} />
                            <div>
                                <strong>磁盘空间低于阈值，已触发熔断暂停</strong>
                                <p>
                                    当前剩余 {diskSummary?.free_space_gb ?? '?'} GB，低于阈值 {diskSummary?.threshold_gb ?? '?'} GB，
                                    自动下载与订阅已暂停，请先释放磁盘空间或调整阈值。
                                </p>
                            </div>
                        </div>
                        <div className="task-alert-actions">
                            <Link to="/cleanup" className="task-link-button">清理已看影片</Link>
                            <Link to="/downloads" className="task-link-button">查看下载</Link>
                        </div>
                    </div>
                )}

                {healthAlerts.length > 0 && (
                    <div className="task-alert-card is-warning" role="alert">
                        <div className="task-alert-main">
                            <AlertTriangle size={18} />
                            <div>
                                <strong>辅助服务健康告警（{healthAlerts.length} 项）</strong>
                                <ul className="task-alert-list">
                                    {healthAlerts.map((alert) => (
                                        <li key={alert.key || alert.message}>
                                            {alert.message || alert.title}
                                        </li>
                                    ))}
                                </ul>
                            </div>
                        </div>
                    </div>
                )}

                <section className="task-summary" aria-label="任务统计">
                    <SummaryItem icon={PlayCircle} label="运行中" value={summary.running} />
                    <SummaryItem icon={RotateCcw} label="等待重试" value={summary.waiting} />
                    <SummaryItem icon={AlertTriangle} label="需处理" value={summary.attention} danger />
                    <SummaryItem icon={CheckCircle2} label="已完成" value={summary.completed} />
                </section>

                {loading && (registryTasks.length > 0 || externalTasks.length > 0) && (
                    <div className="task-banner">正在刷新，保留当前结果</div>
                )}
                {(errors.registry || errors.external) && (
                    <div className="task-banner task-error">
                        {[errors.registry, errors.external].filter(Boolean).join('；')}
                        <button type="button" onClick={loadTasks}>重试</button>
                    </div>
                )}

                <section className="task-section">
                    <div className="task-section-heading">
                        <div>
                            <h2>运行任务</h2>
                            <span>{registryTasks.length} 项</span>
                        </div>
                    </div>
                    <div className="task-list">
                        {registryTasks.map(task => <RegistryTaskRow key={task.name} task={task} />)}
                        {!loading && registryTasks.length === 0 && !errors.registry && (
                            <div className="task-empty">当前没有已注册的后台任务</div>
                        )}
                    </div>
                </section>

                <section className="task-section">
                    <div className="task-section-heading task-external-heading">
                        <div>
                            <h2>持久化重试队列</h2>
                            <span>{externalTasks.length} 项</span>
                        </div>
                        <div className="task-segments" aria-label="持久化任务状态">
                            {STATUS_OPTIONS.map(option => (
                                <button
                                    key={option.value}
                                    type="button"
                                    className={status === option.value ? 'active' : ''}
                                    onClick={() => setStatus(option.value)}
                                >
                                    {option.label}
                                </button>
                            ))}
                        </div>
                    </div>
                    <div className="task-list">
                        {externalTasks.map(task => <ExternalTaskRow key={task.id} task={task} />)}
                        {!loading && externalTasks.length === 0 && !errors.external && (
                            <div className="task-empty">当前筛选条件下没有持久化任务</div>
                        )}
                    </div>
                </section>
            </ContentContainer>
        </div>
    );
}

function SummaryItem({ icon: Icon, label, value, danger = false }) {
    return (
        <div className={`task-summary-item${danger ? ' danger' : ''}`}>
            <Icon size={17} />
            <strong>{Number(value || 0).toLocaleString()}</strong>
            <span>{label}</span>
        </div>
    );
}

function RegistryTaskRow({ task }) {
    const retryCount = Number(task.consecutive_error_count || 0);
    const recoveredCount = Number(task.last_recovery?.retry_count || 0);
    return (
        <article className="task-row">
            <div className={`task-state-icon status-${task.status || 'registered'}`}>
                {task.status === 'failed' ? <AlertTriangle size={18} /> : <Database size={18} />}
            </div>
            <div className="task-body">
                <div className="task-title-row">
                    <h3>{task.description || labelOf(TASK_TYPE_LABELS, task.name, '未命名任务')}</h3>
                    <span className={`task-status status-${task.status || 'registered'}`}>
                        {statusLabel(task.status)}
                    </span>
                </div>
                <div className="task-meta">
                    <span>{labelOf(TASK_CATEGORY_LABELS, task.category, '后台任务')}</span>
                    {task.interval && <span>{intervalLabel(task.interval)}</span>}
                    {task.last_success_at && <span>最近成功 {formatDate(task.last_success_at)}</span>}
                </div>
                {retryCount > 0 && (
                    <p className="task-error-text">
                        连续失败 {retryCount} 次
                        {task.last_error?.message
                            ? `：${labelOf(ERROR_SUMMARY_LABELS, task.last_error.message, '后台将自动重试')}`
                            : '，后台仍会按计划重试'}
                    </p>
                )}
                {recoveredCount > 0 && retryCount === 0 && (
                    <p className="task-recovery">最近一次在重试 {recoveredCount} 次后恢复</p>
                )}
            </div>
        </article>
    );
}

function ExternalTaskRow({ task }) {
    const retryCount = Number(task.retry_count || 0);
    const completedAfterRetry = task.status === 'completed' && retryCount > 0;
    return (
        <article className="task-row">
            <div className={`task-state-icon status-${task.status || 'pending'}`}>
                {task.status === 'needs_attention' ? <AlertTriangle size={18} /> : <ServerOff size={18} />}
            </div>
            <div className="task-body">
                <div className="task-title-row">
                    <h3>{taskTypeLabel(task.task_type)}</h3>
                    <span className={`task-status status-${task.status || 'pending'}`}>
                        {statusLabel(task.status)}
                    </span>
                </div>
                <div className="task-meta">
                    {task.source && <span>{task.source}</span>}
                    <span>尝试 {retryCount}/{Number(task.max_retries || 0)}</span>
                    <span>更新于 {formatDate(task.updated_at)}</span>
                </div>
                {task.last_error && task.status !== 'completed' && (
                    <p className="task-error-text">最近错误：{labelOf(ERROR_SUMMARY_LABELS, task.last_error, '任务执行失败，后台将自动重试')}</p>
                )}
                {task.next_retry_at && (
                    <p className="task-next-retry"><Clock3 size={14} /> 下次重试 {formatDate(task.next_retry_at)}</p>
                )}
                {completedAfterRetry && (
                    <p className="task-recovery">已在重试 {retryCount} 次后成功</p>
                )}
                {task.status === 'completed' && retryCount === 0 && (
                    <p className="task-recovery">一次执行成功</p>
                )}
            </div>
        </article>
    );
}

function taskTypeLabel(value) {
    return labelOf(TASK_TYPE_LABELS, value, '外部服务任务');
}

function intervalLabel(value) {
    if (!value) return '';
    return {
        '6h': '每 6 小时',
        '30m': '每 30 分钟',
        daily: '每天',
    }[value] || '定时执行';
}

function statusLabel(value) {
    const labels = {
        registered: '已注册',
        running: '运行中',
        stopped: '已停止',
        failed: '失败',
        pending: '排队中',
        processing: '处理中',
        waiting_external_service: '等待外部服务',
        needs_attention: '需人工处理',
        completed: '已完成',
    };
    return labelOf(labels, value, '未知状态');
}

function formatDate(value) {
    if (value === undefined || value === null || value === '') return '-';
    const numeric = Number(value);
    const date = Number.isFinite(numeric)
        ? new Date(numeric < 1e12 ? numeric * 1000 : numeric)
        : new Date(value);
    if (Number.isNaN(date.getTime())) return '-';
    return date.toLocaleString('zh-CN', { hour12: false });
}

export default TasksPage;
