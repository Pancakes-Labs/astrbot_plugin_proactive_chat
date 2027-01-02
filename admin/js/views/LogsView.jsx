/**
 * 文件职责：日志中心视图 —— 黄金比例双栏、组件化 Bento 报表卡片与聚合右栏。
 */

(() => {
    const { Typography } = MaterialUI;
    const PREFS_STORAGE_KEY = 'proactive_log_center_prefs_v2';

    const DEFAULT_PREFS = {
        collapseSkips: true,
        includeInfoLogs: false,
        maskOnExport: true,
    };

    function readPrefs() {
        try {
            const raw = localStorage.getItem(PREFS_STORAGE_KEY);
            return raw ? { ...DEFAULT_PREFS, ...JSON.parse(raw) } : { ...DEFAULT_PREFS };
        } catch (e) {
            return { ...DEFAULT_PREFS };
        }
    }

    function writePrefs(prefs) {
        try {
            localStorage.setItem(PREFS_STORAGE_KEY, JSON.stringify(prefs));
        } catch (e) {
            // 隐私模式下忽略写入异常。
        }
    }

    async function copyText(text) {
        if (!text) return false;
        try {
            if (navigator.clipboard && window.isSecureContext) {
                await navigator.clipboard.writeText(text);
                return true;
            }
        } catch (e) {
            // 回退到隐藏文本域。
        }
        try {
            const area = document.createElement('textarea');
            area.value = text;
            area.style.position = 'fixed';
            area.style.opacity = '0';
            document.body.appendChild(area);
            area.select();
            const ok = document.execCommand('copy');
            document.body.removeChild(area);
            return Boolean(ok);
        } catch (e) {
            return false;
        }
    }

    function mergeBySeq(list, incoming, limit) {
        if (!incoming) return list;
        const arr = Array.isArray(incoming) ? incoming : [incoming];
        const map = new Map();
        (list || []).forEach((item) => {
            if (item && item.seq !== undefined) map.set(item.seq, item);
        });
        arr.forEach((item) => {
            if (item && item.seq !== undefined) map.set(item.seq, item);
        });
        return Array.from(map.values())
            .sort((a, b) => a.seq - b.seq)
            .slice(-limit);
    }

    function SessionChip({ card, onFilterSession }) {
        const name = card.session_name || card.session_label || card.session_id || '';
        if (!name) return null;
        return (
            <button
                type="button"
                className="lc-session-chip"
                onClick={(e) => { e.stopPropagation(); onFilterSession(card.session_id || ''); }}
                title={card.session_id ? `点击筛选会话：${card.session_id}` : '点击筛选该会话'}
            >
                <span style={{ opacity: 0.7 }}>💬</span>
                <span>{name}</span>
            </button>
        );
    }

    function SvgIcon({ name }) {
        const paths = {
            chevron: '<path d="m6 9 6 6 6-6"/>',
            copy: '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
            check: '<path d="M20 6 9 17l-5-5"/>',
        };
        return (
            <svg
                className="lc-svg-icon"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.8"
                strokeLinecap="round"
                strokeLinejoin="round"
                aria-hidden="true"
                dangerouslySetInnerHTML={{ __html: paths[name] || paths.chevron }}
            />
        );
    }

    function Collapsible({ open, children }) {
        const innerRef = React.useRef(null);
        React.useEffect(() => {
            if (!innerRef.current) return;
            innerRef.current.inert = !open;
        }, [open]);

        return (
            <div className={`lc-collapse${open ? ' is-open' : ''}`} aria-hidden={!open}>
                <div className="lc-collapse-inner" ref={innerRef}>
                    <div className="lc-collapse-content">{children}</div>
                </div>
            </div>
        );
    }

    function ReportDetail({ model: m, tone, sessionId, onFilterText, onOpenContext, card }) {
        const Domain = window.LogCenterDomain;
        const totalDur = Number(m.totalSec || 0);
        const genPct = totalDur > 0 ? Math.min(100, Math.round((m.genSec / totalDur) * 100)) : 0;
        const delPct = totalDur > 0 ? Math.min(100, Math.max(0, Math.round((m.delivSec / totalDur) * 100))) : 0;
        const durBarUsed = m.genSec > 0 || m.delivSec > 0;

        const contextChips = [];
        if (m.contextLoaded) {
            contextChips.push(m.contextMode);
            contextChips.push(m.historyInjected ? `历史 ${m.historyCount} 条` : `历史 ${m.historyCount} 条（未注入）`);
            if (m.platformRecords > 0) contextChips.push(`流水 ${m.platformInjected}/${m.platformRecords}`);
        }
        m.contextTags.forEach((t) => contextChips.push(t));

        const modelTags = [];
        if (m.fallbackIndex > 0) modelTags.push({ text: `回退 ${m.fallbackIndex} 次`, warn: true });
        else if (m.modelName) modelTags.push({ text: '首选命中', success: true });
        if (m.failuresCount > 0) modelTags.push({ text: `重试 ${m.failuresCount} 次`, warn: true });
        if (m.genModeText && !m.tools.length) modelTags.push({ text: m.genModeText });

        const deliveryTags = [];
        if (m.segmentCount > 0) {
            deliveryTags.push({ text: `送达 ${m.segmentCount} 批`, success: true });
            if (m.textSegmentCount > 1) deliveryTags.push({ text: `文本 ${m.textSegmentCount} 段` });
        } else if (m.outcome === 'send_failed') {
            deliveryTags.push({ text: '未送达平台' });
        }
        m.mediaTags.forEach((t) => deliveryTags.push({ text: t }));
        if (m.viaCoreFallback) deliveryTags.push({ text: '核心 API 兜底' });

        const showErrorCallout = tone === 'error' || (m.outcome === 'sent' && tone === 'warning') || m.reasonDetail;

        return (
            <React.Fragment>
                {m.outcome === 'skipped' ? (
                    <div className="lc-callout is-muted">
                        <span style={{ fontSize: 18 }}>🛡️</span>
                        <div style={{ flex: 1 }}>
                            <div className="lc-callout-title">{m.reasonText || '本轮按策略拦截'}</div>
                            {m.stopStageLabel ? <div className="lc-callout-desc">止步于：{m.stopStageLabel}</div> : null}
                        </div>
                    </div>
                ) : (
                    <div className="lc-bento-row">
                        <div className="lc-bento-cell">
                            <div className="lc-bento-kicker">
                                <span>⏱️ 本轮耗时</span>
                                {m.stopStageLabel ? <span style={{ color: 'var(--md-sys-color-warning)' }}>止步 {m.stopStageLabel}</span> : null}
                            </div>
                            <div className="lc-bento-main">{Domain.formatDuration(totalDur) || '—'}</div>
                            {durBarUsed ? (
                                <React.Fragment>
                                    <div className="lc-dur-bar">
                                        <div className="lc-dur-gen" style={{ width: `${genPct}%` }}></div>
                                        <div className="lc-dur-deliv" style={{ width: `${delPct}%` }}></div>
                                    </div>
                                    <div className="lc-dur-legend">
                                        {m.genSec > 0 ? (
                                            <span className="lc-dur-legend-item">
                                                <i className="lc-dur-swatch" style={{ background: 'var(--md-sys-color-primary)' }}></i>生成 {m.genSec.toFixed(2)}s
                                            </span>
                                        ) : null}
                                        {m.delivSec > 0 ? (
                                            <span className="lc-dur-legend-item">
                                                <i className="lc-dur-swatch" style={{ background: 'var(--md-sys-color-success)' }}></i>投递 {m.delivSec.toFixed(2)}s
                                            </span>
                                        ) : null}
                                    </div>
                                </React.Fragment>
                            ) : null}
                        </div>

                        {m.contextLoaded ? (
                            <div className="lc-bento-cell">
                                <div className="lc-bento-kicker"><span>📚 上下文</span></div>
                                <div className="lc-bento-main" style={{ fontSize: 13 }}>{m.contextMode}</div>
                                <div className="lc-bento-sub">
                                    {contextChips.slice(1).map((chip) => <span key={chip} className="lc-mini-tag">{chip}</span>)}
                                </div>
                            </div>
                        ) : null}

                        <div className="lc-bento-cell">
                            <div className="lc-bento-kicker"><span>📝 提示模板</span></div>
                            <div className="lc-bento-main" style={{ fontSize: 13 }}>{m.templateName || '未进入提示词拼装'}</div>
                            <div className="lc-bento-sub">
                                {m.templateSource ? <span className="lc-mini-tag">{m.templateSource}</span> : null}
                                {m.templateWeight !== null && m.templateWeight !== undefined ? (
                                    <span className="lc-mini-tag">权重 {m.templateWeight}</span>
                                ) : null}
                            </div>
                        </div>
                    </div>
                )}

                {m.outcome !== 'skipped' ? (
                    <div className="lc-detail-grid">
                        <div className="lc-detail-box">
                            <div className="lc-detail-box-title">🤖 模型与生成</div>
                            <div className="lc-kv-line">
                                <span className="lc-kv-name">模型</span>
                                <span className="lc-kv-val">{m.modelName || 'Provider 默认模型'}</span>
                            </div>
                            {m.providerId ? (
                                <div className="lc-kv-line">
                                    <span className="lc-kv-name">Provider</span>
                                    <span className="lc-kv-val" style={{ fontWeight: 500, fontSize: 12 }}>{m.providerId}</span>
                                </div>
                            ) : null}
                            {m.personaText ? (
                                <div className="lc-kv-line">
                                    <span className="lc-kv-name">生效人格</span>
                                    <span className="lc-kv-val">{m.personaText}</span>
                                </div>
                            ) : null}
                            {m.generatedChars > 0 || m.chainComponents > 0 ? (
                                <div className="lc-kv-line">
                                    <span className="lc-kv-name">产出规模</span>
                                    <span className="lc-kv-val">{m.generatedChars} 字 · {m.chainComponents} 个组件</span>
                                </div>
                            ) : null}
                            {modelTags.length > 0 ? (
                                <div className="lc-chips">
                                    {modelTags.map((tag) => (
                                        <span key={tag.text} className={`lc-mini-tag${tag.warn ? ' is-warning' : tag.success ? ' is-success' : ''}`}>{tag.text}</span>
                                    ))}
                                </div>
                            ) : null}
                            {m.tools.length > 0 ? (
                                <div className="lc-tool-flow">
                                    {m.tools.map((tool, idx) => (
                                        <React.Fragment key={`${tool}-${idx}`}>
                                            {idx > 0 ? <span className="lc-tool-arrow">→</span> : null}
                                            <button type="button" className="lc-tool-node" onClick={() => onFilterText(tool)} title="搜索该工具相关记录">
                                                {tool}
                                            </button>
                                        </React.Fragment>
                                    ))}
                                </div>
                            ) : null}
                        </div>

                        {m.outcome !== 'blocked_after_gen' ? (
                            <div className="lc-detail-box">
                                <div className="lc-detail-box-title">📦 投递与触达</div>
                                {deliveryTags.length > 0 ? (
                                    <div className="lc-chips" style={{ marginTop: 0, marginBottom: 8 }}>
                                        {deliveryTags.map((t, idx) => (
                                            <span key={`${t.text}-${idx}`} className={`lc-mini-tag${t.success ? ' is-success' : ''}`}>{t.text}</span>
                                        ))}
                                    </div>
                                ) : (
                                    <div style={{ fontSize: 12, color: 'var(--md-sys-color-on-surface-variant)' }}>未投递</div>
                                )}
                                {m.archiveLabel ? (
                                    <div className="lc-kv-line">
                                        <span className="lc-kv-name">历史存档</span>
                                        <span className={`lc-mini-tag is-${m.archiveTone}`}>{m.archiveLabel}</span>
                                    </div>
                                ) : null}
                                {m.unansweredText ? (
                                    <div className="lc-kv-line">
                                        <span className="lc-kv-name">未回复计数</span>
                                        <span className="lc-kv-val">{m.unansweredText.replace(/^未回复\s*/, '')}</span>
                                    </div>
                                ) : null}
                                {m.nextText ? (
                                    <div className="lc-kv-line">
                                        <span className="lc-kv-name">下一次触发</span>
                                        <span className="lc-kv-val" style={{ fontWeight: 500, fontSize: 12 }}>{m.nextText}</span>
                                    </div>
                                ) : null}
                            </div>
                        ) : null}
                    </div>
                ) : null}

                {m.preview && m.outcome !== 'skipped' ? (
                    <div className={`lc-preview-bubble${m.outcome !== 'sent' ? ' is-draft' : ''}`}>
                        <span className="lc-preview-label">{m.outcome === 'sent' ? '已投递内容' : '已生成但未投递的内容'}</span>
                        {m.preview}
                    </div>
                ) : null}

                {m.outcome !== 'skipped' && (m.outcome === 'blocked_after_gen' || showErrorCallout || m.reasonText) ? (
                    <div className={`lc-callout ${tone === 'error' ? 'is-error' : tone === 'warning' ? 'is-warning' : 'is-muted'}`}>
                        <span style={{ fontSize: 16 }}>{tone === 'error' ? '❗' : '⚠️'}</span>
                        <div style={{ flex: 1 }}>
                            <div className="lc-callout-title">
                                {m.outcome === 'blocked_after_gen' ? '生成结果已安全拦截' : m.outcome === 'sent' ? '收尾环节出现异常' : m.reasonText}
                            </div>
                            {m.outcome === 'blocked_after_gen' && m.reasonText ? (
                                <div className="lc-callout-desc">{m.reasonText}</div>
                            ) : null}
                            {m.reasonDetail && m.reasonDetail !== m.reasonText && !m.reasonText.includes(m.reasonDetail) ? (
                                <div className="lc-callout-desc">{m.reasonDetail}</div>
                            ) : null}
                        </div>
                    </div>
                ) : null}

                <div className="lc-tail-bar">
                    <span style={{ fontSize: 12, color: 'var(--md-sys-color-on-surface-variant)' }}>{card.footer}</span>
                    <span className="lc-tail-spacer"></span>
                    <button
                        type="button"
                        className="lc-text-btn"
                        onClick={(e) => {
                            e.stopPropagation();
                            const endTs = Number(card.ts || 0);
                            onOpenContext({
                                title: `本轮执行日志窗口 · ${card.session_name || card.session_label || ''}`,
                                startTs: endTs - Math.max(Number(m.totalSec || 0), 1) - 20,
                                endTs: endTs + 10,
                                sessionId: sessionId || '',
                            });
                        }}
                    >
                        🔍 前后日志
                    </button>
                </div>
            </React.Fragment>
        );
    }

    function AsciiBannerContent({ rawText }) {
        const lines = String(rawText || '').split('\n');
        // 保留顶框（┌）、字符画主体（含 █ 的行）与底框（└），只剔除铭文分隔线。
        const artRows = lines.filter((line) => line.includes('█'));
        const topFrame = lines.find((line) => line.trimStart().startsWith('┌')) || '';
        const bottomFrame = lines.find((line) => line.trimStart().startsWith('└')) || '';
        const artLines = [topFrame, ...artRows, bottomFrame].filter(Boolean);
        const captions = lines
            .filter((line) => /[\u3000-\u9fff]|Proactive Chat Plugin|Copyright|DBJD-CR/.test(line))
            .map((line) => line.replace(/[│┤├─]/g, '').trim())
            .filter(Boolean);

        return (
            <div className="lc-banner-box">
                <div className="lc-ascii-art-wrap">
                    <pre className="lc-ascii-art">{artLines.join('\n')}</pre>
                </div>
                {captions.length > 0 ? (
                    <div className="lc-banner-captions">
                        {captions.map((c, i) => <span key={`${c}-${i}`} className="lc-banner-caption-pill">{c}</span>)}
                    </div>
                ) : null}
            </div>
        );
    }

    function ReportCard({
        card,
        expanded,
        highlighted,
        copiedKey,
        onToggle,
        onCopy,
        onFilterSession,
        onFilterText,
        onOpenContext,
        cardRef,
    }) {
        const Domain = window.LogCenterDomain;
        const meta = card.meta || {};
        const tone = card.tone || 'primary';
        const isRunReport = card.kind === 'run_report';
        const summaryGroups = Array.isArray(meta.summary_groups) ? meta.summary_groups : null;
        const isAsciiBanner = card.kind === 'banner';
        const isLegacyPanel = !summaryGroups && !isAsciiBanner && Boolean(meta.panel_mode);
        const isMini = card.kind === 'mini_card';
        const model = React.useMemo(() => (isRunReport ? Domain.normalizeReport(card) : null), [card, isRunReport]);
        const miniFields = React.useMemo(() => (isMini ? Domain.normalizeMiniFields(card) : []), [card, isMini]);

        const durText = isRunReport && meta.duration_seconds > 0 ? Domain.formatDuration(meta.duration_seconds) : '';
        const icon = card.icon || (isMini ? '📌' : '🧾');
        const mainTitle = isRunReport ? card.subtitle : isMini ? card.title : card.title;
        const subText = isMini
            ? (miniFields.find((f) => f.label.includes('模板') || f.label.includes('决策档位'))?.value || '')
            : (isRunReport ? '' : card.subtitle);

        const handleCopy = (e) => {
            e.stopPropagation();
            onCopy(card.raw_text || card.footer || card.subtitle, `card-${card.seq}`);
        };

        const badgeClass = isRunReport ? `is-${tone}` : 'is-primary';
        const badgeText = isRunReport
            ? model.triggerLabel
            : isMini ? '决策与抽选'
                : card.kind === 'banner' ? '启动横幅' : '启停汇总';

        return (
            <div ref={cardRef} id={`logs-card-${card.seq}`} className={`card lc-card${expanded ? ' is-open' : ''}${highlighted ? ' is-highlighted' : ''}`}>
                <div
                    className="lc-card-head"
                    role="button"
                    tabIndex={0}
                    onClick={onToggle}
                    onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onToggle(); } }}
                    aria-expanded={expanded}
                >
                    <div className="lc-head-main">
                        <div className={`lc-icon-box is-${tone}`}>{icon}</div>
                        <div className="lc-head-texts">
                            <div className="lc-head-title-line">
                                <span className="lc-head-title">{mainTitle}</span>
                                <span className={`lc-badge ${badgeClass}`}>{badgeText}</span>
                            </div>
                            {subText && subText !== mainTitle ? <div className="lc-head-sub">{subText}</div> : null}
                        </div>
                        <div className="lc-head-right" onClick={(e) => e.stopPropagation()}>
                            {durText ? <span className="lc-duration-pill">{durText}</span> : null}
                            <button
                                type="button"
                                className="lc-icon-btn"
                                onClick={handleCopy}
                                title={copiedKey === `card-${card.seq}` ? '已复制到剪贴板' : '复制报表原文'}
                                aria-label="复制报表原文"
                            >
                                {copiedKey === `card-${card.seq}` ? <SvgIcon name="check" /> : <SvgIcon name="copy" />}
                            </button>
                            <button
                                type="button"
                                className="lc-chevron-btn"
                                onClick={(e) => { e.stopPropagation(); onToggle(); }}
                                aria-expanded={expanded}
                                aria-label={expanded ? '收起详情' : '展开详情'}
                                title={expanded ? '收起详情' : '展开详情'}
                            >
                                <SvgIcon name="chevron" />
                            </button>
                        </div>
                    </div>

                    <div className="lc-head-bottom">
                        <SessionChip card={card} onFilterSession={onFilterSession} />
                        {isRunReport && model.reasonText ? (
                            <span style={{ fontSize: 12, color: tone === 'error' ? 'var(--md-sys-color-error)' : 'var(--md-sys-color-on-surface-variant)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', flex: 1, minWidth: 60 }}>
                                {model.reasonText}
                            </span>
                        ) : null}
                        {!isRunReport && !isMini && card.footer ? (
                            <span style={{ fontSize: 12, color: 'var(--md-sys-color-on-surface-variant)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                {card.footer}
                            </span>
                        ) : null}
                        {isRunReport && !expanded && model.outcome === 'sent' && model.preview ? (
                            <span style={{ fontSize: 12, color: 'var(--md-sys-color-on-surface-variant)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', flex: 1, minWidth: 80 }}>
                                {model.preview}
                            </span>
                        ) : null}
                    </div>
                </div>

                <Collapsible open={expanded}>
                    {summaryGroups ? (
                        <div className="lc-summary-groups">
                            {summaryGroups.map((group, gIdx) => (
                                <div className="lc-summary-group" key={`${group.title}-${gIdx}`}>
                                    <div className="lc-summary-group-title">{group.title}</div>
                                    {group.type === 'status' ? (
                                        <div className="lc-status-table">
                                            {group.rows.map((row, rIdx) => {
                                                const st = String(row.status || '');
                                                const toneCls = st.startsWith('✅') ? 'is-success' : st.startsWith('⚠️') ? 'is-warning' : 'is-muted';
                                                const cleanStatus = st.replace(/^✅\s*|^⚠️\s*|^⚪\s*/, '');
                                                return (
                                                    <div className="lc-status-row" key={`${row.name}-${rIdx}`}>
                                                        <span className="lc-status-name">{row.name}</span>
                                                        <span className={`lc-status-pill ${toneCls}`}>
                                                            <i className="lc-status-dot"></i>
                                                            {cleanStatus}
                                                        </span>
                                                        <span className="lc-status-note" title={row.note}>{row.note || '—'}</span>
                                                    </div>
                                                );
                                            })}
                                        </div>
                                    ) : (
                                        <div className="lc-summary-kv">
                                            {group.rows.map(([k, v], rIdx) => {
                                                const parsed = Domain.splitLabelIcon(k);
                                                const val = String(v || '');
                                                const isWarn = val.includes('⚠️') || val.startsWith('未');
                                                return (
                                                    <div className="lc-summary-kv-row" key={`${k}-${rIdx}`}>
                                                        <span className="lc-summary-kv-key">
                                                            {parsed.icon ? <span className="lc-kv-ico">{parsed.icon}</span> : null}
                                                            {parsed.label}
                                                        </span>
                                                        <span className={`lc-summary-kv-val${isWarn ? ' is-warn' : ''}`}>{val.replace(/^⚠️\s*/, '')}</span>
                                                    </div>
                                                );
                                            })}
                                        </div>
                                    )}
                                </div>
                            ))}
                        </div>
                    ) : isAsciiBanner ? (
                        <AsciiBannerContent rawText={card.raw_text} />
                    ) : isLegacyPanel ? (
                        <div className="lc-ascii-wrap">
                            <pre className="lc-ascii-panel">{card.raw_text}</pre>
                        </div>
                    ) : isMini ? (
                        <div className="lc-mini-grid">
                            {miniFields.map((field, idx) => (
                                <div className="lc-mini-tile" key={`${field.label}-${idx}`}>
                                    <div className="lc-mini-tile-head">
                                        {field.icon ? <span>{field.icon}</span> : null}
                                        <span>{field.label}</span>
                                    </div>
                                    <div className="lc-mini-tile-value">{field.value}</div>
                                </div>
                            ))}
                        </div>
                    ) : model ? (
                        <ReportDetail
                            model={model}
                            tone={tone}
                            sessionId={card.session_id}
                            onFilterText={onFilterText}
                            onOpenContext={onOpenContext}
                            card={card}
                        />
                    ) : null}
                </Collapsible>
            </div>
        );
    }

    function LogEntryCard({ item, timeZone }) {
        const Domain = window.LogCenterDomain;
        return (
            <div className="card lc-card lc-log-row">
                <span className="lc-badge is-primary" style={{ flexShrink: 0, marginTop: 1 }}>INFO</span>
                <div className="lc-log-body">
                    <div className="lc-log-meta">
                        <span>{Domain.formatClock(item.ts, timeZone, true)}</span>
                        {item.meta?.source_file ? <span>· {item.meta.source_file}</span> : null}
                    </div>
                    <div className="lc-log-text">{item.message}</div>
                </div>
            </div>
        );
    }

    function SkipGroupCard({ items, timeZone, expanded, onToggle }) {
        const Domain = window.LogCenterDomain;
        const newest = items[0];
        const oldest = items[items.length - 1];
        return (
            <div className={`card lc-card lc-skip-group${expanded ? ' is-open' : ''}`}>
                <div className="lc-skip-group-btn" role="button" tabIndex={0} onClick={onToggle} onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onToggle(); } }} aria-expanded={expanded}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 12, minWidth: 0 }}>
                        <div className="lc-icon-box is-muted" style={{ width: 32, height: 32, fontSize: 15 }}>⏭️</div>
                        <div style={{ minWidth: 0 }}>
                            <div className="lc-skip-title">连续跳过 {items.length} 轮 · {newest.meta?.reason_text || '相同策略拦截'}</div>
                            <div className="lc-skip-sub">
                                {Domain.formatClock(oldest.ts, timeZone)} ~ {Domain.formatClock(newest.ts, timeZone)} · 最新会话：{newest.session_name || newest.session_label}
                            </div>
                        </div>
                    </div>
                    <span className="lc-chevron-btn" aria-hidden="true"><SvgIcon name="chevron" /></span>
                </div>
                <Collapsible open={expanded}>
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                        {items.map((item) => {
                            const m = Domain.normalizeReport(item);
                            return (
                                <div key={`sg-${item.seq}`} style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, fontSize: 12, padding: '6px 10px', borderRadius: 10, border: '1px solid var(--glass-border)' }}>
                                    <span style={{ fontFamily: 'Consolas, monospace', color: 'var(--md-sys-color-on-surface-variant)' }}>{Domain.formatClock(item.ts, timeZone)}</span>
                                    <span style={{ fontWeight: 600, flex: 1 }}>{item.session_name || item.session_label}</span>
                                    <span style={{ color: 'var(--md-sys-color-on-surface-variant)' }}>{m.nextText}</span>
                                </div>
                            );
                        })}
                    </div>
                </Collapsible>
            </div>
        );
    }

    function AlertItem({ alert, timeZone, relatedCard, copiedKey, onJumpToCard, onCopy, onOpenContext, onFilterSession }) {
        const Domain = window.LogCenterDomain;
        const [showTrace, setShowTrace] = React.useState(false);
        const [expandMsg, setExpandMsg] = React.useState(false);
        const isErr = alert.level === 'ERROR';
        const longMsg = String(alert.message || '').length > 160 || String(alert.message || '').includes('\n');
        const copyId = `alert-${alert.seq}`;

        return (
            <div className={`lc-alert-card ${isErr ? 'is-error' : 'is-warning'}`}>
                <div className="lc-alert-top">
                    <span className={`lc-alert-dot ${isErr ? 'is-error' : 'is-warning'}`}></span>
                    <span className={`lc-alert-level ${isErr ? 'is-error' : 'is-warning'}`}>{isErr ? 'ERROR' : 'WARN'}</span>
                    <span className="lc-alert-time">{Domain.formatClock(alert.ts, timeZone, true)}</span>
                </div>
                <div
                    className={`lc-alert-msg${!expandMsg && longMsg ? ' is-clamped' : ''}`}
                    onClick={() => { if (longMsg) setExpandMsg((v) => !v); }}
                    title={longMsg ? '点击展开/收起完整内容' : undefined}
                >
                    {alert.message}
                </div>

                {alert.traceback ? (
                    <div style={{ marginTop: 6 }}>
                        <button type="button" className="lc-mini-btn" onClick={() => setShowTrace((v) => !v)}>
                            {showTrace ? '收起堆栈' : '异常堆栈'}
                        </button>
                        {showTrace ? <pre className="lc-traceback">{alert.traceback}</pre> : null}
                    </div>
                ) : null}

                <div className="lc-alert-actions">
                    {relatedCard ? (
                        <button type="button" className="lc-mini-btn is-primary" onClick={() => onJumpToCard(relatedCard.seq)}>
                            ↗ 对应报表
                        </button>
                    ) : null}
                    <button
                        type="button"
                        className="lc-mini-btn"
                        onClick={() => onOpenContext({
                            title: `告警前后上下文 · ${Domain.formatClock(alert.ts, timeZone)}`,
                            startTs: Number(alert.ts || 0) - 180,
                            endTs: Number(alert.ts || 0) + 60,
                            sessionId: alert.session_id || '',
                        })}
                    >
                        上下文
                    </button>
                    {alert.session_id ? (
                        <button type="button" className="lc-mini-btn" onClick={() => onFilterSession(alert.session_id)}>同会话</button>
                    ) : null}
                    <button type="button" className="lc-mini-btn" onClick={() => onCopy(alert.message, copyId)}>
                        {copiedKey === copyId ? '已复制' : '复制'}
                    </button>
                </div>
            </div>
        );
    }

    function LogsView({ wsConnected }) {
        const { state, dispatch } = useAppContext();
        const api = useApi();
        const Domain = window.LogCenterDomain;
        const timeZone = state.config?.displayTimezone || 'Asia/Shanghai';
        const nowMs = useNow();

        const [cards, setCards] = React.useState([]);
        const [alerts, setAlerts] = React.useState([]);
        const [logs, setLogs] = React.useState([]);
        const [loading, setLoading] = React.useState(true);
        const [loadError, setLoadError] = React.useState('');

        const [prefs, setPrefs] = React.useState(readPrefs);
        const [kindFilter, setKindFilter] = React.useState('all');
        const [triggerFilter, setTriggerFilter] = React.useState('all');
        const [outcomeFilter, setOutcomeFilter] = React.useState('all');
        const [sessionFilter, setSessionFilter] = React.useState('');
        const [query, setQuery] = React.useState('');
        const [alertLevelFilter, setAlertLevelFilter] = React.useState('all');
        const [showAllAlerts, setShowAllAlerts] = React.useState(false);

        const [followPaused, setFollowPaused] = React.useState(false);
        const [frozenCards, setFrozenCards] = React.useState(null);
        const [frozenLogs, setFrozenLogs] = React.useState(null);
        const [pendingCount, setPendingCount] = React.useState(0);

        const [expandedMap, setExpandedMap] = React.useState({});
        const [groupExpanded, setGroupExpanded] = React.useState({});
        const [highlightedSeq, setHighlightedSeq] = React.useState(null);
        const [copiedKey, setCopiedKey] = React.useState('');

        const [contextModal, setContextModal] = React.useState(null);
        const [contextItems, setContextItems] = React.useState([]);
        const [contextLoading, setContextLoading] = React.useState(false);

        const timelineRef = React.useRef(null);
        const highlightTimerRef = React.useRef(null);
        const copiedTimerRef = React.useRef(null);

        const mergeCardAndAlert = React.useCallback((item) => {
            if (!item || !item.seq) return;
            if (item.entry_type === 'card') {
                setCards((prev) => mergeBySeq(prev, item, 500));
            } else if (item.entry_type === 'log') {
                setLogs((prev) => mergeBySeq(prev, item, 1500));
                if (item.level === 'WARNING' || item.level === 'ERROR') {
                    setAlerts((prev) => mergeBySeq(prev, item, 500));
                }
            }
        }, []);

        React.useEffect(() => {
            const onWsLogEvent = (event) => {
                const detail = event.detail || {};
                if (detail.type === 'log_event') {
                    if (followPaused) setPendingCount((c) => c + 1);
                    mergeCardAndAlert(detail.data);
                } else if (detail.type === 'log_center_cleared') {
                    setCards([]);
                    setAlerts([]);
                    setLogs([]);
                    setPendingCount(0);
                    if (followPaused) {
                        setFrozenCards([]);
                        setFrozenLogs([]);
                    }
                }
            };
            window.addEventListener('proactive:log-ws', onWsLogEvent);
            return () => window.removeEventListener('proactive:log-ws', onWsLogEvent);
        }, [followPaused, mergeCardAndAlert]);

        const loadSnapshot = React.useCallback(async (silent) => {
            if (!silent) setLoading(true);
            try {
                const res = await api.getLogsSnapshot();
                setCards(res.cards || []);
                setAlerts(res.alerts || []);
                setLogs(res.logs || []);
                setLoadError('');
            } catch (e) {
                setLoadError(e && e.message ? e.message : '加载日志失败');
            } finally {
                if (!silent) setLoading(false);
            }
        }, [api]);

        React.useEffect(() => {
            loadSnapshot(false);
            dispatch({ type: 'RESET_LOG_UNREAD' });
        }, [loadSnapshot, dispatch]);

        const prevWsRef = React.useRef(Boolean(wsConnected));
        React.useEffect(() => {
            const prev = prevWsRef.current;
            prevWsRef.current = Boolean(wsConnected);
            if (!prev && wsConnected) loadSnapshot(true);
        }, [wsConnected, loadSnapshot]);

        React.useEffect(() => {
            writePrefs(prefs);
        }, [prefs]);

        React.useEffect(() => () => {
            if (highlightTimerRef.current) clearTimeout(highlightTimerRef.current);
            if (copiedTimerRef.current) clearTimeout(copiedTimerRef.current);
        }, []);

        const filters = React.useMemo(() => ({
            kind: kindFilter,
            trigger: triggerFilter,
            outcome: outcomeFilter,
            sessionId: sessionFilter,
            query,
        }), [kindFilter, triggerFilter, outcomeFilter, sessionFilter, query]);

        const timelineEntries = React.useMemo(() => {
            const activeCards = frozenCards !== null ? frozenCards : cards;
            const activeLogs = frozenLogs !== null ? frozenLogs : logs;
            const filteredCards = Domain.filterCards(activeCards, filters);
            const filteredLogs = prefs.includeInfoLogs ? Domain.filterLogs(activeLogs, filters) : [];
            return Domain.buildTimelineEntries(filteredCards, filteredLogs, {
                collapseSkips: prefs.collapseSkips,
                includeInfoLogs: prefs.includeInfoLogs,
            });
        }, [cards, logs, frozenCards, frozenLogs, filters, prefs.collapseSkips, prefs.includeInfoLogs]);

        const summary = React.useMemo(
            () => Domain.computeSummary(cards, alerts, nowMs),
            [cards, alerts, Math.floor(nowMs / 60000)]
        );

        const visibleAlerts = React.useMemo(() => {
            return Domain.filterAlerts(alerts, alertLevelFilter, query, sessionFilter).slice().reverse();
        }, [alerts, alertLevelFilter, query, sessionFilter]);

        const handleFilterSession = React.useCallback((sid) => {
            setSessionFilter((current) => (sid && current === sid ? '' : sid || ''));
            setKindFilter((k) => (k === 'logs' ? 'all' : k));
        }, []);

        const handleFilterText = React.useCallback((text) => setQuery(text || ''), []);

        const handleCopy = React.useCallback(async (text, key) => {
            const ok = await copyText(text);
            if (window.Toast) {
                if (ok) window.Toast.success('已复制到剪贴板', { title: '日志中心', key: `copy-${key}` });
                else window.Toast.error('复制失败', { title: '日志中心', key: `copy-${key}` });
            }
            if (ok) {
                setCopiedKey(key);
                if (copiedTimerRef.current) clearTimeout(copiedTimerRef.current);
                copiedTimerRef.current = setTimeout(() => setCopiedKey(''), 2000);
            }
        }, []);

        const jumpToCard = React.useCallback((seq) => {
            if (followPaused) handleFollowToggle(false);
            setKindFilter('all');
            setTriggerFilter('all');
            setOutcomeFilter('all');
            setQuery('');
            setExpandedMap((prev) => ({ ...prev, [seq]: true }));

            const attemptScroll = (retries) => {
                const node = document.getElementById(`logs-card-${seq}`);
                if (node) {
                    const container = timelineRef.current;
                    if (container && node.getBoundingClientRect) {
                        const cRect = container.getBoundingClientRect();
                        const nRect = node.getBoundingClientRect();
                        const top = container.scrollTop + (nRect.top - cRect.top) - (cRect.height / 2) + (nRect.height / 2);
                        container.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
                    } else {
                        node.scrollIntoView({ behavior: 'smooth', block: 'center' });
                    }
                    setHighlightedSeq(seq);
                    if (highlightTimerRef.current) clearTimeout(highlightTimerRef.current);
                    highlightTimerRef.current = setTimeout(() => setHighlightedSeq(null), 3000);
                } else if (retries > 0) {
                    setTimeout(() => attemptScroll(retries - 1), 90);
                }
            };
            setTimeout(() => attemptScroll(12), 60);
        }, [followPaused]);

        const openContextModal = React.useCallback(async (params) => {
            setContextModal(params);
            setContextLoading(true);
            setContextItems([]);
            try {
                const res = await api.getLogsContext(params.startTs, params.endTs, params.sessionId || '');
                setContextItems(res.items || []);
            } catch (e) {
                if (window.Toast) window.Toast.error(e && e.message ? e.message : '读取上下文失败', { title: '日志中心' });
            } finally {
                setContextLoading(false);
            }
        }, [api]);

        const handleClear = async () => {
            if (!window.confirm('确定要清空日志中心的全部卡片与告警记录吗？\n（终端日志不受影响）')) return;
            try {
                await api.clearLogs();
                setCards([]);
                setAlerts([]);
                setLogs([]);
                setExpandedMap({});
                if (followPaused) { setFrozenCards([]); setFrozenLogs([]); }
            } catch (e) {
                if (window.Toast) window.Toast.error(e && e.message ? e.message : '清空失败', { title: '日志中心' });
            }
        };

        const handleExport = async () => {
            try {
                await api.downloadLogsExport(prefs.maskOnExport);
                if (window.Toast) window.Toast.success('已开始下载日志文件', { title: '日志导出' });
            } catch (e) {
                if (window.Toast) window.Toast.error(e && e.message ? e.message : '导出失败', { title: '日志导出' });
            }
        };

        const handleFollowToggle = (checked) => {
            setFollowPaused(checked);
            if (checked) {
                setFrozenCards(cards);
                setFrozenLogs(logs);
                setPendingCount(0);
            } else {
                setFrozenCards(null);
                setFrozenLogs(null);
                setPendingCount(0);
                if (timelineRef.current) timelineRef.current.scrollTo({ top: 0, behavior: 'smooth' });
            }
        };

        const resetAllFilters = () => {
            setKindFilter('all');
            setTriggerFilter('all');
            setOutcomeFilter('all');
            setSessionFilter('');
            setQuery('');
        };

        const hasActiveFilters = kindFilter !== 'all' || triggerFilter !== 'all' || outcomeFilter !== 'all' || Boolean(sessionFilter) || Boolean(query.trim());

        const kindOptions = [
            { key: 'all', label: '全部卡片', count: cards.length },
            { key: 'run_report', label: '执行报表', count: cards.filter((c) => c.kind === 'run_report').length },
            { key: 'mini_card', label: '决策小卡', count: cards.filter((c) => c.kind === 'mini_card').length },
            { key: 'lifecycle', label: '启动/停止', count: cards.filter((c) => ['startup', 'stop', 'banner'].includes(c.kind)).length },
        ];

        const sessionOptions = React.useMemo(() => {
            const map = new Map();
            cards.forEach((c) => {
                if (!c.session_id || map.has(c.session_id)) return;
                map.set(c.session_id, c.session_name || c.session_label || c.session_id);
            });
            return Array.from(map.entries()).sort((a, b) => a[1].localeCompare(b[1]));
        }, [cards]);

        // 生成扁平渲染序列；首组「今天」并入面板标题右侧日期，不额外占位，跨天才插入分隔条。
        const todayKey = Domain.formatDayKey(Date.now(), timeZone);
        let lastDayKey = todayKey;
        let firstDayKey = '';
        const renderedItems = timelineEntries.map((entry) => {
            const ts = entry.type === 'skip_group' ? entry.items[0].ts : entry.item.ts;
            const dayKey = Domain.formatDayKey(ts, timeZone);
            if (!firstDayKey) firstDayKey = dayKey;
            const showDay = dayKey !== lastDayKey;
            lastDayKey = dayKey;
            return { entry, ts, showDay, key: entry.type === 'skip_group' ? `grp-${entry.items[0].seq}-${entry.items.length}` : `itm-${entry.item.seq}` };
        });
        const headerDateLabel = firstDayKey === todayKey
            ? `今天 · ${todayKey}`
            : (firstDayKey || '');

        return (
            <div className="logs-view-shell">
                <div className="card logs-toolbar">
                    <div className="logs-toolbar-left">
                        <div className="logs-segmented" role="tablist" aria-label="日志类别">
                            {kindOptions.map((opt) => (
                                <button
                                    key={opt.key}
                                    type="button"
                                    role="tab"
                                    aria-selected={kindFilter === opt.key}
                                    className={`logs-segment-btn${kindFilter === opt.key ? ' is-active' : ''}`}
                                    onClick={() => setKindFilter(opt.key)}
                                >
                                    {opt.label}
                                    {opt.key !== 'all' && opt.count > 0 ? <span className="logs-segment-count">{opt.count}</span> : null}
                                </button>
                            ))}
                        </div>

                        <div className="logs-search-wrap">
                            <span className="logs-search-icon">🔍</span>
                            <input
                                className="logs-search-input"
                                type="text"
                                value={query}
                                onChange={(e) => setQuery(e.target.value)}
                                placeholder="搜索会话、原因、模板或内容..."
                            />
                            {query ? <button type="button" className="logs-search-clear" onClick={() => setQuery('')}>✕</button> : null}
                        </div>
                    </div>

                    <div className="logs-toolbar-right">
                        <select
                            className="logs-select"
                            value={triggerFilter}
                            onChange={(e) => setTriggerFilter(e.target.value)}
                            title="按触发来源筛选"
                        >
                            <option value="all">全部触发来源</option>
                            {Object.entries(Domain.TRIGGER_LABELS).map(([key, label]) => (
                                <option key={key} value={key}>{label}</option>
                            ))}
                        </select>
                        <select
                            className="logs-select"
                            value={sessionFilter}
                            onChange={(e) => setSessionFilter(e.target.value)}
                            style={sessionFilter ? { borderColor: 'rgb(var(--md-primary-rgb) / 0.5)' } : undefined}
                        >
                            <option value="">全部会话</option>
                            {sessionFilter && !sessionOptions.some(([sid]) => sid === sessionFilter) ? (
                                <option value={sessionFilter}>{sessionFilter}</option>
                            ) : null}
                            {sessionOptions.map(([sid, name]) => <option key={sid} value={sid}>{name}</option>)}
                        </select>
                        {hasActiveFilters ? (
                            <button type="button" className="logs-filter-chip" onClick={resetAllFilters}>✕ 重置筛选</button>
                        ) : null}
                    </div>
                </div>

                <div className="logs-golden-grid">
                    <div className="card logs-pane-card">
                        <div className="logs-pane-head">
                            <div className="logs-pane-head-title">
                                <span>🕒 时间轴</span>
                                <span className="logs-segment-count">{renderedItems.length}</span>
                            </div>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 10, fontSize: 12, color: 'var(--md-sys-color-on-surface-variant)' }}>
                                {headerDateLabel ? <span style={{ fontWeight: 600 }}>{headerDateLabel}</span> : null}
                                <span>{wsConnected ? '实时更新中' : '轮询同步中'}</span>
                            </div>
                        </div>
                    <div className="logs-timeline-col" ref={timelineRef}>
                        {followPaused || pendingCount > 0 ? (
                            <div className="logs-pending-banner">
                                <button type="button" className="logs-pending-btn" onClick={() => handleFollowToggle(false)}>
                                    {pendingCount > 0 ? `回到顶部 · 已新到 ${pendingCount} 条` : '恢复实时跟随'}
                                </button>
                            </div>
                        ) : null}

                        {loading ? (
                            <div className="card lc-empty-card">
                                <div className="lc-empty-icon">⏳</div>
                                <Typography variant="h6" sx={{ fontWeight: 700 }}>正在加载日志中心...</Typography>
                            </div>
                        ) : loadError ? (
                            <div className="card lc-empty-card">
                                <div className="lc-empty-icon">⚠️</div>
                                <Typography variant="h6" sx={{ fontWeight: 700 }}>加载失败</Typography>
                                <Typography variant="body2" sx={{ mt: 1 }}>{loadError}</Typography>
                                <button type="button" className="lc-mini-btn is-primary" style={{ marginTop: 14 }} onClick={() => loadSnapshot(false)}>重新加载</button>
                            </div>
                        ) : renderedItems.length === 0 ? (
                            <div className="card lc-empty-card">
                                <div className="lc-empty-icon">🫧</div>
                                <Typography variant="h6" sx={{ fontWeight: 700, mb: 1 }}>
                                    {cards.length === 0 ? '还没有执行卡片' : '没有匹配的记录'}
                                </Typography>
                                <Typography variant="body2">
                                    {cards.length === 0
                                        ? '插件触发主动消息、调度档位决策或启停汇总时，会自动挂上对应卡片。'
                                        : '调整一下筛选条件就能看到其它记录。'}
                                </Typography>
                                {hasActiveFilters ? (
                                    <button type="button" className="lc-mini-btn" style={{ marginTop: 14 }} onClick={resetAllFilters}>清除全部筛选</button>
                                ) : null}
                            </div>
                        ) : (
                            renderedItems.map(({ entry, ts, showDay, key }, idx) => (
                                <React.Fragment key={key}>
                                    {showDay ? (
                                        <div className="logs-day-separator">
                                            <span>{Domain.formatDayLabel(ts, timeZone)}</span>
                                            <span className="logs-day-date">{Domain.formatDayKey(ts, timeZone)}</span>
                                        </div>
                                    ) : null}
                                    <div className={`logs-timeline-item${idx === renderedItems.length - 1 ? ' is-last' : ''}`}>
                                        <div className="logs-timeline-rail">
                                            <span className="logs-timeline-time">{Domain.formatClock(ts, timeZone).slice(0, 5)}</span>
                                        </div>
                                        <div className="logs-timeline-body">
                                            <span className={`logs-timeline-dot is-${entry.type === 'log' ? 'info' : entry.type === 'skip_group' ? 'muted' : (entry.item.tone || 'primary')}`}></span>
                                            {entry.type === 'log' ? (
                                                <LogEntryCard item={entry.item} timeZone={timeZone} />
                                            ) : entry.type === 'skip_group' ? (
                                                <SkipGroupCard
                                                    items={entry.items}
                                                    timeZone={timeZone}
                                                    expanded={Boolean(groupExpanded[key])}
                                                    onToggle={() => setGroupExpanded((prev) => ({ ...prev, [key]: !prev[key] }))}
                                                />
                                            ) : (
                                                <ReportCard
                                                    card={entry.item}
                                                    expanded={Boolean(expandedMap[entry.item.seq])}
                                                    highlighted={highlightedSeq === entry.item.seq}
                                                    copiedKey={copiedKey}
                                                    cardRef={null}
                                                    onToggle={() => setExpandedMap((prev) => ({ ...prev, [entry.item.seq]: !prev[entry.item.seq] }))}
                                                    onCopy={handleCopy}
                                                    onFilterSession={handleFilterSession}
                                                    onFilterText={handleFilterText}
                                                    onOpenContext={openContextModal}
                                                />
                                            )}
                                        </div>
                                    </div>
                                </React.Fragment>
                            ))
                        )}
                    </div>
                    </div>

                    <aside className="logs-aside-col">
                        {/* 1. 运行概览 + 触发来源胶囊矩阵 */}
                        <div className="card logs-aside-card">
                            <div className="logs-aside-head">
                                <div className="logs-aside-title">
                                    <span className="logs-head-icon">📊</span>
                                    运行概览
                                </div>
                                <span className="logs-aside-meta">{summary.scopeLabel} {summary.total} 轮</span>
                            </div>

                            <div className="lc-stat-grid">
                                {[
                                    { key: 'sent', label: '已送达', cls: 'is-success', count: summary.counts.sent },
                                    { key: 'skipped', label: '跳过顺延', cls: '', count: summary.counts.skipped },
                                    { key: 'blocked_after_gen', label: '生成拦截', cls: 'is-warning', count: summary.counts.blocked },
                                    { key: 'send_failed', label: '投递失败', cls: 'is-error', count: summary.counts.failed },
                                ].map((item) => {
                                    const active = outcomeFilter === item.key;
                                    return (
                                        <button
                                            key={item.key}
                                            type="button"
                                            className={`lc-stat-box ${item.cls}${active ? ' is-active' : ''}`}
                                            onClick={() => { setKindFilter('run_report'); setOutcomeFilter(active ? 'all' : item.key); }}
                                            title={`点击${active ? '取消' : ''}筛选「${item.label}」执行报表`}
                                        >
                                            <div className="lc-stat-num">{item.count}</div>
                                            <div className="lc-stat-label">{item.label}</div>
                                        </button>
                                    );
                                })}
                            </div>

                            <div className="lc-progress-track">
                                {summary.total > 0 ? (
                                    <React.Fragment>
                                        <div className="lc-progress-seg is-success" style={{ width: `${(summary.counts.sent / summary.total) * 100}%` }}></div>
                                        <div className="lc-progress-seg is-muted" style={{ width: `${(summary.counts.skipped / summary.total) * 100}%` }}></div>
                                        <div className="lc-progress-seg is-warning" style={{ width: `${(summary.counts.blocked / summary.total) * 100}%` }}></div>
                                        <div className="lc-progress-seg is-error" style={{ width: `${(summary.counts.failed / summary.total) * 100}%` }}></div>
                                    </React.Fragment>
                                ) : null}
                            </div>
                            <div className="lc-progress-caption">
                                <span className="lc-seg-tag is-success"><i></i>已送达 {summary.counts.sent}</span>
                                <span className="lc-seg-tag is-muted"><i></i>跳过 {summary.counts.skipped}</span>
                                {summary.counts.blocked > 0 ? <span className="lc-seg-tag is-warning"><i></i>拦截 {summary.counts.blocked}</span> : null}
                                {summary.counts.failed > 0 ? <span className="lc-seg-tag is-error"><i></i>失败 {summary.counts.failed}</span> : null}
                                <span style={{ marginLeft: 'auto', fontFamily: 'Consolas, monospace' }}>
                                    {summary.deliveryRate !== null ? `${summary.deliveryRate}%` : '—'}
                                </span>
                            </div>
                            {summary.avgDuration > 0 ? (
                                <div style={{ fontSize: 11.5, color: 'var(--md-sys-color-on-surface-variant)', marginBottom: 4 }}>
                                    平均耗时 {Domain.formatDuration(summary.avgDuration)} · 送达率按触发轮次统计
                                </div>
                            ) : null}

                            {summary.triggerBreakdown.length > 0 ? (
                                <React.Fragment>
                                    <div className="lc-sub-divider"></div>
                                    <div className="lc-pill-group-title">触发来源</div>
                                    <div className="lc-filter-pills">
                                        {summary.triggerBreakdown.map(([trig, count]) => {
                                            const active = triggerFilter === trig;
                                            return (
                                                <button
                                                    key={trig}
                                                    type="button"
                                                    className={`lc-filter-pill${active ? ' is-active' : ''}`}
                                                    onClick={() => { setKindFilter('all'); setTriggerFilter(active ? 'all' : trig); }}
                                                >
                                                    <span>{Domain.triggerLabel(trig)}</span>
                                                    <span className="lc-filter-pill-count">{count}</span>
                                                </button>
                                            );
                                        })}
                                    </div>
                                </React.Fragment>
                            ) : null}
                        </div>

                        {/* 2. 告警收集 */}
                        <div className="card logs-aside-card">
                            <div className="logs-aside-head" style={{ marginBottom: 10 }}>
                                <div className="logs-aside-title">
                                    <span className="logs-head-icon">⚠️</span>
                                    告警与错误
                                </div>
                                {summary.alertCounts.lastHour > 0 ? (
                                    <span className="lc-mini-tag is-warning">近 1h 新增 {summary.alertCounts.lastHour}</span>
                                ) : null}
                            </div>

                            <div className="lc-alert-toolbar">
                                {[
                                    { key: 'all', label: '全部' },
                                    { key: 'ERROR', label: `错误 ${summary.alertCounts.error}` },
                                    { key: 'WARNING', label: `警告 ${summary.alertCounts.warning}` },
                                ].map((opt) => (
                                    <button
                                        key={opt.key}
                                        type="button"
                                        className={`lc-mini-btn${alertLevelFilter === opt.key ? ' is-primary' : ''}`}
                                        onClick={() => setAlertLevelFilter(opt.key)}
                                    >
                                        {opt.label}
                                    </button>
                                ))}
                                {summary.alertCounts.lastHour === 0 && alerts.length > 0 ? (
                                    <span style={{ marginLeft: 'auto', fontSize: 11, color: 'var(--md-sys-color-success)', fontWeight: 600 }}>近 1 小时平稳</span>
                                ) : null}
                            </div>

                            {visibleAlerts.length === 0 ? (
                                <div style={{ padding: '22px 8px', textAlign: 'center', fontSize: 13, color: 'var(--md-sys-color-on-surface-variant)' }}>
                                    🫧 暂无 WARNING / ERROR 记录
                                </div>
                            ) : (
                                <>
                                    <div className="lc-alert-list">
                                        {visibleAlerts.slice(0, showAllAlerts ? 40 : 5).map((alert) => (
                                            <AlertItem
                                                key={`al-${alert.seq}`}
                                                alert={alert}
                                                timeZone={timeZone}
                                                relatedCard={Domain.findRelatedReport(alert, cards)}
                                                copiedKey={copiedKey}
                                                onJumpToCard={jumpToCard}
                                                onCopy={handleCopy}
                                                onOpenContext={openContextModal}
                                                onFilterSession={handleFilterSession}
                                            />
                                        ))}
                                    </div>
                                    {visibleAlerts.length > 5 ? (
                                        <button
                                            type="button"
                                            className="lc-mini-btn"
                                            style={{ width: '100%', marginTop: 10 }}
                                            onClick={() => setShowAllAlerts((v) => !v)}
                                        >
                                            {showAllAlerts ? '收起更多告警' : `展开剩余 ${Math.min(visibleAlerts.length - 5, 35)} 条`}
                                        </button>
                                    ) : null}
                                </>
                            )}
                        </div>

                        {/* 3. 会话与模型速览（合并精简卡） */}
                        <div className="card logs-aside-card">
                            <div className="logs-aside-head">
                                <div className="logs-aside-title">
                                    <span className="logs-head-icon">💬</span>
                                    会话活跃榜
                                </div>
                                {sessionFilter ? (
                                    <button type="button" className="lc-text-btn" onClick={() => setSessionFilter('')}>清除筛选</button>
                                ) : null}
                            </div>

                            {summary.topSessions.length === 0 ? (
                                <div style={{ fontSize: 12.5, color: 'var(--md-sys-color-on-surface-variant)' }}>有触发后自动统计各会话表现。</div>
                            ) : (
                                <div className="lc-session-list">
                                    {summary.topSessions.map((row) => {
                                        const maxTotal = summary.topSessions[0].total || 1;
                                        const active = sessionFilter === row.session_id;
                                        return (
                                            <button
                                                key={row.session_id || row.name}
                                                type="button"
                                                className={`lc-session-row${active ? ' is-active' : ''}`}
                                                onClick={() => handleFilterSession(row.session_id)}
                                            >
                                                <div className="lc-session-row-top">
                                                    <span className="lc-session-row-name" title={row.session_id}>{row.name}</span>
                                                    <span className="lc-session-row-nums">✅ {row.sent} / 共 {row.total}</span>
                                                </div>
                                                <div className="lc-session-mini-bar">
                                                    <div style={{ width: `${Math.round((row.total / maxTotal) * 100)}%` }}></div>
                                                </div>
                                            </button>
                                        );
                                    })}
                                </div>
                            )}

                            {(summary.topModels.length > 0 || summary.llmFailureTotal > 0 || summary.archiveWarn > 0) ? (
                                <React.Fragment>
                                    <div className="lc-sub-divider"></div>
                                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
                                        {summary.topModels.map(([name]) => (
                                            <button key={name} type="button" className="lc-filter-pill" onClick={() => { resetAllFilters(); setQuery(name); }} title="点击搜索该模型记录">
                                                🧠 {name}
                                            </button>
                                        ))}
                                        {summary.llmFailureTotal > 0 ? <span className="lc-mini-tag is-warning">模型失败 {summary.llmFailureTotal}</span> : null}
                                        {summary.archiveWarn > 0 ? <span className="lc-mini-tag is-warning">存档异常 {summary.archiveWarn}</span> : null}
                                    </div>
                                </React.Fragment>
                            ) : null}
                        </div>

                        {/* 4. 偏好与数据管理 */}
                        <div className="card logs-aside-card">
                            <div className="logs-aside-head" style={{ marginBottom: 10 }}>
                                <div className="logs-aside-title">
                                    <span className="logs-head-icon">⚙️</span>
                                    偏好与管理
                                </div>
                            </div>

                            <div className="lc-switch-list">
                                <label className="lc-switch-row">
                                    <span>
                                        折叠连续同类跳过
                                        <span className="lc-switch-desc">连续 ≥3 轮相同拦截原因自动合并</span>
                                    </span>
                                    <input type="checkbox" checked={prefs.collapseSkips} onChange={(e) => setPrefs((p) => ({ ...p, collapseSkips: e.target.checked }))} />
                                </label>
                                <label className="lc-switch-row">
                                    <span>
                                        混入 INFO 流水日志
                                        <span className="lc-switch-desc">在时间轴穿插插件普通运行日志</span>
                                    </span>
                                    <input type="checkbox" checked={prefs.includeInfoLogs} onChange={(e) => setPrefs((p) => ({ ...p, includeInfoLogs: e.target.checked }))} />
                                </label>
                                <label className="lc-switch-row">
                                    <span>
                                        暂停实时跟随
                                        <span className="lc-switch-desc">冻结左侧阅读位置，右侧汇总照常更新</span>
                                    </span>
                                    <input type="checkbox" checked={followPaused} onChange={(e) => handleFollowToggle(e.target.checked)} />
                                </label>
                                <label className="lc-switch-row">
                                    <span>
                                        导出时脱敏会话 ID
                                        <span className="lc-switch-desc">隐藏群号 / QQ 号，保留会话备注</span>
                                    </span>
                                    <input type="checkbox" checked={prefs.maskOnExport} onChange={(e) => setPrefs((p) => ({ ...p, maskOnExport: e.target.checked }))} />
                                </label>
                            </div>

                            <div className="lc-btn-row">
                                <button type="button" className="lc-mini-btn" onClick={() => {
                                    const next = {};
                                    Domain.filterCards(cards, filters).forEach((c) => { next[c.seq] = true; });
                                    setExpandedMap(next);
                                }}>全部展开</button>
                                <button type="button" className="lc-mini-btn" onClick={() => setExpandedMap({})}>全部收起</button>
                                <button type="button" className="lc-mini-btn" onClick={handleExport}>导出日志</button>
                                <button type="button" className="lc-mini-btn is-danger" style={{ marginLeft: 'auto' }} onClick={handleClear}>清空</button>
                            </div>
                            <div className="lc-foot-note">自动保存在数据目录 logs/ · 插件重载后保留</div>
                        </div>
                    </aside>
                </div>

                {contextModal ? (
                    <div className="logs-modal-mask" onClick={(e) => { if (e.target === e.currentTarget) setContextModal(null); }}>
                        <div className="card logs-modal" role="dialog" aria-modal="true">
                            <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12, marginBottom: 14 }}>
                                <div>
                                    <Typography variant="h6" sx={{ fontWeight: 800 }}>{contextModal.title}</Typography>
                                    <Typography variant="caption" sx={{ color: 'text.secondary' }}>共 {contextItems.length} 条相关日志与卡片</Typography>
                                </div>
                                <div style={{ display: 'flex', gap: 8 }}>
                                    <button
                                        type="button"
                                        className="lc-mini-btn"
                                        onClick={() => {
                                            const text = contextItems.map((it) => {
                                                const clock = Domain.formatClock(it.ts, timeZone, true);
                                                return it.entry_type === 'card'
                                                    ? `[${clock}] [卡片] ${it.subtitle} (${it.session_name || ''})`
                                                    : `[${clock}] [${it.level}] ${it.message}`;
                                            }).join('\n');
                                            handleCopy(text, 'context-modal');
                                        }}
                                    >复制窗口日志</button>
                                    <button type="button" className="lc-icon-btn" onClick={() => setContextModal(null)}>✕</button>
                                </div>
                            </div>
                            <div className="lc-modal-body">
                                {contextLoading ? (
                                    <div style={{ padding: 28, textAlign: 'center' }}>正在检索...</div>
                                ) : contextItems.length === 0 ? (
                                    <div style={{ padding: 28, textAlign: 'center', color: 'var(--md-sys-color-on-surface-variant)' }}>该时间窗口内暂无日志</div>
                                ) : contextItems.map((item) => (
                                    <div key={`ctx-${item.seq}`} className={`lc-context-item${item.entry_type === 'card' ? ' is-card' : ''}`}>
                                        <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 11, color: 'var(--md-sys-color-on-surface-variant)', fontFamily: 'Consolas, monospace', marginBottom: 4 }}>
                                            <span>{Domain.formatClock(item.ts, timeZone, true)}</span>
                                            {item.entry_type === 'card' ? (
                                                <React.Fragment>
                                                    <span className="lc-badge is-primary">卡片 · {item.subtitle}</span>
                                                    <button type="button" className="lc-text-btn" onClick={() => { setContextModal(null); jumpToCard(item.seq); }}>跳转卡片 ↗</button>
                                                </React.Fragment>
                                            ) : (
                                                <span className={`lc-alert-level ${item.level === 'ERROR' ? 'is-error' : item.level === 'WARNING' ? 'is-warning' : ''}`}>{item.level}</span>
                                            )}
                                        </div>
                                        <div style={{ fontSize: 12.5, lineHeight: 1.55, wordBreak: 'break-word', whiteSpace: 'pre-wrap' }}>
                                            {item.entry_type === 'card' ? (item.footer || '') : item.message}
                                        </div>
                                    </div>
                                ))}
                            </div>
                        </div>
                    </div>
                ) : null}
            </div>
        );
    }

    window.LogsView = LogsView;
})();
