import React, { useState, useEffect, useCallback } from 'react';
import { Link } from 'react-router-dom';
import { X, Download, CheckCircle2, Clock, ExternalLink, HardDrive, Film } from 'lucide-react';
import { useMovieDrawer } from './MovieDrawerContext';
import { movieApi, getProxyImageUrl } from '../api';
import { useLibraryItemId } from '../utils/libraryPresence';
import { ERROR_SUMMARY_LABELS, labelOf } from '../utils/displayLabels';
import { useToast } from './Toast';
import './MovieContextDrawer.css';

const ACTIVE_DOWNLOAD_STATUSES = new Set(['pending', 'waiting_external_service', 'submitted']);
const DOWNLOAD_STATUS_LABELS = {
    pending: '待提交',
    waiting_external_service: '等待外部服务',
    submitted: '已提交',
};

export default function MovieContextDrawer() {
    const { isOpen, drawerData, closeMovieDrawer } = useMovieDrawer();
    const { showToast } = useToast();

    // 内部查询的三方状态
    const [loadingStatus, setLoadingStatus] = useState(false);
    const [jellyfinStatus, setJellyfinStatus] = useState(null); // { inLibrary: boolean, item: object }
    const [qbStatus, setQbStatus] = useState(null); // { isDownloading: boolean, status: string, progress: number|null }
    const [downloadingAction, setDownloadingAction] = useState(false);

    // 解析番号 (Code)
    const extractCode = (title = '', url = '') => {
        const codeMatch = (title || url).match(/([A-Z0-9]{2,8}[-_][0-9]{3,5})/i);
        return codeMatch ? codeMatch[1].toUpperCase() : null;
    };

    const movieCode = drawerData ? (drawerData.code || extractCode(drawerData.title, drawerData.url)) : null;
    const indexedLibraryId = useLibraryItemId(movieCode, isOpen && Boolean(movieCode));

    // 当抽屉打开时，并发异步检测 Jellyfin 和 qBittorrent 状态
    const checkStatuses = useCallback(async () => {
        if (!drawerData) return;
        setLoadingStatus(true);
        setJellyfinStatus(null);
        setQbStatus(null);

        try {
            // 1. 查询 Jellyfin 库（复用全站索引优先，未命中再用 query 参数查一次）
            if (movieCode) {
                if (indexedLibraryId) {
                    setJellyfinStatus({ inLibrary: true, item: { id: indexedLibraryId } });
                } else {
                    const jfRes = await movieApi.getLibrary({ query: movieCode, limit: 5 });
                    const jfItems = Array.isArray(jfRes?.data) ? jfRes.data : (jfRes?.data?.items || jfRes?.items || []);
                    const normalizedCode = movieCode.toUpperCase();
                    const matchedItem = jfItems.find((item) => {
                        const itemCode = String(item?.movie_id || item?.code || item?.id || '').toUpperCase();
                        const itemName = String(item?.title || item?.name || '').toUpperCase();
                        return itemCode === normalizedCode || itemName.includes(normalizedCode);
                    });
                    if (matchedItem) {
                        setJellyfinStatus({ inLibrary: true, item: matchedItem });
                    } else {
                        setJellyfinStatus({ inLibrary: false });
                    }
                }
            } else {
                setJellyfinStatus({ inLibrary: false });
            }

            // 2. 查询 qB / 本地下载队列（仅活跃状态视为下载中，不让 failed/cancelled 误禁用下载）
            const queueRes = await movieApi.getDownloadQueue({ limit: 50 });
            const queueItems = queueRes?.data?.items || queueRes?.items || [];
            const normalizedCode = movieCode ? movieCode.toUpperCase() : '';
            const activeTask = queueItems.find((t) => {
                if (!ACTIVE_DOWNLOAD_STATUSES.has(t?.status)) return false;
                const taskCode = String(t?.movie_id || '').toUpperCase();
                const taskTitle = String(t?.title || '');
                return (
                    (normalizedCode && (taskCode === normalizedCode || taskTitle.toUpperCase().includes(normalizedCode)))
                    || (drawerData.title && taskTitle.includes(drawerData.title))
                );
            });
            if (activeTask) {
                const rawProgress = activeTask.progress;
                const hasProgress = typeof rawProgress === 'number' && Number.isFinite(rawProgress);
                setQbStatus({
                    isDownloading: true,
                    status: activeTask.status,
                    progress: hasProgress ? rawProgress : null,
                    speed: activeTask.speed || '',
                });
            } else {
                setQbStatus({ isDownloading: false });
            }
        } catch (err) {
            console.error('检查影片关联状态失败:', err);
        } finally {
            setLoadingStatus(false);
        }
    }, [drawerData, movieCode, indexedLibraryId]);

    useEffect(() => {
        if (isOpen && drawerData) {
            checkStatuses();
        }
    }, [isOpen, drawerData, checkStatuses]);

    // 键盘 Esc 关闭监听
    useEffect(() => {
        const handleKeyDown = (e) => {
            if (e.key === 'Escape' && isOpen) {
                closeMovieDrawer();
            }
        };
        window.addEventListener('keydown', handleKeyDown);
        return () => window.removeEventListener('keydown', handleKeyDown);
    }, [isOpen, closeMovieDrawer]);

    if (!drawerData) return null;

    const posterUrl = drawerData.cover || drawerData.poster || drawerData.img;
    const resolvedPoster = posterUrl ? getProxyImageUrl(posterUrl, { w: 360 }) : '';
    const detailParams = new URLSearchParams();
    if (movieCode) detailParams.set('movie_id', movieCode);
    if (drawerData.title) detailParams.set('title', drawerData.title);
    const detailSuffix = detailParams.toString();
    const detailPath = drawerData.url
        ? `/movie/${encodeURIComponent(drawerData.url)}${detailSuffix ? `?${detailSuffix}` : ''}`
        : '';
    const isInLibrary = Boolean(indexedLibraryId || jellyfinStatus?.inLibrary);

    // 一键极速下载
    const handleQuickDownload = async () => {
        setDownloadingAction(true);
        try {
            const res = await movieApi.downloadMovie({
                movie_url: drawerData.url,
                movie_id: movieCode,
                title: drawerData.title,
                preference: '1080P'
            });
            if (res && res.success !== false) {
                showToast('极速下载任务已成功提交！', 'success');
                checkStatuses(); // 重新加载状态
            } else {
                showToast(labelOf(ERROR_SUMMARY_LABELS, res?.message, '极速下载提交失败'), 'error');
            }
        } catch (err) {
            showToast('下载请求发生异常', 'error');
        } finally {
            setDownloadingAction(false);
        }
    };

    return (
        <>
            {/* Backdrop Blur Overlay */}
            <div
                className={`drawer-overlay ${isOpen ? 'active' : ''}`}
                onClick={closeMovieDrawer}
            />

            {/* Slide-over Drawer Panel */}
            <div className={`drawer-panel ${isOpen ? 'active' : ''}`}>
                {/* Header Banner */}
                <div className="drawer-banner-header">
                    <button
                        className="drawer-close-btn"
                        onClick={closeMovieDrawer}
                        type="button"
                        aria-label="关闭"
                    >
                        <X size={18} />
                    </button>

                    <div className="drawer-media-meta">
                        {resolvedPoster ? (
                            <img
                                src={resolvedPoster}
                                alt={drawerData.title}
                                className="drawer-poster-thumb"
                                onError={(e) => { e.target.style.display = 'none'; }}
                            />
                        ) : (
                            <div className="drawer-poster-thumb" style={{ background: 'var(--surface-2)', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                                <Film size={24} style={{ color: 'var(--text-muted)' }} />
                            </div>
                        )}

                        <div className="drawer-meta-info">
                            <div>
                                {movieCode && <span className="drawer-code-badge">{movieCode}</span>}
                                <h2 className="drawer-title" title={drawerData.title}>
                                    {drawerData.title || '未知影片'}
                                </h2>
                            </div>
                            <div className="drawer-meta-tags">
                                {drawerData.date && <span>📅 {drawerData.date}</span>}
                                {drawerData.actress && <span>👩 {drawerData.actress}</span>}
                            </div>
                        </div>
                    </div>
                </div>

                {/* Body Content */}
                <div className="drawer-body">
                    {/* 三方状态矩阵卡片 (Status Matrix) */}
                    <div className="status-matrix-card">
                        <div className="matrix-title">
                            <HardDrive size={14} /> 实时关联服务诊断
                        </div>

                        {/* Jellyfin 关联 */}
                        <div className="status-row">
                            <span className="status-label">
                                <Film size={15} style={{ color: 'var(--brand)' }} />
                                Jellyfin 本地影音库
                            </span>
                            {loadingStatus && !isInLibrary ? (
                                <span className="status-badge not-found">检测中...</span>
                            ) : isInLibrary ? (
                                <span className="status-badge in-library">
                                    <CheckCircle2 size={13} /> 已入库
                                </span>
                            ) : (
                                <span className="status-badge not-found">未在库</span>
                            )}
                        </div>

                        {/* qBittorrent 关联 */}
                        <div className="status-row">
                            <span className="status-label">
                                <Download size={15} style={{ color: 'var(--brand)' }} />
                                qBittorrent 下载任务
                            </span>
                            {loadingStatus ? (
                                <span className="status-badge not-found">检测中...</span>
                            ) : qbStatus?.isDownloading ? (
                                <span className="status-badge downloading">
                                    <Clock size={13} /> {DOWNLOAD_STATUS_LABELS[qbStatus.status] || qbStatus.status || '下载中'}
                                    {qbStatus.progress != null ? ` (${Math.round(qbStatus.progress * 100)}%)` : ''}
                                </span>
                            ) : (
                                <span className="status-badge not-found">无活动任务</span>
                            )}
                        </div>
                    </div>
                </div>

                {/* Footer Action Bar */}
                <div className="drawer-actions-footer">
                    <div className="action-btn-row">
                        <button
                            type="button"
                            className="btn btn-primary flex-btn"
                            onClick={handleQuickDownload}
                            disabled={downloadingAction || qbStatus?.isDownloading}
                        >
                            <Download size={16} />
                            {downloadingAction ? '提交中...' : qbStatus?.isDownloading ? '已在下载队列中' : '一键推送下载'}
                        </button>
                    </div>
                    {detailPath && (
                        <Link
                            to={detailPath}
                            onClick={closeMovieDrawer}
                            className="btn btn-secondary"
                            style={{ textAlign: 'center', justifyContent: 'center', textDecoration: 'none' }}
                        >
                            <ExternalLink size={15} /> 查看完整详情页
                        </Link>
                    )}
                </div>
            </div>
        </>
    );
}

