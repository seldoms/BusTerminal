// 全站后台枚举 → 自然中文的统一映射。
// 原则：对用户有价值的状态/来源/原因码一律中文化；纯后台噪音不在页面暴露。
// 未命中的值由各调用方兜底为通用文案，绝不回退裸英文 / JSON。

export const CLEANUP_SOURCE_LABELS = {
    jellyfin_cleanup_scan: 'Jellyfin 观看记录扫描',
    cleanup_scan: '清理扫描',
    lifecycle_retention_scan: '保留期扫描',
    jable_hot: 'Jable 热榜',
    jellyfin_behavior: 'Jellyfin 观看行为',
    manual: '手动添加',
};

export const DECISION_ACTOR_LABELS = {
    user: '手动处理',
    system: '系统自动',
};

export const CLEANUP_REASON_LABELS = {
    watched_not_favorite: '已看且未收藏',
    retention_expired: '超出保留期',
    disk_below_threshold: '磁盘空间不足',
    quiet_hours: '静默期暂停',
    daily_limit: '达到每日上限',
    no_magnet_found: '未找到磁力链接',
    low_risk_cleanup_candidate_auto_approved: '低风险候选自动通过',
};

export const DOWNLOAD_STATUS_LABELS = {
    pending: '待提交',
    waiting_external_service: '等待外部服务',
    submitted: '已提交',
    failed: '失败',
    duplicate_skipped: '重复跳过',
    cancelled: '已取消',
    completed: '已完成',
};

export const TASK_CATEGORY_LABELS = {
    background: '后台任务',
    maintenance: '维护任务',
    download: '下载任务',
    automation: '自动化任务',
};

export const TASK_TYPE_LABELS = {
    jellyfin_automation_sync: 'Jellyfin 收藏与已看同步',
    actress_metadata: '演员元数据补全',
    groom_torrents_task: '做种清理任务',
    disk_space_monitor_task: '磁盘空间监控',
    external_tasks: '外部服务任务',
};

export const ERROR_SUMMARY_LABELS = {
    ReadTimeout: '请求超时，后台将自动重试',
    ConnectionError: '连接中断，后台将自动重试',
    HTTPError: '上游返回错误，后台将自动重试',
    SSLError: '上游证书校验失败，后台将自动重试',
};

export const QB_STATE_LABELS = {
    forcedDL: '强制下载中',
    checkingResumeData: '校验续传数据',
    forcedUP: '强制做种中',
    stoppedDL: '下载已停止',
    stoppedUP: '做种已停止',
};

export const CACHE_CATEGORY_LABELS = {
    remote_images: '远程图片',
    jellyfin_images: 'Jellyfin 图片',
    thumbnails: '缩略图',
    failure_markers: '失败标记',
    discovery_feeds: '发现列表',
    movie_details: '影片详情',
    navigation: '导航分类',
    translations: '翻译结果',
};

export const TRANSLATION_PROVIDER_LABELS = {
    google_free: 'Google 免费翻译',
    baidu_dev: '百度翻译 API',
    ollama_local: '本地大模型',
};

export const DATABASE_TABLE_LABELS = {
    movies: '影片',
    actresses: '演员',
    download_queue: '下载队列',
    translations: '翻译结果',
    movie_actresses: '影片演员关联',
};

export const JELLYFIN_LIBRARY_TYPE_LABELS = {
    movies: '电影库',
    tvshows: '剧集库',
    music: '音乐库',
};

/** 便捷查表：命中返回中文，未命中返回 fallback（默认 '-'）。 */
export function labelOf(mapping, value, fallback = '-') {
    if (value === null || value === undefined || value === '') return fallback;
    return mapping[value] || fallback;
}
