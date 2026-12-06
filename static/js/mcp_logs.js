/* [역할] MCP 로그 조회(커서 페이징)·월간 도구 호출 사용량·정리 화면 동작.
 * [의존성] /api/admin/mcp/audit/{summary,events,usage,purge}, data-csrf, 네이티브 dialog, 공용 카드·표 클래스.
 * [영향] 모든 값은 textContent 로만 넣는다. 정리 요청은 확인 후 한 번만 보내며, 응답 유실 시 자동 재전송하지 않고
 *        같은 request_id 로 다시 확인할 수 있게 유지한다. 허브 장애는 "수집 불가"로만 표시한다. */
(function () {
    'use strict';
    const root = document.getElementById('mcp-logs');
    if (!root) return;
    const $ = id => document.getElementById(id);
    const reasons = { timeout: '응답 시간 초과', connect: '허브 연결 실패', status: '허브 오류 응답', format: '응답 형식 오류', config: '연동 설정 없음' };
    const CARD = 'bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-4 shadow-sm';
    const CELL = 'py-2 px-4 align-top break-all';
    let cursor = null, pendingPurge = null, busy = false;
    let summaryCards = [], usageCard = null;

    async function call(path, body) {
        const options = { credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' } };
        if (body !== undefined) { options.method = 'POST'; options.headers['Content-Type'] = 'application/json'; options.headers['X-CSRFToken'] = root.dataset.csrf; options.body = JSON.stringify(body); }
        try {
            const response = await fetch(path, options);
            const value = await response.json().catch(() => ({}));
            return { ok: response.ok && value.success === true, value };
        } catch (_) {
            return { ok: false, value: { reason: 'connect' } };
        }
    }

    // 최고 권한 관리자 화면에만 있는 계정 필터. 일반 관리자는 서버가 본인 범위로 강제하므로 보내지 않는다.
    function account() { const select = $('mcp-account'); return select ? select.value : ''; }
    function scoped(params) { if (account()) params.set('owner_sub', account()); return params; }
    function unavailable(value) { return '수집 불가 · ' + (reasons[value.reason] || '알 수 없는 오류'); }
    function count(value) { return typeof value === 'number' ? value.toLocaleString() : '—'; }
    function time(epoch) { return typeof epoch === 'number' ? new Date(epoch * 1000).toLocaleString() : '—'; }

    function cell(row, text) { const td = document.createElement('td'); td.className = CELL; td.textContent = text == null ? '' : String(text); row.append(td); }

    function renderCards() {
        const box = $('mcp-summary');
        box.replaceChildren(...summaryCards.concat(usageCard ? [usageCard] : []).map(([label, value, note]) => {
            const card = document.createElement('div'); card.className = CARD;
            const head = document.createElement('div'); head.className = 'text-xs text-slate-500 dark:text-slate-400'; head.textContent = label;
            const body = document.createElement('div'); body.className = 'mt-1 text-lg font-semibold text-slate-900 dark:text-slate-100';
            body.textContent = value == null ? '—' : String(value);
            card.append(head, body);
            if (note) { const extra = document.createElement('div'); extra.className = 'mt-1 text-xs text-slate-500 dark:text-slate-400'; extra.textContent = note; card.append(extra); }
            return card;
        }));
    }

    async function loadSummary() {
        const params = scoped(new URLSearchParams());
        const { ok, value } = await call('/api/admin/mcp/audit/summary' + (params.toString() ? '?' + params : ''));
        summaryCards = ok ? [['기록 수', count(value.data.count)], ['가장 오래된 기록', time(value.data.oldest)], ['가장 최근 기록', time(value.data.newest)]]
                          : [['상태', unavailable(value)]];
        renderCards();
    }

    // 월 선택: 현재 KST 월부터 최근 12개월. 값은 서버가 다시 검증한다(YYYY-MM).
    function fillMonths() {
        const select = $('mcp-month');
        const parts = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit' }).formatToParts(new Date());
        let year = Number(parts.find(p => p.type === 'year').value), month = Number(parts.find(p => p.type === 'month').value);
        for (let i = 0; i < 12; i++) {
            const value = year + '-' + String(month).padStart(2, '0');
            const option = document.createElement('option'); option.value = value; option.textContent = i === 0 ? value + ' (이번 달)' : value;
            select.append(option);
            month -= 1; if (month === 0) { month = 12; year -= 1; }
        }
    }

    function topTools(entry) {
        const tools = Array.isArray(entry.by_tool) ? entry.by_tool.slice() : [];
        tools.sort((a, b) => (b.calls || 0) - (a.calls || 0));
        return tools.slice(0, 3).map(t => String(t.tool) + ' (' + count(t.calls) + ')').join(', ') || '—';
    }

    async function loadUsage() {
        const month = $('mcp-month').value;
        const params = scoped(new URLSearchParams({ month }));
        const { ok, value } = await call('/api/admin/mcp/audit/usage?' + params);
        const section = $('mcp-usage-section');
        const label = (month === $('mcp-month').options[0]?.value ? '이번 달' : month) + ' 도구 호출';
        if (!ok || typeof value.data !== 'object' || value.data === null) {
            usageCard = [label, unavailable(value)];
            if (section) section.hidden = true;
            renderCards();
            return;
        }
        const data = value.data;
        usageCard = [label, count(data.total_calls), data.tracking_since ? '집계 시작 ' + data.tracking_since + ' · ' + (data.timezone || 'Asia/Seoul') : null];
        renderCards();
        if (!section) return;
        // 최고 권한 관리자가 '전체'를 볼 때만 계정별 표를 보여 준다.
        section.hidden = Boolean(account());
        const body = $('mcp-usage').tBodies[0]; body.replaceChildren();
        if (section.hidden) return;
        const accounts = Array.isArray(data.accounts) ? data.accounts : [];
        for (const entry of accounts) {
            const row = document.createElement('tr');
            cell(row, entry.login_id || entry.owner_sub);
            cell(row, count(entry.tool_calls));
            cell(row, count(entry.succeeded) + ' / ' + count(entry.failed) + ' / ' + count(entry.unknown));
            cell(row, topTools(entry));
            body.append(row);
        }
        if (!accounts.length) { const row = document.createElement('tr'); cell(row, '이 달의 도구 호출이 없습니다.'); row.firstChild.colSpan = 4; body.append(row); }
    }

    async function loadEvents(reset) {
        if (reset) { cursor = null; $('mcp-events').tBodies[0].replaceChildren(); }
        const params = scoped(new URLSearchParams({ limit: '50' }));
        if (cursor) params.set('cursor', cursor);
        if ($('mcp-kind').value) params.set('kind', $('mcp-kind').value);
        const { ok, value } = await call('/api/admin/mcp/audit/events?' + params);
        if (!ok) { $('mcp-status').textContent = unavailable(value); $('mcp-more').hidden = true; return; }
        for (const event of value.data.events || []) {
            const row = document.createElement('tr');
            for (const text of [time(event.ts), event.kind, event.client, event.device_name || event.device_id, event.tool, event.summary, event.exit_code, event.source_ip]) cell(row, text);
            $('mcp-events').tBodies[0].append(row);
        }
        cursor = value.data.next_cursor || null;
        $('mcp-more').hidden = !cursor;
        $('mcp-status').textContent = $('mcp-events').tBodies[0].rows.length ? '' : '기록이 없습니다.';
    }

    function confirmPurge() {
        return new Promise(resolve => {
            const dialog = $('mcp-dialog'); dialog.returnValue = '';
            dialog.addEventListener('close', () => resolve(dialog.returnValue === 'accept'), { once: true });
            dialog.showModal();
        });
    }

    async function purge() {
        if (busy) return;
        if (!pendingPurge && !await confirmPurge()) return;
        // 응답이 유실된 이전 요청이 있으면 같은 request_id 로만 다시 확인한다(허브가 멱등 처리).
        // 정리 범위(계정)는 요청을 만들 때 고정한다. 재확인은 같은 request_id·범위로만 보낸다.
        if (!pendingPurge) {
            pendingPurge = { request_id: crypto.randomUUID(), before: null, all: true };
            if (account()) pendingPurge.owner_sub = account();
        }
        busy = true; $('mcp-purge').disabled = true;
        try {
            const { ok, value } = await call('/api/admin/mcp/audit/purge', pendingPurge);
            if (ok) { pendingPurge = null; $('mcp-status').textContent = '정리 완료 · ' + (value.data.deleted ?? 0) + '건 삭제'; await Promise.all([loadSummary(), loadEvents(true)]); }
            else $('mcp-status').textContent = (value.message === '수집 불가' ? unavailable(value) : value.message || '정리 실패') + ' · 같은 버튼으로 결과를 다시 확인할 수 있습니다.';
        } catch (_) {
            $('mcp-status').textContent = '응답을 확인하지 못했습니다. 같은 버튼으로 결과를 다시 확인할 수 있습니다(새 요청을 만들지 않음).';
        } finally { busy = false; $('mcp-purge').disabled = false; }
    }

    function reloadAll() { loadSummary(); loadUsage(); loadEvents(true); }

    fillMonths();
    $('mcp-reload').addEventListener('click', reloadAll);
    $('mcp-kind').addEventListener('change', () => loadEvents(true));
    $('mcp-month').addEventListener('change', loadUsage);
    if ($('mcp-account')) $('mcp-account').addEventListener('change', reloadAll);
    $('mcp-more').addEventListener('click', () => loadEvents(false));
    $('mcp-purge').addEventListener('click', purge);
    reloadAll();
})();
