/* [MINI-COMMENT: ASSISTANT.PROVIDERS.CLIENT]
 * [EN rev.6]
 * [Role] Edits connections through Overview / Connection settings / Served models tabs: display fields save
 * immediately, route changes become a pending change with steps and cancel, and served models are compact rows.
 * [Dependencies] Same-origin CSRF/revision APIs, existing global loading, owner-bound probe reads and safe DOM.
 * [Impact] Separates ACK/refresh/unknown outcomes, never resends a POST, and never cancels shared generation.
 */
(function () {
    'use strict';
    const root = document.getElementById('ai-providers-admin');
    if (!root) return;
    const $ = id => document.getElementById(id), form = $('provider-form'), displayForm = $('provider-display-form');
    const changeLabels = { new: '새 연결', base_url: 'API 기본 주소', adapter: '연결 종류', resource_group: '물리 자원 그룹', api_key: 'API 키', trust: '서버 인증서 검증', enabled: '신규 요청 허용' };
    let activeTab = 'overview';
    const reasoningLevels = ['off', 'low', 'medium', 'high', 'xhigh', 'max'];
    const controls = $('provider-controls'), dialog = $('provider-dialog');
    const disabledBefore = new Map();
    const probeStorage = 'eqmgmt.ai.admin.probe.v1';
    let state = null, current = null, selectedId = null, disposed = false, probeTimer = null;
    let busy = false, dirty = false, pending = null, probeJob = null, probeClientKey = null;
    let dialogTail = Promise.resolve();
    const notice = text => { $('provider-notice').textContent = text || ''; };

    /** [Role] Reports transport uncertainty separately from a definite validation/permission rejection. */
    async function api(path, data) {
        let response, value;
        const controller = new AbortController(), requestTimer = setTimeout(() => controller.abort(), 30000);
        try {
            response = await fetch(path, { method: data === undefined ? 'GET' : 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
                signal: controller.signal,
                headers: data === undefined ? {} : { 'Content-Type': 'application/json', 'X-CSRFToken': root.dataset.csrf },
                body: data === undefined ? undefined : JSON.stringify(data) });
            value = await response.json();
        } catch (_) {
            const error = Error(data === undefined ? '상태를 조회하지 못했습니다. 연결을 확인해 주세요.' : '요청 응답을 확인하지 못했습니다. 서버에 반영되었을 수 있습니다.');
            error.uncertain = data !== undefined; throw error;
        } finally {
            clearTimeout(requestTimer);
        }
        if (!response.ok || value.success !== true) {
            const error = Error(value.message || '연결 관리 요청을 완료하지 못했습니다.');
            error.status = response.status; error.uncertain = data !== undefined && response.status >= 500; throw error;
        }
        return value;
    }

    /** [Role] Captures stable IDs so focus can return even after the affected form was rendered again. */
    function focusTarget(element = document.activeElement) {
        return element && { id: element.id, key: element.dataset && element.dataset.focusKey,
            form: element.form && element.form.id, name: element.name };
    }

    /** [Role] Restores focus to a surviving equivalent control or the current connection heading. */
    function restoreFocus(target) {
        if (disposed || dialog.open) return;
        const candidate = target && (target.id && $(target.id) || target.key && [...root.querySelectorAll('[data-focus-key]')].find(node => node.dataset.focusKey === target.key) ||
            target.form && target.name && $(target.form) && $(target.form).elements.namedItem(target.name));
        const element = candidate && !candidate.disabled && !candidate.closest('[hidden],[inert]') ? candidate : $('provider-heading');
        if (element) element.focus({ preventScroll: true });
    }

    /** [MINI-COMMENT: ASSISTANT.PROVIDERS.CLIENT.DIALOG]
     * [EN rev.3]
     * [Role] Serializes text-only native dialogs and restores stable focus atomically with submit/Escape closure.
     * [Dependencies] A labeled dialog outside the locked controls and the browser top layer.
     * [Impact] Closure restores focus once; a prior queued close event cannot resolve the next still-open dialog.
     */
    function resultDialog(title, message, options = {}) {
        const next = dialogTail.then(() => new Promise(resolve => {
            if (disposed) { resolve(false); return; }
            const returnTo = options.focus || focusTarget();
            $('provider-dialog-title').textContent = title; $('provider-dialog-message').textContent = message;
            const accept = $('provider-dialog-accept'), cancel = $('provider-dialog-cancel');
            accept.textContent = options.accept || '확인'; cancel.textContent = options.cancel || '취소'; cancel.hidden = !options.confirm;
            dialog.returnValue = '';
            let finished = false;
            const closed = () => {
                if (finished || dialog.open) return;
                finished = true;
                dialog.removeEventListener('close', closed);
                dialog.removeEventListener('submit', submitted);
                dialog.removeEventListener('cancel', cancelled);
                restoreFocus(returnTo);
                resolve(dialog.returnValue === 'accept');
            };
            // Native method=dialog clears open before its queued close event. Close in the
            // initiating event so focus is restored before another handler observes closure.
            const closeWithValue = value => { dialog.close(value); closed(); };
            const submitted = event => { event.preventDefault(); closeWithValue(event.submitter ? event.submitter.value : 'cancel'); };
            const cancelled = event => { event.preventDefault(); closeWithValue('cancel'); };
            dialog.addEventListener('close', closed);
            dialog.addEventListener('submit', submitted);
            dialog.addEventListener('cancel', cancelled);
            dialog.showModal();
            (options.danger ? cancel : accept).focus();
        }));
        dialogTail = next.catch(() => false);
        return next;
    }

    /** [Role] Locks all form/selection actions during a short request while preserving intrinsic disabled states. */
    function setBusy(value, message = '') {
        busy = value; root.setAttribute('aria-busy', String(value));
        if (value) {
            controls.querySelectorAll('input,select,textarea,button').forEach(node => {
                if (!disabledBefore.has(node)) disabledBefore.set(node, node.disabled);
                node.disabled = true;
            });
            controls.inert = true;
            $('provider-busy-status').textContent = message;
            window.showGlobalLoading(message);
        } else {
            controls.inert = false;
            for (const [node, disabled] of disabledBefore) if (node.isConnected) node.disabled = disabled;
            disabledBefore.clear(); $('provider-busy-status').textContent = '';
            window.hideGlobalLoading(); applyRestrictions();
        }
    }

    /** [Role] Keeps unresolved writes from being accidentally repeated and prevents a second tracked probe. */
    function applyRestrictions() {
        $('provider-default').disabled = busy || Boolean(pending) || !state;
        $('provider-reconcile').hidden = !pending; $('provider-dismiss-pending').hidden = !pending;
        $('provider-reconcile').disabled = busy; $('provider-dismiss-pending').disabled = busy;
        controls.querySelectorAll('[data-mutation]').forEach(node => {
            if (!busy) node.disabled = !state || Boolean(pending) || node.dataset.intrinsicDisabled === 'true' || node.dataset.probe === 'true' && Boolean(probeJob || probeClientKey);
        });
        $('provider-reload').disabled = busy || Boolean(pending);
        $('provider-new').disabled = busy || !state || Boolean(pending);
        $('provider-list').querySelectorAll('button').forEach(node => { node.disabled = busy || Boolean(pending); });
    }

    /** [Role] Marks fixed controls for request locking without overriding known unsupported settings. */
    function mutationControl(node, disabled = false) {
        node.dataset.mutation = 'true'; node.dataset.intrinsicDisabled = String(disabled); node.disabled = disabled; return node;
    }

    /** [Role] Creates bounded labeled controls using text nodes, never model-provided HTML. */
    function field(container, label, type, value) {
        const wrapper = document.createElement('label'); wrapper.append(document.createTextNode(label));
        const input = document.createElement('input'); input.type = type;
        if (type === 'checkbox') { input.checked = Boolean(value); wrapper.className = 'provider-check'; } else input.value = value;
        wrapper.append(input); container.append(wrapper); return input;
    }

    /** [Role] Loads a safe snapshot only after a read succeeds; failed reads preserve all displayed lists and inputs. */
    async function load() {
        const fresh = await api('/api/admin/ai/providers');
        state = fresh; render(); return fresh;
    }

    /** [Role] Builds one small status chip from fixed text (never server-provided HTML). */
    function badge(text, tone = 'muted') {
        const chip = document.createElement('span'); chip.className = 'provider-badge provider-badge-' + tone; chip.textContent = text; return chip;
    }

    /** [Role] Derives the counts shown in the list, overview and tab labels from the safe admin projection. */
    function summary(provider) {
        const models = provider.models || [];
        const verified = model => model.verified_revision === provider.revision;
        return {
            serving: models.filter(model => model.published && verified(model)).length,
            needsTest: models.filter(model => model.published && !verified(model)).length,
            hidden: models.filter(model => !model.published).length,
            archived: provider.archived_count || 0,
            state: provider.retired ? '폐기' : !provider.revision ? '새 연결 · 적용 전' : provider.enabled ? (provider.last_error ? '목록 확인 실패' : '서비스 중') : '중지',
        };
    }

    /** [Role] Displays safe registry metadata and preserves the selected opaque provider ID. */
    function render() {
        const preference = $('provider-default');
        preference.replaceChildren(new Option('자동', ''));
        for (const item of state.providers) {
            if (!item.revision || item.retired || !item.enabled) continue;
            preference.append(new Option(item.name, item.id));
        }
        if (state.default_provider && ![...preference.options].some(option => option.value === state.default_provider)) {
            const inactive = new Option('사용 중지된 연결 · 자동 선택 중', state.default_provider);
            inactive.disabled = true; preference.append(inactive);
        }
        preference.value = state.default_provider || '';
        $('provider-encryption').textContent = state.encryption_configured ? '독립 암호화 키 설정됨' : 'API 키 저장 전 서버의 독립 암호화 키 설정 필요';
        $('provider-list').replaceChildren();
        for (const provider of state.providers) {
            const info = summary(provider);
            const button = document.createElement('button'); button.type = 'button'; button.className = 'provider-list-item';
            const name = document.createElement('strong'); name.textContent = provider.name; button.append(name);
            const chips = document.createElement('span'); chips.className = 'provider-chips';
            chips.append(badge(info.state, provider.retired || provider.last_error ? 'bad' : provider.enabled && provider.revision ? 'ok' : 'muted'));
            if (state.default_provider === provider.id) chips.append(badge('기본 프로바이더', 'info'));
            if (!provider.retired && provider.revision) chips.append(badge('제공 ' + info.serving, 'ok'));
            if (!provider.retired && info.needsTest) chips.append(badge('시험 필요 ' + info.needsTest, 'warn'));
            if (provider.candidate) chips.append(badge('변경 적용 대기', 'warn'));
            button.append(chips);
            button.dataset.providerId = provider.id; button.dataset.focusKey = 'connection:' + provider.id;
            button.setAttribute('aria-current', String(provider.id === selectedId));
            button.addEventListener('click', () => switchEditor(provider)); $('provider-list').append(button);
        }
        edit(selectedId ? state.providers.find(provider => provider.id === selectedId) : null);
        if (busy) setBusy(true, $('provider-busy-status').textContent); else applyRestrictions();
    }

    /** [Role] Shows one tab panel; a new connection has only the settings tab. */
    function setTab(name) {
        activeTab = name;
        for (const tab of $('provider-tabs').querySelectorAll('[role=tab]')) {
            const selected = tab.dataset.tab === name;
            tab.setAttribute('aria-selected', String(selected)); tab.tabIndex = selected ? 0 : -1;
            $(tab.getAttribute('aria-controls')).hidden = !selected;
        }
    }
    $('provider-tabs').addEventListener('click', event => { const tab = event.target.closest('[role=tab]'); if (tab && !tab.disabled) setTab(tab.dataset.tab); });
    $('provider-tabs').addEventListener('keydown', event => {
        if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
        const tabs = [...$('provider-tabs').querySelectorAll('[role=tab]:not(:disabled)')], index = tabs.findIndex(tab => tab.dataset.tab === activeTab);
        const next = tabs[(index + (event.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length]; setTab(next.dataset.tab); next.focus();
    });

    /** [Role] Confirms before discarding unsaved settings; a modal or active request blocks selection races. */
    async function switchEditor(provider) {
        if (busy || pending || dialog.open) return;
        if (dirty && !await resultDialog('입력 변경 폐기', '저장하지 않은 입력을 폐기하고 다른 연결을 열까요?', { confirm: true, danger: true, accept: '입력 폐기' })) return;
        if (!provider) activeTab = 'settings'; else if (!current) activeTab = 'overview';
        edit(provider); applyRestrictions();
    }

    /** [Role] Opens one connection without reading credentials. Display fields come from the active row; route fields
     * show the pending change when one exists, because that is what a further route save would replace. */
    function edit(provider) {
        current = provider || null; selectedId = current && current.id; form.reset(); displayForm.reset(); dirty = false;
        $('provider-list').querySelectorAll('button').forEach(button => button.setAttribute('aria-current', String(button.dataset.providerId === selectedId)));
        const draft = current && (current.candidate || current);
        $('provider-heading').textContent = current ? current.name + (current.retired ? ' · 폐기' : current.candidate ? ' · 변경 적용 대기' : '') : '연결 추가';
        const groups = document.createDocumentFragment();
        for (const group of state.groups) { const option = document.createElement('option'); option.value = group.id; option.textContent = group.name; groups.append(option); }
        $('provider-group').replaceChildren(groups);
        if (current) for (const name of ['name', 'sort_order', 'manual']) {
            const input = displayForm.elements.namedItem(name); if (input.type === 'checkbox') input.checked = Boolean(current[name]); else input.value = current[name] ?? '';
        }
        if (draft) for (const name of ['base_url', 'adapter', 'resource_group', 'enabled']) {
            const input = form.elements.namedItem(name); if (input.type === 'checkbox') input.checked = Boolean(draft[name]); else input.value = draft[name] ?? '';
        }
        form.elements.api_key.placeholder = draft && draft.has_key ? '같은 출처의 키 저장됨' : '인증이 필요하면 API 키 입력';
        form.elements.trust_mode.value = draft && draft.fingerprint ? 'private' : 'system';
        showUpload();
        $('provider-display-save').hidden = !current;
        $('provider-save').textContent = current ? '연결 경로 저장' : '연결 추가';
        $('provider-route-badge').textContent = current ? '변경 시 기능 시험 후 적용' : '추가 후 모델 목록 확인·기능 시험 필요';
        // A connection that was never applied has no served models yet; its overview shows the pending steps.
        $('provider-tab-overview').disabled = !current;
        $('provider-tab-models').disabled = !current || !current.revision;
        $('provider-tab-models').textContent = current && current.revision ? '제공 모델 ' + summary(current).serving : '제공 모델';
        setTab(!current ? 'settings' : activeTab === 'models' && !current.revision ? 'overview' : activeTab);
        renderOverview(current);
        renderTrust(current);
        renderPending(current);
        $('provider-retire').hidden = !current || Boolean(current.retired);
        mutationControl($('provider-save'), Boolean(current && current.retired));
        mutationControl($('provider-display-save'), Boolean(current && current.retired));
        mutationControl($('provider-retire'), !current || Boolean(current.retired));
        mutationControl($('provider-discover'), !current || Boolean(current.retired));
        $('provider-models-panel').hidden = !current || !current.revision;
        $('provider-manual').hidden = !current || !current.manual || Boolean(current.retired);
        $('provider-models').replaceChildren(); $('provider-status').textContent = '';
        $('provider-archive-note').hidden = true;
        if (!current) return;
        $('provider-status').textContent = current.last_error || '마지막 목록 확인: ' + (current.last_checked ? new Date(current.last_checked * 1000).toLocaleString() : '아직 없음') + ' · 목록은 60초 캐시';
        if (!current.models.length) { const empty = document.createElement('p'); empty.textContent = '현재 목록에서 제공되는 모델이 없습니다.'; $('provider-models').append(empty); }
        for (const model of current.models) renderModel(model, current);
        if (current.archived_count) {
            const link = document.createElement('a'); link.href = '/admin/ai/models/archive?provider=' + encodeURIComponent(current.id);
            link.textContent = '현재 목록에 없는 저장된 모델 기록 ' + current.archived_count + '건 보기';
            $('provider-archive-note').replaceChildren(link); $('provider-archive-note').hidden = false;
        }
    }

    /** [Role] Summarizes the connection state so the admin sees what users get before opening any form. */
    function renderOverview(provider) {
        const box = $('provider-overview'); box.replaceChildren();
        if (!provider) return;
        const info = summary(provider);
        const items = [['상태', info.state], ['사용자에게 제공 중', info.serving + '개 모델'], ['기능 시험 필요', info.needsTest + '개'],
            ['비공개 모델', info.hidden + '개'], ['저장된 기록(현재 목록에 없음)', info.archived + '건'],
            ['적용 중인 연결', provider.revision ? '버전 ' + provider.revision + ' · ' + provider.base_url : '아직 없음'],
            ['마지막 목록 확인', provider.last_checked ? new Date(provider.last_checked * 1000).toLocaleString() : '아직 없음']];
        for (const [label, value] of items) {
            const cell = document.createElement('div'); cell.className = 'provider-summary-item';
            const term = document.createElement('span'); term.textContent = label;
            const data = document.createElement('strong'); data.textContent = value; cell.append(term, data); box.append(cell);
        }
        if (provider.last_error) { const error = document.createElement('p'); error.className = 'provider-error'; error.textContent = provider.last_error; box.append(error); }
    }

    function showUpload() {
        const plainHttp = /^http:/i.test(form.elements.base_url.value.trim());
        $('provider-tls-mode').hidden = plainHttp;
        $('provider-http-note').hidden = !plainHttp;
        if (plainHttp) form.elements.trust_mode.value = 'system';
        const visible = !plainHttp && form.elements.trust_mode.value === 'private';
        $('provider-ca-upload').hidden = !visible;
        if (!visible) form.elements.ca_file.value = '';
    }
    form.elements.trust_mode.addEventListener('change', showUpload);
    form.elements.base_url.addEventListener('input', showUpload);

    function trustLabel(rev) {
        if (rev.fingerprint) return 'SHA-256 ' + rev.fingerprint + ' · 만료 ' + new Date(rev.expires).toLocaleString();
        return (rev.origin || rev.base_url || '').startsWith('http:') ? '내부망 HTTP' : '시스템 신뢰 저장소';
    }

    /** [Role] Lists per-version trust only inside the collapsed advanced section. */
    function renderTrust(provider) {
        $('provider-trust').hidden = !provider; $('provider-advanced').hidden = !provider;
        $('provider-trust-version').replaceChildren();
        if (!provider) return;
        const history = provider.trust_history || [];
        $('provider-active-trust').textContent = provider.revision ? (provider.revoked ? '신뢰 철회됨 · 버전 ' : '적용 중 ') + provider.revision + ' · ' + provider.base_url + ' · ' + trustLabel(provider) : '적용 중인 버전 없음';
        for (const rev of history) {
            const option = document.createElement('option'); option.value = rev.revision; option.disabled = Boolean(rev.revoked);
            option.textContent = rev.revision + ' · ' + rev.origin + ' · ' + trustLabel(rev) + (rev.revoked ? ' · 철회됨' : '');
            $('provider-trust-version').append(option);
        }
        mutationControl($('provider-revoke'), !history.some(rev => !rev.revoked));
    }

    /** [Role] Explains a pending route change: what differs, which step it is on, which models still need a probe. */
    function renderPending(provider) {
        const draft = provider && provider.candidate;
        $('provider-candidate').hidden = !draft;
        $('provider-candidate-models').replaceChildren(); $('provider-steps').replaceChildren();
        $('provider-changes').tBodies[0].replaceChildren();
        if (!draft) return;
        const required = draft.required || [], passed = required.filter(model => model.passed).length;
        const steps = [['새 설정 저장', true, '버전 ' + draft.revision],
            ['새 설정의 모델 목록 확인', Boolean(draft.discovered), draft.discovered ? '완료' : '아래 버튼으로 확인하세요'],
            ['공개 모델 기능 시험', draft.discovered && passed === required.length, required.length ? passed + ' / ' + required.length + ' 통과' : '시험할 공개 모델 없음'],
            ['자동 적용', false, '모든 시험 통과 시 기존 설정을 대체']];
        steps.forEach(([title, done, detail], index) => {
            const item = document.createElement('li'); item.className = done ? 'is-done' : index === steps.findIndex(step => !step[1]) ? 'is-current' : '';
            const head = document.createElement('strong'); head.textContent = title; const note = document.createElement('span'); note.textContent = detail;
            item.append(head, note); $('provider-steps').append(item);
        });
        const values = { base_url: [provider.base_url, draft.base_url], adapter: [provider.adapter, draft.adapter],
            resource_group: [groupName(provider.resource_group), groupName(draft.resource_group)], api_key: ['기존 키', '새 키(값은 표시하지 않음)'],
            trust: [trustLabel(provider), trustLabel(draft)], enabled: [provider.enabled ? '허용' : '중지', draft.enabled ? '허용' : '중지'], new: ['없음', draft.base_url] };
        for (const key of draft.changes || []) {
            const row = document.createElement('tr');
            for (const text of [changeLabels[key] || key, ...(values[key] || ['', ''])]) { const cell = document.createElement(row.children.length ? 'td' : 'th'); if (!row.children.length) cell.scope = 'row'; cell.textContent = text || '—'; row.append(cell); }
            $('provider-changes').tBodies[0].append(row);
        }
        $('provider-changes').hidden = !(draft.changes || []).length;
        if (!(draft.changes || []).length) {
            // Saved by the previous editor, where even a rename created a pending revision. Display fields are now
            // saved immediately, so nothing here needs a probe and the wait can simply be cancelled.
            const note = document.createElement('p'); note.className = 'provider-legacy-note';
            note.textContent = '현재 적용 중인 설정과 다른 연결 경로·키·인증서가 없습니다. 이전 화면에서 이름만 바꿨거나 원래 설정으로 되돌려 저장한 경우입니다. 표시 정보는 "연결 설정 > 표시 정보"에서 즉시 저장되므로, 이 대기는 취소해도 됩니다.';
            $('provider-candidate-models').append(note);
        }
        $('provider-candidate-status').textContent = '진행 상황: ' + draft.result;
        $('provider-candidate-trust').textContent = '새 설정의 승인 IP ' + draft.addresses.join(', ') + ' · ' + trustLabel(draft);
        mutationControl($('provider-candidate-discover')); mutationControl($('provider-pending-cancel'));
        if (required.length) {
            const list = document.createElement('ul'); list.className = 'provider-required';
            for (const model of required) { const item = document.createElement('li'); item.append(badge(model.passed ? '통과' : '시험 필요', model.passed ? 'ok' : 'warn'), document.createTextNode(' ' + model.label)); list.append(item); }
            const title = document.createElement('h4'); title.textContent = '자동 적용 전에 시험을 통과해야 하는 공개 모델';
            $('provider-candidate-models').append(title, list);
        }
        if (!draft.discovered) return;
        for (const model of draft.models) {
            const row = document.createElement('div'); row.className = 'provider-card provider-candidate-card';
            const heading = document.createElement('h4'); heading.textContent = model.label; heading.append(' ', badge(model.passed ? '새 설정 시험 통과' : '새 설정 시험 전', model.passed ? 'ok' : 'muted')); row.append(heading);
            const context = field(row, '확인한 모델 컨텍스트 한도 (토큰)', 'number', model.context_tokens ?? '');
            context.min = 2048; context.max = 1048576; context.required = true; context.readOnly = model.context_tokens != null;
            const tools = field(row, '장비 도구 시험', 'checkbox', Boolean(model.profile.tools));
            const limitTools = () => { tools.disabled = Number(context.value) < 8192; if (tools.disabled) tools.checked = false; };
            context.addEventListener('input', limitTools); limitTools();
            const reasoning = field(row, '허용한 추론 수준 시험', 'checkbox', model.profile.enabled_levels.length > 0);
            reasoning.disabled = !model.profile.enabled_levels.length;
            const probe = mutationControl(document.createElement('button')); probe.type = 'button'; probe.dataset.probe = 'true';
            probe.textContent = '새 설정으로 기능 시험';
            probe.addEventListener('click', () => {
                if (context.reportValidity()) startProbe(model, tools.checked, reasoning.checked, draft.revision, Number(context.value));
            });
            row.append(probe); $('provider-candidate-models').append(row);
        }
    }

    function groupName(id) { const group = state.groups.find(item => item.id === id); return group ? group.name : id; }
    /** [MINI-COMMENT: ASSISTANT.PROVIDERS.CLIENT.OPERATION]
     * [EN rev.1]
     * [Role] Separates committed writes, failed refreshes and unknown POST outcomes without automatic replay.
     * [Dependencies] An operation-specific read-only verifier and optimistic provider/profile revisions.
     * [Impact] 409/input failures preserve inputs; only acknowledged saves clear key fields or reset forms.
     */
    async function mutate(options) {
        if (busy || pending || dialog.open) return;
        const focus = focusTarget();
        if (options.confirm && !await resultDialog(options.confirm.title, options.confirm.message, { confirm: true, danger: true, accept: options.confirm.accept, focus })) return;
        if (busy || pending || disposed) return;
        setBusy(true, options.loading);
        let title, message;
        try {
            const value = await options.send();
            if (options.ack) options.ack(value);
            try {
                await load(); title = options.title; message = typeof options.success === 'function' ? options.success(value) : options.success;
            } catch (_) {
                pending = { acknowledged: true, verify: options.verify, title: options.title };
                title = options.title + ' · 목록 갱신 실패';
                message = '서버의 완료 응답을 받았습니다. 작업은 완료되었으나 목록을 다시 읽지 못했습니다. 결과 확인으로 목록만 갱신해 주세요. 저장 요청은 다시 보내지 않습니다.';
            }
        } catch (error) {
            if (error.uncertain) {
                pending = { acknowledged: false, verify: options.verify, title: options.title };
                title = '결과 확인 필요';
                message = '요청 응답이 유실되어 반영 여부를 확정할 수 없습니다. 자동 재전송하지 않습니다. ';
                try { const result = await options.verify(); message += result.message; } catch (_) { message += '상태 조회도 실패했습니다. 연결이 복구되면 결과 확인을 눌러 주세요.'; }
            } else {
                title = error.status === 409 ? '다른 변경과 충돌했습니다' : '요청을 완료하지 못했습니다';
                message = error.message + (error.status === 409 ? ' 입력은 유지했습니다. 현재 설정을 새로고침한 뒤 변경 내용을 다시 확인해 주세요.' : ' 입력과 기존 목록은 유지했습니다.');
            }
        } finally {
            setBusy(false);
        }
        notice(title + ' · ' + message); await resultDialog(title, message, { focus });
    }

    /** [Role] Verifies current public settings after response loss without claiming secret equality or resending writes. */
    function providerVerification(id, priorIds, expected) {
        return async () => {
            const fresh = await api('/api/admin/ai/providers');
            const rows = id ? fresh.providers.filter(provider => provider.id === id) : fresh.providers.filter(provider => {
                const draft = provider.candidate || provider;
                return !priorIds.includes(provider.id) && draft.name === expected.name && draft.base_url === new URL(expected.base_url).origin;
            });
            const row = rows.length === 1 ? rows[0] : null;
            return { fresh, selected: row && row.id,
                message: row ? '현재 목록에서 연결 “' + row.name + '”의 활성 버전 ' + row.revision + (row.candidate ? ' · 적용 대기 ' + row.candidate.revision : '') + (row.retired ? ' · 폐기 상태' : '') + '를 확인했습니다. 비밀 키의 내용이나 이 요청의 처리 여부는 목록 정보만으로 확정할 수 없습니다. 확인한 설정을 불러와 검토해 주세요.' :
                    '현재 목록에서 요청 대상을 확정하지 못했습니다. 아직 처리 중일 수 있습니다. 잠시 후 다시 확인해 주세요.' };
        };
    }

    /** [Role] Reads the affected model inventory after an unknown save/add/discovery, preserving the unsaved form. */
    function modelVerification(providerId, modelId, upstream) {
        return async () => {
            const fresh = await api('/api/admin/ai/providers'), provider = fresh.providers.find(value => value.id === providerId);
            const model = provider && provider.models.find(value => modelId ? value.id === modelId : value.upstream === upstream);
            return { fresh, selected: providerId, message: model ? '현재 목록에서 모델 “' + model.label + '”을 확인했습니다. 설정과 시험 상태를 다시 검토해 주세요.' :
                '현재 모델 목록을 읽었습니다. 요청한 변경의 반영 여부는 현재 설정에서 직접 확인해 주세요.' };
        };
    }

    /** [Role] Fetches unresolved results and requires an explicit choice before replacing preserved user input. */
    async function reconcile() {
        if (busy || !pending || dialog.open) return;
        const item = pending, focus = focusTarget(); setBusy(true, '처리 결과 확인 중입니다...');
        let result;
        try { result = await item.verify(); }
        catch (error) { setBusy(false); await resultDialog('결과 조회 실패', error.message + ' 이전 요청은 다시 보내지 않았습니다.', { focus }); return; }
        setBusy(false);
        if (result.probe) {
            if (result.job_id) {
                pending = null; probeJob = result.job_id; saveProbe(); applyRestrictions(); watchProbe();
                await resultDialog('기능 시험 접수 확인', '저장된 접수 키로 기존 시험을 찾았습니다. 새 시험을 만들지 않고 이 요청의 상태 조회를 계속합니다.', { focus });
            } else await resultDialog('접수 결과 확인 필요', result.message, { focus });
            return;
        }
        const accepted = await resultDialog(item.acknowledged ? '완료 결과 확인' : '현재 설정 확인', result.message + '\n확인한 목록을 불러오면 저장하지 않은 입력은 지워집니다. 이전 요청을 다시 전송하지 않습니다.',
            { confirm: true, accept: '확인한 설정 불러오기', cancel: '입력 유지', focus });
        if (accepted) {
            pending = null; if (result.selected) selectedId = result.selected; state = result.fresh; render(); applyRestrictions();
            restoreFocus(focus);
            notice('현재 설정을 불러왔습니다. 필요한 변경은 내용을 확인한 뒤 직접 저장해 주세요.');
        }
    }

    /** [Role] Allows an explicit manual exit from an unknown state without replaying a request or asserting failure. */
    async function dismissPending() {
        if (busy || !pending || dialog.open) return;
        if (!await resultDialog('확인 상태 해제', '이전 요청은 이미 반영되었거나 아직 처리 중일 수 있습니다. 현재 목록을 다시 읽고 입력을 지운 뒤 검토를 계속할까요? 같은 연결을 다시 추가하기 전에 기존 목록을 확인하세요. 요청은 자동 재전송하지 않습니다.',
            { confirm: true, danger: true, accept: '현재 목록에서 계속' })) return;
        setBusy(true, '현재 목록 확인 중입니다...');
        let failure;
        try { const fresh = await api('/api/admin/ai/providers'); pending = null; if (!probeJob) { probeClientKey = null; clearSavedProbe(); } state = fresh; render(); notice('현재 목록을 불러왔습니다. 이전 요청을 재전송하지 않았습니다.'); }
        catch (error) { failure = error; }
        finally { setBusy(false); }
        if (failure) await resultDialog('목록 조회 실패', failure.message);
    }

    /** [MINI-COMMENT: ASSISTANT.PROVIDERS.CLIENT.REASONING]
     * [EN rev.2]
     * [Role] Edits the complete allowed effort/default policy inside the shared operation-lock and model-save flow.
     * [Dependencies] Server-projected model ceiling, versioned profile and native checkbox/select controls.
     * [Impact] Only stored settings reach a probe; a known unsupported value cannot be selected here or at the server.
     */
    function reasoningFields(card, model, profile) {
        const section = document.createElement('fieldset'); section.className = 'provider-reasoning';
        const legend = document.createElement('legend'); legend.textContent = '사용자에게 허용할 추론 수준'; section.append(legend);
        const options = document.createElement('div'); options.className = 'provider-reasoning-options'; section.append(options);
        const inputs = new Map(), enabled = model.enabled_levels || profile.enabled_levels || [];
        const supported = model.supported_levels || reasoningLevels;
        const defaultLabel = document.createElement('label'); defaultLabel.append(document.createTextNode('새 선택의 기본 추론 수준'));
        const defaultSelect = document.createElement('select'); defaultSelect.dataset.reasoningDefault = model.id; defaultLabel.append(defaultSelect);
        /** [Role] Keeps the unsaved default inside the unsaved allowed set; an empty set explicitly means model-default behavior. */
        const renderDefaults = () => {
            const prior = defaultSelect.value || model.default_level || profile.default_level;
            const allowed = [...inputs].filter(([, input]) => input.checked).map(([level]) => level);
            defaultSelect.replaceChildren();
            for (const level of allowed.length ? allowed : ['default']) { const option = document.createElement('option'); option.value = level; option.textContent = level === 'default' ? '모델 기본값 · 수준 지정 안 함' : level; defaultSelect.append(option); }
            defaultSelect.value = allowed.includes(prior) ? prior : allowed.includes('medium') ? 'medium' : allowed[0] || 'default';
        };
        for (const level of reasoningLevels) {
            const input = field(options, level + (supported.includes(level) ? '' : ' · 모델 미지원'), 'checkbox', enabled.includes(level));
            input.dataset.reasoningLevel = level; input.disabled = !supported.includes(level); inputs.set(level, input);
            input.addEventListener('change', renderDefaults);
        }
        section.append(defaultLabel);
        const note = document.createElement('p'); note.textContent = (model.known_reasoning ? 'Qwen3.8 Flash Next 지원 사전 설정: off / low / medium / xhigh. ' : '이 모델의 지원 단계는 저장 후 기능 시험으로 확인합니다. ') + '허용 단계를 바꾸면 다시 시험해야 합니다. 모두 해제하면 추론 값을 보내지 않고 모델 기본 동작을 사용합니다. 기존 대화의 선택이나 접수된 요청은 바뀌지 않습니다.';
        section.append(note); card.append(section); renderDefaults(); return { inputs, defaultSelect };
    }


    /** [Role] Shows one served model as a compact summary row; its saved settings and tracked inert probe open on demand,
     * keeping stable keyboard-focus targets. Records absent from the inventory are not rendered here (archive screen). */
    function renderModel(model, provider) {
        const row = document.createElement('details'); row.className = 'provider-model-row'; row.dataset.modelId = model.id;
        const profile = JSON.parse(model.profile), verified = model.verified_revision === provider.revision;
        const head = document.createElement('summary'); const title = document.createElement('strong'); title.textContent = model.label;
        const chips = document.createElement('span'); chips.className = 'provider-chips';
        chips.append(badge(model.published ? '사용자에게 공개' : '비공개', model.published ? 'ok' : 'muted'),
            badge(verified ? '시험 통과' : '기능 시험 필요', verified ? 'ok' : 'warn'));
        if (verified) chips.append(badge(profile.tools ? '장비 업무 가능' : '대화 전용', 'muted'));
        if ((profile.enabled_levels || []).length) chips.append(badge('추론 ' + profile.enabled_levels.join('·'), 'muted'));
        if (state.default_model === model.id) chips.append(badge('새 대화 기본', 'info'));
        const meta = document.createElement('span'); meta.className = 'provider-model-meta'; meta.textContent = model.upstream + ' · 컨텍스트 ' + Number(model.context_tokens).toLocaleString();
        head.append(title, chips, meta); row.append(head);
        const card = document.createElement('form'); card.className = 'provider-model-card'; row.append(card);
        const status = document.createElement('p');
        status.textContent = verified ? '현재 연결 설정에서 시험 통과 · ' + (profile.tools ? '장비 업무 가능' : '대화 전용') : '현재 연결 설정에서 기능 시험이 필요합니다. 통과 전에는 사용자가 호출할 수 없습니다.'; card.append(status);
        const fields = document.createElement('div'); fields.className = 'provider-fields'; card.append(fields);
        const label = field(fields, '표시 이름', 'text', model.label); label.required = true; label.maxLength = 80;
        const published = field(fields, '사용자에게 공개', 'checkbox', model.published);
        const order = field(fields, '공개 순서', 'number', model.sort_order); order.min = 0; order.max = 10000; order.required = true;
        const context = field(fields, '검증한 컨텍스트 token 한도', 'number', model.context_tokens); context.min = 2048; context.max = 1048576; context.required = true;
        const defaultModel = field(fields, '새 대화 기본 모델', 'checkbox', state.default_model === model.id);
        const tools = field(fields, '장비 도구 호출도 시험', 'checkbox', Boolean(profile.tools));
        const reasoning = field(fields, '허용한 추론 수준도 시험', 'checkbox', Boolean(profile.enabled_levels && profile.enabled_levels.length)); reasoning.disabled = !profile.enabled_levels || !profile.enabled_levels.length;
        const effort = reasoningFields(card, model, profile);
        const actions = document.createElement('div'); actions.className = 'provider-actions'; card.append(actions);
        const save = mutationControl(document.createElement('button'), Boolean(provider.retired)); save.type = 'submit'; save.textContent = '모델 설정 저장'; actions.append(save);
        const probe = mutationControl(document.createElement('button'), !provider.enabled || Boolean(provider.retired)); probe.type = 'button'; probe.dataset.probe = 'true'; probe.textContent = '저장된 설정으로 기능 시험'; actions.append(probe);
        card.querySelectorAll('input,select,button').forEach((element, index) => { element.dataset.focusKey = 'model:' + model.id + ':' + index; });
        card.addEventListener('input', () => { dirty = true; });
        card.addEventListener('submit', event => {
            event.preventDefault(); if (busy || pending || dialog.open || !card.reportValidity()) return;
            const payload = { id: model.id, label: label.value.trim(), published: published.checked, sort_order: Number(order.value), context_tokens: Number(context.value), revision: provider.revision, default: defaultModel.checked,
                reasoning_levels: [...effort.inputs].filter(([, input]) => input.checked).map(([level]) => level), reasoning_default: effort.defaultSelect.value, profile_revision: model.profile_revision };
            mutate({ loading: '모델 설정 저장 중입니다...', title: '모델 설정 저장 완료', success: '모델 “' + payload.label + '” 설정을 저장했습니다. 기능 계약이 바뀌었다면 현재 설정으로 다시 시험해 주세요.',
                send: () => api('/api/admin/ai/providers/' + provider.id + '/models', payload), verify: modelVerification(provider.id, model.id) });
        });
        probe.addEventListener('click', () => startProbe(model, tools.checked, reasoning.checked));
        $('provider-models').append(row);
    }

    /** [Role] Saves only opaque probe identifiers for same-session status recovery; no prompt/key is stored. */
    function saveProbe() {
        try { sessionStorage.setItem(probeStorage, JSON.stringify({ job_id: probeJob, client_key: probeClientKey })); } catch (_) { /* Status can still be resumed in this page. */ }
    }

    /** [Role] Reads an idempotency key to recover an existing accepted probe, never repeating the POST. */
    function probeVerification(clientKey) {
        return async () => {
            const value = await api('/api/admin/ai/probes?client_key=' + encodeURIComponent(clientKey));
            return { probe: true, job_id: value.found ? value.job_id : null, message: '접수 키로 시험을 아직 찾지 못했습니다. 처리 중일 수 있으므로 잠시 후 결과 확인을 다시 눌러 주세요. 새 시험은 자동 접수하지 않습니다.' };
        };
    }

    /** [MINI-COMMENT: ASSISTANT.PROVIDERS.CLIENT.PROBE]
     * [EN rev.1]
     * [Role] Ends the global overlay after queue ACK, then polls one owner-bound job with no total-time cancellation.
     * [Dependencies] A stable client key, job read API and session-scoped opaque identifiers.
     * [Impact] Lost status responses are never reported as model failure; leaving the page never controls shared Strata.
     */
    async function startProbe(model, tools, reasoning, candidateRevision, contextTokens) {
        if (busy || pending || probeJob || probeClientKey || dialog.open) return;
        const focus = focusTarget();
        const confirmText = candidateRevision ? '적용 대기 중인 새 설정과 화면에서 선택한 컨텍스트 한도·기능으로 시험할까요?' : '저장하지 않은 입력은 이번 기능 시험에 반영되지 않습니다. 현재 서버에 저장된 설정으로 시험할까요?';
        if (dirty && !await resultDialog('저장된 설정으로 시험', confirmText, { confirm: true, accept: '저장된 설정 시험', focus })) return;
        probeClientKey = crypto.randomUUID().replaceAll('-', ''); saveProbe(); setBusy(true, '기능 시험 접수 중입니다...');
        let title, message;
        try {
            const candidate = candidateRevision ? { provider_id: current.id, candidate_revision: candidateRevision, context_tokens: contextTokens } : {};
            const value = await api('/api/admin/ai/models/' + model.id + '/probe', { tools, reasoning, client_key: probeClientKey, ...candidate });
            probeJob = value.job_id; saveProbe(); title = '기능 시험 접수 완료';
            message = '내부 자원 그룹 큐에 접수했습니다. 접수는 시험 성공을 뜻하지 않습니다. 대기·진행·최종 결과는 상태 영역에서 확인할 수 있습니다. 긴 생성 중에도 화면을 사용할 수 있습니다.';
        } catch (error) {
            if (error.uncertain) {
                pending = { acknowledged: false, verify: probeVerification(probeClientKey), title: '기능 시험 접수' };
                title = '기능 시험 접수 결과 확인 필요'; message = error.message + ' 결과 확인에서 같은 접수 키를 조회해 주세요. 새 시험은 자동 접수하지 않습니다.';
                try { const found = await pending.verify(); if (found.job_id) { probeJob = found.job_id; pending = null; saveProbe(); title = '기능 시험 접수 확인'; message = '기존 접수 키로 시험을 찾았습니다. 새 요청 없이 상태 조회를 계속합니다.'; } } catch (_) { /* The key remains available for a read-only retry. */ }
            } else {
                title = '기능 시험 접수 실패'; message = error.message; probeClientKey = null; clearSavedProbe();
            }
        } finally { setBusy(false); }
        notice(title + ' · ' + message); if (probeJob) watchProbe();
        await resultDialog(title, message, { focus });
    }

    /** [Role] Clears only this screen's opaque resume token after a terminal result, never browser conversations. */
    function clearSavedProbe() {
        try { sessionStorage.removeItem(probeStorage); } catch (_) { /* No model control is performed. */ }
    }

    /** [Role] Displays accepted, draining and paused-read states independently from final model success. */
    async function watchProbe() {
        clearTimeout(probeTimer); if (disposed || !probeJob) return;
        const jid = probeJob; $('provider-probe').hidden = false; $('provider-probe-resume').hidden = true;
        try {
            const value = await api('/api/ai/jobs/' + jid);
            if (disposed || probeJob !== jid) return;
            if (['done','failed','cancelled','recovery_required'].includes(value.state)) {
                const messages = { done: ['기능 시험 성공', '저장된 모델의 기능 시험이 정상 완료되었습니다.'],
                    failed: ['기능 시험 실패', value.error || '모델 기능 시험이 실패했습니다. 연결과 저장된 설정을 확인해 주세요.'],
                    cancelled: ['기능 시험 취소됨', '기능 시험이 취소되었습니다. 새 시험을 자동 접수하지 않습니다.'],
                    recovery_required: ['기능 시험 종료 확인 필요', 'upstream 종료가 확인되지 않았습니다. 현재 실행 점유를 보존하며 관리자 확인이 필요합니다. 새 시험이나 공유 모델 초기화를 자동 실행하지 않습니다.'] };
                const result = messages[value.state]; $('provider-probe-status').textContent = result[0] + ' · ' + (value.steps || 0) + '단계 완료';
                probeJob = null; probeClientKey = null; clearSavedProbe(); applyRestrictions();
                notice(result[0] + ' · 설정 목록은 새로고침으로 확인해 주세요.');
                await resultDialog(result[0], result[1] + ' 편집 중인 입력은 유지했습니다. 최신 시험 결과를 모델 목록에 반영하려면 새로고침해 주세요.');
                return;
            }
            const labels = { queued: '큐 대기 중', running: '진행 중', draining: '자기 요청 종료 확인 중' };
            $('provider-probe-status').textContent = '기능 시험 · ' + (labels[value.state] || '처리 상태 확인 중') + ' · ' + (value.steps || 0) + '단계 완료';
            probeTimer = setTimeout(watchProbe, 2000);
        } catch (error) {
            if (disposed || probeJob !== jid) return;
            $('provider-probe-status').textContent = '상태 조회 중단 · 시험 결과는 아직 확인되지 않았습니다.';
            $('provider-probe-resume').hidden = false;
            await resultDialog('시험 상태 조회 실패', error.message + ' 시험 자체의 실패로 처리하지 않았습니다. 저장된 job ID로 조회 재개를 눌러 주세요. 새 시험을 접수하거나 공유 모델을 취소하지 않습니다.');
        }
    }

    /** [Role] Saves display-only fields immediately; no revision, probe or pending change is created. */
    displayForm.addEventListener('submit', event => {
        event.preventDefault(); const provider = current;
        if (busy || pending || dialog.open || !state || !provider || !displayForm.reportValidity()) return;
        const payload = { name: displayForm.elements.name.value.trim(), sort_order: Number(displayForm.elements.sort_order.value), manual: displayForm.elements.manual.checked, revision: provider.revision };
        mutate({ loading: '표시 정보 저장 중입니다...', title: '표시 정보 저장 완료', success: '연결 이름 “' + payload.name + '”과 표시 정보를 바로 적용했습니다. 사용자 모델 선택 목록은 다음 조회부터 새 이름을 표시합니다.',
            send: () => api('/api/admin/ai/providers/' + provider.id + '/display', payload),
            verify: providerVerification(provider.id, [], { name: payload.name, base_url: provider.base_url }) });
    });

    /** [Role] Validates and saves connection input through the single request flow; route changes become pending. */
    form.addEventListener('submit', event => {
        event.preventDefault(); if (busy || pending || dialog.open || !state || !form.reportValidity() || !displayForm.reportValidity()) return;
        const data = Object.fromEntries(new FormData(form)), original = current;
        const payload = { name: displayForm.elements.name.value.trim(), base_url: data.base_url.trim(), adapter: data.adapter, resource_group: data.resource_group,
            new_group: data.new_group.trim(), enabled: form.elements.enabled.checked, manual: displayForm.elements.manual.checked, sort_order: Number(displayForm.elements.sort_order.value), revision: original ? original.revision : 0 };
        if (original && original.candidate) payload.candidate_revision = original.candidate.revision;
        payload.trust_mode = data.trust_mode;
        const file = form.elements.ca_file.files[0];
        if (file && file.size > 16384) { resultDialog('인증서 크기 초과', '16 KiB 이하의 공개 CA 인증서 한 장을 선택해 주세요.'); return; }
        if (data.api_key || form.elements.clear_key.checked) payload.api_key = form.elements.clear_key.checked ? '' : data.api_key;
        const verify = providerVerification(original && original.id, state.providers.map(provider => provider.id), { name: payload.name, base_url: payload.base_url });
        mutate({ loading: '연결 저장 중입니다...', title: '연결 저장 완료',
            success: value => value.applied === 'immediate' ? '연결 “' + payload.name + '”의 변경을 바로 적용했습니다. 연결 경로는 바뀌지 않았습니다.'
                : '연결 “' + payload.name + '”의 새 설정을 저장했습니다. 기존 설정으로 계속 서비스하며, 개요 탭의 "변경 적용 대기" 단계(모델 목록 확인 → 공개 모델 기능 시험)를 마치면 자동 적용됩니다.',
            send: async () => {
                if (file && payload.trust_mode === 'private') payload.ca_pem = await file.text();
                return api('/api/admin/ai/providers' + (original ? '/' + original.id : ''), payload);
            },
            ack: value => { form.elements.api_key.value = ''; form.elements.clear_key.checked = false; selectedId = value.id; if (!original) activeTab = 'overview'; }, verify });
    });

    /** [Role] Discards the pending route change after a named confirmation; the active connection keeps serving. */
    $('provider-pending-cancel').addEventListener('click', () => {
        const provider = current; if (!provider || !provider.candidate) return;
        mutate({ loading: '변경 취소 중입니다...', title: '변경 취소 완료', success: '“' + provider.name + '”의 적용 대기 변경을 취소했습니다. 기존 연결 설정은 그대로 서비스합니다.',
            confirm: { title: '변경 적용 취소', message: '“' + provider.name + '”의 적용 대기 중인 새 설정(버전 ' + provider.candidate.revision + ')과 그 시험 결과를 버릴까요? 현재 적용 중인 연결과 대화 기록은 바뀌지 않습니다.' + (provider.revision ? '' : ' 아직 적용된 적 없는 새 연결이므로 연결 자체가 폐기됩니다.'), accept: '변경 취소' },
            send: () => api('/api/admin/ai/providers/' + provider.id + '/pending/cancel', { revision: provider.candidate.revision }),
            verify: providerVerification(provider.id, [], { name: provider.name, base_url: provider.base_url }) });
    });

    /** [Role] Requires named retirement confirmation while preserving all historic and shared model state. */
    $('provider-retire').addEventListener('click', () => {
        const provider = current; if (!provider) return;
        const draft = provider.candidate || provider;
        const payload = { name: draft.name, base_url: draft.base_url, adapter: draft.adapter, resource_group: draft.resource_group, enabled: false, retired: true, manual: Boolean(draft.manual), sort_order: draft.sort_order, revision: provider.revision, candidate_revision: provider.candidate?.revision || 0 };
        mutate({ loading: '연결 폐기 중입니다...', title: '연결 폐기 완료', success: '연결 “' + provider.name + '”을 폐기했습니다. 기존 기록과 실행 중 요청의 종료 보고는 보존되며 공유 모델 프로세스는 중단하지 않습니다.',
            confirm: { title: '연결 폐기', message: '“' + provider.name + '” 연결의 신규 요청을 중지하고 폐기할까요? 폐기한 연결은 다시 활성화할 수 없습니다. 기존 기록은 보존하며 공유 모델 프로세스는 중단하지 않습니다.', accept: '연결 폐기' },
            send: () => api('/api/admin/ai/providers/' + provider.id, payload), verify: providerVerification(provider.id, [], { name: provider.name, base_url: provider.base_url }) });
    });

    /** [Role] Explicit inventory refresh uses a loading/result flow and never erases prior data on failure. */
    $('provider-discover').addEventListener('click', () => {
        const provider = current; if (!provider) return;
        mutate({ loading: '모델 목록 조회 중입니다...', title: '모델 목록 조회 완료', success: '연결 “' + provider.name + '”의 모델 목록을 갱신했습니다. 목록 조회는 기능 시험을 대신하지 않습니다.',
            send: () => api('/api/admin/ai/providers/' + provider.id + '/discover', {}), verify: modelVerification(provider.id) });
    });

    $('provider-candidate-discover').addEventListener('click', () => {
        const provider = current;
        mutate({ loading: '새 설정의 모델 목록 확인 중', title: '새 설정의 모델 목록 확인 완료', success: '표시된 공개 모델을 새 설정으로 기능 시험하세요. 모두 통과하면 자동 적용됩니다.',
            send: () => api('/api/admin/ai/providers/' + provider.id + '/discover', { candidate_revision: provider.candidate.revision }),
            verify: modelVerification(provider.id) });
    });

    $('provider-revoke').addEventListener('click', () => {
        const provider = current, revision = Number($('provider-trust-version').value);
        mutate({ loading: '신뢰 철회 중', title: '신뢰 철회 완료', success: '선택한 버전의 신뢰를 철회했습니다.',
            confirm: { title: '연결 버전 신뢰 철회', message: provider.name + ' 버전 ' + revision + '의 대기 요청을 중단하고 해당 버전의 새 전송을 차단할까요?', accept: '신뢰 철회' },
            send: () => api('/api/admin/ai/providers/' + provider.id + '/revoke-trust', { revision }),
            verify: modelVerification(provider.id) });
    });

    /** [Role] Registers a manually opted-in model without retrying an unknown creation. */
    $('provider-manual').addEventListener('submit', event => {
        event.preventDefault(); const manualForm = event.currentTarget, provider = current; if (busy || pending || dialog.open || !provider || !manualForm.reportValidity()) return;
        const data = Object.fromEntries(new FormData(manualForm)), upstream = data.upstream.trim(), label = data.label.trim();
        mutate({ loading: '수동 모델 등록 중입니다...', title: '수동 모델 등록 완료', success: '모델 “' + label + '”을 등록했습니다. 설정을 확인하고 기능 시험을 진행해 주세요.',
            send: () => api('/api/admin/ai/providers/' + provider.id + '/models', { upstream, label, published: true, sort_order: 0, context_tokens: 4096, revision: provider.revision }),
            ack: () => manualForm.reset(), verify: modelVerification(provider.id, null, upstream) });
    });

    /** [Role] Reads fresh metadata explicitly, confirms input loss and reports a read error without replaying writes. */
    async function reload() {
        if (busy || pending || dialog.open) return;
        const focus = focusTarget();
        if (dirty && !await resultDialog('현재 설정 새로고침', '저장하지 않은 입력을 폐기하고 서버의 현재 설정을 불러올까요?', { confirm: true, danger: true, accept: '입력 폐기 후 조회', focus })) return;
        setBusy(true, '연결 목록 조회 중입니다...');
        let error;
        try { await load(); notice('현재 연결 목록을 불러왔습니다.'); } catch (value) { error = value; }
        finally { setBusy(false); }
        await resultDialog(error ? '목록 조회 실패' : '목록 조회 완료', error ? error.message + ' 기존 목록과 입력은 유지했습니다.' : '현재 연결과 모델 설정을 불러왔습니다.', { focus });
    }
    // 독립적인 기본값 저장 때문에 편집 중인 연결 설정을 잃지 않도록 한다.
    $('provider-default-form').addEventListener('submit', async event => {
        event.preventDefault();
        if (!state || busy || pending || dialog.open) return;
        if (dirty) {
            await resultDialog('편집 중인 설정이 있습니다', '연결 또는 모델 설정을 먼저 저장하거나 새로고침한 후 기본 프로바이더를 지정해 주세요.');
            return;
        }
        const id = $('provider-default').value || null;
        const connection = state.providers.find(item => item.id === id);
        const payload = { provider_id: id, previous: state.default_provider || null, revision: connection?.revision ?? null };
        await mutate({ loading: '기본 프로바이더 저장 중입니다...', title: '기본 프로바이더 저장 완료',
            success: '새 대화에 ' + (connection ? connection.name : '자동 선택') + ' 기준을 적용했습니다. 기존 대화의 모델은 유지됩니다.',
            send: () => api('/api/admin/ai/providers/default', payload),
            verify: async () => {
                const fresh = await api('/api/admin/ai/providers');
                return { fresh, message: (fresh.default_provider || null) === id ? '저장하려던 기본 프로바이더와 일치합니다.' : '현재 기본 프로바이더가 다릅니다. 목록을 확인해 주세요.' };
            } });
    });
    function markEditorDirty(event) {
        if (event.target !== $('provider-default')) dirty = true;
    }
    controls.addEventListener('input', markEditorDirty);
    controls.addEventListener('change', markEditorDirty);
    $('provider-new').addEventListener('click', () => switchEditor(null));
    $('provider-reload').addEventListener('click', reload);
    $('provider-reconcile').addEventListener('click', reconcile);
    $('provider-dismiss-pending').addEventListener('click', dismissPending);
    $('provider-probe-resume').addEventListener('click', () => {
        if (busy || dialog.open) return;
        if (probeJob) watchProbe(); else if (pending) reconcile();
    });
    $('provider-probe-forget').addEventListener('click', async () => {
        if (busy || dialog.open || !await resultDialog('화면 상태 추적 종료', '이 화면의 상태 조회만 종료할까요? 접수된 시험은 계속 처리될 수 있습니다. 모델 요청 취소나 공유 모델 초기화는 수행하지 않습니다.', { confirm: true, accept: '상태 추적 종료' })) return;
        clearTimeout(probeTimer); probeJob = null; probeClientKey = null; clearSavedProbe(); $('provider-probe').hidden = true; applyRestrictions();
    });
    window.addEventListener('pagehide', () => {
        disposed = true; clearTimeout(probeTimer); form.elements.api_key.value = '';
        if (busy) window.hideGlobalLoading();
    }, { once: true });

    /** [Role] Initializes via safe reads and resumes a stored probe without sending any new model request. */
    async function initialize() {
        setBusy(true, 'AI 연결 목록 조회 중입니다...');
        let error;
        try { await load(); } catch (value) { error = value; } finally { setBusy(false); }
        if (error) { await resultDialog('연결 목록 조회 실패', error.message + ' 새로고침으로 다시 조회해 주세요.'); return; }
        try {
            const saved = JSON.parse(sessionStorage.getItem(probeStorage) || 'null');
            if (saved && /^[0-9a-f]{32}$/.test(saved.client_key || '')) {
                probeClientKey = saved.client_key;
                if (/^[0-9a-f]{32}$/.test(saved.job_id || '')) { probeJob = saved.job_id; watchProbe(); }
                else { pending = { acknowledged: false, verify: probeVerification(probeClientKey), title: '기능 시험 접수' }; notice('이전 기능 시험의 접수 결과를 확인해 주세요. 새 시험은 자동 접수하지 않습니다.'); }
                applyRestrictions();
            }
        } catch (_) { clearSavedProbe(); }
    }
    initialize();
})();
