import React, { useCallback, useEffect, useRef, useState } from 'react';
import { CheckCircle, ChevronLeft, ChevronRight, RefreshCw, ShieldCheck, Trash2, X, XCircle } from 'lucide-react';
import { Link } from 'react-router-dom';
import { getApiErrorMessage, logSafeError, movieApi } from '../api';
import ContentContainer from '../components/ContentContainer';
import { useToast } from '../components/Toast';
import {
    CLEANUP_REASON_LABELS,
    CLEANUP_SOURCE_LABELS,
    DECISION_ACTOR_LABELS,
    labelOf,
} from '../utils/displayLabels';
import './CleanupPage.css';

const PAGE_SIZE = 50;
const STATUS_OPTIONS = [
    { value: 'candidate', label: '待审核' },
    { value: 'approved', label: '已批准' },
    { value: 'rejected', label: '已拒绝' },
    { value: 'deleted', label: '已删除' },
    { value: 'all', label: '全部' },
];
const DELETE_CONFIRM_WORD = '确认删除';
const DELETE_SCOPE = 'Jellyfin 条目 + 磁盘成品文件 + 对应的 JAV 种子；保留数据库记录防止重复下载';

function CleanupPage() {
    const [candidates, setCandidates] = useState([]);
    const [status, setStatus] = useState('candidate');
    const [offset, setOffset] = useState(0);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState('');
    const [decision, setDecision] = useState(null);
    const [saving, setSaving] = useState(false);
    const [selectedIds, setSelectedIds] = useState([]);
    const [deleteConfirm, setDeleteConfirm] = useState(null);
    const requestSeqRef = useRef(0);
    const { showToast } = useToast();

    const loadCandidates = useCallback(async () => {
        const requestSeq = ++requestSeqRef.current;
        setLoading(true);
        setError('');
        try {
            const response = await movieApi.getCleanupCandidates({
                status: status === 'all' ? '' : status,
                limit: PAGE_SIZE,
                offset,
            });
            if (requestSeq !== requestSeqRef.current) return;
            if (!response?.success) throw new Error(getApiErrorMessage(response, '清理候选加载失败'));
            setCandidates(Array.isArray(response.data) ? response.data : []);
            setSelectedIds([]);
        } catch (loadError) {
            if (requestSeq !== requestSeqRef.current) return;
            logSafeError('Cleanup candidates load failed:', loadError);
            setError(getApiErrorMessage(loadError, '清理候选加载失败'));
        } finally {
            if (requestSeq === requestSeqRef.current) setLoading(false);
        }
    }, [offset, status]);

    useEffect(() => {
        loadCandidates();
    }, [loadCandidates]);

    const openDecision = (candidate, action) => {
        setDecision({
            candidate,
            action,
            reason: action === 'approve' ? '人工审核通过清理候选' : '',
        });
    };

    const submitDecision = async () => {
        const reason = decision?.reason?.trim();
        if (!decision || reason.length < 2) {
            showToast('请填写处理原因', 'warning');
            return;
        }
        setSaving(true);
        try {
            const payload = { actor: 'user', reason };
            const response = decision.action === 'approve'
                ? await movieApi.approveCleanupCandidate(decision.candidate.id, payload)
                : await movieApi.rejectCleanupCandidate(decision.candidate.id, payload);
            if (!response?.success) {
                showToast(getApiErrorMessage(response, '清理候选处理失败'), 'error');
                return;
            }
            showToast(
                decision.action === 'approve' ? '候选已批准，未执行删除' : '清理候选已拒绝',
                'success',
            );
            setDecision(null);
            await loadCandidates();
        } catch (actionError) {
            logSafeError('Cleanup candidate decision failed:', actionError);
            showToast(getApiErrorMessage(actionError, '清理候选处理失败'), 'error');
        } finally {
            setSaving(false);
        }
    };

    const toggleSelected = (candidateId) => {
        setSelectedIds(current => (
            current.includes(candidateId)
                ? current.filter(id => id !== candidateId)
                : [...current, candidateId]
        ));
    };

    const openDeleteConfirm = (ids, batchStatus = null) => {
        const uniqueIds = [...new Set(ids.filter(Boolean))];
        if (!batchStatus && !uniqueIds.length) {
            showToast('请先选择要删除的清理候选', 'warning');
            return;
        }
        const samples = candidates
            .filter(item => !batchStatus || uniqueIds.includes(item.id))
            .slice(0, 5)
            .map(item => item.title || item.movie_id || item.jellyfin_id || '未命名候选');
        setDeleteConfirm({
            ids: batchStatus ? [] : uniqueIds,
            status: batchStatus,
            samples,
            word: '',
            reason: '批量删除已看且未收藏的清理候选',
        });
    };

    const submitDelete = () => {
        const payload = deleteConfirm;
        if (!payload) return;
        if (payload.word.trim() !== DELETE_CONFIRM_WORD) {
            showToast(`请输入「${DELETE_CONFIRM_WORD}」以确认删除`, 'warning');
            return;
        }
        if (payload.reason.trim().length < 4) {
            showToast('请填写删除理由（至少 4 个字）', 'warning');
            return;
        }
        const requestBody = {
            confirm: 'DELETE_JELLYFIN_ITEMS',
            reason: payload.reason.trim(),
            actor: 'user',
        };
        if (payload.status) requestBody.status = payload.status;
        else requestBody.ids = payload.ids;

        // 异步发起：即刻关闭弹窗并提示已受理，后台执行完成后再弹结果气泡
        setDeleteConfirm(null);
        setSelectedIds([]);
        showToast('删除任务已发起，正在后台执行…', 'info');

        movieApi.executeCleanupCandidates(requestBody)
            .then(response => {
                if (!response?.success) {
                    showToast(getApiErrorMessage(response, '删除执行失败'), 'error');
                    return;
                }
                const data = response.data || {};
                showToast(
                    `删除完成：已处理 ${data.executed || 0} 条，成功 ${data.deleted_jellyfin || 0} 条，跳过 ${(data.skipped || []).length} 条`,
                    'success',
                );
                loadCandidates();
            })
            .catch(deleteError => {
                logSafeError('Cleanup execute failed:', deleteError);
                showToast(getApiErrorMessage(deleteError, '删除执行失败'), 'error');
            });
    };

    const visibleSelectable = candidates.filter(item => item.status === 'candidate' || item.status === 'approved');
    const allSelected = visibleSelectable.length > 0 && visibleSelectable.every(item => selectedIds.includes(item.id));
    const canDelete = status === 'candidate' || status === 'approved';

    return (
        <div className="cleanup-page">
            <ContentContainer className="cleanup-container">
                <header className="cleanup-header">
                    <div>
                        <h1>清理候选</h1>
                        <span>{candidates.length} 条</span>
                    </div>
                    <div className="cleanup-header-actions">
                        <Link to="/candidates" className="cleanup-link-button">
                            <ShieldCheck size={16} /> 候选中心
                        </Link>
                        <button
                            type="button"
                            className="cleanup-icon-button"
                            onClick={loadCandidates}
                            disabled={loading}
                            title="刷新清理候选"
                            aria-label="刷新清理候选"
                        >
                            <RefreshCw size={17} className={loading ? 'is-spinning' : ''} />
                        </button>
                    </div>
                </header>

                <div className="cleanup-filters" aria-label="清理候选状态">
                    {STATUS_OPTIONS.map(option => (
                        <button
                            key={option.value}
                            type="button"
                            className={status === option.value ? 'active' : ''}
                            onClick={() => { setStatus(option.value); setOffset(0); setDecision(null); setSelectedIds([]); }}
                        >
                            {option.label}
                        </button>
                    ))}
                </div>

                {canDelete && (
                    <div className="cleanup-batch-bar">
                        <label className="cleanup-select-all">
                            <input
                                type="checkbox"
                                checked={allSelected}
                                disabled={visibleSelectable.length === 0}
                                onChange={() => setSelectedIds(allSelected ? [] : visibleSelectable.map(item => item.id))}
                            />
                            <span>{allSelected ? '取消全选' : `全选本页 ${visibleSelectable.length} 项`}</span>
                        </label>
                        <span className="cleanup-selected-count">已选 {selectedIds.length} 项</span>
                        <button
                            type="button"
                            className="cleanup-command danger"
                            disabled={!selectedIds.length || saving}
                            onClick={() => openDeleteConfirm(selectedIds)}
                        >
                            <Trash2 size={15} /> 一键删除选中
                        </button>
                        <button
                            type="button"
                            className="cleanup-command danger"
                            disabled={saving || !candidates.length}
                            onClick={() => openDeleteConfirm([], status === 'approved' ? 'approved' : 'candidate')}
                        >
                            <Trash2 size={15} /> 一键删除全部待删
                        </button>
                    </div>
                )}

                {deleteConfirm && (
                    <div className="cleanup-confirm" role="dialog" aria-label="删除二次确认">
                        <div className="cleanup-confirm-card">
                            <div className="cleanup-confirm-title">
                                <Trash2 size={18} /> {deleteConfirm.status
                                    ? `确认删除全部${deleteConfirm.status === 'approved' ? '已批准' : '待审核'}清理候选`
                                    : `确认删除 ${deleteConfirm.ids.length} 条清理候选`}
                            </div>
                            <p className="cleanup-confirm-scope">删除范围：{DELETE_SCOPE}</p>
                            {deleteConfirm.samples.length > 0 && (
                                <div className="cleanup-confirm-samples">
                                    <span>示例：</span>
                                    {deleteConfirm.samples.map((name, index) => (
                                        <span key={`${name}-${index}`} className="cleanup-confirm-sample">{name}</span>
                                    ))}
                                    {deleteConfirm.status && (
                                        <span>（以上为部分示例，实际数量以执行结果为准）</span>
                                    )}
                                    {!deleteConfirm.status && deleteConfirm.ids.length > deleteConfirm.samples.length && (
                                        <span>等 {deleteConfirm.ids.length} 条</span>
                                    )}
                                </div>
                            )}
                            <label className="cleanup-confirm-field">
                                <span>删除理由</span>
                                <input
                                    value={deleteConfirm.reason}
                                    maxLength={500}
                                    onChange={event => setDeleteConfirm(current => ({ ...current, reason: event.target.value }))}
                                    placeholder="请说明本次删除理由"
                                />
                            </label>
                            <label className="cleanup-confirm-field">
                                <span>请输入 <strong>{DELETE_CONFIRM_WORD}</strong> 解锁执行</span>
                                <input
                                    value={deleteConfirm.word}
                                    autoFocus
                                    onChange={event => setDeleteConfirm(current => ({ ...current, word: event.target.value }))}
                                    onKeyDown={event => {
                                        if (event.key === 'Enter') submitDelete();
                                        if (event.key === 'Escape') setDeleteConfirm(null);
                                    }}
                                    placeholder={DELETE_CONFIRM_WORD}
                                />
                            </label>
                            <div className="cleanup-confirm-actions">
                                <button
                                    type="button"
                                    className="cleanup-command primary"
                                    disabled={saving || deleteConfirm.word.trim() !== DELETE_CONFIRM_WORD}
                                    onClick={submitDelete}
                                >
                                    <Trash2 size={15} /> 确认执行删除
                                </button>
                                <button
                                    type="button"
                                    className="cleanup-command"
                                    disabled={saving}
                                    onClick={() => setDeleteConfirm(null)}
                                >
                                    <X size={15} /> 取消
                                </button>
                            </div>
                        </div>
                    </div>
                )}

                {loading && candidates.length > 0 && <div className="cleanup-banner">正在刷新，保留当前结果</div>}
                {error && (
                    <div className="cleanup-banner cleanup-error">
                        {error}<button type="button" onClick={loadCandidates}>重试</button>
                    </div>
                )}

                <div className="cleanup-list">
                    {candidates.map(candidate => (
                        <CleanupCandidateRow
                            key={candidate.id}
                            candidate={candidate}
                            decision={decision?.candidate?.id === candidate.id ? decision : null}
                            busy={saving && decision?.candidate?.id === candidate.id}
                            selected={selectedIds.includes(candidate.id)}
                            selectable={canDelete && (candidate.status === 'candidate' || candidate.status === 'approved')}
                            onToggleSelected={toggleSelected}
                            onDecision={openDecision}
                            onReasonChange={reason => setDecision(current => ({ ...current, reason }))}
                            onSubmit={submitDecision}
                            onCancel={() => setDecision(null)}
                            onDelete={openDeleteConfirm}
                        />
                    ))}
                    {!loading && !error && candidates.length === 0 && (
                        <div className="cleanup-empty">当前筛选条件下没有清理候选</div>
                    )}
                    {loading && candidates.length === 0 && <div className="cleanup-empty">正在加载清理候选</div>}
                </div>

                <footer className="cleanup-pagination">
                    <button
                        type="button"
                        className="cleanup-icon-button"
                        disabled={offset === 0 || loading}
                        onClick={() => setOffset(value => Math.max(0, value - PAGE_SIZE))}
                        title="上一页"
                        aria-label="上一页"
                    ><ChevronLeft size={17} /></button>
                    <span>第 {Math.floor(offset / PAGE_SIZE) + 1} 页</span>
                    <button
                        type="button"
                        className="cleanup-icon-button"
                        disabled={candidates.length < PAGE_SIZE || loading}
                        onClick={() => setOffset(value => value + PAGE_SIZE)}
                        title="下一页"
                        aria-label="下一页"
                    ><ChevronRight size={17} /></button>
                </footer>
            </ContentContainer>
        </div>
    );
}

