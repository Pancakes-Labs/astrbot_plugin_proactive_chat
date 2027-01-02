/**
 * 文件职责：日志中心纯函数领域层，负责数据归一、筛选、聚合统计与告警关联。
 * 将后端卡片字段（含新版结构化 ui 与旧版 sections 兜底）转换为前端视图模型。
 */

(function () {
    const TRIGGER_LABELS = {
        schedule: '定时任务',
        group_idle: '群聊沉默判定',
        auto_trigger: '启动后检测',
        group_independent: '群独立计时器',
        manual: '手动触发',
    };

    const KIND_GROUPS = {
        lifecycle: ['startup', 'stop', 'banner'],
    };

    function tsMs(ts) {
        const num = Number(ts || 0);
        return num < 1000000000000 ? num * 1000 : num;
    }

    function getParts(value, timeZone) {
        if (window.getZonedDateParts) {
            return window.getZonedDateParts(value, timeZone || 'Asia/Shanghai', {
                includeYear: true,
                includeSeconds: true,
            });
        }
        const d = new Date(value);
        return {
            year: String(d.getFullYear()),
            month: String(d.getMonth() + 1).padStart(2, '0'),
            day: String(d.getDate()).padStart(2, '0'),
            hour: String(d.getHours()).padStart(2, '0'),
            minute: String(d.getMinutes()).padStart(2, '0'),
            second: String(d.getSeconds()).padStart(2, '0'),
        };
    }

    function formatClock(ts, timeZone, withMs) {
        const p = getParts(tsMs(ts), timeZone);
        if (!p) return '--:--:--';
        let base = `${p.hour}:${p.minute}:${p.second}`;
        if (withMs) {
            const ms = Math.floor(tsMs(ts) % 1000);
            base += `.${String(ms).padStart(3, '0')}`;
        }
        return base;
    }

    function formatDayKey(ts, timeZone) {
        const p = getParts(tsMs(ts), timeZone);
        return `${p.year}-${p.month}-${p.day}`;
    }

    function formatDayLabel(ts, timeZone) {
        const key = formatDayKey(ts, timeZone);
        const today = formatDayKey(Date.now(), timeZone);
        const yesterday = formatDayKey(Date.now() - 86400000, timeZone);
        if (key === today) return '今天';
        if (key === yesterday) return '昨天';
        return `${Number(key.slice(5, 7))} 月 ${Number(key.slice(8, 10))} 日`;
    }

    function formatDuration(seconds) {
        const s = Number(seconds);
        if (!Number.isFinite(s) || s <= 0) return '';
        if (s < 10) return `${s.toFixed(2)}s`;
        if (s < 60) return `${s.toFixed(1)}s`;
        const m = Math.floor(s / 60);
        return `${m}m ${Math.round(s - m * 60)}s`;
    }

    function triggerLabel(trigger) {
        return TRIGGER_LABELS[trigger] || '主动触发';
    }

    // 把 "📋 会话" 拆成 { icon: "📋", label: "会话" }，方便前端分槽渲染。
    function splitLabelIcon(text) {
        const raw = String(text || '').trim();
        const match = raw.match(/^(\p{Extended_Pictographic}[\uFE0F\u20E3]?)\s*(.*)$/u);
        if (match) {
            return { icon: match[1], label: match[2] || raw };
        }
        return { icon: '', label: raw };
    }

    // 从 sections 兜底解析结构化字段（兼容升级前持久化在磁盘上的旧卡片）。
    function sectionsToMap(card) {
        const map = {};
        (card.sections || []).forEach((sec) => {
            (sec.rows || []).forEach((row) => {
                const clean = splitLabelIcon(row[0]).label;
                map[clean] = String(row[1] ?? '');
            });
        });
        return map;
    }

    function cleanNextText(text) {
        return String(text || '').replace(/^⚠️\s*/, '').trim();
    }

    function normalizeReport(card) {
        const meta = card.meta || {};
        const ui = meta.ui || null;
        const kv = ui ? null : sectionsToMap(card);
        const pick = (key, fallback) => (kv && kv[key] !== undefined ? kv[key] : fallback);

        const totalSec = Number(meta.duration_seconds || 0);
        let genSec = 0;
        let delivSec = 0;
        if (ui) {
            genSec = Number(ui.gen_seconds || 0);
            delivSec = Number(ui.deliver_seconds || 0);
        }

        let nextText = '';
        if (ui) nextText = ui.next_text;
        else if (kv) nextText = kv['下一次触发'] || kv['后续调度'] || '';
        nextText = cleanNextText(nextText).replace(/\s*\(APScheduler\)\s*$/, '');

        let preview = '';
        if (ui) preview = ui.preview || '';
        else if (kv) preview = kv['内容预览'] || '';

        const rawReason = ui ? ui.reason_text : (meta.reason_text || (kv && (kv['跳过原因'] || kv['拦截原因'])) || '');
        const reasonText = typeof rawReason === 'string' ? rawReason : '';

        // 工具轨迹：优先结构化数组，旧数据按箭头拆分。
        let tools = [];
        if (ui && Array.isArray(ui.tool_names)) tools = ui.tool_names;
        else if (kv && kv['工具轨迹']) tools = kv['工具轨迹'].split('→').map((s) => s.trim()).filter(Boolean);

        // 媒体摘要转为标签数组（按分隔点拆开成独立 chips）。
        const mediaSummary = ui ? ui.media_summary || '' : (kv?.['媒体/语音'] || '');
        const mediaTags = mediaSummary
            ? mediaSummary.split('·').map((s) => s.trim()).filter((s) => s && s !== '降级 0' && s !== '剥离 0')
            : [];

        const archiveStatus = ui ? (ui.archive_status || '') : (meta.archive_status || '');
        let archiveLabel = '';
        let archiveTone = 'muted';
        if (archiveStatus === 'verified') { archiveLabel = '历史已存档'; archiveTone = 'success'; }
        else if (archiveStatus === 'unverified') { archiveLabel = '存档未校验'; archiveTone = 'warning'; }
        else if (archiveStatus === 'failed') { archiveLabel = '存档失败'; archiveTone = 'error'; }
        else if (ui && ui.archive_text && !archiveLabel) { archiveLabel = ui.archive_text.replace(/^✅\s*|^⚠️\s*/, '').split('（')[0]; }

        let unansweredText = '';
        if (ui) {
            if (ui.unanswered_independent_reset) unansweredText = '未回复已归零';
            else if (ui.unanswered_before !== null && ui.unanswered_current !== null && ui.unanswered_before !== undefined && ui.unanswered_current !== undefined) {
                unansweredText = ui.unanswered_before !== ui.unanswered_current
                    ? `未回复 ${ui.unanswered_before} → ${ui.unanswered_current}`
                    : `未回复 ${ui.unanswered_current}`;
            }
        } else if (kv && kv['未回复计数']) {
            unansweredText = `未回复 ${kv['未回复计数'].replace(' 次', '')}`;
        }

        return {
            outcome: meta.outcome || '',
            trigger: meta.trigger || 'schedule',
            triggerLabel: triggerLabel(meta.trigger || 'schedule'),
            totalSec,
            genSec,
            delivSec,
            stopStageLabel: ui ? (ui.stop_stage_label || '') : '',
            reasonText: String(reasonText || ''),
            reasonDetail: ui ? (ui.reason_detail || '') : '',
            personaText: ui ? (ui.persona_text || '') : (kv?.['生效人格'] || ''),
            contextLoaded: ui ? Boolean(ui.context_loaded) : Boolean(kv?.['上下文']),
            contextMode: ui ? (ui.context_mode || '默认') : '',
            historyCount: ui ? Number(ui.history_count || 0) : 0,
            historyInjected: ui ? Boolean(ui.history_injected) : true,
            platformInjected: ui ? Number(ui.platform_injected || 0) : 0,
            platformRecords: ui ? Number(ui.platform_records || 0) : 0,
            contextTags: ui && Array.isArray(ui.context_tags) ? ui.context_tags : [],
            templateName: ui ? (ui.template_name || '') : (meta.template_name || ''),
            templateSource: ui ? (ui.template_source || '') : (meta.template_source || ''),
            templateWeight: ui ? ui.template_weight : null,
            modelName: ui ? (ui.model_name || '') : (meta.model_name || ''),
            providerId: ui ? (ui.provider_id || '') : '',
            fallbackIndex: ui ? Number(ui.fallback_index || 0) : Number(meta.fallback_index || 0),
            failuresCount: ui ? Number(ui.failures_count || 0) : Number(meta.failures_count || 0),
            genModeText: ui ? (ui.gen_mode_text || '') : (kv?.['生成方式'] || ''),
            tools,
            generatedChars: ui ? Number(ui.generated_chars || 0) : 0,
            chainComponents: ui ? Number(ui.chain_components || 0) : 0,
            segmentCount: ui ? Number(ui.segment_count || 0) : 0,
            textSegmentCount: ui ? Number(ui.text_segment_count || 0) : 0,
            mediaTags,
            viaCoreFallback: ui ? Boolean(ui.via_core_fallback) : false,
            preview,
            archiveLabel,
            archiveTone,
            unansweredText,
            nextText,
        };
    }

    function normalizeMiniFields(card) {
        const fields = Array.isArray(card.meta?.fields) ? card.meta.fields : null;
        const source = fields || (card.sections && card.sections[0] ? card.sections[0].rows.map(([k, v]) => ({ key: k, value: v })) : []);
        return source.map((item) => {
            const key = item.key || item[0] || '';
            const value = item.value !== undefined ? item.value : item[1];
            const parsed = splitLabelIcon(key);
            return { icon: parsed.icon, label: parsed.label, value: String(value || '') };
        });
    }

    function matchKindGroup(card, kindFilter) {
        if (!kindFilter || kindFilter === 'all') return true;
        if (kindFilter === 'logs') return card.entry_type === 'log';
        if (card.entry_type !== 'card') return false;
        const kinds = KIND_GROUPS[kindFilter];
        if (kinds) return kinds.includes(card.kind);
        return card.kind === kindFilter;
    }

    function matchQuery(card, query) {
        const q = String(query || '').trim().toLowerCase();
        if (!q) return true;
        const parts = [
            card.title,
            card.subtitle,
            card.session_label,
            card.session_name,
            card.session_id,
            card.footer,
            card.message,
            card.meta?.reason_text,
            card.meta?.model_name,
            card.meta?.template_name,
        ];
        (card.sections || []).forEach((sec) => {
            (sec.rows || []).forEach((row) => {
                parts.push(row[0], row[1]);
            });
        });
        return parts.some((p) => String(p || '').toLowerCase().includes(q));
    }

    function filterCards(cards, filters) {
        return (cards || []).filter((card) => {
            if (filters.kind === 'logs') return false; // 普通日志由日志流单独过滤
            if (!matchKindGroup(card, filters.kind)) return false;
            if (filters.sessionId && card.session_id !== filters.sessionId) return false;
            if (filters.trigger && filters.trigger !== 'all') {
                if (card.kind !== 'run_report' || String(card.meta?.trigger || '') !== filters.trigger) return false;
            }
            if (filters.outcome && filters.outcome !== 'all') {
                if (card.meta?.outcome !== filters.outcome) return false;
            }
            return matchQuery(card, filters.query);
        });
    }

    function filterLogs(logs, filters) {
        return (logs || []).filter((item) => {
            if (item.level !== 'INFO') return false;
            if (filters.sessionId && item.session_id && item.session_id !== filters.sessionId) return false;
            if (filters.trigger && filters.trigger !== 'all') return false;
            return matchQuery(item, filters.query);
        });
    }

    function filterAlerts(alerts, levelFilter, query, sessionId) {
        return (alerts || []).filter((item) => {
            if (levelFilter === 'ERROR' && item.level !== 'ERROR') return false;
            if (levelFilter === 'WARNING' && item.level !== 'WARNING') return false;
            if (sessionId && item.session_id && item.session_id !== sessionId) return false;
            return matchQuery(item, query);
        });
    }

    function buildTimelineEntries(cards, logs, options) {
        const opts = options || {};
        const all = [];
        (cards || []).forEach((c) => all.push(c));
        if (opts.includeInfoLogs) (logs || []).forEach((l) => all.push(l));
        all.sort((a, b) => (b.ts - a.ts) || (b.seq - a.seq));

        if (!opts.collapseSkips) {
            return all.map((item) => ({ type: item.entry_type === 'log' ? 'log' : 'card', item }));
        }

        const entries = [];
        let run = [];
        const flushRun = () => {
            if (run.length === 0) return;
            if (run.length >= 3) entries.push({ type: 'skip_group', items: run.slice() });
            else run.forEach((c) => entries.push({ type: 'card', item: c }));
            run = [];
        };

        all.forEach((item) => {
            const isSkipped = item.kind === 'run_report' && item.meta?.outcome === 'skipped';
            if (isSkipped) {
                const code = item.meta?.outcome_code || 'unknown';
                if (run.length > 0 && run[0].meta?.outcome_code !== code) flushRun();
                run.push(item);
            } else {
                flushRun();
                entries.push({ type: item.entry_type === 'log' ? 'log' : 'card', item });
            }
        });
        flushRun();
        return entries;
    }

    function computeSummary(cards, alerts, nowMs) {
        const now = Number(nowMs || Date.now());
        const d = new Date(now);
        const dayStartMs = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();

        const reports = (cards || []).filter((c) => c.kind === 'run_report');
        const todayReports = reports.filter((c) => tsMs(c.ts) >= dayStartMs);
        const baseReports = todayReports.length > 0 ? todayReports : reports;
        const scopeLabel = todayReports.length > 0 ? '今日' : '最近';

        const counts = { sent: 0, skipped: 0, blocked: 0, failed: 0, deferred: 0 };
        let durationSum = 0;
        let durationCount = 0;
        let fallbackTotal = 0;
        let llmFailureTotal = 0;
        let archiveWarn = 0;
        const sessionMap = {};
        const triggerMap = {};
        const modelMap = {};
        const templateMap = {};

        baseReports.forEach((c) => {
            const meta = c.meta || {};
            const outcome = meta.outcome || 'error';
            if (outcome === 'sent') counts.sent += 1;
            else if (outcome === 'skipped') {
                counts.skipped += 1;
                if (meta.outcome_code === 'deferred') counts.deferred += 1;
            } else if (outcome === 'blocked_after_gen') counts.blocked += 1;
            else counts.failed += 1;

            if (meta.duration_seconds > 0) {
                durationSum += Number(meta.duration_seconds);
                durationCount += 1;
            }
            fallbackTotal += Number(meta.fallback_index || 0);
            llmFailureTotal += Number(meta.failures_count || 0);
            if (['unverified', 'failed'].includes(meta.archive_status)) archiveWarn += 1;

            triggerMap[meta.trigger || 'schedule'] = (triggerMap[meta.trigger || 'schedule'] || 0) + 1;
            if (meta.model_name) modelMap[meta.model_name] = (modelMap[meta.model_name] || 0) + 1;
            if (meta.template_name) templateMap[meta.template_name] = (templateMap[meta.template_name] || 0) + 1;
        });

        reports.forEach((c) => {
            const key = c.session_id || c.session_label || '未知会话';
            if (!sessionMap[key]) {
                sessionMap[key] = {
                    session_id: c.session_id || '',
                    name: c.session_name || c.session_label || key,
                    total: 0,
                    sent: 0,
                    failed: 0,
                    lastTs: 0,
                };
            }
            const row = sessionMap[key];
            row.total += 1;
            if (c.meta?.outcome === 'sent') row.sent += 1;
            if (c.meta?.outcome === 'send_failed' || c.meta?.outcome === 'error') row.failed += 1;
            row.lastTs = Math.max(row.lastTs, tsMs(c.ts));
        });

        const total = baseReports.length;
        const errorAlerts = (alerts || []).filter((a) => a.level === 'ERROR');
        const warnAlerts = (alerts || []).filter((a) => a.level === 'WARNING');
        const recentHourAlerts = (alerts || []).filter((a) => tsMs(a.ts) >= now - 3600000);

        return {
            scopeLabel,
            total,
            counts,
            deliveryRate: total > 0 ? Math.round((counts.sent / total) * 100) : null,
            avgDuration: durationCount > 0 ? durationSum / durationCount : 0,
            fallbackTotal,
            llmFailureTotal,
            archiveWarn,
            triggerBreakdown: Object.entries(triggerMap).sort((a, b) => b[1] - a[1]),
            modelCount: Object.keys(modelMap).length,
            topModels: Object.entries(modelMap).sort((a, b) => b[1] - a[1]).slice(0, 2),
            topTemplates: Object.entries(templateMap).sort((a, b) => b[1] - a[1]).slice(0, 2),
            topSessions: Object.values(sessionMap)
                .sort((a, b) => b.total - a.total || b.lastTs - a.lastTs)
                .slice(0, 4),
            alertCounts: {
                error: errorAlerts.length,
                warning: warnAlerts.length,
                lastHour: recentHourAlerts.length,
            },
        };
    }

    function findRelatedReport(alert, cards) {
        const candidates = (cards || []).filter((c) => c.kind === 'run_report');
        if (!candidates.length) return null;
        const alertMs = tsMs(alert.ts);
        let best = null;
        let bestScore = Infinity;
        candidates.forEach((c) => {
            const startMs = tsMs(c.ts) - (Number(c.meta?.duration_seconds || 0) * 1000) - 5000;
            const endMs = tsMs(c.ts) + 15000;
            if (alertMs < startMs || alertMs > endMs) return;
            if (alert.session_id && c.session_id && alert.session_id !== c.session_id) return;
            let score = Math.abs(tsMs(c.ts) - alertMs);
            if (c.session_name && String(alert.message || '').includes(c.session_name)) score -= 60000;
            if (score < bestScore) {
                bestScore = score;
                best = c;
            }
        });
        return best;
    }

    if (typeof getZonedDateParts === 'function' && !window.getZonedDateParts) {
        window.getZonedDateParts = getZonedDateParts;
    }

    window.LogCenterDomain = Object.freeze({
        TRIGGER_LABELS,
        formatClock,
        formatDayKey,
        formatDayLabel,
        formatDuration,
        triggerLabel,
        splitLabelIcon,
        normalizeReport,
        normalizeMiniFields,
        matchKindGroup,
        matchQuery,
        filterCards,
        filterLogs,
        filterAlerts,
        buildTimelineEntries,
        computeSummary,
        findRelatedReport,
    });
})();
