/**
 * 文件职责：API 客户端常量，集中维护后端接口路径与调用方式。
 *
 * HttpUtil 本身是全局单例，引用天然稳定，因此这里直接导出一个冻结对象，
 * 不再用大量 useCallback + 依赖数组去维持引用稳定性。
 */

(function () {
    const HttpUtil = window.HttpUtil;

    // 运维接口要求自定义头：后端据此拒绝跨站页面发起的重启/重载请求。
    const OPS_HEADERS = { 'X-Requested-With': 'AstrBotProactiveChatConsole' };

    const ApiClient = Object.freeze({
        getStatus: () => HttpUtil.get('/api/status'),
        getConfig: () => HttpUtil.get('/api/config'),
        getConfigSchema: () => HttpUtil.get('/api/config-schema'),
        // 人格列表与 AstrBot 人格库同源，用于 select_persona 特殊控件。
        getPersonas: () => HttpUtil.get('/api/personas'),
        // 服务提供商与模型清单，用于 select_provider / select_model / select_providers 控件。
        getProviders: () => HttpUtil.get('/api/providers'),
        // 全局配置保存接口，传入完整 payload 由后端按分组白名单更新。
        updateConfig: (payload) => HttpUtil.post('/api/config', payload),

        // 会话列表用于会话差异配置页与主应用首载。
        listSessions: () => HttpUtil.get('/api/session-config/sessions'),
        // 会话 ID 可能包含特殊字符，路径参数必须先 encodeURIComponent。
        getSessionConfig: (session) => HttpUtil.get(`/api/session-config/${encodeURIComponent(session)}`),
        // 预览该会话最终生效的人格与来源。
        getSessionPersona: (session) => HttpUtil.get(`/api/persona-preview/${encodeURIComponent(session)}`),
        // 同一接口同时支持 override 与 effective 两种保存模式，由 payload.mode 区分。
        updateSessionConfig: (session, payload) => HttpUtil.post(`/api/session-config/${encodeURIComponent(session)}`, payload),
        resetSessionConfig: (session) => HttpUtil.del(`/api/session-config/${encodeURIComponent(session)}`),

        listJobs: () => HttpUtil.get('/api/jobs'),
        listMarkdownFiles: () => HttpUtil.get('/api/markdown-files'),
        getMarkdownFile: (path) => HttpUtil.get(`/api/markdown-files/${encodeURIComponent(path)}`),
        getNotifications: () => HttpUtil.get('/api/notifications'),
        readNotification: (id) => HttpUtil.post('/api/notifications/read', { id }),
        readAllNotifications: () => HttpUtil.post('/api/notifications/read-all', {}),
        refreshNotifications: () => HttpUtil.post('/api/notifications/refresh', {}),
        // 计时器控制：finish 只结束倒计时并转入调度任务，reset 按配置重新计时。
        // timer_kind 走 query 参数，空值由后端自行探测类型。
        finishTimer: (session, timerKind) => HttpUtil.post(
            `/api/timers/${encodeURIComponent(session)}/finish${timerKind ? `?timer_kind=${encodeURIComponent(timerKind)}` : ''}`,
            {},
        ),
        triggerGroupIndependent: (session) => HttpUtil.post(
            `/api/timers/${encodeURIComponent(session)}/group-independent/trigger`,
            {},
        ),
        rescheduleGroupIndependent: (session) => HttpUtil.post(
            `/api/timers/${encodeURIComponent(session)}/group-independent/reschedule`,
            {},
        ),
        resetTimer: (session, timerKind) => HttpUtil.post(
            `/api/timers/${encodeURIComponent(session)}/reset${timerKind ? `?timer_kind=${encodeURIComponent(timerKind)}` : ''}`,
            {},
        ),
        // 运维快捷操作：重载插件与重启 AstrBot，等价于对应的聊天指令。
        // 必须带自定义头：后端据此拒绝跨站页面发起的运维请求。
        reloadPlugin: () => HttpUtil.post('/api/plugin/reload', {}, OPS_HEADERS),
        restartAstrbot: () => HttpUtil.post('/api/astrbot/restart', {}, OPS_HEADERS),
        // “立即触发”接口无参，body 传空对象保持请求格式统一。
        triggerJob: (session) => HttpUtil.post(`/api/jobs/${encodeURIComponent(session)}/trigger`, {}),
        cancelJob: (session) => HttpUtil.del(`/api/jobs/${encodeURIComponent(session)}`),
        rescheduleJob: (session) => HttpUtil.post(`/api/jobs/${encodeURIComponent(session)}/reschedule`, {}),
        // 只重抽本轮提示词模板，不影响排期时间、计时器与未回复计数。
        resampleJobPrompt: (session) => HttpUtil.post(`/api/jobs/${encodeURIComponent(session)}/prompt/resample`, {}),

        // 提示词管理专用接口：与配置页的模板编辑互不影响，走独立路径。
        listPrompts: () => HttpUtil.get('/api/prompts'),
        updatePrompts: (templates) => HttpUtil.put('/api/prompts', { templates }),
        // 保存频率配置组时连同模板与当前配置组一起提交。
        updatePromptProfiles: (payload) => HttpUtil.put('/api/prompts', payload),
        previewPrompt: (payload) => HttpUtil.post('/api/prompts/preview', payload),
        simulatePrompts: (payload) => HttpUtil.post('/api/prompts/simulate', payload),
        exportPrompts: () => HttpUtil.get('/api/prompts/export'),
        importPrompts: (payload) => HttpUtil.post('/api/prompts/import', payload),
        resetPrompts: () => HttpUtil.post('/api/prompts/reset', {}),

        // 日志中心接口
        getLogsSnapshot: () => HttpUtil.get('/api/logs'),
        getLogsContext: (startTs, endTs, sessionId) => {
            const params = new URLSearchParams({ start_ts: String(startTs), end_ts: String(endTs) });
            if (sessionId) params.set('session_id', sessionId);
            return HttpUtil.get(`/api/logs/context?${params.toString()}`);
        },
        clearLogs: () => HttpUtil.del('/api/logs'),
        downloadLogsExport: async (desensitize) => {
            const url = `/api/logs/export${desensitize ? '?desensitize=true' : ''}`;
            const res = await fetch(url, {
                method: 'GET',
                headers: window.AuthUtil.withAuthHeaders({}),
            });
            if (!res.ok) throw new Error('导出日志失败');
            const blob = await res.blob();
            const blobUrl = URL.createObjectURL(blob);
            const link = document.createElement('a');
            link.href = blobUrl;
            link.download = `proactive-chat-logs-${Date.now()}.ndjson`;
            document.body.appendChild(link);
            link.click();
            document.body.removeChild(link);
            setTimeout(() => URL.revokeObjectURL(blobUrl), 5000);
            return true;
        },
    });

    // 兼容旧调用点：useApi() 直接返回同一个冻结对象，不再创建 Hook 内部状态。
    function useApi() {
        return ApiClient;
    }

    window.ApiClient = ApiClient;
    window.useApi = useApi;
})();