function CleanupCandidateRow({
    candidate,
    decision,
    busy,
    selected,
    selectable,
    onToggleSelected,
    onDecision,
    onReasonChange,
    onSubmit,
    onCancel,
    onDelete,
}) {
    const progress = Math.max(0, Math.min(Number(candidate.progress || 0), 100));
    const isPending = candidate.status === 'candidate';
    return (
        <article className={`cleanup-row${selected ? ' selected' : ''}`}>
            <div className="cleanup-visual">
                {selectable ? (
                    <label className="cleanup-row-select" onClick={event => event.stopPropagation()}>
                        <input
                            type="checkbox"
                            checked={selected}
                            onChange={() => onToggleSelected(candidate.id)}
                            aria-label={`选择 ${candidate.title || candidate.movie_id || '清理候选'}`}
                        />
                        <Trash2 size={18} />
                    </label>
                ) : <Trash2 size={19} />}
            </div>
            <div className="cleanup-body">
                <div className="cleanup-title-row">
                    <h2>{candidate.title || '未命名候选'}</h2>
                    <span className={`cleanup-status status-${candidate.status}`}>{statusLabel(candidate.status)}</span>
                </div>
                <div className="cleanup-meta">
                    {candidate.movie_id && <span>影片编号 {candidate.movie_id}</span>}
                    <span>{labelOf(CLEANUP_SOURCE_LABELS, candidate.source, '清理扫描')}</span>
                    <span>{candidate.is_favorite ? '已收藏' : '未收藏'}</span>
                    <span>发现于 {formatDate(candidate.last_seen_at)}</span>
                </div>
                <div className="cleanup-progress">
                    <span>播放进度 {progress}%</span>
                    <div><i style={{ width: `${progress}%` }} /></div>
                </div>
                <p className="cleanup-reason">{labelOf(CLEANUP_REASON_LABELS, candidate.reason, '未提供候选原因')}</p>
                {candidate.decision_reason && (
                    <p className="cleanup-decision-record">
                        {labelOf(DECISION_ACTOR_LABELS, candidate.decision_actor, '手动处理')}：{candidate.decision_reason}
                    </p>
                )}
                {decision && (
                    <div className="cleanup-decision-form">
                        <input
                            value={decision.reason}
                            maxLength={500}
                            autoFocus
                            placeholder="处理原因"
                            onChange={event => onReasonChange(event.target.value)}
                            onKeyDown={event => {
                                if (event.key === 'Enter') onSubmit();
                                if (event.key === 'Escape') onCancel();
                            }}
                        />
                        <button type="button" className="cleanup-command primary" onClick={onSubmit} disabled={busy}>
                            <CheckCircle size={15} /> 确认
                        </button>
                        <button type="button" className="cleanup-icon-button" onClick={onCancel} disabled={busy} title="取消" aria-label="取消">
                            <XCircle size={17} />
                        </button>
                    </div>
                )}
            </div>
            {(isPending || candidate.status === 'approved') && !decision && (
                <div className="cleanup-actions">
                    {isPending && (
                        <>
                            <button type="button" className="cleanup-command primary" onClick={() => onDecision(candidate, 'approve')}>
                                <CheckCircle size={15} /> 批准候选
                            </button>
                            <button type="button" className="cleanup-command" onClick={() => onDecision(candidate, 'reject')}>
                                <XCircle size={15} /> 拒绝
                            </button>
                        </>
                    )}
                    {!candidate.is_favorite && candidate.jellyfin_id && (
                        <button type="button" className="cleanup-command danger" onClick={() => onDelete([candidate.id])}>
                            <Trash2 size={15} /> 删除
                        </button>
                    )}
                </div>
            )}
        </article>
    );
}

function statusLabel(value) {
    return { candidate: '待审核', approved: '已批准', rejected: '已拒绝', deleted: '已删除' }[value] || '未知状态';
}

function formatDate(value) {
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) return '-';
    return new Date(numeric * 1000).toLocaleString('zh-CN', { hour12: false });
}

export default CleanupPage;
