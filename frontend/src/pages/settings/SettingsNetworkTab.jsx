import React from 'react';

export default function SettingsNetworkTab({ sysConfig, handleSysChange }) {
    const dns = sysConfig.dns_fallback_status || {};
    const dnsOn = sysConfig.dns_fallback_enabled !== false && sysConfig.dns_fallback_enabled !== 'false';
    const dnsPill = !dnsOn ? '已关闭' : (dns.active ? '正在使用备用 DNS' : '系统 DNS 正常');

    return (
        <div className="settings-tab-pane">
            <div className="settings-card">
                <div className="card-body">
                    <div className="form-group">
                        <label className="control-label">系统代理</label>
                        <input
                            type="text"
                            className="settings-input"
                            value={sysConfig.system_proxy || ''}
                            onChange={(e) => handleSysChange('system_proxy', e.target.value)}
                            placeholder={sysConfig.system_proxy_configured ? '已配置 (留空保持原代理)' : 'http://127.0.0.1:7890'}
                        />
                        <div className="control-help-text">支持 HTTP / SOCKS5 格式，访问国外元数据节点时建议配置</div>
                    </div>

                    <div className="toggle-control-row">
                        <div>
                            <span className="toggle-label">启用域名自动轮询与防封锁 (Domain Rotation)</span>
                            <span className="toggle-help">当当前域名失效时，系统自动测试并切换至可用备用域名节点</span>
                        </div>
                        <label className="settings-switch">
                            <input
                                type="checkbox"
                                checked={!!sysConfig.enable_domain_rotation}
                                onChange={(e) => handleSysChange('enable_domain_rotation', e.target.checked)}
                            />
                            <span className="switch-slider"></span>
                        </label>
                    </div>

                    <div className="toggle-control-row">
                        <div>
                            <span className="toggle-label">内网服务跟随系统代理</span>
                            <span className="toggle-help">amane / Jellyfin / qB 也走上面的代理；生产环境保持关闭</span>
                        </div>
                        <label className="settings-switch">
                            <input
                                type="checkbox"
                                checked={!!sysConfig.internal_proxy_enabled}
                                onChange={(e) => handleSysChange('internal_proxy_enabled', e.target.checked)}
                            />
                            <span className="switch-slider"></span>
                        </label>
                    </div>

                    {!sysConfig.enable_domain_rotation && (
                        <div className="form-group" style={{ marginTop: 16 }}>
                            <label className="control-label">固定节点域名 (Fixed Domain)</label>
                            <input
                                type="text"
                                className="settings-input"
                                value={sysConfig.fixed_domain || ''}
                                onChange={(e) => handleSysChange('fixed_domain', e.target.value)}
                                placeholder="https://www.javbus.com"
                            />
                        </div>
                    )}
                </div>
            </div>

            <div className="settings-card" style={{ marginTop: 16 }}>
                <div className="card-body">
                    <div className="policy-row" style={{ marginBottom: 12 }}>
                        <span className="control-label" style={{ margin: 0 }}>DNS 解析</span>
                        <div className={`status-pill ${dnsOn && !dns.active ? 'success' : (dnsOn ? '' : 'error')}`}>
                            {dnsPill}
                        </div>
                    </div>

                    <div className="toggle-control-row">
                        <div>
                            <span className="toggle-label">DNS 解析失败自动切换备用 DNS</span>
                            <span className="toggle-help">系统 DNS 挂掉时，自动改用下面的服务器解析外网域名，不改容器配置、立即生效</span>
                        </div>
                        <label className="settings-switch">
                            <input
                                type="checkbox"
                                checked={dnsOn}
                                onChange={(e) => handleSysChange('dns_fallback_enabled', e.target.checked)}
                            />
                            <span className="switch-slider"></span>
                        </label>
                    </div>

                    <div className="form-group" style={{ marginTop: 12 }}>
                        <label className="control-label">备用 DNS 服务器 (IPv4，逗号分隔)</label>
                        <input
                            type="text"
                            className="settings-input"
                            value={sysConfig.dns_servers || ''}
                            onChange={(e) => handleSysChange('dns_servers', e.target.value)}
                            placeholder="223.5.5.5, 119.29.29.29, 8.8.8.8"
                        />
                        <div className="control-help-text">
                            留空恢复默认。按顺序尝试，成功结果缓存 5 分钟；抓取、qB 反代、封面下载等出网请求都会自动走这条兜底。
                        </div>
                    </div>

                    <div className="form-group" style={{ marginTop: 12 }}>
                        <label className="control-label">qBittorrent 请求超时 (秒)</label>
                        <input
                            type="number"
                            min="5"
                            max="120"
                            step="1"
                            className="settings-input"
                            value={sysConfig.qb_api_timeout_seconds ?? 20}
                            onChange={(e) => handleSysChange('qb_api_timeout_seconds', e.target.value)}
                        />
                        <div className="control-help-text">
                            5~120 秒，默认 20。qB 全量同步一次约 26MB / 6~8 秒，超时太短会让种子整理和磁盘监控每轮报 ReadTimeout。
                        </div>
                    </div>

                    <div className="control-help-text" style={{ marginTop: 8 }}>
                        累计兜底 {dns.fallback_count ?? 0} 次
                        {dns.last_fallback_at ? ` · 最近 ${dns.last_fallback_at}` : ''}
                        {dns.last_server ? ` · 生效 ${dns.last_server}` : ''}
                        {dns.last_error ? ` · 上次失败 ${dns.last_error}` : ''}
                    </div>
                </div>
            </div>
        </div>
    );
}
