/* [MINI-COMMENT: ASSISTANT.CLIENT]
 * [EN rev.31]
 * [Role] Renders owner chat and requested file/CSV workspaces with measured viewport fitting, preserved conversation lifecycle and account-specific input shortcuts.
 * [Dependencies] Vanilla DOM/fetch, the disposable cumulative-snapshot presenter and /api/ai; file/CSV authorization remains independent.
 * [Impact] Viewport/reader state survives reflow; owner snapshots also reconcile confirmed terminal jobs without replaying requests, while unknown execution stays locked and old polls cannot block a newly selected request. Input shortcuts retain native composition/newlines, pending submissions remain single, navigation stays on the accepted conversation and later drafts survive acceptance. Startup resolves the owner’s actual history, and unsaved drafts use atomic first-turn acceptance.
 */
(function () {
    'use strict';
    const reasoningLevels = ['off', 'low', 'medium', 'high', 'xhigh', 'max'];
    const reasoningHelp = { off: '추론을 끄고 답합니다.', low: '적은 추론으로 답합니다.', medium: '중간 수준으로 검토합니다.', high: '높은 수준으로 검토합니다.', xhigh: '더 깊게 검토하며 시간이 길어질 수 있습니다.', max: '모델이 지원하는 최대 추론 수준입니다.', default: '추론 수준을 지정하지 않고 모델 기본 동작을 사용합니다.' };

    /** [Role] Validates a single-line title by Unicode code points, matching the server's bounded plain-text contract. */
    function conversationTitleInput(value) {
        if (typeof value !== 'string' || /[\u0000-\u001f\u007f-\u009f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]/u.test(value) || [...value].some(char => char.codePointAt(0) >= 0xd800 && char.codePointAt(0) <= 0xdfff)) return { error: '대화 이름에는 줄바꿈이나 제어 문자를 사용할 수 없습니다.' };
        const title = value.trim();
        return [...title].length >= 1 && [...title].length <= 100 ? { title } : { error: '대화 이름은 공백을 제외하고 1~100자로 입력해 주세요.' };
    }

    /** [Role] Uses the server model default only when initializing a new choice, never to replace a saved unavailable effort. */
    const initialLevel = model => model && model.default_level || (model && model.levels && model.levels.includes('medium') ? 'medium' : model && model.levels && model.levels[0] || 'default');

    /** [Role] Merges cumulative thoughts and closes them once per turn, across model generations.
     * [Dependencies] Server generation/code-point cursors and a sticky answer_started flag.
     * [Impact] A later tool step cannot erase thoughts or close a manually reopened section.
     */
    function mergeStream(previous, delta) {
        const reset = previous.generation !== delta.generation;
        const answer = (reset ? '' : previous.content) + delta.content;
        const started = previous.answerStarted;
        const hasAnswer = Boolean(delta.content) || Boolean(delta.answer_started);
        return { reasoning: previous.reasoning + delta.reasoning, content: answer,
            generation: delta.generation, r: delta.r, c: delta.c,
            answerStarted: started || hasAnswer, closeThought: !started && hasAnswer };
    }

    const pendingMarkdown = new WeakMap();
    const tableLimit = { columns: 40, rows: 200 };

    /** [MINI-COMMENT: ASSISTANT.CLIENT.FILE.LINK]
     * [EN rev.1]
     * [Role] Maps only exact app-owned file links to a fixed dialog panel.
     * [Dependencies] Two literal workspace paths and the existing my/public CSV export URL.
     * [Impact] Query additions, remote origins, fragments and model HTML cannot choose an endpoint, owner or executable.
     */
    function fileWorkspaceTarget(href) {
        if (href === '/assistant?panel=csv-import') return { panel: 'csv-import' };
        if (href === '/assistant?panel=attachment') return { panel: 'attachment' };
        for (const scope of ['my','public']) if (href === '/api/ai/csv/export?scope=' + scope) return { panel: 'csv-export', scope };
        return null;
    }

    /** [Role] Marks a safely rendered local anchor as a dialog trigger without parsing model attributes. */
    function workspaceLink(anchor, href) {
        const target = fileWorkspaceTarget(href);
        if (target) {
            anchor.dataset.aiWorkspace = target.panel;
            if (target.scope) anchor.dataset.aiScope = target.scope;
            anchor.setAttribute('aria-haspopup', 'dialog');
            anchor.setAttribute('aria-controls', 'ai-file-dialog');
        }
        return anchor;
    }

    /** [Role] Splits unescaped table pipes, retaining escapes until safe inline rendering. */
    function tableCells(line) {
        const source = line.trim();
        const cells = []; let start = 0, pipes = 0;
        for (let i = 0; i < source.length; i++) {
            if (source[i] === '\\') { i++; continue; }
            if (source[i] === '|') { cells.push(source.slice(start, i).trim()); start = i + 1; pipes++; }
        }
        cells.push(source.slice(start).trim());
        if (!pipes) return null;
        if (source.startsWith('|')) cells.shift();
        if (start === source.length) cells.pop();
        return cells;
    }

    /** [Role] Adds text, inline code, emphasis and existing allowlisted local links only. */
    function markdownInline(block, source) {
        const doc = block.ownerDocument;
        const unescape = text => text.replace(/\\([\\|`*])/g, '$1');
        for (const part of source.split(/(`[^`\n]*`|\*\*[^*\n]+\*\*|\[[^\]\n]{1,200}\]\(\/[^\s)\n]{1,200}\))/g)) {
            const link = /^\[([^\]]+)\]\((\/[^)]+)\)$/.exec(part);
            if (part.startsWith('`') && part.endsWith('`') && part.length >= 2) {
                const code = doc.createElement('code'); code.textContent = unescape(part.slice(1, -1)); block.append(code);
            } else if (part.startsWith('**') && part.endsWith('**') && part.length > 4) {
                const strong = doc.createElement('strong'); strong.textContent = unescape(part.slice(2, -2)); block.append(strong);
            } else if (link && (fileWorkspaceTarget(link[2]) || /^(?:\/api\/ai\/equipment\/[1-9]\d*\/files\/[1-9]\d*\/download|\/(?:my_equipment|public_equipment|my_approvals|mypage))$/.test(link[2]))) {
                const anchor = doc.createElement('a'); anchor.href = link[2]; anchor.textContent = unescape(link[1]); block.append(workspaceLink(anchor, link[2]));
            } else block.append(doc.createTextNode(unescape(part || '')));
        }
    }

    /** [MINI-COMMENT: ASSISTANT.CLIENT.MARKDOWN]
     * [EN rev.1]
     * [Role] Renders a bounded DOM-only Markdown subset with pipe tables, alignment, escaped pipes and fenced code.
     * [Dependencies] Safe inline allowlist, completed streaming lines and the existing stable message/details nodes.
     * [Impact] No model HTML is parsed; selected text defers replacement, table scroll survives updates and oversized tables retain an explicit raw-text view.
     */
    function markdown(target, value, { streaming = false } = {}) {
        const doc = target.ownerDocument;
        value = String(value ?? '').replace(/\r\n?/g, '\n');
        const selected = doc.getSelection?.();
        if (selected && !selected.isCollapsed && (target.contains(selected.anchorNode) || target.contains(selected.focusNode))) {
            const pending = pendingMarkdown.get(target);
            if (pending) { pending.value = value; pending.streaming = streaming; }
            else {
                const state = { value, streaming };
                const resume = () => {
                    const selection = doc.getSelection?.();
                    if (target.isConnected && selection && !selection.isCollapsed && (target.contains(selection.anchorNode) || target.contains(selection.focusNode))) return;
                    doc.removeEventListener('selectionchange', resume); pendingMarkdown.delete(target);
                    if (target.isConnected) markdown(target, state.value, { streaming: state.streaming });
                };
                pendingMarkdown.set(target, state); doc.addEventListener('selectionchange', resume);
            }
            return;
        }
        const positions = [...target.querySelectorAll('.ai-table-scroll')].map(node => ({ left: node.scrollLeft, top: node.scrollTop, focused: node === doc.activeElement }));
        const rawPositions = [...target.querySelectorAll('.ai-table-raw')].map(node => ({ open: node.open, top: node.querySelector('pre')?.scrollTop || 0, left: node.querySelector('pre')?.scrollLeft || 0 }));
        const fragment = doc.createDocumentFragment();
        const lines = value.split('\n');
        const complete = index => !streaming || index < lines.length - 1;
        let code = null, fence = null;
        for (let index = 0; index < lines.length; index++) {
            const line = lines[index];
            const marker = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
            if (code) {
                if (marker && marker[1][0] === fence[0] && marker[1].length >= fence.length && !marker[2].trim()) {
                    fragment.append(code); code = null; fence = null;
                } else code.append(doc.createTextNode(line + (index < lines.length - 1 ? '\n' : '')));
                continue;
            }
            if (marker) { code = doc.createElement('pre'); fence = marker[1]; continue; }
            const header = complete(index) && tableCells(line);
            const separator = index + 1 < lines.length && complete(index + 1) && tableCells(lines[index + 1]);
            if (header && separator && header.length && header.length === separator.length && separator.every(cell => /^:?-+:?$/.test(cell))) {
                const start = index; index += 2;
                const rows = [];
                while (index < lines.length && complete(index) && lines[index].trim() && tableCells(lines[index])) { rows.push(tableCells(lines[index])); index++; }
                const source = lines.slice(start, index).join('\n'); index--;
                const clipped = header.length > tableLimit.columns || rows.length > tableLimit.rows || rows.some(row => row.length > header.length);
                if (header.length <= tableLimit.columns) {
                    const wrapper = doc.createElement('div'); wrapper.className = 'ai-table-scroll'; wrapper.tabIndex = 0;
                    wrapper.setAttribute('role', 'region'); wrapper.setAttribute('aria-label', '응답 표 · 가로로 스크롤할 수 있습니다');
                    const table = doc.createElement('table'), head = doc.createElement('thead'), body = doc.createElement('tbody');
                    const appendRow = (parent, cells, heading) => {
                        const row = doc.createElement('tr');
                        header.forEach((_, column) => {
                            const cell = doc.createElement(heading ? 'th' : 'td');
                            if (heading) cell.setAttribute('scope', 'col');
                            const align = separator[column];
                            cell.className = align.startsWith(':') && align.endsWith(':') ? 'ai-align-center' : align.endsWith(':') ? 'ai-align-right' : 'ai-align-left';
                            markdownInline(cell, cells[column] || ''); row.append(cell);
                        });
                        parent.append(row);
                    };
                    appendRow(head, header, true); rows.slice(0, tableLimit.rows).forEach(row => appendRow(body, row, false));
                    table.append(head, body); wrapper.append(table); fragment.append(wrapper);
                }
                if (clipped) {
                    const raw = doc.createElement('details'); raw.className = 'ai-table-raw';
                    const summary = doc.createElement('summary'); summary.textContent = header.length > tableLimit.columns ? '열이 많은 표입니다. 전체 원문 보기' : `표는 최대 ${tableLimit.rows}행과 머리글 열까지 표시합니다. 전체 원문 보기`;
                    const original = doc.createElement('pre'); original.textContent = source; raw.append(summary, original); fragment.append(raw);
                }
                continue;
            }
            const heading = /^(#{1,4})\s+(.+)$/.exec(line);
            const bullet = /^\s*(?:[-*]|\d+\.)\s+(.+)$/.exec(line);
            const block = doc.createElement(heading ? 'h3' : bullet ? 'li' : 'p');
            const source = heading ? heading[2] : bullet ? bullet[1] : line;
            markdownInline(block, source);
            fragment.append(block);
        }
        if (code) fragment.append(code);
        target.replaceChildren(fragment);
        target.querySelectorAll('.ai-table-scroll').forEach((node, index) => {
            if (!positions[index]) return;
            node.scrollLeft = positions[index].left; node.scrollTop = positions[index].top;
            if (positions[index].focused) node.focus({ preventScroll: true });
        });
        target.querySelectorAll('.ai-table-raw').forEach((node, index) => {
            if (!rawPositions[index]) return;
            node.open = rawPositions[index].open; const original = node.querySelector('pre');
            original.scrollTop = rawPositions[index].top; original.scrollLeft = rawPositions[index].left;
        });
    }

    /** [MINI-COMMENT: ASSISTANT.CLIENT.VIEWPORT]
     * [EN rev.6]
     * [Role] Fits the assistant to measured viewport space and keeps a focused mobile composer above a reduced visible area.
     * [Dependencies] Existing CSS minimums, composer focus, Send-only pointer/click lifecycle, bounded abandoned-activation recovery, actual frame geometry, ResizeObserver and batched animation frames.
     * [Impact] Normal/zoom minimum fallback is preserved; focused mobile compact fitting bounds the textarea with native inner scrolling and reserves chat space. A Send gesture retains geometry through default click activation; cancellation/outside release/blur recover immediately, and teardown releases every listener/timer without changing drafts, selection, scroll or network state.
     */
    function fitViewport(root) {
        const pane = root.querySelector('#ai-scroll'), viewport = window.visualViewport;
        const composer = root.querySelector('#ai-form'), input = root.querySelector('#ai-input');
        const originalInputMaximum = input?.style.maxHeight || '';
        let frame = null, stopped = false, pointerHeld = false, heldPointerId = null, awaitingActivation = false, activationRecovery = null;
        const pixels = value => Number.parseFloat(value) || 0;
        const setStyle = (name, value) => { if (root.style.getPropertyValue(name) !== value) root.style.setProperty(name,value); };
        const setData = (name, value) => { if (root.dataset[name] !== String(value)) root.dataset[name] = String(value); };
        const measure = () => {
            frame = null; if (stopped || !root.isConnected || !pane || pointerHeld) return;
            const style = getComputedStyle(root), box = root.getBoundingClientRect();
            let bottom = pixels(style.marginBottom);
            for (let ancestor = root.parentElement; ancestor; ancestor = ancestor.parentElement) {
                const parentStyle = getComputedStyle(ancestor);
                bottom += pixels(parentStyle.paddingBottom) + pixels(parentStyle.borderBottomWidth) + pixels(parentStyle.marginBottom);
                if (ancestor === document.body) break;
            }
            const height = viewport?.height || window.innerHeight;
            const available = Math.floor(height - Math.max(0, box.top + window.scrollY) - bottom - 1);
            const unzoomed = !viewport || Math.abs(viewport.scale - 1) < .01;
            const mobileFocus = window.matchMedia('(max-width:760px)').matches && composer?.contains(document.activeElement) && unzoomed;
            let fixed = Math.max(0,box.height - pane.getBoundingClientRect().height);
            const baseMinimum = pixels(style.getPropertyValue('--ai-min-height'));
            let minimum = Math.ceil(Math.max(baseMinimum,fixed + 120));
            let fittedAvailable = available, compact = false;
            if (mobileFocus && input && available < minimum) {
                // The visual viewport can pan independently of the layout viewport while the keyboard is open.
                const visibleAvailable = Math.floor((viewport?.offsetTop || 0) + height - box.top - bottom - 1);
                const inputHeight = input.getBoundingClientRect().height;
                const inputFloor = Math.max(52,pixels(getComputedStyle(input).minHeight));
                const inputBudget = Math.floor(visibleAvailable - (fixed - inputHeight) - 48);
                if (inputBudget >= inputFloor) {
                    const maximumInput = Math.min(160,inputBudget) + 'px';
                    if (input.style.maxHeight !== maximumInput) input.style.maxHeight = maximumInput;
                    fixed = Math.max(0,root.getBoundingClientRect().height - pane.getBoundingClientRect().height);
                    minimum = Math.ceil(fixed + 48);
                    compact = visibleAvailable >= minimum;
                    if (compact) fittedAvailable = visibleAvailable;
                }
            }
            if (!compact && input && input.style.maxHeight !== originalInputMaximum) {
                input.style.maxHeight = originalInputMaximum;
                fixed = Math.max(0,root.getBoundingClientRect().height - pane.getBoundingClientRect().height);
                minimum = Math.ceil(Math.max(baseMinimum,fixed + 120));
            }
            const maximum = Number.parseFloat(style.maxHeight);
            setStyle('--ai-measured-min-height',minimum + 'px');
            const fits = unzoomed && fittedAvailable >= minimum;
            if (fits) setStyle('--ai-fitted-height',Math.max(minimum,Math.min(fittedAvailable,Number.isFinite(maximum) ? maximum : fittedAvailable)) + 'px');
            else if (root.style.getPropertyValue('--ai-fitted-height')) root.style.removeProperty('--ai-fitted-height');
            setData('viewportFit',fits ? 'fit' : 'minimum'); setData('viewportCompact',compact); setData('viewportBaseMinimum',Math.ceil(baseMinimum)); setData('viewportAvailable',fittedAvailable); setData('viewportMinimum',minimum);
        };
        const queue = () => { if (!stopped && frame === null) frame = requestAnimationFrame(measure); };
        const sendTarget = target => target instanceof Element ? target.closest('#ai-send') : null;
        const releasePointer = () => {
            clearTimeout(activationRecovery); activationRecovery = null;
            if (pointerHeld) { pointerHeld = false; heldPointerId = null; awaitingActivation = false; queue(); }
        };
        const holdPointer = event => {
            const target = sendTarget(event.target);
            if (!target || target.disabled || !composer?.contains(target) || event.isPrimary === false) return;
            clearTimeout(activationRecovery); activationRecovery = null;
            pointerHeld = true; heldPointerId = event.pointerId; awaitingActivation = false;
        };
        const finishPointer = event => {
            if (!pointerHeld || event.pointerId !== heldPointerId) return;
            const target = sendTarget(document.elementFromPoint(event.clientX,event.clientY));
            if (!target || target.disabled || !composer?.contains(target)) { releasePointer(); return; }
            // Touch compatibility clicks may run after pointerup/lostcapture in a later task.
            // Keep layout fixed through default form activation; this UI-only bound releases an abandoned gesture.
            awaitingActivation = true;
            clearTimeout(activationRecovery); activationRecovery = setTimeout(releasePointer,600);
        };
        const cancelPointer = event => { if (pointerHeld && event.pointerId === heldPointerId) releasePointer(); };
        const lostPointer = event => { if (!awaitingActivation) cancelPointer(event); };
        const completeActivation = event => { if (pointerHeld && sendTarget(event.target)) releasePointer(); };
        const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(queue) : null;
        for (const element of [root,root.parentElement,pane,document.querySelector('nav[aria-label="전역 네비게이션"]')]) if (element) observer?.observe(element);
        window.addEventListener('resize',queue); window.addEventListener('orientationchange',queue);
        root.addEventListener('focusin',queue); root.addEventListener('focusout',queue); root.addEventListener('pointerdown',holdPointer);
        window.addEventListener('pointerup',finishPointer,true); window.addEventListener('pointercancel',cancelPointer,true); window.addEventListener('lostpointercapture',lostPointer,true); window.addEventListener('click',completeActivation,true); window.addEventListener('contextmenu',releasePointer,true); window.addEventListener('blur',releasePointer);
        viewport?.addEventListener('resize',queue); viewport?.addEventListener('scroll',queue);
        document.fonts?.addEventListener('loadingdone',queue); document.fonts?.ready.then(queue);
        queue();
        return () => {
            stopped = true; if (frame !== null) cancelAnimationFrame(frame); observer?.disconnect();
            window.removeEventListener('resize',queue); window.removeEventListener('orientationchange',queue);
            root.removeEventListener('focusin',queue); root.removeEventListener('focusout',queue); root.removeEventListener('pointerdown',holdPointer);
            window.removeEventListener('pointerup',finishPointer,true); window.removeEventListener('pointercancel',cancelPointer,true); window.removeEventListener('lostpointercapture',lostPointer,true); window.removeEventListener('click',completeActivation,true); window.removeEventListener('contextmenu',releasePointer,true); window.removeEventListener('blur',releasePointer);
            clearTimeout(activationRecovery); activationRecovery = null; pointerHeld = false; heldPointerId = null; awaitingActivation = false;
            if (input) input.style.maxHeight = originalInputMaximum;
            viewport?.removeEventListener('resize',queue); viewport?.removeEventListener('scroll',queue); document.fonts?.removeEventListener('loadingdone',queue);
        };
    }

    /** [MINI-COMMENT: ASSISTANT.CLIENT.COMPOSER.HEIGHT] [EN rev.1]
     * [Role] Sizes the composer to its current draft and returns an empty composer to the default CSS height.
     * [Dependencies] Textarea rows/min-height/max-height CSS and the existing 160px draft growth limit.
     * [Impact] Programmatic clears no longer retain a previous long-draft height; draft text, selection, focus and network state are unchanged, and viewport fitting reacts through its existing ResizeObserver.
     */
    function fitInputHeight(input) {
        input.style.height = '';
        if (input.value) input.style.height = Math.min(input.scrollHeight, 160) + 'px';
    }

    /** [MINI-COMMENT: ASSISTANT.CLIENT.SCROLL.FOLLOW] [EN rev.1]
     * [Role] Keeps one scroll container on its newest output until the reader scrolls away, and resumes once the reader returns to the end.
     * [Dependencies] Native wheel/touch/key/pointer/scroll events on that container only, nested scroll ownership, and callers that apply output through keep().
     * [Impact] Streaming never pulls a reader back after an upward gesture; inner reasoning/table/code scrollers keep their own gestures; clamps caused by shorter content are not mistaken for reading, and the only timer is one bounded catch-up after a gesture.
     */
    function scrollFollower(element, { edge = 24, quiet = 450 } = {}) {
        // pinned: follow new output. top: last observed position, used to tell upward reading from downward/clamped movement.
        const state = { pinned: true, top: element.scrollTop, intent: -Infinity, timer: null, touchY: null };
        const now = () => performance.now();
        const remaining = () => element.scrollHeight - element.scrollTop - element.clientHeight;
        const holding = () => now() - state.intent < quiet;
        // A nested scroller that can still move in the gesture direction owns that gesture; at its boundary the browser chains to this container.
        const nested = (target, delta) => {
            for (let node = target instanceof Element ? target : target?.parentElement; node && node !== element; node = node.parentElement) {
                if (node.scrollHeight <= node.clientHeight + 1 || !/(auto|scroll)/.test(getComputedStyle(node).overflowY)) continue;
                if (delta < 0 ? node.scrollTop > 0 : node.scrollTop + node.clientHeight < node.scrollHeight - 1) return true;
            }
            return false;
        };
        const leave = () => { state.pinned = false; clearTimeout(state.timer); state.timer = null; };
        const toEnd = () => { element.scrollTop = element.scrollHeight; state.top = element.scrollTop; };
        // While a gesture is in progress the pinned view waits, then catches up once; the timer stops when detached or removed.
        const catchUp = () => {
            if (state.timer !== null) return;
            state.timer = setTimeout(() => {
                state.timer = null;
                if (!element.isConnected || !state.pinned) return;
                if (holding()) catchUp(); else toEnd();
            }, quiet);
        };
        // Upward movement detaches only when this container can actually move up; a short, unscrollable view stays pinned.
        const upward = target => {
            if (nested(target, -1)) return;
            state.intent = now();
            if (element.scrollTop > 0) leave();
        };
        element.addEventListener('wheel', event => { if (event.deltaY < 0) upward(event.target); }, { passive: true });
        element.addEventListener('touchstart', event => { state.touchY = event.touches[0]?.clientY ?? null; state.intent = now(); }, { passive: true });
        element.addEventListener('touchmove', event => {
            const y = event.touches[0]?.clientY;
            if (y === undefined) return;
            // A finger moving down scrolls the content up.
            const delta = state.touchY === null ? 0 : state.touchY - y;
            state.touchY = y; state.intent = now();
            if (delta < 0) upward(event.target);
        }, { passive: true });
        const release = () => { state.touchY = null; state.intent = now(); };
        element.addEventListener('touchend', release, { passive: true });
        element.addEventListener('touchcancel', release, { passive: true });
        // A press on the container itself is a scrollbar drag; presses on content remain ordinary reading or selection.
        element.addEventListener('pointerdown', event => { if (event.target === element) state.intent = now(); });
        element.addEventListener('keydown', event => {
            const target = event.target instanceof Element ? event.target : null;
            if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || target?.closest('input,textarea,select,[contenteditable]')) return;
            if (event.key === ' ' && target?.closest('button,a,summary')) return;
            if (['ArrowUp', 'PageUp', 'Home'].includes(event.key) || event.key === ' ' && event.shiftKey) upward(target);
        });
        element.addEventListener('scroll', () => {
            const top = element.scrollTop, movedUp = top < state.top - 1;
            if (remaining() <= edge && !(movedUp && holding())) state.pinned = true;
            else if (movedUp) leave();
            state.top = top;
        }, { passive: true });
        return {
            get pinned() { return state.pinned; },
            /** [Role] Applies one output change, then follows the end or restores the reader's exact position. */
            keep(action) {
                const position = element.scrollTop, result = action();
                if (state.pinned && !holding()) toEnd();
                else { element.scrollTop = position; state.top = element.scrollTop; if (state.pinned) catchUp(); }
                return result;
            },
            /** [Role] Sets the follow state after a caller positions the container itself (open, restore, review). */
            stick(pinned) { if (pinned) state.pinned = true; else leave(); state.top = element.scrollTop; },
        };
    }

    /** [MINI-COMMENT: ASSISTANT.CLIENT.INPUT.SHORTCUTS] [EN rev.3]
     * [Role] Resolves physical Enter and explicit mobile line-break intents through the same guarded form while retaining native newlines/IME confirmation.
     * [Dependencies] Account action, composition/focus/keyboard/editing events, exact pre-edit snapshots and the existing submit latch.
     * [Impact] Paired events never duplicate a send; focus loss releases stale IME state, and only an exact noncancelable newline edit may be restored before submission. Unrecognized edits remain untouched.
     */
    function bindInputShortcuts(input, form, action, canSubmit) {
        let composing = false, compositionEnded = false, resetComposition = null, keyIntent = null, resetIntent = null, pendingEdit = null;
        const clearCompositionEnd = () => { compositionEnded = false; clearTimeout(resetComposition); };
        const clearIntent = () => { keyIntent = null; clearTimeout(resetIntent); };
        const releaseIntent = () => { clearTimeout(resetIntent); resetIntent = setTimeout(clearIntent, 0); };
        const reset = () => { composing = false; clearCompositionEnd(); clearIntent(); pendingEdit = null; };
        const mode = () => action() === 'newline' ? 'newline' : 'send';
        const sends = shift => (mode() === 'send') !== Boolean(shift);
        const send = () => { if (!input.disabled && !input.readOnly && canSubmit()) form.requestSubmit(); };
        const start = () => { composing = true; clearCompositionEnd(); clearIntent(); pendingEdit = null; };
        const end = () => {
            composing = false; compositionEnded = true;
            // Some IMEs finish composition before dispatching the same Enter keydown.
            clearTimeout(resetComposition); resetComposition = setTimeout(clearCompositionEnd, 0);
        };
        const keyup = event => { if (event.key === 'Enter' || event.keyCode === 229) { clearCompositionEnd(); clearIntent(); } };
        const keydown = event => {
            pendingEdit = null; clearIntent();
            if (event.key !== 'Enter' && event.keyCode !== 229 && event.key !== 'Unidentified') { clearCompositionEnd(); return; }
            keyIntent = { shift: event.shiftKey, repeat: event.repeat, handled: false,
                suppressed: event.defaultPrevented || event.ctrlKey || event.altKey || event.metaKey || event.isComposing || composing || compositionEnded };
            // IME/legacy229 keys alone cannot authorize sending. A later plain editing intent may do so.
            if (keyIntent.suppressed || event.key !== 'Enter' || event.keyCode === 229) return;
            keyIntent.handled = true; keyIntent.sends = sends(event.shiftKey);
            if (!keyIntent.sends) return;
            event.preventDefault();
            releaseIntent();
            if (!event.repeat) send();
        };
        /** [Role] Captures the exact native newline replacement without inferring intent from user text. [Dependencies] Textarea UTF-16 selection. [Impact] Any intervening or different edit invalidates restoration and submission. */
        const captureEdit = (event, submit) => {
            const value = input.value, start = input.selectionStart, end = input.selectionEnd;
            pendingEdit = { value, start, end, direction: input.selectionDirection, type: event.inputType, mode: mode(), submit,
                expected: value.slice(0, start) + '\n' + value.slice(end), cursor: start + 1 };
        };
        const beforeinput = event => {
            pendingEdit = null;
            if (!['insertLineBreak', 'insertParagraph'].includes(event.inputType)) { clearIntent(); return; }
            const intent = keyIntent;
            if (event.defaultPrevented || event.isComposing || composing || compositionEnded || intent?.suppressed) return;
            const shouldSend = intent?.handled ? intent.sends : sends(intent?.shift);
            if (!shouldSend) return;
            const submit = !intent?.handled && !intent?.repeat;
            if (intent) { intent.handled = true; intent.sends = true; releaseIntent(); }
            if (event.cancelable) { event.preventDefault(); if (submit) send(); }
            else captureEdit(event, submit);
        };
        const edited = event => {
            const pending = pendingEdit; pendingEdit = null; clearIntent();
            if (!pending || event.isComposing || composing || compositionEnded || event.inputType !== pending.type || mode() !== pending.mode ||
                input.value !== pending.expected || input.selectionStart !== pending.cursor || input.selectionEnd !== pending.cursor) return;
            input.value = pending.value; fitInputHeight(input); input.setSelectionRange(pending.start, pending.end, pending.direction);
            if (pending.submit) send();
        };
        input.addEventListener('compositionstart', start); input.addEventListener('compositionend', end);
        input.addEventListener('keydown', keydown); input.addEventListener('keyup', keyup);
        input.addEventListener('beforeinput', beforeinput); input.addEventListener('input', edited); input.addEventListener('blur', reset);
        const view = input.ownerDocument?.defaultView; view?.addEventListener('blur', reset);
        return () => {
            reset();
            input.removeEventListener('compositionstart', start); input.removeEventListener('compositionend', end);
            input.removeEventListener('keydown', keydown); input.removeEventListener('keyup', keyup);
            input.removeEventListener('beforeinput', beforeinput); input.removeEventListener('input', edited); input.removeEventListener('blur', reset);
            view?.removeEventListener('blur', reset);
        };
    }

    /** Remove only an unambiguous bold wrapper around the leading mail header or its label. */
    function plainMailSubject(content) {
        const header = /^([ \t\r\n]*)\*\*(Subject|제목)(\*\*[ \t]*[:：]|[ \t]*[:：](?:\*\*)?)([^\r\n\u2028\u2029]*)/iu;
        return content.replace(header, (line, prefix, label, colon, title) => {
            const indent = prefix.slice(Math.max(prefix.lastIndexOf('\r'), prefix.lastIndexOf('\n')) + 1);
            if (indent.includes('\t') || indent.length >= 4 || !title.trim()) return line;
            if (colon.includes('**')) {
                if (colon.endsWith('**') && title.startsWith('*')) return line;
                return prefix + label + colon.replace('**', '') + title;
            }

            const close = /(?<=[^\s*\\])\*\*[ \t]*$/.exec(title);
            if (!close) return line;
            const value = title.slice(0, close.index);
            // A second possible closing mark makes the outer pair ambiguous. Backtick
            // spans, escaped stars and directory wildcards can contain literal pairs.
            let codeWidth = 0;
            for (const token of value.matchAll(/`+|\*{2,}/g)) {
                const mark = token[0];
                if (codeWidth) {
                    if (mark[0] === '`' && mark.length === codeWidth) codeWidth = 0;
                    continue;
                }
                let start = token.index;
                while (value[start - 1] === '\\') start--;
                const width = mark.length - (token.index - start) % 2;
                if (mark[0] === '`') codeWidth = width;
                else if (width >= 2) {
                    const glob = mark === '**' && value[token.index + 2] === '/' &&
                        (token.index === 0 || /[\s/]/.test(value[token.index - 1]));
                    if (!glob) return line;
                }
            }
            return codeWidth ? line : prefix + label + colon + value + title.slice(close.index + 2);
        });
    }

    function renderAnswer(element, content, source, options) {
        if (source?.mail_translation) {
            element.style.whiteSpace = 'pre-wrap';
            element.textContent = options?.streaming || options?.complete === false ? content : plainMailSubject(content);
        } else {
            markdown(element, content, options);
        }
    }

    function mailStatus(job) {
        if (!job?.source?.mail_translation) return '';
        if (job.state === 'done') return ' · 메일 번역';
        if (job.state === 'queued' || job.state === 'running') return ' · 번역 대기/생성 중';
        return ' · 번역 미완료' + (job.error ? ' · ' + job.error : '');
    }

    /** [Role] Formats failed, cancelled, draining, and recovery-required job metadata for message-level and progress-bar notices.
     * [Dependencies] Server job projection fields (state, error, error_code) and bounded uppercase error-code token allowlist.
     * [Impact] Keeps failure reasons and sanitized error codes readable across turns and read-only views without altering mailStatus.
     */
    function formatJobFailure(job) {
        if (!job || !['failed', 'cancelled', 'draining', 'recovery_required'].includes(job.state)) return null;
        // 허용된 대문자·숫자·밑줄 오류 코드만 통과시켜 비정상 문자열이나 제어문자가 배지에 노출되지 않도록 제한한다.
        const code = typeof job.error_code === 'string' && /^[A-Z0-9_]{2,64}$/.test(job.error_code) ? job.error_code : '';
        const confirmedIncomplete = job.state === 'failed' && ['STREAM_INCOMPLETE', 'CONNECTION_TIMEOUT', 'CONNECTION_FAILED'].includes(code);
        const rawError = typeof job.error === 'string' ? job.error.trim() : '';
        // 이미 종료 확인이 완료된 failed 상태에서는 구 안내 문구만 화면에서 걷어내고 새 요청 가능 안내를 덧붙인다.
        const cause = confirmedIncomplete ? rawError.replace(/ 이전 요청의 종료 확인이 필요합니다\.$/u, '').trim() : rawError;
        const recoveredText = confirmedIncomplete ? '이전 요청의 종료가 확인되었습니다. 이 대화에서 새 요청을 보낼 수 있습니다.' : '';
        const heading = {
            failed: '작업 중단됨',
            cancelled: '작업 취소됨',
            recovery_required: '작업 중단됨 · 종료 확인 필요',
            draining: '작업 중단됨 · 응답 종료 확인 중',
        }[job.state];
        const defaultReason = {
            failed: '응답을 완료하지 못했습니다.',
            cancelled: '사용자의 요청으로 작업을 중단했습니다. 이미 적용된 결과는 유지됩니다.',
            recovery_required: '이 요청의 종료 확인이 필요합니다. 관리자에게 문의해 주세요.',
            draining: '이 요청의 응답 종료를 확인하고 있습니다.',
        }[job.state];
        const detail = cause || defaultReason;
        return { state: job.state, heading, detail, recoveredText, code, confirmedIncomplete };
    }

    if (typeof module !== 'undefined' && module.exports) module.exports = { mergeStream, markdown, fileWorkspaceTarget, conversationTitleInput, bindInputShortcuts, renderAnswer, mailStatus, formatJobFailure, scrollFollower };
    if (typeof document === 'undefined') return;

    /** [Role] Initializes this standalone screen, preserving drafts/details/scroll across incremental polling. */
    async function initialize() {
        const root = document.getElementById('equipment-ai');
        if (!root) return;
        const $ = id => document.getElementById(id);
        // Remove legacy opt-in controls when a running server still holds the earlier template in cache.
        $('ai-web-search')?.remove(); $('ai-web-search-help')?.remove();
        // Cached server templates may precede these static assets during an idle-safe hot deployment.
        if (!$('ai-refresh-state')) {
            const refreshState = document.createElement('button');
            refreshState.id = 'ai-refresh-state'; refreshState.type = 'button'; refreshState.className = 'ai-button'; refreshState.hidden = true;
            refreshState.textContent = '상태 다시 확인'; refreshState.title = '이 대화의 현재 요청 상태를 다시 확인합니다. 요청을 다시 보내거나 종료하지 않습니다.';
            $('ai-progress').append(refreshState);
        }
        const csrf = root.dataset.csrf;
        const disposeViewport = fitViewport(root);
        // One reader-owned follow state for the conversation pane; each assistant reasoning box owns its own (messageNode).
        const paneFollow = scrollFollower($('ai-scroll'));
        const nodes = new Map(), streams = new Map(), cards = new Map(), presenters = new Map();
        const history = { active: { items: new Map(), cursor: null, depth: 1, request: 0, pending: null }, trash: { items: new Map(), cursor: null, depth: 1, request: 0, pending: null } };
        const uncertainLifecycle = new Map();
        const trashSelection = new Set();
        const terminal = new Set(['done', 'failed', 'cancelled', 'waiting_confirmation']);
        let conversation = null, activeJob = null, timer = null, disposed = false, polling = null;
        let selection = 0, requestKey = null, csvToken = null, retryDelay = 1500, accountContext = null, identityTimer = null, checkingIdentity = false;
        let historyView = 'active', conversationView = 'active', conversationMeta = null, nextBefore = null, loadingHistory = false;
        let lifecycleBusy = false, lifecycleIntent = false, syncingLifecycle = false, dialogResolve = null, dialogFocus = null, lifecycleChannel = null, invalidationPending = false;
        let modelChoices = [], modelId = null, defaultModel = null, modelRevision = 0, modelUnavailable = false, changingModel = false, openingConversation = false, unattributedSelection = false, capabilities = null;
        let inventoryReady = false, loadingModels = false, modelsPromise = null, inventoryError = '', currentNoticeSource = null, submitting = false;
        let inventoryExpires = 0, inventoryTimer = null, draftSelectionEdited = false;
        let entryState = 'loading', entryGeneration = 0, entryRetry = null, uncertainFirst = null;
        const hasDestination = () => entryState === 'draft' || entryState === 'ready';
        const canSteer = () => !openingConversation || !hasDestination();
        let enterAction = 'send';
        let fileEpoch = 0, fileBusy = false, filePanel = null, fileFocus = null, csvFileVersion = 0;
        let renameContext = null, renameBusy = false, renameFocus = null, bulkStopRequested = false;
        const controller = new AbortController();

        /** [MINI-COMMENT: ASSISTANT.CLIENT.INPUT.SETTINGS] [EN rev.5]
         * [Role] Applies the current account's server setting without allocating composer guidance space.
         * [Dependencies] Owner-scoped HTML bootstrap, session_timer's account-local userSettings and roadmap_preferences' bounded settings event.
         * [Impact] The initial keystroke honors a saved mode even before settings fetch completes; unset modes default to send. Keyboard metadata uses no visible footer and cached guidance is removed without changing drafts or active requests.
         */
        function applyInputSettings(settings) {
            if (disposed || !$('ai-input') || !$('ai-form')) return;
            enterAction = settings?.ai_enter_action === 'newline' ? 'newline' : 'send';
            $('ai-input-shortcut')?.remove();
            const describedBy = new Set(($('ai-input').getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean));
            describedBy.delete('ai-input-shortcut'); $('ai-input').setAttribute('aria-describedby', [...describedBy].join(' '));
            $('ai-input').setAttribute('enterkeyhint', enterAction === 'send' ? 'send' : 'enter');
            $('ai-input').setAttribute('aria-keyshortcuts', enterAction === 'send' ? 'Enter' : 'Shift+Enter');
        }
        const earlyInputAction = window.userSettings?.ai_enter_action;
        applyInputSettings({ ai_enter_action: ['newline', 'send'].includes(earlyInputAction) ? earlyInputAction : root.dataset.enterAction });
        window.addEventListener('user-settings-applied', event => applyInputSettings(event.detail), { signal: controller.signal });
        const labels = { equipment_create: '내 장비 등록', equipment_update: '내 장비 정보 수정', equipment_status: '내 장비 상태 변경',
            catalog_request: '카탈로그 등록 신청', option_request: '옵션 등록 신청', preferences: '내 설정 변경', csv_export: 'CSV 내보내기' };
        const fields = { equipment_id: '장비 번호', name: '장비 이름', option_id: '옵션 번호', serial_number: '시리얼 번호', purchase_date: '구입일',
            warranty_end_date: '보증 종료일', replacement_due_date: '교체 예정일', memo: '메모', is_public: '공개 여부', is_draft: '임시저장',
            status: '상태', reason: '변경 사유', kind: '신청 종류', category_id: '카테고리 번호', manufacturer_id: '제조사 번호', parent_id: '상위 노드 번호',
            lineup_node_id: '모델 노드 번호', option_name: '옵션 이름', specs: '사양', theme: '테마', layout_skin: '화면 구성', deadline_email_opt_in: '기한 알림 수신', scope: '조회 범위' };

        /** [Role] Shows safe text feedback; source-specific recovery clears only its own current notice, while a generic reset retains its existing unconditional behavior. */
        function notice(message = '', source = 'general') {
            if (!message && source !== 'general' && currentNoticeSource !== source) return;
            currentNoticeSource = message ? source : null;
            $('ai-notice').textContent = message; $('ai-notice').hidden = !message;
        }

        /** [Role] Keeps the complete current title available when the compact mobile heading is visually truncated. */
        function setConversationTitle(title) {
            const heading = $('ai-title'), fullTitle = String(title ?? '');
            heading.textContent = fullTitle; heading.title = fullTitle; heading.setAttribute('aria-label', fullTitle);
        }
        /** Shows only the resolved reader, an unsaved draft, or an actionable loading/error state. */
        function showEntry(state, message = '', retry = null) {
            entryState = state; entryRetry = retry; root.dataset.entry = state;
            $('ai-title').hidden = !hasDestination();
            $('ai-entry').hidden = hasDestination();
            $('ai-entry-text').textContent = message;
            $('ai-entry-retry').hidden = !retry;
            if (!hasDestination()) $('ai-welcome').hidden = true;
        }
        $('ai-entry-retry').addEventListener('click', () => entryRetry?.());

        /** [Role] Adds lifecycle UI with DOM-only text so this module owns its controls without parsing user titles as HTML. */
        function installConversationControls() {
            const button = (id, text, classes = 'ai-button') => {
                const element = document.createElement('button'); element.type = 'button'; element.id = id; element.className = classes; element.textContent = text; return element;
            };
            const rename = button('ai-rename-current', '✎', 'ai-button ai-rename-action');
            rename.title = '대화 세션의 이름 변경'; rename.setAttribute('aria-label', rename.title);
            $('ai-trash-current').before(rename);
            const group = document.createElement('div'); group.id = 'ai-trash-selection-controls'; group.className = 'ai-trash-selection-controls'; group.hidden = true;
            group.setAttribute('role', 'group'); group.setAttribute('aria-label', '불러온 휴지통 대화 선택');
            const label = document.createElement('label'); label.className = 'ai-trash-select-all-label';
            const all = document.createElement('input'); all.id = 'ai-trash-select-all'; all.type = 'checkbox';
            const range = document.createElement('span'); range.id = 'ai-trash-select-all-label'; label.append(all, range);
            const count = document.createElement('p'); count.id = 'ai-trash-selected-count'; count.setAttribute('role', 'status'); count.setAttribute('aria-live', 'polite');
            const actions = document.createElement('div'); actions.className = 'ai-trash-bulk-actions';
            actions.append(button('ai-trash-bulk-restore', '선택 항목 전체 복구'), button('ai-trash-bulk-purge', '선택 항목 전체 영구삭제', 'ai-button ai-danger'));
            group.append(label, count, actions); $('ai-conversations').before(group);
            const dialog = document.createElement('dialog'); dialog.id = 'ai-rename-dialog'; dialog.className = 'ai-dialog ai-lifecycle-dialog';
            dialog.setAttribute('aria-labelledby', 'ai-rename-title'); dialog.setAttribute('aria-describedby', 'ai-rename-current-title ai-rename-error');
            const form = document.createElement('form'); form.id = 'ai-rename-form';
            const title = document.createElement('h2'); title.id = 'ai-rename-title'; title.textContent = '대화 세션의 이름 변경';
            const current = document.createElement('p'); current.id = 'ai-rename-current-title';
            const inputLabel = document.createElement('label'); inputLabel.htmlFor = 'ai-rename-input'; inputLabel.textContent = '대화 이름 (1~100자)';
            const input = document.createElement('input'); input.id = 'ai-rename-input'; input.name = 'title'; input.type = 'text'; input.maxLength = 200; input.autocomplete = 'off'; input.required = true;
            const error = document.createElement('p'); error.id = 'ai-rename-error'; error.setAttribute('role', 'alert');
            const footer = document.createElement('div'); footer.className = 'ai-dialog-actions';
            const save = button('ai-rename-save', '저장'); save.type = 'submit';
            footer.append(button('ai-rename-cancel', '취소'), save); form.append(title, current, inputLabel, input, error, footer); dialog.append(form); root.append(dialog);
            const stop = button('ai-bulk-stop', '남은 항목 중단'); stop.hidden = true;
            $('ai-dialog-cancel').before(stop);
        }
        installConversationControls();

        /** [Role] Limits select-all to currently loaded, revision-known trash and keeps unresolved operations out of new batches. */
        function selectableTrash() {
            return [...history.trash.items.values()].filter(item => Number.isSafeInteger(item.lifecycle_revision) && item.lifecycle_revision >= 0 && !uncertainLifecycle.has(item.id));
        }

        /** [Role] Preserves valid ID selections through rerenders and reports loaded scope, partial selection and uncertain items. */
        function trashSelectionControls() {
            for (const id of trashSelection) if (!history.trash.items.has(id)) trashSelection.delete(id);
            const items = selectableTrash(), selected = items.filter(item => trashSelection.has(item.id)).length;
            const unresolved = [...trashSelection].filter(id => uncertainLifecycle.has(id)).length;
            const locked = submitting || lifecycleBusy || lifecycleIntent || openingConversation || changingModel;
            $('ai-trash-selection-controls').hidden = historyView !== 'trash';
            $('ai-trash-select-all-label').textContent = `불러온 ${history.trash.items.size}개 전체 선택`;
            $('ai-trash-select-all').checked = Boolean(items.length) && selected === items.length;
            $('ai-trash-select-all').indeterminate = selected > 0 && selected < items.length;
            $('ai-trash-select-all').disabled = locked || !items.length;
            $('ai-trash-selected-count').textContent = `선택 ${trashSelection.size}개${unresolved ? ` · 확인 중 ${unresolved}개` : ''}`;
            for (const id of ['ai-trash-bulk-restore', 'ai-trash-bulk-purge']) $(id).disabled = locked || !selected;
            root.querySelectorAll('.ai-trash-select').forEach(input => {
                input.checked = trashSelection.has(input.dataset.conversationId);
                input.disabled = locked || uncertainLifecycle.has(input.dataset.conversationId);
            });
        }

        /** [Role] Locks all conversation-dependent writes while trash or a mutation result is unresolved. */
        function readOnly() { return conversationView === 'trash' || Boolean(conversationMeta?.is_deleted) || uncertainLifecycle.has(conversation); }

        /** [Role] Formats only server UTC epoch values in the reader's local timezone. */
        function lifecycleDate(epoch) {
            return typeof epoch === 'number' && Number.isFinite(epoch) ? new Date(epoch * 1000).toLocaleString(undefined, { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', timeZoneName: 'short' }) : '서버 확인 필요';
        }

        /** [Role] Updates the selected-conversation lock and exposes only actions valid for its current view. */
        function lifecycleControls() {
            const locked = readOnly() || lifecycleBusy;
            const navigationLocked = submitting || lifecycleBusy || lifecycleIntent || !canSteer() || changingModel;
            $('ai-input').disabled = locked;
            $('ai-form').hidden = readOnly();
            if (readOnly() && (filePanel || $('ai-file-dialog').open)) resetFileWorkspace();
            $('ai-file-controls').disabled = locked || fileBusy;
            root.querySelectorAll('[data-prompt]').forEach(button => { button.disabled = locked; });
            root.querySelectorAll('.ai-confirm').forEach(button => { button.disabled = locked || Number(button.dataset.expires) * 1000 < Date.now(); });
            $('ai-conversation-actions').hidden = !conversation || !conversationMeta;
            $('ai-trash-current').hidden = conversationView !== 'active';
            $('ai-rename-current').hidden = conversationView !== 'active';
            $('ai-restore-current').hidden = $('ai-purge-current').hidden = conversationView !== 'trash';
            for (const id of ['ai-rename-current', 'ai-trash-current', 'ai-restore-current', 'ai-purge-current']) $(id).disabled = navigationLocked || uncertainLifecycle.has(conversation);
            for (const id of ['ai-active-tab', 'ai-trash-tab']) $(id).disabled = navigationLocked;
            $('ai-new').disabled = navigationLocked;
            $('ai-first-uncertain').hidden = entryState !== 'draft' || !uncertainFirst;
            $('ai-first-retry').disabled = submitting;
            root.querySelectorAll('.ai-conversation').forEach(button => { button.disabled = navigationLocked; });
            root.querySelectorAll('[data-lifecycle-action]').forEach(button => {
                button.disabled = navigationLocked || uncertainLifecycle.has(button.dataset.conversationId);
            });
            $('ai-cancel').disabled = locked;
            $('ai-refresh-state').disabled = submitting || locked || syncingLifecycle || openingConversation;
            $('ai-lifecycle-reconcile').hidden = !uncertainLifecycle.size;
            $('ai-lifecycle-reconcile').disabled = submitting || lifecycleBusy || syncingLifecycle;
            const trashText = conversationView === 'trash' && conversationMeta ? `휴지통의 대화입니다. 읽기 전용이며 ${lifecycleDate(conversationMeta.purge_after)}에 보관이 만료됩니다. 이동한 시각부터 30일 동안 보관하며, 만료 시점부터 열람과 복구가 제한됩니다. 취소된 요청과 작업은 복구해도 다시 실행되지 않습니다.` : '';
            $('ai-lifecycle-text').textContent = uncertainLifecycle.size ? '대화 조작의 처리 결과를 확인하지 못했습니다. 자동으로 다시 보내지 않습니다. 처리 결과를 확인해 주세요.' : trashText;
            $('ai-lifecycle-notice').hidden = !uncertainLifecycle.size && !trashText;
            root.setAttribute('aria-busy', String(submitting || lifecycleBusy || openingConversation || entryState === 'loading'));
            trashSelectionControls();
        }

        /** [Role] Presents one native dialog and returns explicit confirmation, with cancel as the destructive-action focus. */
        function lifecycleDialog({ title, message, detail = '', confirm = '확인', cancel = false, danger = false, busy = false }) {
            const dialog = $('ai-lifecycle-dialog');
            $('ai-dialog-title').textContent = title; $('ai-dialog-message').textContent = message; $('ai-dialog-detail').textContent = detail;
            $('ai-dialog-cancel').hidden = !cancel || busy; $('ai-dialog-confirm').hidden = busy;
            $('ai-dialog-confirm').textContent = confirm; $('ai-dialog-confirm').classList.toggle('ai-danger', danger);
            dialog.setAttribute('aria-busy', String(busy));
            if (!dialog.open) { dialogFocus = document.activeElement; dialog.showModal(); }
            (busy ? $('ai-dialog-title') : cancel ? $('ai-dialog-cancel') : $('ai-dialog-confirm')).focus({ preventScroll: true });
            if (busy) return;
            return new Promise(resolve => { dialogResolve = resolve; });
        }

        /** [Role] Finds a visible enabled focus target after a lifecycle refresh replaced or hid the original control. */
        function restoreDialogFocus() {
            const candidates = [dialogFocus, conversationView === 'trash' ? $('ai-restore-current') : $('ai-trash-current'), $('ai-menu-toggle'), conversationView === 'trash' ? $('ai-trash-tab') : $('ai-active-tab'), $('ai-new')];
            const target = candidates.find(node => node?.isConnected && node.matches('button,a[href],input,select,textarea,[tabindex]') && !node.disabled && !node.hidden && node.getClientRects().length);
            target?.focus({ preventScroll: true });
        }

        /** [Role] Resolves dialog input; the mutation finalizer restores focus again after releasing its control lock. */
        function finishDialog(confirmed) {
            const dialog = $('ai-lifecycle-dialog');
            if (dialog.getAttribute('aria-busy') === 'true') return;
            const resolve = dialogResolve; dialogResolve = null; dialog.close();
            restoreDialogFocus();
            if (resolve) resolve(confirmed);
        }

        /** [MINI-COMMENT: ASSISTANT.CLIENT.FILE.WORKSPACE]
         * [EN rev.4]
         * [Role] Opens one user-requested native dialog while retaining the existing file/CSV API boundary.
         * [Dependencies] Current capabilities, owner conversation lifecycle, native dialog focus and a separate operation epoch.
         * [Impact] Closing never resends work; boundaries discard selected files/tokens and reject late previews. A completed write may report its outcome to the same account after a conversation switch, without populating that conversation's file panel. Model/control refreshes retain the pending composer submission lock.
         */
        function openFileWorkspace(panel, scope, trigger) {
            if (disposed || readOnly() || lifecycleBusy || lifecycleIntent || openingConversation || dialogResolve) {
                notice('현재 대화 상태에서는 파일 작업을 열 수 없습니다. 정상 대화에서 다시 요청해 주세요.'); return;
            }
            const exported = panel === 'csv-export' && ['my','public'].includes(scope);
            if (exported ? !(capabilities?.scopes || []).includes(scope) : !['csv-import','attachment'].includes(panel) || !capabilities?.file_tools) {
                notice('이 파일 작업을 사용할 권한이 없거나 현재 비활성 상태입니다.'); return;
            }
            if (fileBusy && filePanel !== panel) { notice('진행 중인 파일 작업의 결과를 확인한 뒤 다른 작업을 열어 주세요.'); return; }
            notice('', 'file');
            if (filePanel !== panel) fileNotice('');
            filePanel = panel;
            $('ai-upload-form').hidden = panel !== 'attachment'; $('ai-csv-form').hidden = panel !== 'csv-import'; $('ai-csv-export').hidden = !exported;
            const descriptions = {
                'csv-import': ['CSV 가져오기', '파일을 선택해 등록 전 내용을 확인하세요. 확인 버튼을 눌러야 본인 장비에 등록됩니다.'],
                attachment: ['내 장비에 파일 첨부', '본인 장비 번호와 첨부할 파일을 선택하세요. 파일은 모델에 보내지 않고 nekohost 관리 채널 서버에 업로드합니다.'],
                'csv-export': ['CSV 내보내기', '선택한 범위를 확인한 뒤 파일을 내려받으세요. 다운로드 시 현재 계정의 권한을 다시 확인합니다.']
            };
            [$('ai-file-title').textContent, $('ai-file-description').textContent] = descriptions[panel];
            if (exported) {
                $('ai-csv-export-scope').textContent = scope === 'my' ? '내보낼 범위: 내 장비' : '내보낼 범위: 공개 장비';
                $('ai-csv-download').href = '/api/ai/csv/export?scope=' + scope;
            }
            const dialog = $('ai-file-dialog');
            if (!dialog.open) { fileFocus = trigger || document.activeElement; dialog.showModal(); }
            $('ai-file-title').focus({ preventScroll: true });
            lifecycleControls();
        }

        /** [Role] Restores a still-visible trigger or the composer after an Escape/close, without changing pending requests. */
        function closeFileWorkspace() {
            if (!$('ai-file-dialog').open) return;
            $('ai-file-dialog').close();
            const target = [fileFocus, $('ai-input'), $('ai-menu-toggle')].find(node => node?.isConnected && !node.disabled && node.getClientRects().length);
            target?.focus({ preventScroll: true });
        }

        /** [Role] Clears all transient file data at an owner/conversation boundary and invalidates late HTTP callbacks. */
        function resetFileWorkspace() {
            ++fileEpoch; ++csvFileVersion; csvToken = null; fileBusy = false; filePanel = null; fileFocus = null;
            const dialog = $('ai-file-dialog');
            if (dialog?.open) dialog.close();
            $('ai-upload-form')?.reset(); $('ai-csv-form')?.reset();
            if ($('ai-csv-preview')) { $('ai-csv-preview').hidden = true; $('ai-csv-preview').textContent = ''; }
            if ($('ai-csv-confirm')) $('ai-csv-confirm').hidden = true;
            if ($('ai-csv-download')) $('ai-csv-download').removeAttribute('href');
            if ($('ai-file-notice')) { $('ai-file-notice').hidden = true; $('ai-file-notice').textContent = ''; }
            dialog?.setAttribute('aria-busy', 'false');
        }

        /** [Role] Keeps result/error feedback inside the popup, announcing completed work outside it if the user closed it. */
        function fileNotice(message) {
            if (disposed) return;
            $('ai-file-notice').textContent = message; $('ai-file-notice').hidden = !message;
            if (message && !$('ai-file-dialog').open) notice(message, 'file');
        }

        /** [Role] Admits one explicit file operation and ignores results whose conversation/account epoch was invalidated. */
        async function fileOperation(message, action, { write = false } = {}) {
            if (fileBusy || disposed || readOnly() || lifecycleBusy || !capabilities?.file_tools || !$('ai-file-dialog').open) return;
            const epoch = fileEpoch, account = accountContext, cid = conversation;
            const current = () => !disposed && epoch === fileEpoch && account === accountContext && cid === conversation && !readOnly();
            fileBusy = true; fileNotice(message); $('ai-file-dialog').setAttribute('aria-busy','true'); lifecycleControls();
            try {
                const outcome = await action(current);
                if (typeof outcome === 'string') {
                    if (current()) fileNotice(outcome);
                    else if (write && !disposed && account === accountContext) notice('이전 대화에서 요청한 파일 작업: ' + outcome, 'file');
                }
            }
            catch (error) {
                if (current()) fileNotice(error.message);
                else if (write && !disposed && account === accountContext) notice('이전 대화에서 요청한 파일 작업: ' + error.message, 'file');
            }
            finally {
                if (current()) { fileBusy = false; $('ai-file-dialog').setAttribute('aria-busy','false'); lifecycleControls(); }
            }
        }

        /** [Role] Renders only published opaque choices and restores conversation-specific supported reasoning.
         * [Dependencies] Safe server projections; no provider URL/key/raw metadata reaches this screen.
         * [Impact] A saved unavailable model/effort remains selected and disabled until it returns; only an available model without reasoning uses the default fallback, and short labels expose disabled reasons separately without reserving a normal-status row.
         */
        function modelControls(restoredLevel) {
            if (disposed) return;
            publishStatusContext();
            restoredLevel ??= $('ai-level').value;
            const fragment = document.createDocumentFragment();
            for (const model of modelChoices) {
                const option = document.createElement('option'); option.value = model.id;
                const serving = model.serving && model.available;
                option.textContent = `${serving ? '🟢 ' : ''}${model.provider} / ${model.label}${serving ? ' · 서빙 중' : ''}`;
                if (serving) option.className = 'ai-serving-option';
                option.disabled = !model.available; fragment.append(option);
            }
            const model = modelChoices.find(item => item.id === modelId);
            if (modelId && !model) {
                const missing = document.createElement('option'); missing.value = modelId; missing.textContent = '이 대화의 이전 모델 · 현재 제공되지 않음'; missing.disabled = true; fragment.append(missing);
            }
            $('ai-model').replaceChildren(fragment); $('ai-model').value = modelId || '';
            const selectedServing = Boolean(model?.serving && model.available);
            $('ai-model').classList.toggle('ai-serving-selected', selectedServing);
            $('ai-model').title = model ? `${model.provider} / ${model.label}${model.serving ? ' · 서빙 중' : ''}` : modelId ? '이 대화의 이전 모델 · 현재 제공되지 않음' : '사용 가능한 모델 없음';
            // 좁은 기본 선택 상자가 자른 이름은 펼친 패널 안에서만 원문으로 보여 준다.
            $('ai-serving-model').hidden = !selectedServing;
            $('ai-serving-model').textContent = selectedServing ? $('ai-model').title : '';
            const levels = model && model.available ? model.levels || [] : [];
            const options = document.createDocumentFragment();
            const unsupported = document.createDocumentFragment();
            if (!levels.length || restoredLevel === 'default') {
                const option = document.createElement('option'); option.value = 'default'; option.textContent = '모델 기본값';
                option.disabled = !model || !model.available || Boolean(levels.length); options.append(option);
                if (model && model.available && !levels.length) restoredLevel = 'default';
            }
            for (const level of reasoningLevels) {
                const option = document.createElement('option'); option.value = level;
                option.disabled = !levels.includes(level);
                option.textContent = level; options.append(option);
                if (option.disabled) {
                    const reason = document.createElement('li');
                    reason.textContent = `${level}: ${model && model.level_reasons && model.level_reasons[level] || '사용 불가'}`; unsupported.append(reason);
                }
            }
            $('ai-reasoning-support').hidden = !unsupported.childElementCount;
            $('ai-reasoning-reasons').replaceChildren(unsupported);
            $('ai-level').replaceChildren(options); $('ai-level').value = restoredLevel;
            modelUnavailable = !model || !model.available || (levels.length ? !levels.includes($('ai-level').value) : $('ai-level').value !== 'default');
            $('ai-level').disabled = !levels.length || changingModel || openingConversation || readOnly() || lifecycleBusy;
            $('ai-level-help').textContent = reasoningHelp[$('ai-level').value] || '지원하며 허용된 추론 수준을 선택해 주세요.';
            $('ai-model').disabled = changingModel || openingConversation || readOnly() || lifecycleBusy;
            $('ai-model-refresh').disabled = loadingModels || changingModel || openingConversation || lifecycleBusy;
            $('ai-model-refresh').setAttribute('aria-busy', String(loadingModels));
            const status = [];
            if (loadingModels) status.push('모델 목록을 확인하고 있습니다.');
            if (inventoryError) status.push(`모델 목록 새로고침 실패: ${inventoryError}`);
            if (modelUnavailable) {
                if (inventoryReady && (!loadingModels || modelId)) status.push(model && model.reason || '이 대화의 모델/추론 설정을 복원할 수 없습니다. 모델과 지원 추론을 다시 선택해 주세요.');
            } else if (!model.tools) status.push('대화 전용 · 장비 업무는 지원 모델 또는 수동 화면을 이용해 주세요.');
            if (unattributedSelection) status.push('이전 모델 기록이 없습니다. 표시한 기본 모델은 다음 요청에 적용됩니다.');
            $('ai-model-status').textContent = status.join(' · ');
            $('ai-model-status').hidden = !status.length;
            const unavailable = document.createDocumentFragment();
            for (const item of modelChoices.filter(choice => !choice.available)) {
                const reason = document.createElement('li'); reason.textContent = `${item.provider} / ${item.label}: ${item.reason || '현재 사용할 수 없습니다.'}`; unavailable.append(reason);
            }
            $('ai-unavailable-model-reasons').replaceChildren(unavailable);
            $('ai-unavailable-models').hidden = !modelChoices.some(choice => !choice.available);
            if (capabilities) root.querySelectorAll('[data-tool]').forEach(button => {
                button.hidden = !model || !model.tools || !(capabilities.tools || []).includes(button.dataset.tool) || button.dataset.write && !capabilities.writes || button.dataset.own === 'true' && !(capabilities.scopes || []).includes('my');
            });
            $('ai-send').disabled = !hasDestination() || !capabilities || (entryState === 'draft' && Boolean(uncertainFirst)) || submitting || modelUnavailable || changingModel || openingConversation || Boolean(activeJob) || readOnly() || lifecycleBusy;
            lifecycleControls();
        }

        /** [Role] Shares one pending backend inventory read while keeping an existing saved choice intact.
         * [Dependencies] Sanitized same-origin models API and current conversation selection.
         * [Impact] Inventory changes never silently replace a saved unavailable model; repeated refreshes cannot race inventories, loading preserves button text/size and failures release the control with near-composer feedback without discarding the last inventory. Success clears only an inventory-owned global notice.
         */
        async function loadModels() {
            if (modelsPromise) return modelsPromise;
            if (disposed) return;
            loadingModels = true; inventoryError = ''; modelControls();
            modelsPromise = (async () => {
                try {
                    const result = await api('/api/ai/models');
                    if (disposed) return;
                    const firstInventory = !inventoryReady;
                    inventoryReady = true; modelChoices = result.models; defaultModel = result.default_model;
                    scheduleInventoryExpiry();
                    if (!modelId || (!conversation && entryState === 'draft' && !draftSelectionEdited && !submitting && !uncertainFirst && !$('ai-input').value && !openingConversation)) {
                        modelId = defaultModel; const model = modelChoices.find(item => item.id === modelId); modelControls(initialLevel(model));
                    }
                    else modelControls(firstInventory && conversationMeta ? conversationMeta.next_level : undefined);
                    notice('', 'inventory');
                } catch (error) {
                    inventoryError = error.message;
                    throw error;
                } finally {
                    loadingModels = false; modelsPromise = null;
                    if (!disposed) modelControls();
                }
            })();
            return modelsPromise;
        }

        // 시간 경과만으로 세션을 연장하지 않는다. 표시를 만료시키고 사용자가 다시 열 때 조회한다.
        function scheduleInventoryExpiry() {
            clearTimeout(inventoryTimer);
            const received = Date.now();
            inventoryExpires = received + 60000;
            for (const item of modelChoices) {
                if (!item.online) continue;
                item.expires = received + Math.max(0, item.fresh_for ?? 60) * 1000;
                inventoryExpires = Math.min(inventoryExpires, item.expires);
            }
            function expire() {
                if (disposed) return;
                const now = Date.now();
                let changed = false, next = Infinity;
                for (const item of modelChoices) {
                    if (!item.online) continue;
                    if (item.expires > now) { next = Math.min(next, item.expires); continue; }
                    item.serving = false; item.online = false; changed = true;
                }
                if (changed) {
                    // 다른 연결의 유효한 증거는 보존한다. 선택된 모델·추론 수준은 바꾸지 않는다.
                    modelChoices.sort((a, b) => Number(b.serving) - Number(a.serving) || Number(b.online) - Number(a.online));
                    modelControls();
                }
                if (Number.isFinite(next)) inventoryTimer = setTimeout(expire, Math.max(1, next - now));
            }
            expire();
        }
        function refreshStaleInventory() {
            if (inventoryReady && Date.now() >= inventoryExpires && !disposed) {
                loadModels().catch(error => { if (!disposed) notice(error.message, 'inventory'); });
            }
        }

        /** [Role] Persists next-turn selection with optimistic concurrency and clears only its own recovered notice; an in-flight request is unaffected. */
        async function saveSelection() {
            if (readOnly() || lifecycleBusy) return;
            requestKey = null;
            if (!conversation) { modelControls(); return; }
            changingModel = true; $('ai-model').disabled = true; $('ai-send').disabled = true;
            try {
                const result = await api(`/api/ai/conversations/${conversation}/selection`, { method: 'POST', data: { selection_id: modelId, level: $('ai-level').value, revision: modelRevision, reasoning_version: 2 } });
                modelRevision = result.revision;
                unattributedSelection = false;
                notice('', 'selection');
            } finally { changingModel = false; if (!disposed) { $('ai-model').disabled = false; modelControls(); } }
        }

        /** [Role] Labels each answer from its immutable accepted route.
         * [Dependencies] Server provenance projection and an existing owner message node.
         * [Impact] Provider renames and next-turn choices cannot relabel older answers.
         */
        function sourceLabel(messageId, source, job) {
            if (!source || !nodes.has(messageId)) return;
            const node = nodes.get(messageId);
            let label = node.article.querySelector('.ai-source');
            if (!label) { label = document.createElement('p'); label.className = 'ai-source'; node.article.append(label); }
            label.textContent = `${source.provider_name} / ${source.model_label} · ${source.reasoning_effort === 'none' ? 'off' : source.reasoning_effort || '모델 기본값'}` + mailStatus(job);
        }

        /** [Role] Renders or clears a durable per-message failure/interruption notice inside an assistant article.
         * [Dependencies] Existing message node map and formatJobFailure().
         * [Impact] Preserves failure causes and sanitized error codes between .ai-answer and .ai-web-sources/.ai-source across follow-up turns, pagination, and read-only views using textContent only.
         */
        function jobErrorNotice(messageId, job) {
            const node = nodes.get(messageId);
            if (!node || node.article.dataset.role !== 'assistant') return;
            const info = formatJobFailure(job);
            if (!info) {
                node.errorBox?.remove();
                node.errorBox = null;
                node.errorSignature = '';
                return;
            }
            // 동일한 오류 스냅샷이 반복 폴링될 때 DOM을 다시 쓰지 않아 스크롤·보조기술 안정성을 유지한다.
            const signature = JSON.stringify(info);
            if (node.errorBox?.isConnected && node.errorSignature === signature) return;
            let box = node.errorBox;
            if (!box) {
                box = document.createElement('div');
                box.className = 'ai-job-error';
                box.setAttribute('role', 'status');
                node.answer.insertAdjacentElement('afterend', box);
                node.errorBox = box;
            } else if (box.previousElementSibling !== node.answer) {
                // 후속 폴링이나 하이드레이션에서도 항상 본문(.ai-answer) 바로 아래, 출처(.ai-web-sources/.ai-source) 앞에 위치시킨다.
                node.answer.insertAdjacentElement('afterend', box);
            }
            box.dataset.state = info.state;
            const head = document.createElement('div');
            head.className = 'ai-job-error-head';
            const title = document.createElement('strong');
            title.textContent = info.heading;
            head.append(title);
            if (info.code) {
                const code = document.createElement('span');
                code.className = 'ai-job-error-code';
                code.textContent = `오류 코드: ${info.code}`;
                head.append(code);
            }
            const reason = document.createElement('p');
            reason.className = 'ai-job-error-reason';
            reason.textContent = info.detail + (info.recoveredText ? ' ' + info.recoveredText : '');
            box.replaceChildren(head, reason);
            node.errorSignature = signature;
        }

        /** [Role] Explains the baseline and extra storage separately from errors.
         * [Dependencies] Authenticated server-side message accounting, including reserved future output.
         * [Impact] Existing results remain readable when new requests are blocked for space.
         */
        function storageNotice(storage) {
            if (!storage) return;
            const target = $('ai-storage-notice');
            target.hidden = !storage.above_base;
            target.textContent = `대화 보관량이 기준 ${storage.base_chars.toLocaleString()}자를 넘었습니다. 추가 예산을 포함한 ${storage.total_chars.toLocaleString()}자 중 ${storage.used_chars.toLocaleString()}자를 보관하고 있습니다. 생성 결과를 보존하며, 완료에 필요한 공간이 부족하면 새 요청이 제한됩니다.`;
        }

        /** [Role] Adds browser credentials/CSRF only to fixed application paths; reads are passive activity. */
        async function api(path, { method = 'GET', data, form } = {}) {
            const headers = { 'X-Assistant-Poll': method === 'GET' ? '1' : '0' };
            if (method !== 'GET') headers['X-CSRFToken'] = csrf;
            if (data !== undefined) headers['Content-Type'] = 'application/json';
            let response;
            try {
                response = await fetch(path, { method, headers, body: form || (data === undefined ? undefined : JSON.stringify(data)),
                    credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: controller.signal });
            } catch (_) {
                throw Object.assign(new Error(method === 'GET' ? '연결 상태를 확인해 주세요.' : '서버의 처리 결과를 확인하지 못했습니다.'), { outcomeUnknown: method !== 'GET', status: 0 });
            }
            const context = response.headers.get('X-Assistant-Account');
            if (response.status === 401 || response.status === 403 && method === 'GET' && !context || context && accountContext && context !== accountContext) {
                resetFileWorkspace(); disposed = true; clearTimeout(timer); disposePresenters(); trashSelection.clear(); uncertainLifecycle.clear(); nodes.clear(); streams.clear(); cards.clear(); root.replaceChildren();
                window.location.assign(response.status === 401 ? '/login' : response.status === 403 ? '/portal' : '/assistant');
                throw new Error('로그인 상태가 변경되었습니다.');
            }
            if (context) accountContext = context;
            let result;
            try { result = await response.json(); } catch (_) { throw Object.assign(new Error('응답을 읽을 수 없습니다. 연결 상태를 확인해 주세요.'), { outcomeUnknown: method !== 'GET', status: response.status }); }
            if (!result || typeof result !== 'object' || Array.isArray(result)) throw Object.assign(new Error('올바른 서버 응답을 확인하지 못했습니다.'), { outcomeUnknown: method !== 'GET', status: response.status });
            if (!response.ok || result.success === false || result.error && result.success !== true) throw Object.assign(new Error(typeof result.message === 'string' ? result.message : typeof result.error === 'string' ? result.error : '요청을 처리하지 못했습니다.'), { status: response.status, code: result.code || result.error_code, outcomeUnknown: method !== 'GET' && response.status >= 500 && !(path === '/api/ai/conversations/first-turn' && result.success === false && [503,507].includes(response.status)) });
            return result;
        }

        /** [Role] Applies conversation output and follows it only while the reader has not scrolled away.
         * [Dependencies] paneFollow (ASSISTANT.CLIENT.SCROLL.FOLLOW), set by open() and by the reader's own gestures.
         * [Impact] A reader who scrolls up keeps the exact position until returning to the newest output.
         */
        function follow(action) {
            paneFollow.keep(action);
        }

        /** [Role] Publishes only opaque local selection/job identifiers for passive status display.
         * [Dependencies] Current controller state and the independent header status adapter.
         * [Impact] No provider probe, chat request or user content is included in the event.
         */
        function publishStatusContext() {
            if (!disposed) window.dispatchEvent(new CustomEvent('assistant-status-context', { detail: { selectionId: modelId, jobId: activeJob } }));
        }

        /** [Role] Cancels pending display work before a conversation/account loses its DOM.
         * [Dependencies] Disposable presenters keyed by the current request ID.
         * [Impact] Received text remains in the authoritative streams map until its owner clears it.
         */
        function disposePresenters() {
            for (const entry of presenters.values()) entry.presenter.dispose();
            presenters.clear();
        }

        /** [MINI-COMMENT: ASSISTANT.CLIENT.PRESENT]
         * [EN rev.4]
         * [Role] Renders paced prefixes and displays a translated mail literally, including commands and hyperlinks.
         * [Dependencies] One disposable presenter per request, the existing safe Markdown/reader guard, and pane/reasoning scroll followers.
         * [Impact] First visible answer closes thoughts once; live reasoning follows inside its own box under the same reader rule as the pane; terminal/error text flushes synchronously and no stale frame enters a different conversation.
         */
        function presentStream(jid, previous, next, result) {
            const selected = selection;
            const node = messageNode({ id: result.message_id, role: 'assistant' });
            const mailComplete = Boolean(result.source?.mail_translation && result.state === 'done' && next.c === result.content_length);
            node.displayAnswerStarted ??= Boolean(previous.answerStarted);
            const render = frame => {
                if (disposed || selected !== selection || nodes.get(result.message_id) !== node) return;
                follow(() => {
                    const firstThought = !node.thought.textContent && Boolean(frame.reasoning);
                    if (node.thought.textContent !== frame.reasoning) node.thoughtFollow.keep(() => { node.thought.textContent = frame.reasoning; });
                    node.details.hidden = !frame.reasoning;
                    if (firstThought && !node.displayAnswerStarted && !frame.content) node.details.open = true;
                    if (frame.content && !node.displayAnswerStarted) { node.details.open = false; node.displayAnswerStarted = true; }
                    node.summary.textContent = frame.streaming && !node.displayAnswerStarted ? '추론 중 · 접기/펼치기' : '추론 과정 · 다시 보기';
                    if (frame.content !== node.content || node.streaming !== frame.streaming || node.mailComplete !== mailComplete) {
                        renderAnswer(node.answer, frame.content, result.source, { streaming: frame.streaming, complete: mailComplete });
                        node.content = frame.content; node.streaming = frame.streaming; node.mailComplete = mailComplete;
                    }
                });
            };
            const snapshot = { reasoning: next.reasoning, content: next.content, generation: next.generation, streaming: ['running', 'queued'].includes(result.state) };
            if (!snapshot.streaming) {
                const final = presenters.get(jid);
                if (final && !final.presenter.disposed) { final.render = render; final.presenter.update(snapshot); }
                else render(snapshot);
                presenters.delete(jid);
                return;
            }
            if (!window.EquipmentAIStreamPresenter) {
                render(snapshot);
                return;
            }
            let entry = presenters.get(jid);
            if (!entry || entry.presenter.disposed) {
                entry = { presenter: window.EquipmentAIStreamPresenter.create({
                    initial: { reasoning: previous.reasoning, content: previous.content, generation: previous.generation, streaming: true },
                    render: frame => entry.render(frame)
                }), render };
                presenters.set(jid, entry);
            }
            entry.render = render;
            entry.presenter.update(snapshot);
        }

        /** [Role] Restores only authoritative web-search evidence for owner-authorized message nodes.
         * [Dependencies] Bounded versioned job projections and the safe native source renderer.
         * [Impact] Pagination/reload/model switches preserve sources; raw tool context never enters the browser.
         */
        function searchEvidence(jobs) {
            for (const item of jobs || []) {
                const stream = streams.get(item.id);
                if (!stream || !nodes.has(stream.messageId)) continue;
                stream.webSearchVersion = item.web_search_version || 0;
                window.EquipmentAiWebSearch?.render(nodes.get(stream.messageId).article,item.web_searches);
            }
        }

        /** [Role] Creates stable message nodes so a poll cannot reset an expanded native details element. */
        function messageNode(message) {
            if (nodes.has(message.id)) return nodes.get(message.id);
            const article = document.createElement('article'); article.className = 'ai-message'; article.dataset.role = message.role;
            const speaker = document.createElement('div'); speaker.className = 'ai-speaker'; speaker.textContent = message.role === 'user' ? '나' : 'AI 도우미';
            const details = document.createElement('details'); details.className = 'ai-thought'; details.hidden = true;
            const summary = document.createElement('summary'); summary.textContent = '추론 과정';
            const thought = document.createElement('div'); thought.className = 'ai-thought-text'; details.append(summary, thought);
            const answer = document.createElement('div'); answer.className = 'ai-answer';
            article.append(speaker); if (message.role !== 'user') article.append(details); article.append(answer);
            $('ai-messages').append(article);
            const node = { article, details, summary, thought, answer, content: null, errorBox: null, errorSignature: '' };
            if (message.role !== 'user') {
                node.thoughtFollow = scrollFollower(thought);
                // Reopening a collapsed reasoning after the answer began is a review: it is not pulled to the end.
                details.addEventListener('toggle', () => { if (details.open && node.displayAnswerStarted) node.thoughtFollow.stick(false); });
            }
            nodes.set(message.id, node);
            return node;
        }

        /** [Role] Hydrates stored user/assistant text safely and keeps raw reasoning out of the answer block. */
        function hydrate(message, job) {
            const node = messageNode(message);
            if (message.role === 'user') node.answer.textContent = message.content;
            else {
                node.thought.textContent = message.reasoning;
                node.details.hidden = !message.reasoning;
                let visible = message.content;
                if (message.job === null && /^(?:nekohost 관리 채널|장비관리) 서버 확인 완료 \[[a-f0-9]{32}\]: /.test(visible)) {
                    try { visible = 'nekohost 관리 채널 서버 확인 완료\n' + resultText(JSON.parse(visible.slice(visible.indexOf(']: ') + 3))); }
                    catch (_) { visible = '처리 결과를 불러오지 못했습니다. 확인 카드를 다시 열어 주세요.'; }
                }
                node.mailComplete = Boolean(job?.source?.mail_translation && job.state === 'done');
                renderAnswer(node.answer, visible, job?.source, { complete: node.mailComplete });
                node.content = visible; node.streaming = false; node.displayAnswerStarted = Boolean(message.content);
                if (message.job) streams.set(message.job, { messageId: message.id, reasoning: message.reasoning, content: message.content,
                    r: Array.from(message.reasoning).length, c: Array.from(message.content).length, generation: null,
                    answerStarted: Boolean(message.content) });
                jobErrorNotice(message.id, job);
            }
        }

        /** [Role] Formats only frozen data fields for a review card, never privileged instructions. */
        function display(value, key = '') {
            const choices = { status: { ACTIVE: '정상', LOANED: '대여', REPAIR: '수리', PENDING: '승인 대기' },
                scope: { my: '내 장비', public: '공개 장비', draft: '임시저장 장비' }, kind: { category: '카테고리', manufacturer: '제조사', node: '라인업' },
                theme: { light: '밝은 화면', dark: '어두운 화면', system: '기기 설정에 맞춤' } };
            if (choices[key] && Object.hasOwn(choices[key], value)) return choices[key][value];
            if (Array.isArray(value)) return value.map(item => display(item)).join(', ');
            if (typeof value === 'object' && value !== null) return Object.entries(value).map(([name, item]) => `${fields[name] || name}: ${display(item, name)}`).join('\n');
            return value === true ? '예' : value === false ? '아니요' : value === null || value === '' ? '미설정' : String(value);
        }

        /** [Role] Projects confirmed business results into readable text without internal receipt identifiers. */
        function resultText(result) {
            const output = [result.message || '처리가 완료되었습니다.'];
            const names = { equipment_id: '장비 번호', request_id: '신청 번호', status: '처리 상태' };
            for (const [key, label] of Object.entries(names)) if (Object.hasOwn(result, key)) output.push(`${label}: ${display(result[key], key)}`);
            return output.join('\n');
        }

        /** [Role] Summarizes only validated CSV business columns and row errors in ordinary user language. */
        function csvPreviewText(result) {
            const errors = result.errors || [];
            if (errors.length) return '등록 전에 아래 내용을 수정해 주세요.\n' + errors.map(item => `${item.row}행: ${item.message}`).join('\n');
            const names = { Name: '장비 이름', OptionId: '옵션 번호', SerialNumber: '시리얼 번호', PurchaseDate: '구입일',
                WarrantyEndDate: '보증 종료일', ReplacementDueDate: '교체 예정일', IsPublic: '공개 여부', Memo: '메모' };
            const rows = (result.rows || []).slice(0, 10).map((row, index) => `${index + 1}. ` + Object.entries(names).filter(([key]) => row[key] !== '' && row[key] != null)
                .map(([key, label]) => `${label}: ${key === 'IsPublic' ? Number(row[key]) === 1 ? '공개' : '비공개' : display(row[key])}`).join(' · '));
            return `등록할 장비 ${result.count}개\n` + rows.join('\n') + (result.count > 10 ? '\n미리보기는 처음 10행입니다. 선택한 원본 전체가 등록됩니다.' : '');
        }

        /** [MINI-COMMENT: ASSISTANT.UI.PROPOSAL.CARD]
         * [EN rev.3]
         * [Role] Renders server proposals with operation-specific field labels; confirms only an opaque ID.
         * [Dependencies] Frozen payload kind and the server-owned operation, never model HTML.
         * [Impact] Catalog names retain their meaning; trash/unknown lifecycle views cannot execute pending cards and restoration never replays cancelled work.
         */
        function proposalCard(proposal) {
            const previous = cards.get(proposal.id);
            const version = proposal.state + (proposal.result || '') + String(readOnly());
            if (previous && previous.version === version) return;
            const card = previous?.element || document.createElement('section'); card.className = 'ai-proposal';
            const title = document.createElement('h3'); title.textContent = labels[proposal.operation] || '작업 내용 확인';
            const note = document.createElement('p');
            const applied = proposal.state === 'applied';
            note.textContent = applied ? 'nekohost 관리 채널 서버에서 처리한 실제 결과입니다.' : readOnly() ? '읽기 전용 대화입니다. 이 작업을 실행할 수 없습니다. 취소된 작업은 복구해도 다시 실행되지 않습니다.' : proposal.state === 'pending' ? '아직 적용되지 않았습니다. 내용을 확인한 뒤 실행해 주세요.' : proposal.state === 'superseded' ? '수정한 새 확인 카드로 대체되었습니다. 이 항목은 실행할 수 없습니다.' : '확인 기한이 만료되었거나 취소된 항목입니다. 새로 요청해 주세요.';
            const list = document.createElement('dl');
            let payload = {}, before = {};
            try { payload = JSON.parse(proposal.payload); before = JSON.parse(proposal.before_json); } catch (_) { note.textContent = '확인 내용을 읽지 못했습니다.'; }
            for (const [key, value] of Object.entries(payload)) {
                if (!(key in fields)) continue;
                const term = document.createElement('dt');
                term.textContent = key === 'name' && proposal.operation === 'catalog_request'
                    ? ({ category: '카테고리 이름', manufacturer: '제조사 이름', node: '라인업 이름' }[payload.kind] || '신청 이름')
                    : fields[key];
                const description = document.createElement('dd');
                description.textContent = (Object.hasOwn(before, key) && display(before[key], key) !== display(value, key) ? display(before[key], key) + ' → ' : '') + display(value, key);
                list.append(term, description);
            }
            card.replaceChildren(title, note, list);
            if (before._selected_option) {
                const option = before._selected_option;
                const selected = document.createElement('p'); selected.textContent = `선택 옵션: ${option.official_model_name || option.model} / ${option.option_name} (번호 ${option.id})`;
                card.append(selected);
            }
            if (applied) {
                const result = JSON.parse(proposal.result || '{}');
                const text = document.createElement('p'); text.textContent = resultText(result); text.style.whiteSpace = 'pre-line'; card.append(text);
                if (fileWorkspaceTarget(result.download_url)?.panel === 'csv-export') {
                    const link = document.createElement('a'); link.href = result.download_url; link.className = 'ai-button'; link.textContent = 'CSV 다운로드'; card.append(workspaceLink(link, result.download_url));
                }
            } else if (proposal.state === 'pending' && !readOnly()) {
                const execute = document.createElement('button'); execute.type = 'button'; execute.className = 'ai-confirm'; execute.textContent = '이 내용으로 실행';
                execute.disabled = proposal.expires * 1000 < Date.now();
                execute.dataset.expires = String(proposal.expires);
                execute.addEventListener('click', async () => {
                    if (readOnly() || lifecycleBusy || execute.disabled) return;
                    const selected = selection;
                    execute.disabled = true; notice();
                    try {
                        const result = await api(`/api/ai/proposals/${proposal.id}/confirm`, { method: 'POST', data: {} });
                        if (selected === selection) proposalCard({ ...proposal, state: 'applied', result: JSON.stringify(result.result) });
                    } catch (error) { if (selected === selection) notice(error.message); execute.disabled = readOnly() || lifecycleBusy; }
                });
                card.append(execute);
            }
            if (!previous) $('ai-proposals').append(card);
            cards.set(proposal.id, { element: card, version });
        }

        /** [Role] Retains original failure causes and error codes, and distinguishes unknown execution from confirmed terminal state.
         * [Dependencies] formatJobFailure(), publishStatusContext(), and progress/composer DOM controls.
         * [Impact] Shows safe progress-bar guidance and error code tokens while preserving existing recovery/cancellation assertions.
         */
        function progress(job) {
            publishStatusContext();
            const states = {
                queued: `장비관리 요청 대기 · 내부 순서 ${job.position || '확인 중'}`,
                running: '응답을 기다리거나 생성하고 있습니다.',
                waiting_confirmation: '변경할 내용을 확인해 주세요.',
                done: '',
            };
            const info = formatJobFailure(job);
            let text = '';
            if (info) {
                if (info.state === 'failed') {
                    const reasonPart = info.detail !== '응답을 완료하지 못했습니다.' ? ' ' + info.detail : '';
                    const recoveredPart = info.recoveredText ? ' ' + info.recoveredText : '';
                    text = '작업 중단됨 · 응답을 완료하지 못했습니다.' + reasonPart + recoveredPart;
                } else if (info.state === 'recovery_required') {
                    const raw = typeof job.error === 'string' ? job.error.trim() : '';
                    text = '작업 중단됨 · 이 요청의 종료 확인이 필요합니다. 관리자에게 문의해 주세요.' + (raw ? ' ' + raw : '');
                } else if (info.state === 'draining') {
                    const raw = typeof job.error === 'string' ? job.error.trim() : '';
                    text = '작업 중단됨 · 이 요청의 응답 종료를 확인하고 있습니다.' + (raw ? ' ' + raw : '');
                } else {
                    text = '작업 취소됨 · ' + info.detail;
                }
                if (info.code) text += ` (오류 코드: ${info.code})`;
            } else {
                text = (job.worker_stale && job.state === 'running' ? '처리 작업자의 연결 상태를 확인하고 있습니다.' : states[job.state] || '');
            }
            const progressEl = $('ai-progress');
            progressEl.dataset.state = job.state || '';
            progressEl.hidden = !info && !states[job.state];
            $('ai-progress-text').textContent = text;
            const busy = !terminal.has(job.state);
            $('ai-cancel').hidden = !['queued','running'].includes(job.state);
            $('ai-refresh-state').hidden = !['draining','recovery_required','failed'].includes(job.state);
            $('ai-send').disabled = submitting || !hasDestination() || busy || modelUnavailable || changingModel || openingConversation || readOnly() || lifecycleBusy;
            $('ai-input').disabled = readOnly() || lifecycleBusy;
            progressEl.querySelector('.ai-pulse').hidden = !['queued','running'].includes(job.state);
        }

        /** [Role] Renders separate owner list views and names every lifecycle action for keyboard/screen-reader use. */
        function renderConversations() {
            const fragment = document.createDocumentFragment();
            const displayed = new Map(history[historyView].items);
            if (conversationMeta && conversationView === historyView && history[historyView].cursor && !displayed.has(conversation))
                displayed.set(conversation, conversationMeta);
            const items = [...displayed.values()].sort((a,b) => (historyView === 'trash' ? (b.deleted_at || 0) - (a.deleted_at || 0) : (b.updated || 0) - (a.updated || 0)) || b.id.localeCompare(a.id));
            for (const item of items) {
                const row = document.createElement('div'); row.className = 'ai-conversation-row';
                if (historyView === 'trash') {
                    const checkbox = document.createElement('input'); checkbox.type = 'checkbox'; checkbox.className = 'ai-trash-select';
                    checkbox.dataset.conversationId = item.id; checkbox.setAttribute('aria-label', `${item.title} · 선택`);
                    checkbox.addEventListener('change', () => {
                        if (submitting || checkbox.disabled || lifecycleBusy || lifecycleIntent) return;
                        if (checkbox.checked) trashSelection.add(item.id); else trashSelection.delete(item.id);
                        trashSelectionControls();
                    }); row.append(checkbox);
                }
                const button = document.createElement('button'); button.type = 'button'; button.className = 'ai-conversation';
                button.textContent = item.title; button.title = item.title; button.setAttribute('aria-current', String(item.id === conversation));
                button.dataset.conversationId = item.id;
                const view = historyView;
                button.addEventListener('click', () => { if (!submitting && !lifecycleBusy && !lifecycleIntent && canSteer() && !changingModel) open(item.id, view).catch(error => notice(error.message)); }); row.append(button);
                if (historyView === 'trash') {
                    const dates = document.createElement('p'); dates.className = 'ai-conversation-dates';
                    const remaining = typeof item.purge_after === 'number' ? Math.max(0, Math.ceil((item.purge_after * 1000 - Date.now()) / 86400000)) : null;
                    dates.textContent = `이동 ${lifecycleDate(item.deleted_at)}\n만료 ${lifecycleDate(item.purge_after)}${remaining === null ? '' : remaining ? ` · 약 ${remaining}일 남음` : ' · 보관 만료'}`; row.append(dates);
                }
                const actions = document.createElement('div'); actions.className = 'ai-conversation-row-actions';
                for (const action of historyView === 'trash' ? ['restore', 'purge'] : ['trash']) {
                    const control = document.createElement('button'); control.type = 'button'; control.className = 'ai-conversation-action' + (action === 'purge' ? ' ai-danger' : '');
                    control.textContent = { trash: '휴지통', restore: '복구', purge: '영구삭제' }[action];
                    if (action === 'trash') { control.classList.add('ai-trash-action'); control.title = '휴지통으로 이동'; control.textContent = ''; }
                    control.setAttribute('aria-label', `${item.title} · ${{ trash: '휴지통으로 이동', restore: '복구', purge: '영구삭제' }[action]}`);
                    control.dataset.conversationId = item.id; control.dataset.lifecycleAction = action;
                    control.addEventListener('click', () => mutateLifecycle(action, item).catch(error => notice(error.message))); actions.append(control);
                }
                row.append(actions); fragment.append(row);
            }
            $('ai-conversations').replaceChildren(fragment);
            $('ai-active-tab').setAttribute('aria-pressed', String(historyView === 'active'));
            $('ai-trash-tab').setAttribute('aria-pressed', String(historyView === 'trash'));
            $('ai-history-title').textContent = historyView === 'trash' ? '휴지통' : '최근 대화';
            $('ai-conversations').setAttribute('aria-label', historyView === 'trash' ? '휴지통 대화 목록' : '대화 목록');
            $('ai-trash-help').hidden = historyView !== 'trash';
            $('ai-list-empty').hidden = !history[historyView].loaded || Boolean(items.length); $('ai-list-empty').textContent = historyView === 'trash' ? '휴지통이 비어 있습니다.' : '저장된 대화가 없습니다.';
            $('ai-more-conversations').hidden = !history[historyView].cursor;
            lifecycleControls();
        }

        /** [MINI-COMMENT: ASSISTANT.CLIENT.HISTORY]
         * [EN rev.6]
         * [Role] Serializes each active/trash cursor chain and replaces stale entries on refresh.
         * [Dependencies] Owner/account-scoped list API, per-view request queues and retained loaded-ID boundaries.
         * [Impact] A background refresh cannot discard an in-flight explicit older-page load; deletion/restore refreshes still remove stale entries, failed refreshes retain the last known list, and a missing selected title clears through the accessible-heading path.
         */
        function conversations(more = false, resume = false) {
            const view = historyView, state = history[view];
            const next = (state.pending || Promise.resolve()).catch(() => {}).then(() => loadConversationPages(view, more, resume));
            state.pending = next;
            return next.finally(() => { if (state.pending === next) state.pending = null; });
        }

        /** [Role] Reads one serialized view request using the latest completed cursor/depth, never an older in-flight snapshot. */
        async function loadConversationPages(view, more, resume) {
            if (disposed) return [];
            const state = history[view], request = ++state.request;
            let cursor = more ? state.cursor : null;
            if (more && !cursor) return [];
            const entries = more ? new Map(state.items) : new Map();
            let candidate = null, pages = 0;
            const depth = more ? 1 : state.depth;
            const retained = new Set(more ? [] : state.items.keys()), seenCursors = new Set();
            for (let index = 0; index < depth || retained.size; index++) {
                if (cursor && seenCursors.has(cursor)) throw new Error('대화 목록을 갱신하지 못했습니다. 잠시 뒤 다시 확인해 주세요.');
                if (cursor) seenCursors.add(cursor);
                const result = await api(`/api/ai/conversations?view=${view}${cursor ? '&cursor=' + encodeURIComponent(cursor) : resume ? '&resume=1' : ''}`);
                if (request !== state.request || disposed) return [];
                if (!index && resume) {
                    candidate = result.resume_conversation;
                    if (candidate !== null && !/^[a-f0-9]{32}$/.test(candidate?.id || ''))
                        throw new Error('이어갈 대화 정보를 확인하지 못했습니다. 다시 불러와 주세요.');
                }
                for (const item of result.conversations) { entries.set(item.id, item); retained.delete(item.id); }
                cursor = result.next_cursor || null; pages++;
                if (!cursor) break;
            }
            const changed = JSON.stringify([...state.items]) !== JSON.stringify([...entries]) || state.cursor !== cursor;
            state.loaded = true; state.items = entries; state.cursor = cursor; state.depth = more ? state.depth + pages : pages;
            if (view === historyView && (changed || !$('ai-conversations').childElementCount)) renderConversations();
            return candidate;
        }

        /** [Role] Changes only the sidebar view; a selected trash conversation stays read-only until explicitly restored. */
        async function changeHistoryView(view) {
            if (submitting || lifecycleBusy || lifecycleIntent || !canSteer()) return;
            if (!hasDestination()) {
                ++entryGeneration; ++selection; openingConversation = false;
                showEntry('choose', '목록에서 대화를 선택하거나 새 대화를 시작하세요.');
                modelControls();
            }
            if (view !== historyView) trashSelection.clear();
            historyView = view; renderConversations();
            try { await conversations(); } catch (error) { notice(error.message); }
        }

        /** [Role] Reads both permitted views without treating a missing target as proof of permanent deletion. */
        async function readLifecycle(cid, preferred = conversationView) {
            for (const view of [preferred, preferred === 'trash' ? 'active' : 'trash']) {
                try { return { view, result: await api(`/api/ai/conversations/${cid}/messages?view=${view}`) }; }
                catch (error) { if (![404, 409, 410].includes(error.status)) throw error; }
            }
            return null;
        }

        /** [Role] Clears an unavailable selected chat without creating a new conversation or replaying any cancelled work. */
        function clearConversation() {
            resetFileWorkspace();
            ++selection; clearTimeout(timer); conversation = null; conversationMeta = null; conversationView = 'active'; activeJob = null; nextBefore = null;
            disposePresenters(); nodes.clear(); streams.clear(); cards.clear(); requestKey = null;
            openingConversation = false; modelId = defaultModel; modelRevision = 0; unattributedSelection = false;
            draftSelectionEdited = false;
            $('ai-messages').replaceChildren(); $('ai-proposals').replaceChildren(); setConversationTitle('새로운 대화');
            showEntry('draft');
            $('ai-welcome').hidden = false; $('ai-progress').hidden = true; $('ai-progress').dataset.state = ''; $('ai-more-messages').hidden = true;
            modelControls(initialLevel(modelChoices.find(item => item.id === modelId)));
        }

        /** [MINI-COMMENT: ASSISTANT.CLIENT.RECOVERY] [EN rev.2]
         * [Role] Reconciles lifecycle and a confirmed terminal state of the exact locally active job.
         * [Dependencies] Fresh owner-authenticated snapshot, current selection and existing full-message hydration.
         * [Impact] Unknown/missing jobs stay locked; pending turn acceptance defers lifecycle reconciliation until its snapshot settles, and no cancellation, execution ACK or inference replay is performed.
         */
        async function refreshLifecycle() {
            if (submitting) { invalidationPending = true; return; }
            if (disposed || !capabilities || syncingLifecycle || lifecycleBusy || openingConversation) return;
            syncingLifecycle = true; lifecycleControls();
            const cid = conversation, selected = selection;
            try {
                if (cid) {
                    const current = await readLifecycle(cid);
                    if (selected !== selection || disposed) return;
                    if (submitting) { invalidationPending = true; return; }
                    const confirmedJob = current?.result.jobs.find(job => job.id === activeJob && terminal.has(job.state));
                    if (!current) { clearConversation(); notice('이 대화는 현재 열 수 없습니다. 목록을 갱신했습니다.'); }
                    else if (confirmedJob && current.view === conversationView && current.result.conversation.lifecycle_revision === conversationMeta?.lifecycle_revision) {
                        await open(cid, current.view, { preserveReader: true, result: current.result, refreshList: false });
                    } else if (current.view === conversationView && current.result.conversation.title !== conversationMeta?.title &&
                        current.result.conversation.deleted_at === conversationMeta?.deleted_at && current.result.conversation.purge_after === conversationMeta?.purge_after &&
                        (!activeJob || current.result.jobs.some(job => job.id === activeJob && !terminal.has(job.state)))) {
                        applyRenameMetadata(current.result.conversation);
                    } else if (current.view !== conversationView || current.result.conversation.lifecycle_revision !== conversationMeta?.lifecycle_revision) {
                        await open(cid, current.view, { preserveReader: true, result: current.result, refreshList: false });
                        notice(current.view === 'trash' ? '다른 화면에서 휴지통으로 이동한 대화입니다. 읽기 전용으로 표시합니다.' : '서버에서 변경된 대화 상태를 반영했습니다. 취소된 작업은 다시 실행하지 않습니다.');
                    }
                }
                await conversations();
            } finally { syncingLifecycle = false; if (!disposed) lifecycleControls(); }
        }

        /** [Role] Broadcasts only an invalidation hint; every receiving tab rereads its own authenticated server state. */
        function announceLifecycle(cid) {
            const hint = { account: accountContext, conversation: cid, nonce: crypto.randomUUID() };
            if (lifecycleChannel) { try { lifecycleChannel.postMessage(hint); } catch (_) { /* Return/focus polling also invalidates stale views. */ } }
            else { try { localStorage.setItem('eqmgmt.ai.lifecycle', JSON.stringify(hint)); } catch (_) { /* Focus/visibility revalidation remains available. */ } }
        }

        /** [Role] Updates only title/lifecycle metadata, preserving the composer, message nodes and any running inference. */
        function applyRenameMetadata(metadata) {
            if (metadata.id === conversation) {
                conversationMeta = { ...conversationMeta, ...metadata };
                if (typeof metadata.title === 'string') setConversationTitle(metadata.title);
            }
            for (const view of ['active', 'trash']) {
                const previous = history[view].items.get(metadata.id);
                if (previous) history[view].items.set(metadata.id, { ...previous, ...metadata });
            }
            renderConversations();
        }

        /** [Role] Opens a native naming form with an exact original-title snapshot for automatic-title and concurrent-edit checks. */
        function openRename() {
            if (submitting || !conversationMeta || readOnly() || lifecycleBusy || lifecycleIntent || openingConversation || changingModel || dialogResolve || disposed) return;
            // The trigger remains the return target even when pointer activation does not focus a button.
            renameFocus = $('ai-rename-current');
            renameContext = { id: conversation, title: conversationMeta.title, expected_title: conversationMeta.title, lifecycle_revision: conversationMeta.lifecycle_revision, account: accountContext };
            lifecycleIntent = true;
            $('ai-rename-input').value = conversationMeta.title;
            $('ai-rename-current-title').textContent = `현재 이름: ${conversationMeta.title}`;
            $('ai-rename-error').textContent = '';
            $('ai-rename-dialog').setAttribute('aria-busy', 'false');
            $('ai-rename-input').disabled = $('ai-rename-cancel').disabled = $('ai-rename-save').disabled = false;
            $('ai-rename-dialog').showModal(); $('ai-rename-input').focus(); $('ai-rename-input').select(); lifecycleControls();
        }

        /** [Role] Cancels naming without touching the selected chat, draft, model or stream and returns focus to its trigger. */
        function closeRename(force = false) {
            if (renameBusy && !force) return;
            if ($('ai-rename-dialog').open) $('ai-rename-dialog').close();
            renameContext = null; lifecycleIntent = false;
            if (!disposed) { modelControls(); if (renameFocus?.isConnected && !renameFocus.disabled && !renameFocus.hidden) renameFocus.focus({ preventScroll: true }); }
        }

        /** [MINI-COMMENT: ASSISTANT.CLIENT.RENAME]
         * [EN rev.3]
         * [Role] Sends an explicit bounded title edit with a stable request identity and both title/lifecycle CAS snapshots.
         * [Dependencies] Owner/CSRF API, content-free server receipts and the same uncertain-operation map as lifecycle writes.
         * [Impact] ACK loss locks fresh edits until reconciliation; receipt replay displays current server metadata without replacing live message nodes or replaying model turns, while an expired receipt clears the unavailable chat without fetching its title.
         */
        async function commitRename(operation, retry = false) {
            if (submitting || lifecycleBusy || disposed || operation.account !== accountContext) return;
            renameBusy = true; lifecycleBusy = true; lifecycleControls();
            for (const id of ['ai-rename-input', 'ai-rename-cancel', 'ai-rename-save']) $(id).disabled = true;
            $('ai-rename-dialog').setAttribute('aria-busy', 'true');
            let acknowledged = false;
            try {
                const result = await api(`/api/ai/conversations/${operation.id}/rename`, { method: 'POST', data: {
                    title: operation.new_title, expected_title: operation.expected_title, lifecycle_revision: operation.lifecycle_revision, operation_id: operation.operation_id } });
                if (!result.conversation || result.conversation.id !== operation.id || !Number.isSafeInteger(result.conversation.lifecycle_revision) ||
                    (result.purged !== true && (!['undefined', 'boolean'].includes(typeof result.expired) || ![0, 1, false, true].includes(result.conversation.is_deleted) ||
                    (result.expired !== true && typeof result.conversation.title !== 'string') || (result.expired === true && !result.conversation.is_deleted)))) throw Object.assign(new Error('서버의 이름 변경 확인 정보를 읽지 못했습니다.'), { outcomeUnknown: true });
                acknowledged = true; uncertainLifecycle.delete(operation.id); announceLifecycle(operation.id);
                if (result.purged || result.expired) {
                    history.active.items.delete(operation.id); history.trash.items.delete(operation.id);
                    if (conversation === operation.id) clearConversation();
                } else {
                    applyRenameMetadata(result.conversation);
                    if (conversation === operation.id && Boolean(result.conversation.is_deleted) !== (conversationView === 'trash')) {
                        const latest = await readLifecycle(operation.id);
                        if (latest) await open(operation.id, latest.view, { preserveReader: true, result: latest.result, refreshList: false }); else clearConversation();
                    }
                }
                closeRename(true);
                let refreshFailed = false;
                try { await conversations(); } catch (_) { refreshFailed = true; }
                notice((result.expired ? '이전 대화의 보관 기간이 만료되어 해당 이름과 내용을 더 이상 표시하지 않습니다.' : result.replayed ? '같은 이름 변경 요청의 현재 상태를 확인했습니다.' : '대화 이름을 변경했습니다.') + (refreshFailed ? ' 요청 처리는 확인했으나 목록 새로고침을 완료하지 못했습니다.' : ''));
            } catch (error) {
                if (disposed) return;
                if (acknowledged) {
                    closeRename(true); notice('이름 변경 처리는 확인했습니다. 현재 대화 상태를 다시 확인해 주세요.');
                } else if (error.outcomeUnknown) {
                    uncertainLifecycle.set(operation.id, operation); closeRename(true);
                    await lifecycleDialog({ title: '이름 변경 결과 확인 필요', message: error.message, detail: '자동으로 다시 보내지 않습니다. 처리 결과 확인에서 현재 이름을 읽거나 같은 조작 식별자로 직접 다시 확인할 수 있습니다.' });
                } else if (retry) {
                    await lifecycleDialog({ title: '이름을 변경하지 못했습니다.', message: error.message, detail: '확인하지 못한 기존 요청은 새 식별자로 다시 보내지 않습니다. 처리 결과를 다시 확인해 주세요.' });
                } else {
                    $('ai-rename-error').textContent = error.message;
                    if ([404, 409, 410].includes(error.status)) {
                        try {
                            const current = await readLifecycle(operation.id);
                            if (current?.view === 'active') {
                                applyRenameMetadata(current.result.conversation);
                                if (renameContext) Object.assign(renameContext, { expected_title: current.result.conversation.title, lifecycle_revision: current.result.conversation.lifecycle_revision });
                                $('ai-rename-current-title').textContent = `현재 이름: ${current.result.conversation.title}`;
                                $('ai-rename-error').textContent += ' 현재 이름을 확인한 뒤 저장을 다시 눌러 주세요.';
                            } else {
                                closeRename(true);
                                if (conversation === operation.id) { if (current) await open(operation.id, current.view, { preserveReader: true, result: current.result, refreshList: false }); else clearConversation(); }
                                notice(error.message);
                            }
                        } catch (_) { $('ai-rename-error').textContent += ' 최신 상태를 읽지 못했습니다. 잠시 뒤 다시 확인해 주세요.'; }
                    }
                }
            } finally {
                renameBusy = false; lifecycleBusy = false;
                if (!disposed) {
                    $('ai-rename-dialog').setAttribute('aria-busy', 'false');
                    for (const id of ['ai-rename-input', 'ai-rename-cancel', 'ai-rename-save']) $(id).disabled = false;
                    modelControls(); renderConversations();
                    if (renameContext && $('ai-rename-dialog').open) $('ai-rename-input').focus(); else if (renameFocus?.isConnected && !renameFocus.disabled && !renameFocus.hidden) renameFocus.focus({ preventScroll: true });
                    if (invalidationPending) { invalidationPending = false; refreshLifecycle().catch(error => notice(error.message)); }
                }
            }
        }

        /** [Role] Reconfirms a rename's exact original payload before any explicit receipt replay; no new operation identity is allocated. */
        async function retryRename(operation) {
            lifecycleIntent = true; lifecycleControls();
            try {
                const confirmed = await lifecycleDialog({ title: '이름 변경 요청 확인', message: `“${operation.title}” 대화의 이름을 “${operation.new_title}”로 바꾸는 같은 요청을 확인할까요?`,
                    detail: '같은 조작 식별자로 다시 보냅니다. 이미 처리되었다면 현재 이름을 확인하며, 아직 처리되지 않았다면 지금 적용됩니다.', confirm: '같은 요청 확인', cancel: true });
                if (confirmed && !disposed) await commitRename(operation, true);
            } finally { lifecycleIntent = false; if (!disposed) lifecycleControls(); }
        }

        /** [Role] Applies one acknowledged bulk result locally; selected restores hydrate once and never restart cancelled work. */
        async function acceptBulkLifecycle(item, result) {
            uncertainLifecycle.delete(item.id); trashSelection.delete(item.id); announceLifecycle(item.id); storageNotice(result.storage);
            history.active.items.delete(item.id); history.trash.items.delete(item.id);
            if (result.purged) {
                if (conversation === item.id) clearConversation();
                return;
            }
            const metadata = { ...item, ...result.conversation }, view = metadata.is_deleted ? 'trash' : 'active';
            history[view].items.set(item.id, metadata);
            if (conversation === item.id) {
                conversationMeta = { ...conversationMeta, ...metadata }; conversationView = view;
                clearTimeout(timer); activeJob = null; disposePresenters(); ++selection; requestKey = null; cards.clear(); $('ai-proposals').replaceChildren();
                const current = await readLifecycle(item.id, view);
                if (current) await open(item.id, current.view, { preserveReader: true, result: current.result, refreshList: false }); else clearConversation();
            }
        }

        /** [MINI-COMMENT: ASSISTANT.CLIENT.TRASH.BULK]
         * [EN rev.2]
         * [Role] Confirms a loaded-ID snapshot and calls the existing owner/revision/operation-bound API strictly sequentially.
         * [Dependencies] Native destructive confirmation, per-item durable receipts, a fifty-request/sixty-one-second pacing window and the existing uncertain-write reconciliation.
         * [Impact] Newly loaded rows stay unselected; partial success, known failure, unknown results and unsubmitted work remain distinct. Stop affects only remaining items, and ambiguous operations are never resent automatically or with new IDs.
         */
        async function mutateSelectedTrash(action) {
            if (submitting || !['restore', 'purge'].includes(action) || historyView !== 'trash' || lifecycleBusy || lifecycleIntent || openingConversation || changingModel || dialogResolve || disposed) return;
            const items = selectableTrash().filter(item => trashSelection.has(item.id)).map(item => ({ ...item }));
            if (!items.length) return;
            const account = accountContext, name = action === 'restore' ? '복구' : '영구삭제';
            lifecycleIntent = true; lifecycleControls();
            let confirmed;
            try {
                confirmed = await lifecycleDialog({ title: `선택 ${items.length}개 ${name} 확인`, message: `현재 불러온 목록에서 선택한 ${items.length}개 대화를 모두 ${name}할까요?`,
                    detail: (action === 'purge' ? '영구삭제한 대화는 앱에서 복구할 수 없습니다. 별도 감사 기록과 운영 백업은 기존 정책에 따라 남을 수 있습니다.\n\n' : '취소된 AI 요청이나 장비 업무는 다시 실행되지 않습니다.\n\n') + items.map(item => `• ${item.title}`).join('\n'),
                    confirm: `선택 ${items.length}개 ${name}`, cancel: true, danger: action === 'purge' });
            } finally { lifecycleIntent = false; if (!disposed) lifecycleControls(); }
            if (!confirmed || disposed || account !== accountContext) return;
            lifecycleBusy = true; bulkStopRequested = false; modelControls();
            const outcomes = [], total = items.length; let windowStart = Date.now(), inWindow = 0;
            lifecycleDialog({ title: `선택 항목 ${name} 중`, message: `0 / ${total}개 처리`, detail: '선택한 항목을 차례로 처리합니다. 처리 중에는 대화와 보관함 전환이 잠깁니다.', busy: true });
            $('ai-bulk-stop').hidden = false; $('ai-bulk-stop').disabled = false;
            try {
                for (const item of items) {
                    if (disposed || account !== accountContext) return;
                    if (!bulkStopRequested && inWindow >= 50) {
                        const deadline = windowStart + 61000;
                        while (!bulkStopRequested && Date.now() < deadline && !disposed) {
                            $('ai-dialog-message').textContent = `${outcomes.length} / ${total}개 처리 · 다음 묶음까지 ${Math.ceil((deadline - Date.now()) / 1000)}초`;
                            $('ai-dialog-detail').textContent = '서버의 분당 요청 한도를 지키기 위해 기다립니다. 남은 항목 중단을 누르면 아직 보내지 않은 항목은 변경하지 않습니다.';
                            await new Promise(resolve => setTimeout(resolve, 1000));
                        }
                        windowStart = Date.now(); inWindow = 0;
                    }
                    if (disposed || account !== accountContext) return;
                    if (bulkStopRequested) { outcomes.push({ item, state: 'notSent', reason: '사용자 중단 또는 권한/요청 한도로 아직 전송하지 않았습니다.' }); continue; }
                    const operation = { action, id: item.id, title: String(item.title || '제목 없는 대화'), lifecycle_revision: item.lifecycle_revision, operation_id: crypto.randomUUID().replaceAll('-', '') };
                    let acknowledged = false;
                    try {
                        inWindow++;
                        const result = await api(`/api/ai/conversations/${item.id}/${action}`, { method: 'POST', data: { lifecycle_revision: operation.lifecycle_revision, operation_id: operation.operation_id } });
                        if (action === 'purge' ? result.purged !== true : result.purged !== true && (!result.conversation || !Number.isSafeInteger(result.conversation.lifecycle_revision) || ![0, 1, false, true].includes(result.conversation.is_deleted))) throw Object.assign(new Error('서버의 처리 확인 정보를 읽지 못했습니다.'), { outcomeUnknown: true });
                        acknowledged = true;
                        await acceptBulkLifecycle(item, result);
                        outcomes.push({ item, state: 'success', reason: result.replayed ? '같은 요청의 처리 결과를 확인했습니다.' : `${name} 완료` });
                    } catch (error) {
                        if (disposed) return;
                        if (acknowledged) outcomes.push({ item, state: 'success', reason: `${name} 처리는 확인했으나 현재 대화 화면을 갱신하지 못했습니다.` });
                        else if (error.outcomeUnknown) { uncertainLifecycle.set(item.id, operation); outcomes.push({ item, state: 'unknown', reason: error.message + ' 처리 결과 확인이 필요합니다.' }); }
                        else {
                            outcomes.push({ item, state: 'failure', reason: error.message });
                            if ([401, 403, 429].includes(error.status)) bulkStopRequested = true;
                        }
                    }
                    if (disposed) return;
                    renderConversations();
                    $('ai-dialog-message').textContent = `${outcomes.length} / ${total}개 처리`;
                    $('ai-dialog-detail').textContent = `성공 ${outcomes.filter(outcome => outcome.state === 'success').length}개 · 실패 ${outcomes.filter(outcome => outcome.state === 'failure').length}개 · 확인 중 ${outcomes.filter(outcome => outcome.state === 'unknown').length}개. 처리 결과를 확인하지 못한 요청은 다시 보내지 않습니다.`;
                }
                let refreshFailed = false;
                try { await conversations(); } catch (_) { refreshFailed = true; }
                renderConversations(); $('ai-bulk-stop').hidden = true;
                const count = state => outcomes.filter(outcome => outcome.state === state).length;
                const stateName = { success: '성공', failure: '실패', unknown: '확인 중', notSent: '미처리' };
                await lifecycleDialog({ title: `선택 항목 ${name} 결과`, message: `성공 ${count('success')}개 · 실패 ${count('failure')}개 · 확인 중 ${count('unknown')}개 · 미처리 ${count('notSent')}개`,
                    detail: outcomes.map(outcome => `[${stateName[outcome.state]}] ${outcome.item.title} · ${outcome.reason}`).join('\n') + (refreshFailed ? '\n요청별 결과는 위와 같습니다. 목록 새로고침을 완료하지 못했으므로 최신 목록을 다시 확인해 주세요.' : '') });
            } finally {
                lifecycleBusy = false; bulkStopRequested = false;
                if (!disposed) {
                    $('ai-bulk-stop').hidden = true; modelControls(); renderConversations(); restoreDialogFocus();
                    if (invalidationPending) { invalidationPending = false; refreshLifecycle().catch(error => notice(error.message)); }
                }
            }
        }

        /** [MINI-COMMENT: ASSISTANT.CLIENT.LIFECYCLE]
         * [EN rev.4]
         * [Role] Submits one explicitly intended trash/restore/purge operation with a server revision and stable operation ID.
         * [Dependencies] Existing same-origin CSRF/account boundary, native dialogs and server-owned lifecycle timestamps.
         * [Impact] Duplicate clicks lock; cancelled confirmation releases controls immediately, state changes dispose display queues even if a later snapshot fails, and restoration never replays turns/proposals.
         */
        async function mutateLifecycle(action, item, retry = null) {
            if (submitting || lifecycleBusy || lifecycleIntent || openingConversation || changingModel || dialogResolve || disposed) return;
            if (item && uncertainLifecycle.has(item.id) && !retry) { notice('이 대화의 이전 처리 결과를 먼저 확인해 주세요.'); return; }
            if (!item || !Number.isSafeInteger(item.lifecycle_revision) || item.lifecycle_revision < 0) { notice('대화 상태를 먼저 새로 확인해 주세요.'); await refreshLifecycle(); return; }
            const title = String(item.title || '제목 없는 대화');
            const names = { trash: '휴지통으로 이동', restore: '복구', purge: '영구삭제' };
            if (action !== 'restore' || retry) {
                lifecycleIntent = true;
                const confirmed = await lifecycleDialog({ title: `${names[action]} 확인`, message: `“${title}” 대화를 ${action === 'trash' ? '휴지통으로 옮길까요?' : action === 'restore' ? '복구할까요?' : '영구삭제할까요?'}`,
                    detail: retry ? '같은 조작 식별자로 다시 보냅니다. 아직 처리되지 않았다면 지금 적용됩니다. 영구삭제한 대화는 앱에서 복구할 수 없습니다.' : action === 'trash' ? '이동 시점부터 30일간 보관됩니다. 대기 요청과 미확정 작업은 취소되며, 이미 적용한 장비 업무는 유지됩니다.' : `만료 예정: ${lifecycleDate(item.purge_after)}. 앱의 대화 저장소에서 복구할 수 없게 제거합니다. 별도 감사 기록과 운영 백업은 기존 정책에 따라 남을 수 있습니다.`,
                    confirm: retry ? '같은 요청 다시 보내기' : names[action], cancel: true, danger: action === 'purge' });
                lifecycleIntent = false;
                if (!disposed) lifecycleControls();
                if (!confirmed || disposed) return;
            }
            lifecycleBusy = true; modelControls();
            lifecycleDialog({ title: `${names[action]} 중`, message: `“${title}” 대화를 처리하고 있습니다.`, busy: true });
            const operation = retry || { action, id: item.id, title, lifecycle_revision: item.lifecycle_revision, operation_id: crypto.randomUUID().replaceAll('-', '') };
            let acknowledged = false, refreshError = null;
            try {
                const result = await api(`/api/ai/conversations/${item.id}/${action}`, { method: 'POST', data: { lifecycle_revision: operation.lifecycle_revision, operation_id: operation.operation_id } });
                if (action === 'purge' ? result.purged !== true : result.purged !== true && (!result.conversation || !Number.isSafeInteger(result.conversation.lifecycle_revision) || ![0,1,false,true].includes(result.conversation.is_deleted))) throw Object.assign(new Error('서버의 처리 확인 정보를 읽지 못했습니다.'), { outcomeUnknown: true });
                acknowledged = true; uncertainLifecycle.delete(item.id); announceLifecycle(item.id);
                storageNotice(result.storage);
                let currentMeta = result.purged ? null : result.conversation;
                let currentView = currentMeta?.is_deleted ? 'trash' : 'active';
                let snapshot = null;
                if (!result.purged) {
                    try {
                        const current = await readLifecycle(item.id, currentView);
                        currentMeta = current?.result.conversation || null;
                        currentView = current?.view || currentView; snapshot = current?.result || null;
                    } catch (error) { refreshError = error; }
                }
                history.active.items.delete(item.id); history.trash.items.delete(item.id);
                if (currentMeta) history[currentView].items.set(item.id, currentMeta);
                if (conversation === item.id) {
                    if (!currentMeta) clearConversation();
                    else {
                        conversationMeta = currentMeta; conversationView = currentView; historyView = currentView;
                        clearTimeout(timer); activeJob = null; disposePresenters(); ++selection; requestKey = null; cards.clear(); $('ai-proposals').replaceChildren();
                        if (snapshot) {
                            try { await open(item.id, currentView, { preserveReader: true, result: snapshot, refreshList: false }); } catch (error) { refreshError = error; }
                        }
                    }
                }
                try { await conversations(); } catch (error) { refreshError = error; }
                renderConversations();
                const stateText = result.purged ? '현재 앱의 대화 저장소에서 영구삭제된 상태이며 휴지통에서도 복구할 수 없습니다.' : !currentMeta ? '현재 이 대화를 열 수 없습니다. 목록에서 최신 상태를 확인해 주세요.' : currentView === 'trash' ? `현재 휴지통에 있습니다. 자동 삭제 예정: ${lifecycleDate(currentMeta.purge_after)}. 30일 안에 복구할 수 있습니다.` : '현재 정상 대화 목록에 있습니다. 취소된 요청과 작업은 다시 실행되지 않습니다. 새 질문은 직접 보낼 수 있습니다.';
                await lifecycleDialog({ title: result.replayed ? '기처리 요청 확인' : `${names[action]} 완료`, message: result.replayed ? `“${title}” 대화의 같은 요청은 이미 처리되었습니다. 이 요청으로 현재 상태를 다시 바꾸지 않았습니다.` : `“${title}” 대화의 ${names[action]} 처리가 완료되었습니다.`,
                    detail: stateText + (refreshError ? ' 요청 처리는 확인했으나 화면 새로고침을 완료하지 못했습니다. 목록을 다시 확인해 주세요.' : '') });
            } catch (error) {
                if (disposed) return;
                if (!acknowledged && error.outcomeUnknown) uncertainLifecycle.set(item.id, operation);
                if (!acknowledged && !error.outcomeUnknown && [404,409,410].includes(error.status)) {
                    try {
                        const current = await readLifecycle(item.id);
                        if (conversation === item.id) { if (current) await open(item.id, current.view, { preserveReader: true, result: current.result, refreshList: false }); else clearConversation(); }
                        await conversations();
                    } catch (_) { /* The error dialog retains the unresolved refresh instead of claiming a state. */ }
                }
                await lifecycleDialog({ title: error.outcomeUnknown ? '처리 결과 확인 필요' : '처리하지 못했습니다.', message: `“${title}” · ${error.message}`,
                    detail: error.outcomeUnknown ? '요청을 자동으로 다시 보내지 않습니다. 처리 결과 확인에서 서버 상태를 읽거나, 같은 요청을 직접 다시 보낼 수 있습니다.' : error.status === 409 ? '다른 탭에서 상태가 바뀌었습니다. 갱신된 상태를 확인한 뒤 다시 선택해 주세요.' : '입력과 기존 대화는 유지됩니다. 서버 상태를 확인한 뒤 다시 시도해 주세요.' });
            } finally {
                lifecycleBusy = false;
                if (!disposed) { modelControls(); renderConversations(); restoreDialogFocus(); if (invalidationPending) { invalidationPending = false; refreshLifecycle().catch(error => notice(error.message)); } }
            }
        }

        /** [Role] Reconciles ambiguous writes using GET first; only a second explicit confirmation can resend the same operation. */
        async function reconcileLifecycle() {
            if (submitting || lifecycleBusy || lifecycleIntent || syncingLifecycle || dialogResolve || !uncertainLifecycle.size) return;
            const operation = uncertainLifecycle.values().next().value;
            syncingLifecycle = true; lifecycleControls();
            let current;
            try { current = await readLifecycle(operation.id, operation.action === 'trash' ? 'trash' : 'active'); }
            catch (error) { notice(error.message); return; }
            finally { syncingLifecycle = false; lifecycleControls(); }
            const changed = current && current.result.conversation.lifecycle_revision > operation.lifecycle_revision;
            if (changed) {
                uncertainLifecycle.delete(operation.id);
                if (operation.action === 'rename' && current.view === conversationView) applyRenameMetadata(current.result.conversation);
                else if (conversation === operation.id) await open(operation.id, current.view, { preserveReader: true, result: current.result });
                else await conversations();
                modelControls();
                await lifecycleDialog({ title: '현재 상태 확인', message: operation.action === 'rename' ? `현재 대화 이름: ${current.result.conversation.title}` : `“${operation.title}” 대화는 현재 ${current.view === 'trash' ? '휴지통에 있습니다.' : '정상 대화 목록에 있습니다.'}`, detail: '서버에서 현재 상태를 확인했습니다. 이전 요청이나 취소된 작업을 자동으로 다시 실행하지 않았습니다.' });
                return;
            }
            if (operation.action === 'rename') { await retryRename(operation); return; }
            await mutateLifecycle(operation.action, { id: operation.id, title: operation.title, lifecycle_revision: operation.lifecycle_revision }, operation);
        }

        /** [Role] Prepends an older page without replacing live nodes or moving the reader.
         * [Dependencies] Owner-scoped before IDs and a conversation selection guard.
         * [Impact] Every retained message is reachable; stale responses cannot enter another conversation.
         */
        async function olderMessages() {
            if (!nextBefore || loadingHistory) return;
            const selected = selection, cid = conversation;
            loadingHistory = true; $('ai-more-messages').disabled = true;
            try {
                const result = await api(`/api/ai/conversations/${cid}/messages?view=${conversationView}&before=${nextBefore}`);
                if (selected !== selection || disposed) return;
                const pane = $('ai-scroll'), height = pane.scrollHeight, position = pane.scrollTop;
                const anchor = $('ai-messages').firstChild;
                const jobs = new Map(result.jobs.map(job => [job.id, job]));
                for (const message of result.messages) if (!nodes.has(message.id)) {
                    const job = jobs.get(message.job);
                    hydrate(message, job);
                    if (message.role === 'assistant' && job?.source?.mail_translation) sourceLabel(message.id, job.source, job);
                    $('ai-messages').insertBefore(nodes.get(message.id).article, anchor);
                }
                for (const item of result.proposals) proposalCard(item);
                searchEvidence(result.jobs);
                nextBefore = result.next_before; $('ai-more-messages').hidden = !nextBefore;
                pane.scrollTop = position + pane.scrollHeight - height;
            } finally { loadingHistory = false; $('ai-more-messages').disabled = false; }
        }

        /** [MINI-COMMENT: ASSISTANT.CLIENT.OPEN]
         * [EN rev.5]
         * [Role] Hydrates a selected conversation before enabling its composer; the sidebar refresh runs independently.
         * [Dependencies] Owner snapshot, selection generation, disposable presentation queues, serialized history reads and pane/reasoning scroll followers.
         * [Impact] A delayed/background list read cannot swallow a ready user's submit; unchanged lifecycle checks preserve drafts, streams, active jobs, message nodes and each reader's follow/detached state, a fresh open starts following at the end, while the compact heading exposes the complete selected title.
         */
        async function open(cid, view = historyView, { preserveReader = false, result: loaded = null, refreshList = true, automatic = false } = {}) {
            if (!automatic) ++entryGeneration;
            if (entryState === 'draft' || entryState === 'choose' || entryState === 'error')
                showEntry('loading', '대화를 불러오는 중입니다.');
            if (conversation !== cid || conversationView !== view) resetFileWorkspace();
            const pane = $('ai-scroll');
            const reader = preserveReader && conversation === cid ? { top: pane.scrollTop, pinned: paneFollow.pinned, thoughts: new Map([...nodes].map(([id,node]) => [id, { open: node.details.open, top: node.thought.scrollTop, pinned: node.thoughtFollow?.pinned ?? true }])), tables: [...pane.querySelectorAll('.ai-table-scroll')].map(node => node.scrollLeft) } : null;
            disposePresenters();
            const selected = ++selection; clearTimeout(timer); activeJob = null; nextBefore = null;
            openingConversation = true; root.setAttribute('aria-busy', 'true'); modelControls();
            try {
            $('ai-more-messages').hidden = true;
            const result = loaded || await api(`/api/ai/conversations/${cid}/messages?view=${view}`);
            if (selected !== selection || disposed) return;
            showEntry('ready');
            conversationMeta = result.conversation; conversationView = result.conversation.is_deleted ? 'trash' : view;
            conversation = cid; nodes.clear(); streams.clear(); cards.clear(); requestKey = null;
            unattributedSelection = !result.conversation.selection_id;
            modelId = result.conversation.selection_id || defaultModel;
            modelRevision = result.conversation.selection_revision || 0;
            modelControls(result.conversation.next_level || 'medium');
            nextBefore = result.next_before; $('ai-more-messages').hidden = !nextBefore; storageNotice(result.storage);
            $('ai-messages').replaceChildren(); $('ai-proposals').replaceChildren(); setConversationTitle(result.conversation.title);
            $('ai-welcome').hidden = Boolean(result.messages.length) || readOnly(); $('ai-progress').hidden = true; $('ai-progress').dataset.state = '';
            const jobs = new Map(result.jobs.map(job => [job.id, job]));
            for (const message of result.messages) hydrate(message, jobs.get(message.job));
            for (const item of result.proposals) proposalCard(item);
            const job = !readOnly() && result.jobs.find(item => !terminal.has(item.state));
            for (const item of result.jobs) {
                const stream = streams.get(item.id);
                if (stream) stream.generation = item.steps + (['running','draining','recovery_required'].includes(item.state) ? 1 : 0);
                if (stream) stream.answerStarted ||= Boolean(item.answer_started);
                if (stream && nodes.has(stream.messageId)) nodes.get(stream.messageId).displayAnswerStarted ||= stream.answerStarted;
                if (stream) sourceLabel(stream.messageId, item.source, item);
                if (stream) jobErrorNotice(stream.messageId, item);
                if (stream && stream.reasoning && !stream.answerStarted && ['running','draining'].includes(item.state)) nodes.get(stream.messageId).details.open = true;
            }
            searchEvidence(result.jobs);
            if (job) { activeJob = job.id; progress(job); schedule(100); }
            else if (!readOnly() && result.jobs[0]) progress(result.jobs[0]);
            modelControls(result.conversation.next_level || 'medium');
            if (reader) {
                for (const [id, state] of reader.thoughts) if (nodes.has(id)) { nodes.get(id).details.open = state.open; nodes.get(id).thought.scrollTop = state.top; nodes.get(id).thoughtFollow?.stick(state.pinned); }
                pane.querySelectorAll('.ai-table-scroll').forEach((node,index) => { node.scrollLeft = reader.tables[index] || 0; });
                pane.scrollTop = reader.top; paneFollow.stick(reader.pinned);
            } else { pane.scrollTop = pane.scrollHeight; paneFollow.stick(true); }
            $('ai-sidebar').classList.remove('is-open'); $('ai-menu-toggle').setAttribute('aria-expanded', 'false');
            if (automatic || refreshList) renderConversations();
            if (refreshList) {
                conversations().catch(error => { if (!disposed && selected === selection) notice(error.message); });
            }
            } catch (error) {
                if (selected !== selection || disposed) return;
                if (!automatic && !hasDestination()) {
                    showEntry('error', error.message, () => open(cid, view).catch(error => notice(error.message)));
                }
                throw error;
            } finally {
                if (selected === selection) { openingConversation = false; modelControls(); }
            }
        }

        /** [Role] Schedules at most one poll; hidden tabs back off and terminal jobs stop polling. */
        function schedule(delay = 1500) { clearTimeout(timer); if (!disposed && activeJob && !readOnly()) timer = setTimeout(poll, document.hidden ? Math.max(5000, delay) : delay); }

        /** [MINI-COMMENT: ASSISTANT.CLIENT.STREAM]
         * [EN rev.10]
         * [Role] Accepts original deltas immediately and paces only the visible prefixes.
         * [Dependencies] Server generation/code-point cursors, selection/job-owned poll tokens and disposable snapshot presenters.
         * [Impact] Automatic close occurs once per turn; selected text, table scroll and manual reopening survive updates, remotely trashed chats stop polling, and a completed explicit new-chat action releases every composer/model lock. Model-setting/inventory errors own their notices so unrelated successful work cannot erase them. Explicit new-chat actions also respect a still-pending composer submission.
         */
        async function poll() {
            if (polling?.job === activeJob && polling.selected === selection || !activeJob || disposed || readOnly()) { schedule(); return; }
            const jid = activeJob, selected = selection;
            const token = { job: jid, selected }; polling = token;
            try {
                const previous = streams.get(jid) || { messageId: null, reasoning: '', content: '', r: 0, c: 0, generation: 0, answerStarted: false };
                const result = await api(`/api/ai/jobs/${jid}?r=${previous.r}&c=${previous.c}&v=${previous.generation}&w=${previous.webSearchVersion ?? -1}`);
                if (selected !== selection || jid !== activeJob || disposed) return;
                const next = { ...mergeStream(previous, result), messageId: result.message_id, webSearchVersion: result.web_search_version ?? previous.webSearchVersion ?? 0 };
                storageNotice(result.storage);
                streams.set(jid, next);
                presentStream(jid, previous, next, result);
                follow(() => {
                    sourceLabel(result.message_id, result.source, result);
                    window.EquipmentAiWebSearch?.render(nodes.get(result.message_id)?.article,result.web_searches);
                    for (const item of result.proposals) proposalCard(item);
                    jobErrorNotice(result.message_id, result);
                });
                progress(result); retryDelay = 1500;
                if (terminal.has(result.state) && next.r >= result.reasoning_length && next.c >= result.content_length) { activeJob = null; modelControls(); }
                else schedule(next.r < result.reasoning_length || next.c < result.content_length ? 100 : result.state === 'running' ? 250 : 1500);
            } catch (error) {
                if (!disposed && selected === selection) {
                    notice(error.message);
                    if ([404,409,410].includes(error.status)) { await refreshLifecycle(); if (selected !== selection || readOnly()) return; }
                    retryDelay = Math.min(retryDelay * 2, 15000); schedule(retryDelay);
                }
            } finally { if (polling === token) polling = null; }
        }

        /** [MINI-COMMENT: ASSISTANT.CLIENT.NEW.CONVERSATION] [EN rev.2]
         * [Role] Enters a local draft without a server row or a queue job.
         * [Dependencies] Shared selection generation, current user capabilities and model defaults.
         * [Impact] An old read/poll cannot overwrite the chosen draft or cancel its previous server job.
         */
        function newConversation(focus = true) {
            if (submitting || lifecycleBusy || lifecycleIntent || !canSteer() || changingModel) return;
            ++entryGeneration;
            if (entryState !== 'draft' || conversation || historyView !== 'active') {
                historyView = 'active'; trashSelection.clear();
                clearConversation();
                renderConversations();
            }
            $('ai-sidebar').classList.remove('is-open'); $('ai-menu-toggle').setAttribute('aria-expanded', 'false');
            refreshStaleInventory();
            if (focus) $('ai-input').focus();
        }

        /** [Role] Revalidates idle/returning screens too, so a different login cannot retain a prior account's DOM. */
        async function checkIdentity() {
            if (disposed || checkingIdentity || document.hidden) return;
            checkingIdentity = true;
            try { const result = await api('/api/ai/capabilities'); storageNotice(result.storage); await refreshLifecycle(); }
            catch (error) { if (!disposed) notice(error.message); }
            finally { checkingIdentity = false; }
        }

        $('ai-dialog-confirm').addEventListener('click', () => finishDialog(true));
        $('ai-dialog-cancel').addEventListener('click', () => finishDialog(false));
        $('ai-lifecycle-dialog').addEventListener('cancel', event => { event.preventDefault(); finishDialog(false); });
        $('ai-rename-current').addEventListener('click', openRename);
        $('ai-rename-cancel').addEventListener('click', () => closeRename());
        $('ai-rename-dialog').addEventListener('cancel', event => { event.preventDefault(); closeRename(); });
        $('ai-rename-form').addEventListener('submit', async event => {
            event.preventDefault();
            if (submitting || !renameContext || renameBusy || lifecycleBusy || disposed) return;
            const input = conversationTitleInput($('ai-rename-input').value);
            if (input.error) { $('ai-rename-error').textContent = input.error; $('ai-rename-input').focus(); return; }
            if (renameContext.id !== conversation || readOnly()) { $('ai-rename-error').textContent = '정상 대화의 현재 상태를 다시 확인해 주세요.'; return; }
            $('ai-rename-error').textContent = '';
            await commitRename({ ...renameContext, action: 'rename', new_title: input.title, operation_id: crypto.randomUUID().replaceAll('-', '') });
        });
        $('ai-trash-select-all').addEventListener('change', () => {
            if (submitting || lifecycleBusy || lifecycleIntent || openingConversation || changingModel || $('ai-trash-select-all').disabled) return;
            for (const item of selectableTrash()) { if ($('ai-trash-select-all').checked) trashSelection.add(item.id); else trashSelection.delete(item.id); }
            trashSelectionControls();
        });
        $('ai-trash-bulk-restore').addEventListener('click', () => mutateSelectedTrash('restore').catch(error => notice(error.message)));
        $('ai-trash-bulk-purge').addEventListener('click', () => mutateSelectedTrash('purge').catch(error => notice(error.message)));
        $('ai-bulk-stop').addEventListener('click', () => { bulkStopRequested = true; $('ai-bulk-stop').disabled = true; $('ai-dialog-detail').textContent = '진행 중인 한 항목의 결과를 확인한 뒤 나머지 항목을 중단합니다.'; });
        $('ai-active-tab').addEventListener('click', () => changeHistoryView('active'));
        $('ai-trash-tab').addEventListener('click', () => changeHistoryView('trash'));
        $('ai-trash-current').addEventListener('click', () => mutateLifecycle('trash', conversationMeta).catch(error => notice(error.message)));
        $('ai-restore-current').addEventListener('click', () => mutateLifecycle('restore', conversationMeta).catch(error => notice(error.message)));
        $('ai-purge-current').addEventListener('click', () => mutateLifecycle('purge', conversationMeta).catch(error => notice(error.message)));
        $('ai-lifecycle-reconcile').addEventListener('click', () => reconcileLifecycle().catch(error => notice(error.message)));
        $('ai-new').addEventListener('click', () => newConversation());
        $('ai-more-conversations').addEventListener('click', async () => {
            $('ai-more-conversations').disabled = true;
            try { await conversations(true); } catch (error) { notice(error.message); }
            finally { $('ai-more-conversations').disabled = false; }
        });
        $('ai-more-messages').addEventListener('click', () => olderMessages().catch(error => notice(error.message)));
        $('ai-menu-toggle').addEventListener('click', () => { const show = $('ai-sidebar').classList.toggle('is-open'); $('ai-menu-toggle').setAttribute('aria-expanded', String(show)); });
        $('ai-input').addEventListener('input', () => { requestKey = null; fitInputHeight($('ai-input')); });
        $('ai-level').addEventListener('change', () => { if (readOnly() || lifecycleBusy || openingConversation || changingModel) return; requestKey = null; $('ai-level-help').textContent = reasoningHelp[$('ai-level').value] || ''; saveSelection().catch(error => { modelUnavailable = true; $('ai-send').disabled = true; notice(error.message, 'selection'); }); });
        $('ai-model').addEventListener('change', () => { if (openingConversation || changingModel || readOnly() || lifecycleBusy) return; modelId = $('ai-model').value; const model = modelChoices.find(item => item.id === modelId); modelControls(initialLevel(model)); saveSelection().catch(error => { modelUnavailable = true; $('ai-send').disabled = true; notice(error.message, 'selection'); }); });
        for (const id of ['ai-model', 'ai-level']) $(id).addEventListener('change', () => { if (!conversation) draftSelectionEdited = true; });
        $('ai-model-settings').addEventListener('toggle', () => { if ($('ai-model-settings').open) refreshStaleInventory(); });
        $('ai-model').addEventListener('focus', refreshStaleInventory);
        $('ai-model-refresh').addEventListener('click', () => loadModels().catch(error => notice(error.message, 'inventory')));
        window.addEventListener('pagehide', () => clearTimeout(inventoryTimer), { once: true });
        /** [MINI-COMMENT: ASSISTANT.CLIENT.COMPOSER] [EN rev.5]
         * [Role] Shares keyboard/button submission guards and keeps any draft entered after the accepted snapshot.
         * [Dependencies] Current owner/model/lifecycle state, a synchronous submission latch and the idempotent turns endpoint.
         * [Impact] A control refresh, history switch, lifecycle action or repeated shortcut cannot redirect or duplicate a pending request; accepted snapshots reload their immutable conversation, rejected requests keep their draft and accepted requests clear only the submitted text, returning that emptied composer to its default height.
         */
        const disposeInputShortcuts = bindInputShortcuts($('ai-input'), $('ai-form'), () => enterAction,
            () => !disposed && !submitting && !activeJob && !changingModel && !$('ai-send').disabled && !readOnly() && !lifecycleBusy && !lifecycleIntent && !openingConversation);
        root.querySelectorAll('[data-prompt]').forEach(button => button.addEventListener('click', () => { if (readOnly() || lifecycleBusy) return; $('ai-input').value = button.dataset.prompt; requestKey = null; $('ai-input').focus(); }));
        /** Sends one immutable composer snapshot. Unknown first receipts remain available by the same key. */
        async function submitTurn(retry = false) {
            const recovering = retry && entryState === 'draft' && uncertainFirst;
            if (disposed || submitting || !capabilities || !hasDestination() || activeJob || changingModel ||
                readOnly() || lifecycleBusy || lifecycleIntent || openingConversation || (!recovering && ($('ai-input').disabled || $('ai-send').disabled || modelUnavailable ||
                (entryState === 'draft' && uncertainFirst)))) return;
            const raw = recovering ? uncertainFirst.raw : $('ai-input').value;
            const content = raw.trim();
            if (!content) return;
            const first = !conversation;
            const payload = recovering ? uncertainFirst.payload : { content, level: $('ai-level').value, client_key: requestKey ||= crypto.randomUUID().replaceAll('-', ''), selection_id: modelId, reasoning_version: 2 };
            submitting = true; modelControls(); notice();
            try {
                let cid = conversation;
                if (first) {
                    let result;
                    try {
                        result = await api('/api/ai/conversations/first-turn', { method: 'POST', data: payload });
                    } catch (error) {
                        uncertainFirst = error.outcomeUnknown ? { raw, payload } : null;
                        if (!uncertainFirst) requestKey = null;
                        throw error;
                    }
                    if (disposed) return;
                    cid = result.conversation_id;
                    if (!/^[a-f0-9]{32}$/.test(cid || '') || !result.job_id) {
                        uncertainFirst = { raw, payload };
                        throw new Error('첫 메시지의 접수 결과를 확인해 주세요.');
                    }
                    uncertainFirst = null; conversation = cid; activeJob = result.job_id;
                    historyView = 'active'; trashSelection.clear();
                    showEntry('loading', '접수한 대화를 불러오는 중입니다.');
                } else {
                    await api('/api/ai/conversations/' + cid + '/turns', { method: 'POST', data: payload });
                }
                if (disposed) return;
                if ($('ai-input').value === raw) { $('ai-input').value = ''; fitInputHeight($('ai-input')); }
                requestKey = null; await open(cid, 'active');
            } catch (error) {
                if (disposed) return;
                if (entryState !== 'error') notice(error.message);
                if (!first && [404,409,410].includes(error.status)) await refreshLifecycle();
            } finally {
                submitting = false;
                if (!disposed) {
                    modelControls();
                    if (invalidationPending) { invalidationPending = false; refreshLifecycle().catch(error => notice(error.message)); }
                }
            }
        }
        $('ai-form').addEventListener('submit', event => { event.preventDefault(); submitTurn(); });
        $('ai-first-retry').addEventListener('click', () => { if (uncertainFirst) submitTurn(true); });
        $('ai-cancel').addEventListener('click', async () => { if (!activeJob || readOnly() || lifecycleBusy) return; try { await api(`/api/ai/jobs/${activeJob}/cancel`, { method: 'POST', data: {} }); schedule(50); } catch (error) { notice(error.message); } });
        $('ai-refresh-state').addEventListener('click', async () => {
            if ($('ai-refresh-state').disabled || disposed) return;
            notice();
            try { await refreshLifecycle(); } catch (error) { if (!disposed) notice(error.message); }
        });

        root.addEventListener('click', event => {
            const anchor = event.target.closest('a[data-ai-workspace]');
            if (!anchor || !root.contains(anchor)) return;
            event.preventDefault(); openFileWorkspace(anchor.dataset.aiWorkspace, anchor.dataset.aiScope, anchor);
        });
        $('ai-file-close').addEventListener('click', closeFileWorkspace);
        $('ai-file-dialog').addEventListener('cancel', event => { event.preventDefault(); closeFileWorkspace(); });
        $('ai-csv-download').addEventListener('click', event => {
            const target = fileWorkspaceTarget($('ai-csv-download').getAttribute('href'));
            if (readOnly() || lifecycleBusy || disposed || !target || !(capabilities?.scopes || []).includes(target.scope)) { event.preventDefault(); fileNotice('현재 권한과 대화 상태를 확인한 뒤 다시 요청해 주세요.'); }
        });

        /** [Role] Sends only a user-selected file from the requested popup to the existing own-equipment endpoint. */
        $('ai-upload-form').addEventListener('submit', async event => {
            event.preventDefault(); if (filePanel !== 'attachment') return;
            const id = Number($('ai-upload-equipment').value), file = $('ai-upload-file').files[0];
            if (!Number.isSafeInteger(id) || id < 1 || !file || file.size > 10 * 1024 * 1024) { fileNotice('장비 번호와 10MiB 이하 파일을 선택해 주세요.'); return; }
            const form = new FormData(); form.append('file', file);
            await fileOperation('파일을 업로드하고 있습니다.', async current => {
                await api(`/api/ai/equipment/${id}/files`, { method: 'POST', form });
                if (current()) $('ai-upload-file').value = '';
                return '선택한 파일이 첨부되었습니다.';
            }, { write: true });
        });
        /** [Role] Reuses the existing authenticated CSV preview token, never asks the model to parse a raw file. */
        $('ai-csv-form').addEventListener('submit', async event => {
            event.preventDefault(); if (fileBusy || filePanel !== 'csv-import') return;
            csvToken = null; $('ai-csv-confirm').hidden = true; $('ai-csv-preview').hidden = true;
            const file = $('ai-csv-file').files[0], version = ++csvFileVersion;
            if (!file || file.size > 1024 * 1024) { fileNotice('1MiB 이하 CSV 파일을 선택해 주세요.'); return; }
            const form = new FormData(); form.append('file', file);
            await fileOperation('CSV 파일의 등록 전 내용을 확인하고 있습니다.', async current => {
                const result = await api('/api/ai/csv/preview', { method: 'POST', form });
                if (!current() || version !== csvFileVersion || file !== $('ai-csv-file').files[0]) return;
                $('ai-csv-preview').textContent = csvPreviewText(result);
                $('ai-csv-preview').hidden = false; csvToken = typeof result.token === 'string' && result.token ? result.token : null; $('ai-csv-confirm').hidden = !csvToken;
                fileNotice(csvToken ? '등록 전 내용을 확인한 뒤 아래 버튼을 눌러 주세요.' : 'CSV 내용을 확인해 주세요. 오류가 있는 파일은 등록할 수 없습니다.');
            });
        });
        $('ai-csv-file').addEventListener('change', () => { ++csvFileVersion; csvToken = null; $('ai-csv-confirm').hidden = true; $('ai-csv-preview').hidden = true; });
        $('ai-csv-confirm').addEventListener('click', async () => {
            if (!csvToken || fileBusy || filePanel !== 'csv-import') return;
            const token = csvToken;
            await fileOperation('확인한 CSV 장비를 등록하고 있습니다.', async current => {
                try {
                    const result = await api('/api/ai/csv/commit', { method: 'POST', data: { token } });
                    if (current()) { csvToken = null; $('ai-csv-confirm').hidden = true; }
                    return `${result.count}개 장비가 등록되었습니다.`;
                } catch (error) {
                    if (current()) { csvToken = null; $('ai-csv-confirm').hidden = true; }
                    return error.outcomeUnknown ? 'CSV 등록 결과를 확인하지 못했습니다. 내 장비에서 반영 여부를 확인해 주세요. 자동으로 다시 등록하지 않습니다.' : error.message;
                }
            }, { write: true });
        });

        /** [Role] Treats cross-tab storage/channel data only as a hint to authenticated rereads. */
        function lifecycleHint(hint) {
            if (!hint || !accountContext || hint.account !== accountContext || disposed) return;
            if (submitting || lifecycleBusy || openingConversation || syncingLifecycle) { invalidationPending = true; return; }
            refreshLifecycle().catch(error => notice(error.message));
        }
        if (typeof BroadcastChannel !== 'undefined') {
            lifecycleChannel = new BroadcastChannel('eqmgmt-ai-lifecycle');
            lifecycleChannel.addEventListener('message', event => lifecycleHint(event.data));
        }
        window.addEventListener('storage', event => { if (event.key === 'eqmgmt.ai.lifecycle') { try { lifecycleHint(JSON.parse(event.newValue)); } catch (_) { /* Malformed hints have no authority. */ } } });
        window.addEventListener('pagehide', () => { disposed = true; disposeInputShortcuts(); disposePresenters(); trashSelection.clear(); disposeViewport(); clearTimeout(timer); clearInterval(identityTimer); lifecycleChannel?.close(); controller.abort(); }, { once: true });
        window.addEventListener('pageshow', event => { if (event.persisted) window.location.reload(); });
        window.addEventListener('focus', checkIdentity);
        document.addEventListener('visibilitychange', () => { if (!document.hidden) checkIdentity(); });
        /** [MINI-COMMENT: ASSISTANT.CLIENT.STARTUP] [EN rev.2]
         * [Role] Resolves a real saved chat or the first-use draft before revealing the reader.
         * [Dependencies] Owner-authenticated history, independent inventory and explicit navigation generations.
         * [Impact] A slow model cannot hide saved history and a late restore cannot replace an explicit choice.
         */
        async function startEntry() {
            const generation = ++entryGeneration;
            const current = () => !disposed && generation === entryGeneration;
            showEntry('loading', '대화를 불러오는 중입니다.'); modelControls();
            try {
                if (!capabilities) {
                    const result = await api('/api/ai/capabilities');
                    if (disposed) return;
                    if (result.reasoning_version !== 2) throw Error('AI 서버와 화면의 추론 설정 버전이 다릅니다. 화면을 갱신해 주세요.');
                    capabilities = result; storageNotice(result.storage);
                    if (!result.writes) notice('현재 조회와 대화 기능을 사용할 수 있습니다. 변경 제안은 운영 설정에서 비활성 상태입니다.');
                }
                if (!identityTimer) identityTimer = setInterval(checkIdentity, 10000);
                if (!modelChoices.length) loadModels().catch(error => { if (!disposed) notice(error.message, 'inventory'); });
                if (!current()) { conversations().catch(error => { if (!disposed) notice(error.message); }); return; }
                for (let attempt = 0; attempt < 2; attempt++) {
                    const candidate = await conversations(false, true);
                    if (!current()) return;
                    if (!candidate) { newConversation(false); return; }
                    try {
                        await open(candidate.id, 'active', { automatic: true, refreshList: false });
                        return;
                    } catch (error) {
                        if (!current()) return;
                        if (attempt || ![404,409,410].includes(error.status)) throw error;
                    }
                }
            } catch (error) {
                if (!current()) {
                    if (!disposed && !capabilities) showEntry('error', error.message, startEntry);
                    return;
                }
                showEntry('error', error.message, startEntry); modelControls();
            }
        }
        await startEntry();
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initialize, { once: true });
    else initialize();
})();
