/* [역할] MCP 로그 조회(커서 페이징)·전체 정리 화면 동작.
 * [의존성] /api/admin/mcp/audit/{summary,events,purge}, data-csrf, 네이티브 dialog.
 * [영향] 모든 값은 textContent 로만 넣는다. 정리 요청은 확인 후 한 번만 보내며, 응답 유실 시 자동 재전송하지 않고
 *        같은 request_id 로 다시 확인할 수 있게 유지한다. 허브 장애는 "수집 불가"로만 표시한다. */
(function () {
    'use strict';
    const root = document.getElementById('mcp-logs');
    if (!root) return;
    const $ = id => document.getElementById(id);
    const reasons = { timeout: '응답 시간 초과', connect: '허브 연결 실패', status: '허브 오류 응답', format: '응답 형식 오류', config: '연동 설정 없음' };
    let cursor = null, pendingPurge = null, busy = false;

    async function call(path, body) {
        const options = { credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' } };
        if (body !== undefined) { options.method = 'POST'; options.headers['Content-Type'] = 'application/json'; options.headers['X-CSRFToken'] = root.dataset.csrf; options.body = JSON.stringify(body); }
        const response = await fetch(path, options);
        const value = await response.json().catch(() => ({}));
        return { ok: response.ok && value.success === true, value };
    }

    // 최고 권한 관리자 화면에만 있는 계정 필터. 일반 관리자는 서버가 본인 범위로 강제하므로 보내지 않는다.
    function account() { const select = $('mcp-account'); return select ? select.value : ''; }

    function unavailable(value) { return '수집 불가 · ' + (reasons[value.reason] || '알 수 없는 오류'); }

    function cell(row, text) { const td = document.createElement('td'); td.className = 'p-2 align-top break-all'; td.textContent = text == null ? '' : String(text); row.append(td); }

    async function loadSummary() {
        const box = $('mcp-summary'); box.replaceChildren();
        const scope = account();
        const { ok, value } = await call('/api/admin/mcp/audit/summary' + (scope ? '?' + new URLSearchParams({ owner_sub: scope }) : ''));
        const items = ok ? [['기록 수', value.data.count], ['가장 오래된 기록', time(value.data.oldest)], ['가장 최근 기록', time(value.data.newest)]] : [['상태', unavailable(value)]];
        for (const [label, text] of items) {
            const card = document.createElement('div'); card.className = 'border rounded p-3';
            const head = document.createElement('div'); head.className = 'text-xs text-slate-500'; head.textContent = label;
            const body = document.createElement('div'); body.className = 'font-semibold'; body.textContent = text == null ? '—' : String(text);
            card.append(head, body); box.append(card);
        }
    }

    function time(epoch) { return typeof epoch === 'number' ? new Date(epoch * 1000).toLocaleString() : '—'; }

    async function loadEvents(reset) {
        if (reset) { cursor = null; $('mcp-events').tBodies[0].replaceChildren(); }
        const params = new URLSearchParams({ limit: '50' });
        if (cursor) params.set('cursor', cursor);
        if ($('mcp-kind').value) params.set('kind', $('mcp-kind').value);
        if (account()) params.set('owner_sub', account());
        const { ok, value } = await call('/api/admin/mcp/audit/events?' + params);
        if (!ok) { $('mcp-status').textContent = unavailable(value); $('mcp-more').hidden = true; return; }
        for (const event of value.data.events || []) {
            const row = document.createElement('tr'); row.className = 'border-t';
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

    $('mcp-reload').addEventListener('click', () => { loadSummary(); loadEvents(true); });
    $('mcp-kind').addEventListener('change', () => loadEvents(true));
    if ($('mcp-account')) $('mcp-account').addEventListener('change', () => { loadSummary(); loadEvents(true); });
    $('mcp-more').addEventListener('click', () => loadEvents(false));
    $('mcp-purge').addEventListener('click', purge);
    loadSummary(); loadEvents(true);
})();
