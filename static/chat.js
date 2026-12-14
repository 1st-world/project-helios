/* Own conversation state, render messages and request feedback, and coordinate reply streaming and regeneration. */

import { $, closeMobileSidebar, escapeHtml, nameInText, refreshIcons, renderMarkdown, setStatusMessage, toast } from './ui.js';
import { describeContextWarning, describeRequestError } from './chat-feedback.js';
import { createMessageTableLayout, observeChatGutter } from './chat-layout.js';
import { describeWorkRun } from './work-run-status.js';
import { describeAttachmentNotes } from './attachment-display.js';
import { createMessageAttachments } from './attachment-message.js';
import { calendarDate, formatMessageTimestamp, getTimezone } from './timezone.js';
import { createDisclosure } from './disclosure.js';
import { showActionDialog } from './dialogs.js';
import { createResponseFooter } from './response-footer.js';
import { createResponseProgress, memoryWaitingLabel } from './response-progress.js';
import { createReasoningSummary } from './reasoning-summary.js';
import { createConversationNotice } from './conversation-notice.js';
import { createMemoryUpdates } from './memory-updates.js';
import { describeResume, resumeBoundary, resumeSelection } from './work-resume.js';

export function createChat({ getActiveProfileId, getModelSelection = () => ({}), onPausedModelChange = () => {}, prepareRequestProfile = async () => ({ profile_id: getActiveProfileId() }), selectModel, startModelDraft, adoptModel, refreshModelSelection, prepareAttachmentSelection, reuseAttachment, getWorkspaceContext = () => ({}), selectWorkspace, chooseWorkspace, startWorkspaceDraft, adoptWorkspace, clearFocusFiles, onGeneratingChange, onConversationChange, onMemoryUpdated = () => {}, onInputContextEvent = () => {}, onDraftChange = () => {}, openSettings, exploration }) {
  const state = {
    conversationId: null,
    conversationVersion: null,
    conversationLoadVersion: 0,
    conversationLoading: false,
    draftKey: Symbol(),
    pausedRun: null,
    approvalRun: null,
    workContextUnavailable: false,
    showConversationUsage: true,
    showResponseUsage: true,
    draftText: new Map(),
    // Keep the latest request's feedback per conversation without storing estimates as transcript usage.
    requestFeedback: new Map()
  };
  const activeRequests = new Map();
  const resumePreparations = new Set();
  const discardingRuns = new Set();
  let conversationNavigation = null;
  let conversationListRevision = 0;

  const chat = $('#chat');
  const messageTables = createMessageTableLayout();
  const messageMetadata = new WeakMap();
  const messageAttachments = new WeakMap();
  const responseFooters = new Map();
  const responseProgress = new Map();
  const responseSummaries = new Map();
  let timestampRefreshTimer = null;
  let timestampDay = '';
  let timestampTimezone = '';
  let messageEditor = null;
  const prompt = $('#prompt');
  const send = $('#send');
  const pauseResponse = $('#pause-response');
  const conversationNotice = createConversationNotice($('#composer-conversation-notices'), renderUsageContent);
  const memoryUpdates = createMemoryUpdates((id, notice, phase) => {
    conversationNotice.show(id, notice);
    if (phase === 'updated') onMemoryUpdated();
  });
  const feedbackRegion = document.createElement('aside');
  feedbackRegion.className = 'chat-request-notices';
  feedbackRegion.setAttribute('aria-label', 'Latest request status');
  feedbackRegion.setAttribute('aria-live', 'polite');
  const usageFooter = document.createElement('aside');
  usageFooter.className = 'conversation-usage';
  usageFooter.id = 'conversation-usage';
  usageFooter.setAttribute('aria-label', 'Recorded conversation usage');
  usageFooter.setAttribute('aria-live', 'off');
  usageFooter.innerHTML = `
    <div class="conversation-usage-heading"><i data-lucide="chart-no-axes-combined"></i><strong>Conversation usage</strong><button class="quiet-btn" type="button" data-usage-retry hidden><i data-lucide="refresh-cw" aria-hidden="true"></i><span>Reload usage</span></button></div>
    <p data-usage-state role="status">Select a conversation to see recorded usage.</p>
    <dl class="conversation-usage-metrics">
      <div><dt>Calls</dt><dd data-usage-field="calls">—</dd></div>
      <div><dt>Input / output</dt><dd data-usage-field="input_output">— / —</dd></div>
      <div><dt>Total tokens</dt><dd data-usage-field="total_tokens">—</dd></div>
      <div><dt>Cache read / write</dt><dd data-usage-field="cache">— / —</dd></div>
      <div><dt>Reasoning</dt><dd data-usage-field="reasoning_tokens">—</dd></div>
      <div><dt>Memory-summary calls</dt><dd data-usage-field="summaries">—</dd></div>
      <div><dt>Estimated cost (USD)</dt><dd data-usage-field="cost">—</dd></div>
    </dl>
    <p data-usage-completeness></p>
    <details class="usage-details"><summary><i data-lucide="chevron-down" class="usage-details-chevron" aria-hidden="true"></i><span>Usage and coverage details</span></summary><div class="usage-details-body"><p data-usage-notes></p></div></details>
  `;
  const footerDetails = usageFooter.querySelector('.usage-details');
  const footerDisclosure = createDisclosure(footerDetails, footerDetails.querySelector(':scope > .usage-details-body'));
  const footerResizeObserver = new ResizeObserver(() => {
    if (usageFooter.isConnected && !usageFooter.hidden && isNearBottom()) scrollDown(false);
  });
  footerResizeObserver.observe(usageFooter);
  const emptyChatMarkup = `
    <div class="empty-state">
      <span><i data-lucide="sparkles"></i></span>
      <h1>How can I help?</h1>
      <p>Use your Microsoft Foundry deployment to explore and work with local project files.</p>
    </div>
  `;

  const { marked, markedHighlight, hljs, DOMPurify } = window;
  if (typeof marked?.use === 'function' && typeof markedHighlight?.markedHighlight === 'function'
      && typeof hljs?.highlightAuto === 'function' && typeof hljs.highlight === 'function' && typeof hljs.getLanguage === 'function') {
    marked.use(markedHighlight.markedHighlight({
      highlight(code, language) {
        return language && hljs.getLanguage(language) ? hljs.highlight(code, { language }).value : hljs.highlightAuto(code).value;
      }
    }));
  }

  if (DOMPurify?.isSupported === true && typeof DOMPurify.addHook === 'function') {
    DOMPurify.addHook('afterSanitizeAttributes', (node) => {
      if (node.tagName === 'A') {
        node.setAttribute('target', '_blank');
        node.setAttribute('rel', 'noopener noreferrer');
      }
    });
  }

  function isNearBottom(threshold = 80) {
    return chat.scrollHeight - chat.scrollTop - chat.clientHeight <= threshold;
  }

  function scrollDown(smooth = true) {
    chat.scrollTo({
      top: chat.scrollHeight,
      behavior: smooth ? 'smooth' : 'auto'
    });
  }

  function autoResize() {
    prompt.style.height = 'auto';
    prompt.style.height = `${Math.min(prompt.scrollHeight, 180)}px`;
  }

  function viewKey() {
    return state.conversationId ?? state.draftKey;
  }

  function visibleRequest(request = activeRequests.get(viewKey())) {
    return request && request === activeRequests.get(viewKey()) ? request : null;
  }

  function isGenerating() {
    return Boolean(visibleRequest());
  }

  function leaveRequestView(nextKey) {
    const request = visibleRequest();
    if (!request) return;
    request.view = null;
    if (request.key !== nextKey && !request.submitted && !request.settled) {
      if (request.conversationId && !request.preserveDraft && !prompt.value) {
        state.draftText.set(request.key, request.text);
      }
      request.controller.abort();
    }
  }

  function switchDraftText(nextKey) {
    const previous = viewKey();
    if (previous === nextKey) return;
    if (typeof previous !== 'symbol' && prompt.value) state.draftText.set(previous, prompt.value);
    prompt.value = state.draftText.get(nextKey) || '';
    state.draftText.delete(nextKey);
    autoResize();
  }

  function syncRequestView() {
    const value = isGenerating();
    onGeneratingChange(value);
    chat.querySelectorAll('[data-mutates-conversation]').forEach((button) => { button.disabled = value; });
    updateComposerState();
    updateConversationUsage();
  }

  function hasSavedWait() {
    return Boolean(state.pausedRun || state.approvalRun || state.workContextUnavailable);
  }

  function waitMessage() {
    if (state.workContextUnavailable) return 'Saved work could not be read. Review Storage diagnostics in Settings or start a new conversation.';
    return state.approvalRun ? `Review the pending ${state.approvalRun.pending_change_review ? 'edit' : 'read'} or discard this run before sending another message.`
      : 'Resume or discard the paused run before sending another message.';
  }

  function updateComposerState() {
    const request = visibleRequest();
    const locked = hasSavedWait() && !request;
    const discarding = discardingRuns.has(state.conversationId);
    const verifyingResume = resumePreparations.has(state.conversationId);
    const modelLocked = Boolean(request) || state.conversationLoading || verifyingResume || discarding
      || Boolean(state.approvalRun || state.workContextUnavailable);
    const optionsLocked = locked || modelLocked;
    const selection = getModelSelection();
    $('#composer-inputs').dataset.locked = String(locked);
    $('#composer-context-inputs').disabled = locked || state.conversationLoading;
    $('#load-file').disabled = optionsLocked;
    exploration?.setComposerLocked(optionsLocked);
    prompt.disabled = locked || state.conversationLoading;
    $('#composer-pause-notice').hidden = !locked;
    if (locked) {
      const message = state.workContextUnavailable ? waitMessage()
        : state.approvalRun ? `Review the pending ${state.approvalRun.pending_change_review ? 'edit' : 'read'} next to Work process to continue.`
        : `Paused on ${nameInText(state.pausedRun.profile?.name || state.pausedRun.profile?.deployment, 'the saved model')}. Choose a model to resume, or discard this run before sending another message.`;
      setStatusMessage($('#composer-pause-notice'), message, state.workContextUnavailable ? 'warning' : state.approvalRun ? 'info' : 'paused');
    }
    document.querySelectorAll('#model-picker, #work-tools').forEach(details => {
      const disabled = details.id === 'model-picker' ? modelLocked : optionsLocked;
      const summary = details.querySelector('summary');
      summary.setAttribute('aria-disabled', String(disabled));
      summary.tabIndex = disabled ? -1 : 0;
      if (disabled) details.open = false;
    });
    const action = request ? 'stop' : locked && state.pausedRun && !state.workContextUnavailable ? 'resume' : 'send';
    const labels = { send: 'Send message', stop: 'Stop response', resume: describeResume(state.pausedRun || {}, selection).label };
    const icons = { send: 'arrow-up', stop: 'square', resume: 'play' };
    if (send.dataset.action !== action) {
      send.dataset.action = action;
      send.innerHTML = `<i data-lucide="${icons[action]}" aria-hidden="true"></i>`;
      refreshIcons(send);
    }
    send.setAttribute('aria-label', labels[action]);
    send.title = labels[action];
    const finishing = Boolean(request?.settled || request?.stopping);
    send.disabled = finishing || verifyingResume || discarding || state.conversationLoading
      || (!request && Boolean(state.approvalRun || state.workContextUnavailable))
      || action === 'resume' && (!pausedSource() || state.pausedRun.resume_available === false || !selection.ready || selection.saving || selection.available === false || !selection.profile?.is_configured);
    if (discarding) send.title = 'Discarding the saved run.';
    else if (action === 'resume' && send.disabled) send.title = verifyingResume || selection.saving ? 'Verifying the model selection...'
      : !selection.ready || selection.available === false || !selection.profile?.is_configured ? 'Choose an available, configured model before resuming.'
      : 'Resume unavailable. Review or discard the saved run.';
    pauseResponse.classList.toggle('hidden', !request?.pauseAvailable);
    pauseResponse.disabled = finishing || state.conversationLoading || Boolean(request?.pauseRequested);
    chat.querySelectorAll('[data-requires-resolved-work]').forEach(button => {
      button.disabled = optionsLocked;
    });
    chat.querySelectorAll('[data-recovers-response]').forEach(button => {
      button.disabled = optionsLocked || button.dataset.recoversResponse === 'true';
    });
    messageEditor?.updateSave();
  }

  function pausedSource() {
    const index = state.pausedRun?.message_link?.user_index;
    if (!Number.isInteger(index)) return null;
    const element = [...chat.querySelectorAll('.message.user')].find(message => Number(message.dataset.messageIndex) === index);
    const meta = element && messageMetadata.get(element);
    return meta ? { index, content: meta.content, created_at: meta.created_at } : null;
  }

  function setPausedRun(id, run) {
    if (id !== state.conversationId) return;
    state.pausedRun = run?.status === 'paused' ? run : null;
    onPausedModelChange(state.pausedRun);
    updateComposerState();
  }

  function setApprovalRun(id, run) {
    if (id !== state.conversationId) return;
    state.approvalRun = run?.status === 'waiting_approval' ? run : null;
    updateComposerState();
  }

  function updateConversationUsage() {
    usageFooter.hidden = !state.showConversationUsage || !state.conversationId || isGenerating() || !chat.querySelector('.message');
    if (usageFooter.hidden) {
      footerDisclosure.finish();
    } else {
      chat.append(usageFooter);
      refreshIcons();
    }
  }

  function setUsageVisibility(visible) {
    const wasNearBottom = isNearBottom();
    state.showConversationUsage = visible;
    updateConversationUsage();
    if (wasNearBottom) scrollDown(false);
  }

  function setResponseUsageVisibility(visible) {
    const wasNearBottom = isNearBottom();
    state.showResponseUsage = visible;
    exploration?.setUsageVisibility(visible);
    responseFooters.forEach(footer => footer.setUsageVisibility(visible));
    if (wasNearBottom) scrollDown(false);
  }

  function renderUsageContent(render, { bottomThreshold } = {}) {
    const wasNearBottom = isNearBottom(bottomThreshold);
    render();
    if (wasNearBottom) scrollDown(false);
  }

  function renderRequestFeedback() {
    const items = state.requestFeedback.get(viewKey()) || [];
    feedbackRegion.replaceChildren();
    if (!items.length) {
      feedbackRegion.remove();
      return;
    }
    items.forEach(({ type, title, message, details, recovery, actions = [], sourceCreatedAt }) => {
      const notice = document.createElement('div');
      notice.className = `chat-request-notice status-callout ${type}`;
      notice.dataset.tone = type;
      const heading = document.createElement('strong');
      heading.className = 'status-callout-title';
      setStatusMessage(heading, title, type === 'neutral' ? 'stopped' : type);
      const text = document.createElement('p');
      text.className = 'status-callout-message';
      text.textContent = message;
      notice.append(heading, text);
      if (details.length) {
        const explanation = document.createElement('p');
        explanation.className = 'chat-request-notice-details status-callout-details';
        explanation.textContent = details.join('\n');
        notice.append(explanation);
      }
      const controls = document.createElement('div');
      controls.className = 'chat-request-notice-actions status-callout-actions';
      const labels = { question: 'Review question', attachments: 'Review attachments', workspace: 'Review workspace', model: 'Review model', connections: 'Connection settings', usage: 'Review usage', limits: 'Review input budget', output: 'Review output limits' };
      actions.forEach(action => {
        if (!labels[action]) return;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'quiet-btn';
        button.dataset.mutatesConversation = '';
        button.disabled = isGenerating();
        button.textContent = labels[action];
        button.onclick = () => {
          if (isGenerating()) return;
          if (action === 'attachments') $('#load-file').click();
          else if (action === 'workspace') chooseWorkspace?.();
          else if (action === 'model') {
            if ($('#model-trigger').getAttribute('aria-disabled') === 'true') return;
            $('#model-picker').open = true;
            $('#model-trigger').focus();
          }
          else if (action === 'question') {
            const source = sourceCreatedAt && [...chat.querySelectorAll('.message.user')].find(node => messageMetadata.get(node)?.created_at === sourceCreatedAt);
            if (source) {
              source.scrollIntoView({ block: 'center', behavior: 'smooth' });
              source.querySelector('[aria-label="Edit message"]')?.click();
            } else prompt.focus();
          } else openSettings?.({ connections: 'connections', usage: 'usage', limits: 'context', output: 'context' }[action]);
        };
        controls.append(button);
      });
      if (recovery) {
        const action = document.createElement('button');
        action.type = 'button';
        action.className = 'quiet-btn';
        action.dataset.mutatesConversation = '';
        action.disabled = isGenerating() || recovery.used === true;
        action.dataset.recoversResponse = String(recovery.used === true);
        action.textContent = 'Summarize once & retry…';
        action.onclick = () => recoverResponse(recovery);
        controls.append(action);
      }
      if (controls.childElementCount) notice.append(controls);
      feedbackRegion.append(notice);
    });
    chat.insertBefore(feedbackRegion, usageFooter.parentElement === chat ? usageFooter : null);
  }

  function addRequestFeedback(request, type, feedback) {
    const wasNearBottom = isNearBottom();
    request.items.push({ type, ...feedback, sourceCreatedAt: request.sourceCreatedAt });
    if (request.conversationId != null || request.key === viewKey()) state.requestFeedback.set(request.key, request.items);
    if (request.key === viewKey()) {
      renderRequestFeedback();
      if (wasNearBottom) scrollDown(false);
    }
  }

  function renderMessageTimestamp(el) {
    if (el.classList.contains('assistant')) return responseFooters.get(el)?.refreshTimestamp();
    const meta = messageMetadata.get(el) || {};
    const label = el.querySelector('.message-timestamp');
    const timestamp = formatMessageTimestamp(meta.created_at);
    label.hidden = !meta.created_at;
    if (!timestamp) {
      label.textContent = 'Time unknown';
      label.removeAttribute('title');
      label.removeAttribute('aria-label');
      return;
    }
    const time = document.createElement('time');
    time.dateTime = meta.created_at;
    time.textContent = timestamp.label;
    label.replaceChildren(time);
    const description = `${el.classList.contains('assistant') ? 'Response' : 'Message'} saved: ${timestamp.detail}`;
    label.title = description;
    label.setAttribute('aria-label', description);
  }

  function disposeMessageDisclosures(root = chat) {
    messageTables.unobserve(root);
    for (const [message, summary] of responseSummaries) {
      if (message !== root && !root.contains(message)) continue;
      summary.destroy();
      responseSummaries.delete(message);
    }
    for (const [message, progress] of responseProgress) {
      if (message !== root && !root.contains(message)) continue;
      progress.destroy();
      responseProgress.delete(message);
    }
    for (const [message, footer] of responseFooters) {
      if (message !== root && !root.contains(message)) continue;
      footer.destroy();
      responseFooters.delete(message);
    }
  }

  function refreshMessageTimestamps(force = false) {
    clearTimeout(timestampRefreshTimer);
    if (document.hidden) return;
    const day = calendarDate();
    const timezone = getTimezone();
    if (force || day !== timestampDay || timezone !== timestampTimezone) {
      const wasNearBottom = isNearBottom();
      chat.querySelectorAll('.message.user, .message.assistant').forEach(renderMessageTimestamp);
      exploration?.refreshTimestamps();
      timestampDay = day;
      timestampTimezone = timezone;
      if (wasNearBottom) scrollDown(false);
    }
    // Check minute boundaries rather than assuming calendar days last 24 hours across timezone changes and DST.
    timestampRefreshTimer = setTimeout(refreshMessageTimestamps, 60000 - Date.now() % 60000);
  }

  function appendMessage(role, content = '', messageIndex = null, shouldScroll = true, smooth = false, meta = null, regeneration = null) {
    chat.querySelector('.empty-state')?.remove();
    const el = document.createElement('article');
    el.className = `message ${role}`;
    if (Number.isInteger(messageIndex)) el.dataset.messageIndex = String(messageIndex);
    const avatar = role === 'assistant' ? '<div class="avatar"><i data-lucide="sparkles"></i></div>' : '';
    const timestamp = '<span class="message-timestamp" hidden></span>';
    el.innerHTML = `${avatar}<div class="message-body"><div class="message-text"></div><div class="message-footer"><div class="message-footer-main"><div class="message-actions">${role === 'user' ? timestamp : ''}<div class="message-action-buttons"></div></div></div></div></div>`;
    const textEl = el.querySelector('.message-text');
    const attachments = role === 'user' ? createMessageAttachments({
      onReuse: reuseAttachment,
      isLocked: () => isGenerating() || state.conversationLoading || resumePreparations.has(state.conversationId) || hasSavedWait()
    }) : null;
    if (attachments) {
      messageAttachments.set(el, attachments);
      textEl.before(attachments.el);
    }
    let mounted = false;
    const footer = el.querySelector('.message-footer');
    const responseFooter = role === 'assistant' ? createResponseFooter(footer, { onResize() {
      if (state.showResponseUsage && isNearBottom()) scrollDown(false);
    } }) : null;
    if (responseFooter) responseFooters.set(el, responseFooter);
    const actionsEl = el.querySelector('.message-action-buttons');

    const render = (text) => {
      messageTables.unobserve(textEl);
      textEl.innerHTML = role === 'assistant' ? renderMarkdown(text) : escapeHtml(text).replace(/\n/g, '<br>');
      messageTables.wrap(textEl);
    };
    render(content);

    const setMeta = (newMeta) => {
      const current = { ...messageMetadata.get(el), ...newMeta, ...newMeta.response_metadata };
      messageMetadata.set(el, current);
      attachments?.setSources(current.attachment_sources, current.attachment_files, current.attachment_workspace);
      if (current.run_id) el.dataset.runId = current.run_id;
      if (role === 'assistant' && !current.run_id && Array.isArray(current.reasoning_summary) && (!mounted || el.isConnected)) {
        let summary = responseSummaries.get(el);
        if (!summary && current.reasoning_summary.length) {
          summary = createReasoningSummary();
          el.querySelector('.message-body').insertBefore(summary.el, textEl);
          responseSummaries.set(el, summary);
        }
        summary?.update(current.reasoning_summary);
        if (responseProgress.has(el) && textEl.textContent) summary?.answerStarted();
        summary?.setProgress(responseProgress.get(el));
      }
      if (responseFooter) {
        responseFooter.update(current);
        responseFooter.setUsageVisibility(state.showResponseUsage);
      } else renderMessageTimestamp(el);
      refreshIcons();
    };
    if (meta) setMeta(meta);

    if (role === 'user' && Number.isInteger(messageIndex)) {
      const edit = document.createElement('button');
      edit.className = 'message-action-btn';
      edit.type = 'button';
      edit.dataset.mutatesConversation = '';
      edit.dataset.requiresResolvedWork = '';
      edit.disabled = isGenerating() || hasSavedWait();
      edit.innerHTML = '<i data-lucide="pencil"></i>';
      edit.setAttribute('title', 'Edit message');
      edit.setAttribute('aria-label', 'Edit message');
      edit.onclick = () => editUserMessage(messageIndex, content, el, edit);
      actionsEl.append(edit);
    }
    if (role === 'assistant' && regeneration) {
      const regenerate = document.createElement('button');
      regenerate.className = 'message-action-btn';
      regenerate.type = 'button';
      regenerate.dataset.mutatesConversation = '';
      regenerate.dataset.requiresResolvedWork = '';
      regenerate.disabled = isGenerating() || hasSavedWait();
      regenerate.innerHTML = '<i data-lucide="rotate-cw"></i>';
      regenerate.setAttribute('title', 'Regenerate response');
      regenerate.setAttribute('aria-label', 'Regenerate response');
      regenerate.onclick = () => regenerateResponse(regeneration);
      actionsEl.append(regenerate);
    }
    const copy = document.createElement('button');
    copy.className = 'message-action-btn';
    copy.type = 'button';
    copy.innerHTML = '<i data-lucide="copy"></i>';
    copy.setAttribute('title', 'Copy content');
    copy.setAttribute('aria-label', 'Copy content');
    copy.onclick = async () => {
      try {
        await navigator.clipboard.writeText(textEl.innerText || content);
        toast('Copied to clipboard!', 'success');
      } catch {
        toast('Failed to copy.', 'error');
      }
    };
    actionsEl.append(copy);

    const next = chat.querySelector('.exploration-history') || (feedbackRegion.parentElement === chat ? feedbackRegion : usageFooter.parentElement === chat ? usageFooter : null);
    chat.insertBefore(el, next);
    mounted = true;
    refreshIcons();
    if (shouldScroll) scrollDown(smooth);
    return { el, render, setMeta };
  }

  function selectConversationNotices(id) {
    conversationNotice.selectConversation(id);
    memoryUpdates.selectConversation(id);
  }

  function onStart(event, preparedProfile) {
    state.conversationId = event.conversation_id;
    selectConversationNotices(state.conversationId);
    adoptWorkspace?.(state.conversationId);
    adoptModel?.(state.conversationId, preparedProfile);
  }

  function bindRequestConversation(request, id) {
    const previousKey = request.key;
    request.conversationId = id;
    if (previousKey === id || activeRequests.get(previousKey) !== request || activeRequests.has(id)) return false;
    activeRequests.delete(previousKey);
    request.key = id;
    activeRequests.set(id, request);
    state.requestFeedback.delete(previousKey);
    if (request.items.length) state.requestFeedback.set(id, request.items);
    return true;
  }

  function assignRequestConversation(request, event, profile) {
    const wasVisible = visibleRequest(request);
    if (bindRequestConversation(request, event.conversation_id) && wasVisible) onStart(event, profile);
  }

  function recordWorkEvent(request, event) {
    if (!request.runId || event.type === 'call_context') return;
    if (event.type === 'work_progress' && event.phase !== 'tool_progress') {
      request.workStep = event;
      request.workUpdate = null;
      if (event.phase === 'model') request.workOutput = null;
    } else if (event.type === 'work_output') {
      const prior = request.workOutput;
      const text = prior?.call_id === event.call_id ? prior?.text || '' : '';
      request.workOutput = { ...event, text: event.text ?? `${text}${event.delta || ''}` };
      request.workUpdate = request.workOutput;
    } else if (['work_progress', 'work_usage', 'reasoning_summary'].includes(event.type)) {
      request.workUpdate = event;
    }
    renderWorkEvent(request, event);
  }

  function renderRequestAnswer(request) {
    const assistant = request.view?.assistant;
    if (!assistant) return;
    const wasNearBottom = isNearBottom();
    responseSummaries.get(assistant.el)?.answerStarted();
    assistant.render(request.answer);
    if (wasNearBottom) { scrollDown(false); }
  }

  function updateRequestPhase(request, phase) {
    request.phase = phase;
    request.view?.progress?.update(phase);
  }

  function updateRequestMeta(request, meta) {
    Object.assign(request.meta, meta);
    request.view?.assistant.setMeta(meta);
  }

  function renderWorkEvent(request, event) {
    if (!request.view || !request.runId) return;
    exploration?.progress({ ...event, run_id: event.run_id || request.runId }, {
      user: request.view.source, assistant: request.view.assistant.el, startedAt: request.workStartedAt
    });
  }

  function mountRequest(request, messages = []) {
    const source = messages.find(message => message.role === 'user' && (
      request.clientMessageId && message.client_message_id === request.clientMessageId
      || message.index === request.userIndex && (!request.sourceCreatedAt || message.created_at === request.sourceCreatedAt)
    ))?.element
      || [...chat.querySelectorAll('.message.user')].find(element => Number(element.dataset.messageIndex) === request.userIndex
        && (!request.sourceCreatedAt || messageMetadata.get(element)?.created_at === request.sourceCreatedAt));
    const user = request.appendUser && !source ? appendMessage('user', request.text, null, false) : null;
    if (user && request.userMeta) user.setMeta(request.userMeta);
    if (user && Number.isInteger(request.userIndex)) user.el.dataset.messageIndex = String(request.userIndex);
    const assistant = appendMessage('assistant', request.answer, null, false);
    const view = { user, source: source || user?.el, assistant, progress: null };
    request.view = view;
    assistant.el.querySelector('.message-text').setAttribute('aria-busy', 'true');
    if (!request.workStart) {
      view.progress = createResponseProgress({ startedAt: request.startedAt });
      assistant.el.querySelector('.message-body').insertBefore(view.progress.el, assistant.el.querySelector('.message-footer'));
      responseProgress.set(assistant.el, view.progress);
      if (request.phase !== 'preparing') view.progress.update(request.phase);
    }
    assistant.setMeta(request.meta);
    if (request.workStart) {
      assistant.el.hidden = !request.answer;
      renderWorkEvent(request, request.workStart);
      if (request.workOutput && request.workOutput !== request.workUpdate) renderWorkEvent(request, request.workOutput);
      if (request.workStep) renderWorkEvent(request, request.workStep);
      if (request.workUpdate) renderWorkEvent(request, request.workUpdate);
      if (request.answer) renderWorkEvent(request, { type: 'delta' });
      if (request.stopping || request.pauseRequested) renderWorkEvent(request, {
        type: request.stopping ? 'cancel_requested' : 'pause_requested'
      });
    }
  }

  function finishRequestView(request, { remove = false, reveal = false } = {}) {
    const view = request.view;
    if (!view) return;
    view.progress?.destroy();
    view.progress = null;
    responseProgress.delete(view.assistant.el);
    responseSummaries.get(view.assistant.el)?.setProgress(null);
    view.assistant.el.querySelector('.message-text').setAttribute('aria-busy', 'false');
    if (remove) {
      disposeMessageDisclosures(view.assistant.el);
      view.assistant.el.remove();
      request.view = null;
    } else if (reveal) view.assistant.el.hidden = false;
  }

  function onAbort(assistant, answer) {
    assistant.el.dataset.transientResponse = '';
    assistant.render(answer ? `_Stopped response (not saved)._\n\n${answer}` : '_Stopped before a final answer._');
  }

  async function loadConversations() {
    const revision = ++conversationListRevision;
    let items;
    try {
      const response = await fetch('/api/conversations');
      if (!response.ok) return;
      items = await response.json();
    } catch { return; }
    if (revision !== conversationListRevision) return;
    const list = $('#conversation-list');
    list.innerHTML = '';
    items.forEach((item) => {
      const row = document.createElement('div');
      row.className = `conversation-row ${item.id === state.conversationId ? 'active' : ''}`;
      const open = document.createElement('button');
      open.className = 'conversation';
      open.type = 'button';
      open.textContent = item.title;
      open.title = item.title;
      open.onclick = () => openConversation(item.id);
      const actions = document.createElement('div');
      actions.className = 'conversation-actions';
      const rename = document.createElement('button');
      rename.className = 'conversation-action';
      rename.type = 'button';
      rename.innerHTML = '<i data-lucide="pencil"></i>';
      rename.title = 'Rename conversation';
      rename.setAttribute('aria-label', rename.title);
      rename.onclick = (event) => {
        event.stopPropagation();
        renameConversation(item);
      };
      const remove = document.createElement('button');
      remove.className = 'conversation-action delete';
      remove.type = 'button';
      remove.innerHTML = '<i data-lucide="trash-2"></i>';
      remove.title = 'Delete conversation';
      remove.setAttribute('aria-label', remove.title);
      remove.onclick = (event) => {
        event.stopPropagation();
        deleteConversation(item);
      };
      actions.append(rename, remove);
      row.append(open, actions);
      list.append(row);
    });
    refreshIcons();
  }

  async function openConversation(id, preserveScroll = false) {
    if (messageEditor?.saving && !preserveScroll) return;
    const previousKey = viewKey();
    const loading = [...activeRequests.values()]
      .filter(request => request.key === id || (typeof request.key === 'symbol' && request.submitted))
      .map(request => ({ request, settled: request.settled }));
    const loadVersion = ++state.conversationLoadVersion;
    conversationNavigation?.abort();
    const navigation = new AbortController();
    conversationNavigation = navigation;
    const signal = AbortSignal.any([navigation.signal, AbortSignal.timeout(12000)]);
    state.conversationLoading = true;
    updateComposerState();
    closeMobileSidebar();
    let data;
    let loadedRequest;
    try {
      const response = await fetch(`/api/conversations/${id}`, { signal });
      if (!response.ok) throw new Error('Could not open conversation.');
      data = await response.json();
      // A draft can be saved and listed before its stream delivers start.
      loadedRequest = loading.find(({ request }) => request.key === id || (request.workspaceSessionId
        && request.workspaceSessionId === data.workspace?.session_id));
      const request = loadedRequest?.request;
      if (request && loadVersion === state.conversationLoadVersion
        && ((!loadedRequest.settled && request.settled) || activeRequests.get(request.key) !== request)) {
        const current = await fetch(`/api/conversations/${id}`, { signal });
        if (!current.ok) throw new Error('Could not refresh conversation.');
        data = await current.json();
      }
    } catch {
      if (loadVersion === state.conversationLoadVersion) {
        state.conversationLoading = false;
        updateComposerState();
        toast('Could not open conversation.', 'error');
      }
      return false;
    } finally {
      if (conversationNavigation === navigation) conversationNavigation = null;
    }
    if (loadVersion !== state.conversationLoadVersion) return false;
    leaveRequestView(id);
    switchDraftText(id);
    const savedDraft = loadedRequest?.request;
    if (typeof savedDraft?.key === 'symbol' && savedDraft.workspaceSessionId === data.workspace?.session_id) {
      bindRequestConversation(savedDraft, data.id);
    }
    messageEditor = null;
    const sameConversation = state.conversationId === data.id;
    state.conversationId = data.id;
    state.conversationVersion = data.version;
    state.conversationLoading = false;
    state.workContextUnavailable = data.work_context_unavailable === true;
    const pausedRun = state.workContextUnavailable ? null : data.paused_run;
    const approvalRun = state.workContextUnavailable ? null : data.approval_run;
    selectModel?.(data.id, data);
    setPausedRun(data.id, pausedRun);
    setApprovalRun(data.id, approvalRun);
    selectWorkspace?.(data.id, { ...data.workspace, available: data.workspace_available,
      work_tools: data.work_tools, effective_work_tools: data.effective_work_tools }, { preserveSelection: preserveScroll && sameConversation });
    const summaryStates = new Map();
    if (sameConversation) {
      for (const [message, summary] of responseSummaries) {
        summary.finish();
        const meta = messageMetadata.get(message);
        const key = meta?.run_id || meta?.reasoning_summary?.[0]?.call_id;
        if (key) summaryStates.set(key, summary.el.open);
      }
    }
    const savedScrollTop = chat.scrollTop;
    const wasNearBottom = isNearBottom();
    footerDisclosure.finish();
    disposeMessageDisclosures();
    exploration?.prepareRender();
    chat.innerHTML = '';
    const attachmentWorkspace = { ...data.workspace, available: data.workspace_available };
    const request = visibleRequest();
    const replacementSource = data.messages[request?.regenerateIndex];
    const activeReplacement = request && !request.settled && replacementSource?.role === 'user'
      && typeof request.sourceCreatedAt === 'string' && replacementSource.created_at === request.sourceCreatedAt;
    const messages = activeReplacement ? data.messages.slice(0, request.regenerateIndex + 1) : data.messages;
    const messageTargets = messages.map((message, index) => {
      const source = data.messages[index - 1];
      const regeneration = message.role === 'assistant' && source?.role === 'user'
        ? { userIndex: index - 1, content: source.content, sourceCreatedAt: source.created_at, hasFollowing: index < data.messages.length - 1 }
        : null;
      const meta = message.role === 'user'
        ? { ...message, attachment_files: data.attachment_files, attachment_workspace: attachmentWorkspace } : message;
      const view = appendMessage(message.role, message.content, index, false, false, meta, regeneration);
      const summary = responseSummaries.get(view.el);
      const summaryKey = message.run_id || message.reasoning_summary?.[0]?.call_id;
      if (summary && summaryStates.has(summaryKey)) summary.el.open = summaryStates.get(summaryKey);
      return { ...message, index, element: view.el };
    });
    exploration?.show(data.id, messageTargets, pausedRun, approvalRun);
    if (request && !request.settled) mountRequest(request, messageTargets);
    if (typeof previousKey === 'symbol' && previousKey !== viewKey()) state.requestFeedback.delete(previousKey);
    syncRequestView();
    renderRequestFeedback();
    selectConversationNotices(state.conversationId);
    onConversationChange(state.conversationId);
    if (preserveScroll && !wasNearBottom) { chat.scrollTop = savedScrollTop; }
    else scrollDown(false);
    exploration?.restorePosition({ preserveScroll: preserveScroll && !wasNearBottom });
    loadConversations();
    return data;
  }

  function newChat() {
    if (messageEditor?.saving) return;
    conversationNavigation?.abort();
    const draftKey = Symbol();
    leaveRequestView(draftKey);
    switchDraftText(draftKey);
    ++state.conversationLoadVersion;
    messageEditor = null;
    closeMobileSidebar();
    if (state.conversationId === null) state.requestFeedback.delete(state.draftKey);
    state.conversationId = null;
    state.conversationVersion = null;
    state.draftKey = draftKey;
    state.conversationLoading = false;
    state.workContextUnavailable = false;
    selectConversationNotices(null);
    startModelDraft?.();
    setPausedRun(null, null);
    setApprovalRun(null, null);
    onConversationChange(null);
    clearFocusFiles();
    exploration?.show(null);
    footerDisclosure.finish();
    disposeMessageDisclosures();
    chat.innerHTML = emptyChatMarkup;
    syncRequestView();
    loadConversations();
    prompt.focus();
    return startWorkspaceDraft?.();
  }

  async function renameConversation(item) {
    const renamed = await showActionDialog({ title: 'Rename conversation', description: 'Choose a title to find this conversation easily.',
      confirmLabel: 'Save title', field: { label: 'Conversation title', value: item.title, maxLength: 100 },
      async onConfirm(title) {
        if (title === item.title) return;
        const response = await fetch(`/api/conversations/${item.id}`, {
          method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ title })
        });
        if (!response.ok) throw new Error((await readResponseError(response)).message);
      }
    });
    if (renamed) loadConversations();
  }

  async function deleteConversation(item) {
    if (messageEditor?.saving) return;
    if (activeRequests.has(item.id)) return toast('Stop the response before deleting this conversation.', 'info');
    const deleted = await showActionDialog({ title: 'Delete conversation?', description: `Delete ${nameInText(item.title, 'this conversation')}? This cannot be undone.`,
      confirmLabel: 'Delete conversation', danger: true,
      async onConfirm() {
        if (activeRequests.has(item.id)) throw new Error('Stop the response before deleting this conversation.');
        const response = await fetch(`/api/conversations/${item.id}`, { method: 'DELETE' });
        if (!response.ok) throw new Error((await readResponseError(response)).message);
      }
    });
    if (deleted) forgetRemovedConversations([item.id]);
  }

  function forgetRemovedConversations(ids) {
    for (const id of ids) {
      state.requestFeedback.delete(id);
      state.draftText.delete(id);
    }
    if (ids.includes(state.conversationId)) newChat();
    else loadConversations();
  }

  function editUserMessage(messageIndex, currentContent, message, editButton) {
    if (isGenerating() || resumePreparations.has(state.conversationId) || state.conversationLoading || hasSavedWait() || !state.conversationId) return;
    if (messageEditor) {
      messageEditor.input.focus();
      return;
    }
    const conversationId = state.conversationId;
    const conversationVersion = state.conversationVersion;
    const form = document.createElement('form');
    form.className = 'message-editor';
    form.innerHTML = `
      <label for="message-edit-content">Edit message</label>
      <textarea id="message-edit-content" rows="5" aria-describedby="message-edit-help message-edit-error"></textarea>
      <p id="message-edit-help">Saving removes all following messages and generates a new response using this message’s attachments and the current Tools selection. Enter saves and regenerates; Shift+Enter adds a new line.</p>
      <p id="message-edit-error" role="alert" hidden></p>
      <div class="dialog-actions"><button type="button" class="quiet">Cancel</button><button type="submit" class="primary-btn">Save &amp; regenerate</button></div>
    `;
    const input = form.querySelector('textarea');
    const error = form.querySelector('[role="alert"]');
    const save = form.querySelector('[type="submit"]');
    const cancel = form.querySelector('[type="button"]');
    const editor = { input, saving: false, updateSave };
    messageEditor = editor;
    input.value = currentContent;
    message.classList.add('editing');
    message.querySelector('.message-body').append(form);

    function closeEditor() {
      form.remove();
      message.classList.remove('editing');
      if (messageEditor === editor) messageEditor = null;
      if (editButton.isConnected) editButton.focus({ preventScroll: true });
    }

    function updateSave() {
      const content = input.value.trim();
      save.disabled = editor.saving || activeRequests.has(conversationId) || resumePreparations.has(conversationId) || state.conversationLoading
        || hasSavedWait() || !content || content === currentContent.trim();
    }

    cancel.onclick = closeEditor;
    input.oninput = () => { error.hidden = true; updateSave(); };
    form.onkeydown = event => {
      if (event.isComposing) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        if (!editor.saving) closeEditor();
      } else if (event.target === input && event.key === 'Enter' && !event.shiftKey) {
        event.preventDefault();
        if (!save.disabled) form.requestSubmit();
      }
    };
    form.onsubmit = async event => {
      event.preventDefault();
      const content = input.value.trim();
      updateSave();
      if (save.disabled) return;
      if (state.conversationId !== conversationId || !form.isConnected) return;
      editor.saving = true;
      input.disabled = save.disabled = cancel.disabled = true;
      save.textContent = 'Saving...';
      form.setAttribute('aria-busy', 'true');
      error.hidden = true;
      try {
        const response = await fetch(`/api/conversations/${conversationId}/messages/${messageIndex}`, {
          method: 'PATCH', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ content, expected_conversation_version: conversationVersion })
        });
        if (!response.ok) throw new Error((await readResponseError(response)).message);
      } catch (failure) {
        editor.saving = false;
        input.disabled = cancel.disabled = false;
        save.textContent = 'Save & regenerate';
        updateSave();
        form.setAttribute('aria-busy', 'false');
        setStatusMessage(error, failure.message || 'Could not save your message. Your edits are kept.', 'error');
        error.hidden = false;
        input.focus();
        return;
      }
      try {
        const saved = await openConversation(conversationId, true);
        if (!saved) throw new Error('Could not reload the saved message.');
        closeEditor();
        if (state.conversationId === conversationId) {
          sendMessage({ prompt: content, regenerateMessageIndex: messageIndex,
            sourceCreatedAt: saved.messages[messageIndex]?.created_at, appendUser: false,
            preserveDraft: true, expectedConversationVersion: state.conversationVersion });
        }
      } catch {
        closeEditor();
        toast('Message saved, but the conversation could not be reloaded. Reopen it before continuing.', 'error');
      }
    };
    updateSave();
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
    form.scrollIntoView({ block: 'nearest' });
  }

  async function readResponseError(response) {
    const status = `HTTP ${response.status}${response.statusText ? ` ${response.statusText}` : ''}`;
    let payload = null;
    try {
      const body = await response.text();
      try {
        payload = JSON.parse(body);
      } catch {
        if (response.headers.get('content-type')?.toLowerCase().startsWith('text/plain')) payload = body;
      }
    } catch (error) {
      if (error.name === 'AbortError') throw error;
    }
    return { ...describeRequestError(payload, 'Request failed.', status), code: payload?.detail?.code, approvalRun: payload?.detail?.approval_run,
      workTools: payload?.detail?.work_tools && {
        ...payload.detail.work_tools, effective: payload.detail.effective_work_tools,
      } };
  }

  async function sendMessage(options = {}) {
    if (messageEditor) return toast('Save or cancel your message edit before sending.', 'info');
    if (state.workContextUnavailable || (hasSavedWait() && !options.resumeRun)) return toast(waitMessage(), 'info');
    if (state.conversationLoading) return toast('Wait for the conversation to finish loading.', 'info');
    const text = options.prompt ?? prompt.value.trim();
    if ((!text && !options.approvalDecision) || isGenerating() || resumePreparations.has(state.conversationId) || discardingRuns.has(state.conversationId)) return;
    chat.querySelectorAll('[data-transient-response]').forEach(message => {
      disposeMessageDisclosures(message);
      message.remove();
    });
    const requestConversationId = state.conversationId;
    const requestViewVersion = state.conversationLoadVersion;
    const controller = new AbortController();
    const startedAt = Date.now();
    const replacementIndex = options.regenerateMessageIndex ?? options.recoveryUserIndex;
    const request = {
      key: viewKey(), conversationId: requestConversationId, text, items: [], controller, startedAt,
      sourceCreatedAt: options.sourceCreatedAt, userIndex: replacementIndex ?? options.resumeUserIndex,
      regenerateIndex: replacementIndex, appendUser: options.appendUser !== false,
      preserveDraft: Boolean(options.preserveDraft),
      answer: '', phase: 'preparing', meta: {}, view: null, workStartedAt: startedAt,
      runId: options.resumeRun?.id || null, workControlId: null,
      workStart: null, workStep: null, workOutput: null, workUpdate: null,
      submitted: false, settled: false, stopping: false, pauseRequested: false, pauseAvailable: false
    };
    activeRequests.set(request.key, request);
    const atPreparationOrigin = () => requestViewVersion === state.conversationLoadVersion && Boolean(visibleRequest(request));
    state.requestFeedback.delete(request.key);
    mountRequest(request);
    renderRequestFeedback();
    syncRequestView();
    scrollDown(false);
    if (!options.preserveDraft) {
      prompt.value = '';
      autoResize();
    }
    let contextPolicy = null;
    let requestProfile = null;
    let requestStarted = false;
    let memorySummaryStarted = false;
    let interrupted = false;
    let requestScope = {};
    let submittedFiles = [];
    let receiptUncertain = false;
    let sendFailedBeforeStart = false;
    let userTurnSaved = false;
    const newTurn = options.regenerateMessageIndex == null && !options.recoveryId && !options.resumeRun;
    let reader = null;
    const summaryCalls = new Map();
    let stopRequest = null;
    let attachmentSelection;
    request.cancel = () => {
      if (controller.signal.aborted || request.settled) return;
      request.stopping = true;
      if (visibleRequest(request)) updateComposerState();
      updateRequestPhase(request, 'stopping');
      if (request.runId && request.workControlId) {
        renderWorkEvent(request, { type: 'cancel_requested' });
        // A durable stop also closes a checkpoint committed just before this stream disconnects.
        stopRequest = (async () => {
          try {
            const response = await fetch(`/api/work-runs/${encodeURIComponent(request.runId)}/stop`, {
              method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
              body: JSON.stringify({ conversation_id: request.conversationId, work_control_id: request.workControlId }),
              signal: AbortSignal.timeout(10000)
            });
            return response.ok;
          } catch { return false; }
        })();
      }
      controller.abort();
    };
    request.pause = async () => {
      if (!request.runId || !request.workControlId || !request.pauseAvailable || request.pauseRequested || controller.signal.aborted || request.settled) return;
      request.pauseRequested = true;
      if (visibleRequest(request)) updateComposerState();
      renderWorkEvent(request, { type: 'pause_requested' });
      try {
        const response = await fetch(`/api/work-runs/${encodeURIComponent(request.runId)}/pause`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ conversation_id: request.conversationId, work_control_id: request.workControlId }),
          signal: AbortSignal.timeout(10000)
        });
        if (!response.ok) throw new Error((await readResponseError(response)).message);
      } catch (error) {
        if (request.settled || controller.signal.aborted) return;
        request.pauseRequested = false;
        renderWorkEvent(request, { type: 'pause_failed' });
        const message = `Work may still be running. ${error.message || 'Review the saved state or use Stop.'}`;
        if (visibleRequest(request)) {
          updateComposerState();
          toast(`Could not confirm the pause. ${message}`, 'warning');
        } else addRequestFeedback(request, 'warning', { title: 'Could not confirm the pause', message, details: [] });
      }
    };

    async function prepare(action) {
      controller.signal.throwIfAborted();
      let abort;
      const cancelled = new Promise((_, reject) => {
        abort = () => reject(controller.signal.reason);
        controller.signal.addEventListener('abort', abort, { once: true });
      });
      try {
        // Shared workspace and attachment retention tasks must outlive this request's wait.
        return await Promise.race([action(), cancelled]);
      } finally {
        controller.signal.removeEventListener('abort', abort);
      }
    }

    try {
      requestProfile = options.recoveryId || options.resumeRun ? null : await prepare(prepareRequestProfile);
      if (!atPreparationOrigin()) throw new DOMException('Conversation changed during preparation.', 'AbortError');
      const workspaceContext = options.recoveryId || options.resumeRun ? {} : await prepare(getWorkspaceContext);
      requestScope = workspaceContext;
      request.workspaceSessionId = workspaceContext.workspace_session_id;
      controller.signal.throwIfAborted();
      if (!atPreparationOrigin()) throw new DOMException('Conversation changed during preparation.', 'AbortError');
      const explorationContext = options.recoveryId || options.resumeRun || !exploration
        ? {} : await prepare(exploration.selection);
      if (newTurn) {
        controller.signal.throwIfAborted();
        attachmentSelection = prepareAttachmentSelection();
        if (attachmentSelection.ready) await prepare(() => attachmentSelection.ready);
        submittedFiles = attachmentSelection.files;
        request.clientMessageId = crypto.randomUUID();
      }
      controller.signal.throwIfAborted();
      if (!atPreparationOrigin()) throw new DOMException('Conversation changed during preparation.', 'AbortError');
      request.submitted = true;
      receiptUncertain = Boolean(request.clientMessageId);
      const continuation = options.approvalDecision ? 'approval' : 'resume';
      const response = await fetch(options.resumeRun ? `/api/work-runs/${encodeURIComponent(options.resumeRun.id)}/${continuation}` : '/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(options.resumeRun ? {
          conversation_id: requestConversationId,
          expected_conversation_version: options.expectedConversationVersion,
          report_input_context: true,
          ...options.resumeTarget
        } : {
          prompt: text,
          stream_preparation: true,
          report_input_context: true,
          conversation_id: requestConversationId,
          ...(newTurn ? { attachment_sources: submittedFiles.map(file => file.reference), client_message_id: request.clientMessageId } : {}),
          ...workspaceContext,
          ...explorationContext,
          profile_id: requestProfile?.profile_id,
          expected_profile_revision: requestProfile?.expected_profile_revision,
          regenerate_message_index: options.regenerateMessageIndex,
          expected_conversation_version: options.expectedConversationVersion,
          recovery_id: options.recoveryId,
          operation_id: options.operationId
        }),
        signal: controller.signal
      });
      if (!response.ok) {
        receiptUncertain = false;
        const feedback = await readResponseError(response);
        if (feedback.workTools && visibleRequest(request)) exploration?.restoreSelection(feedback.workTools);
        if (feedback.approvalRun && visibleRequest(request)) {
          exploration?.progress({ type: 'approval_required', run_id: feedback.approvalRun.id, run: feedback.approvalRun });
        }
        if (visibleRequest(request) && (feedback.code?.startsWith('conversation_profile_') || feedback.code?.startsWith('handoff_'))) await refreshModelSelection?.(requestConversationId);
        throw Object.assign(new Error(feedback.message), { feedback });
      }
      reader = response.body.getReader();
      const decoder = new TextDecoder();
      const buffer = { value: '' };
      while (!request.completion) {
        controller.signal.throwIfAborted();
        const { done, value } = await reader.read();
        if (done) break;
        buffer.value += decoder.decode(value, { stream: true });
        const frames = buffer.value.split(/\r?\n\r?\n/);
        buffer.value = frames.pop();
        for (const frame of frames) {
          controller.signal.throwIfAborted();
          if (!frame.startsWith('data: ')) continue;
          const event = JSON.parse(frame.slice(6));
          if (event.type === 'memory_preparation') {
            if (event.phase === 'summary_started') {
              memorySummaryStarted = true;
              updateRequestPhase(request, 'summarizing');
            } else if (event.phase === 'ready' && !request.runId) {
              updateRequestPhase(request, memoryWaitingLabel(event.source));
            }
          }
          if (event.type === 'start') {
            request.runId = event.run_id || null;
            request.workControlId = event.work_control_id || null;
            if (request.runId) {
              request.workStart = event;
              request.pauseAvailable = Boolean(request.workControlId) && event.pause_available !== false;
              if (options.resumeRun && Number.isFinite(event.active_elapsed_seconds)) request.workStartedAt = Date.now() - Math.max(0, event.active_elapsed_seconds) * 1000;
              updateRequestMeta(request, { run_id: request.runId });
              const view = request.view;
              if (view) {
                view.assistant.el.hidden = true;
                view.progress?.destroy();
                view.progress = null;
                responseProgress.delete(view.assistant.el);
              }
            } else updateRequestPhase(request, event.memory_source ? memoryWaitingLabel(event.memory_source) : 'waiting');
            requestStarted = true;
            request.sourceCreatedAt = event.user_created_at || request.sourceCreatedAt;
            request.userIndex = event.user_index ?? request.userIndex;
            assignRequestConversation(request, event, requestProfile);
            if (request.clientMessageId) {
              userTurnSaved = true;
              if (submittedFiles.length && visibleRequest(request) && requestViewVersion === state.conversationLoadVersion) clearFocusFiles();
            }
            if (event.user_created_at) request.userMeta = { created_at: event.user_created_at,
              attachment_sources: submittedFiles.map(file => file.reference),
              attachment_files: Object.fromEntries(submittedFiles.filter(file => file.reference.source === 'upload')
                .map(file => [file.reference.attachment_id, { filename: file.path, size_bytes: file.size_bytes, available: true }])) };
            const user = request.view?.user;
            if (user && request.userMeta) user.setMeta(request.userMeta);
            if (user && Number.isInteger(request.userIndex)) user.el.dataset.messageIndex = String(request.userIndex);
            if (visibleRequest(request)) updateComposerState();
            if (requestConversationId === null) loadConversations();
          }
          if (event.type === 'done' && request.runId) {
            updateRequestMeta(request, { run_id: request.runId, reasoning_summary: [...summaryCalls.values()].flat() });
          }
          if (['start', 'call_context', 'usage', 'work_usage'].includes(event.type)) onInputContextEvent(request, event);
          recordWorkEvent(request, event);
          if (event.type === 'context_policy') contextPolicy = event;
          if (event.type === 'attachments' && Array.isArray(event.files)) {
            const notes = describeAttachmentNotes(event.files);
            if (notes) addRequestFeedback(request, 'info', notes);
          }
          if (event.type === 'history_attachments' && (event.limited || event.unavailable)) {
            const details = [];
            if (event.limited) details.push(`${event.limited} reached the input or file limits.`);
            if (event.unavailable) details.push(`${event.unavailable} could not be reopened as saved copies.`);
            addRequestFeedback(request, 'info', {
              title: 'Earlier attachments skipped',
              message: 'This reply may have only the conversation text for some earlier files.',
              details,
            });
          }
          if (event.type === 'context_warning') {
            addRequestFeedback(request, 'warning', describeContextWarning(event, contextPolicy));
          }
          if (event.type === 'delta') {
            if (!request.runId) updateRequestPhase(request, 'receiving');
            request.answer += event.text;
            renderRequestAnswer(request);
          }
          if (event.type === 'reasoning_summary') {
            const wasNearBottom = request.view && isNearBottom();
            summaryCalls.set(event.call_id, event.parts || []);
            if (!request.runId) {
              updateRequestMeta(request, { reasoning_summary: [...summaryCalls.values()].flat() });
              updateRequestPhase(request, event.parts?.some(part => part.status === 'in_progress') ? 'reasoning' : request.answer ? 'finalizing' : 'waiting');
            }
            if (wasNearBottom) scrollDown(false);
          }
          if (event.type === 'usage') {
            if (!request.runId) updateRequestPhase(request, 'finalizing');
            updateRequestMeta(request, {
                profile_id: event.profile?.id,
                profile_name: event.profile?.name,
                deployment: event.profile?.deployment,
                input_tokens: event.usage.input_tokens,
                output_tokens: event.usage.output_tokens,
                total_tokens: event.usage.total_tokens,
                response_time_ms: event.usage.response_time_ms,
                estimated_cost: event.usage.estimated_cost,
                is_long_context: event.usage.is_long_context,
                uncached_input_tokens: event.usage.uncached_input_tokens,
                cache_read_tokens: event.usage.cache_read_tokens,
                cache_write_tokens: event.usage.cache_write_tokens,
                reasoning_tokens: event.usage.reasoning_tokens,
                usage_status: event.usage.usage_status,
                cost_status: event.usage.cost_status,
            });
          }
          if (event.type === 'done') {
            request.completion = event.type;
            request.settled = true;
            if (visibleRequest(request)) updateComposerState();
            finishRequestView(request, { reveal: true });
            if (event.created_at || event.response_metadata) updateRequestMeta(request, { created_at: event.created_at, response_metadata: event.response_metadata });
          }
          if (event.type === 'paused' || event.type === 'approval_required') {
            request.completion = event.type;
            request.settled = true;
            if (visibleRequest(request)) updateComposerState();
            finishRequestView(request, { remove: true });
          }
          if (event.type === 'error') {
            if (event.preparation_status) receiptUncertain = false;
            const status = event.preparation_status ? `HTTP ${event.preparation_status}` : '';
            const feedback = describeRequestError(event, 'Unable to generate a response.', status);
            throw Object.assign(new Error(feedback.message), { feedback, workRun: event.run_id ? { status: event.run_status, reason: event.code, failure: event } : null });
          }
          if (request.completion) break;
        }
      }
      if (!request.completion) throw new Error('The response stream ended before completion. Review the saved conversation before trying again.');
    } catch (error) {
      const visible = visibleRequest(request);
      if (request.completion) {
        // A transport failure after the saved completion cannot undo the answer or its usage.
      } else if (!request.submitted) {
        const user = request.view?.user;
        finishRequestView(request, { remove: true });
        if (user) {
          disposeMessageDisclosures(user.el);
          user.el.remove();
        }
        if (!options.preserveDraft && visible && !prompt.value) {
          prompt.value = text;
          autoResize();
        }
        if (visible && error.name !== 'AbortError') toast(error.message || 'Review the workspace before sending.', 'error');
      } else if (error.name === 'AbortError') {
        interrupted = true;
        if (request.runId) {
          renderWorkEvent(request, { type: 'cancel_requested' });
          finishRequestView(request, { remove: true });
        }
      } else {
        sendFailedBeforeStart = !requestStarted;
        if ((error.workRun || request.runId) && exploration) {
          finishRequestView(request, { remove: true });
          if (error.feedback && (!error.workRun || error.workRun.status === 'waiting_approval')) {
            addRequestFeedback(request, error.feedback.tone || 'warning', error.feedback);
            if (visible) toast(error.feedback.title, error.feedback.tone || 'warning');
          } else {
            const outcome = describeWorkRun(error.workRun || { status: 'unavailable' });
            if (visible) toast(outcome.label, outcome.tone === 'neutral' ? 'info' : outcome.tone);
          }
        } else {
          request.view?.assistant.render(request.answer || '_Unable to generate a response._');
          const feedback = error.feedback || describeRequestError({ message: error.message });
          const type = feedback.tone || 'error';
          addRequestFeedback(request, type, feedback);
          if (visible) toast(feedback.title, type);
        }
      }
    } finally {
      request.settled = true;
      if (visibleRequest(request)) updateComposerState();
      reader?.releaseLock();
      let stopState = null;
      const stopConfirmed = stopRequest ? await stopRequest : null;
      if (interrupted && request.runId && stopConfirmed === false) {
        addRequestFeedback(request, 'warning', { title: 'Stop could not be confirmed',
          message: 'The stream disconnected, but the app could not confirm the saved stop request. Review this run’s saved state before continuing.',
          details: ['A saved paused checkpoint may still be available. Use Discard run to end it.'], actions: ['usage'] });
      }
      if (interrupted || (!requestStarted && receiptUncertain)) {
        try {
          const scope = new URLSearchParams();
          if (request.conversationId) scope.set('conversation_id', request.conversationId);
          else if (requestScope.workspace_session_id) scope.set('workspace_session_id', requestScope.workspace_session_id);
          if (scope.size) {
            const response = await fetch(`/api/chat/status?${scope}`, { signal: AbortSignal.timeout(12000) });
            if (!response.ok) throw new Error('Unable to confirm request cleanup.');
            stopState = await response.json();
            if (stopState.conversation_id) assignRequestConversation(request, stopState, requestProfile);
          }
        } catch {
          // The server still serializes paid work when cleanup cannot be confirmed by this tab.
        }
      }
      attachmentSelection?.release?.();
      finishRequestView(request);
      try {
        let saved = null;
        let reloadVersion = state.conversationLoadVersion;
        if ((request.submitted || options.preserveDraft) && request.conversationId && visibleRequest(request) && !state.conversationLoading) {
          const reload = openConversation(request.conversationId, true);
          reloadVersion = state.conversationLoadVersion;
          saved = await reload;
        } else {
          loadConversations();
        }
        const committedTurn = !userTurnSaved && request.clientMessageId
          ? saved?.messages?.find(message => message.client_message_id === request.clientMessageId) : null;
        if (committedTurn) {
          // A disconnect can hide the start event after the user turn has committed.
          userTurnSaved = true;
          request.sourceCreatedAt = committedTurn.created_at;
          if (submittedFiles.length && visibleRequest(request) && reloadVersion === state.conversationLoadVersion) clearFocusFiles();
        }
        const stillShowingTurn = visibleRequest(request) && !state.conversationLoading && reloadVersion === state.conversationLoadVersion;
        if (stillShowingTurn && (interrupted || sendFailedBeforeStart)
          && !requestStarted && !userTurnSaved && !options.preserveDraft && !prompt.value) {
          prompt.value = text;
          autoResize();
        }
        if (interrupted && !request.runId) {
          const sourceIndex = saved?.messages?.findIndex(message => message.role === 'user' && message.created_at === request.sourceCreatedAt) ?? -1;
          const sourceChanged = Boolean(saved && request.sourceCreatedAt && sourceIndex < 0);
          const reply = sourceIndex >= 0 ? saved.messages[sourceIndex + 1] : null;
          const alreadyCompleted = reply?.role === 'assistant' && (options.appendUser !== false || reply.created_at !== options.previousReplyCreatedAt);
          if (alreadyCompleted) {
            if (stillShowingTurn) toast('The response completed before it could be stopped.', 'info');
          } else {
            const summaries = [...summaryCalls.values()].flat().map(part => part.status === 'in_progress' ? { ...part, status: 'incomplete' } : part);
            if (stillShowingTurn && !sourceChanged && (request.answer || summaries.length)) {
              const partial = request.view?.assistant || appendMessage('assistant', '', null, false);
              partial.setMeta({ reasoning_summary: summaries });
              onAbort(partial, request.answer);
            } else if (stillShowingTurn && !saved) finishRequestView(request, { remove: true });
            addRequestFeedback(request, 'neutral', {
              title: stopState?.in_progress === false ? 'Response stopped' : 'Stop requested',
              message: memorySummaryStarted && !requestStarted
                ? 'Stop was requested during memory preparation.'
                : 'Only completed answers are saved. Any incomplete output is temporary and is not included in follow-up requests.',
              details: [
                ...(sourceChanged ? ['The original question changed or was removed. Its incomplete output is not shown in this branch.'] : []),
                ...(!stopState || stopState.in_progress ? ['Server cleanup is not yet confirmed. Wait before sending again or changing the Workspace.'] : []),
                'Reported usage is retained. Calls without final usage remain unknown; stopping does not make them free.',
              ],
              actions: ['question', 'usage'],
            });
          }
        }
      } catch {
        if (visibleRequest(request)) {
          if (interrupted && request.view?.assistant.el.isConnected && !request.runId) onAbort(request.view.assistant, request.answer);
          toast('Could not refresh the saved conversation. Reopen it and review usage before continuing.', 'warning');
        }
      } finally {
        if (activeRequests.get(request.key) === request) {
          const wasVisible = visibleRequest(request);
          const wasNearBottom = wasVisible && isNearBottom();
          activeRequests.delete(request.key);
          if (wasVisible) syncRequestView();
          if (wasNearBottom) scrollDown(false);
        }
      }
    }
  }

  async function resumeWorkRun({ conversationId, run, source }) {
    if (activeRequests.has(conversationId) || state.conversationLoading || resumePreparations.has(conversationId) || discardingRuns.has(conversationId) || messageEditor || run.status !== 'paused' || !source) return;
    const version = state.conversationVersion;
    const viewVersion = state.conversationLoadVersion;
    const boundary = resumeBoundary(run);
    const isCurrent = () => !activeRequests.has(conversationId) && !state.conversationLoading && !state.workContextUnavailable && !messageEditor && state.conversationId === conversationId
      && state.conversationVersion === version && state.conversationLoadVersion === viewVersion
      && resumeBoundary(state.pausedRun || {}) === boundary;
    if (!isCurrent()) return;
    const regenerating = run.kind === 'regeneration';
    let resumeTarget;
    resumePreparations.add(conversationId);
    updateComposerState();
    try {
      await refreshModelSelection(conversationId);
      const prepared = await prepareRequestProfile();
      if (!isCurrent()) return;
      const selected = getModelSelection();
      const approvedSelection = resumeSelection(selected);
      const description = describeResume(run, selected);
      if (!await showActionDialog(description) || !isCurrent()) return;
      await refreshModelSelection(conversationId);
      await prepareRequestProfile();
      if (!isCurrent()) return;
      if (resumeSelection(getModelSelection()) !== approvedSelection) throw new Error('The selected model or its settings changed. Review them and resume again.');
      if (![run.execution_revision, run.checkpoint_revision].every(value => Number.isSafeInteger(value) && value >= 0)) throw new Error('Reload this conversation to verify its paused checkpoint before resuming.');
      resumeTarget = { target_profile_id: prepared.profile_id, expected_profile_revision: prepared.expected_profile_revision,
        expected_checkpoint_revision: run.checkpoint_revision, expected_execution_revision: run.execution_revision };
    } catch (error) {
      if (isCurrent()) toast(error.message || 'Could not verify the selected model. Review it in the model picker before resuming.', 'warning');
      return;
    } finally {
      resumePreparations.delete(conversationId);
      if (state.conversationId === conversationId) updateComposerState();
    }
    if (!resumeTarget || !isCurrent()) return;
    const previousReplyCreatedAt = regenerating
      ? messageMetadata.get([...chat.querySelectorAll('.message.user, .message.assistant')][source.index + 1])?.created_at : undefined;
    if (regenerating) {
      [...chat.querySelectorAll('.message.user, .message.assistant')].slice(source.index + 1).forEach(message => {
        disposeMessageDisclosures(message);
        message.remove();
      });
    }
    return sendMessage({ prompt: source.content, appendUser: false, preserveDraft: true,
      resumeRun: run, resumeTarget, resumeUserIndex: source.index, sourceCreatedAt: source.created_at, expectedConversationVersion: version,
      regenerateMessageIndex: regenerating ? source.index : undefined, previousReplyCreatedAt });
  }

  async function decideWorkApproval({ conversationId, run, source, onStart }, decision) {
    const revision = approvalRevision(run);
    const review = run.pending_change_review;
    const currentReview = state.approvalRun?.pending_change_review;
    if (activeRequests.has(conversationId) || resumePreparations.has(conversationId) || discardingRuns.has(conversationId) || state.conversationLoading || state.workContextUnavailable || messageEditor || state.conversationId !== conversationId
      || state.approvalRun?.id !== run.id || approvalRevision(state.approvalRun) !== revision
      || !Number.isSafeInteger(revision) || revision < 1
      || currentReview?.proposal_revision !== review?.proposal_revision
      || (review && (!Number.isSafeInteger(review.proposal_revision) || review.proposal_revision < 1))) return false;
    onStart?.();
    await sendMessage({ prompt: source?.content || '', appendUser: false, preserveDraft: true, approvalDecision: decision,
      resumeRun: run, resumeTarget: { decision, expected_approval_revision: revision,
        ...(review ? { expected_proposal_revision: review.proposal_revision } : {}) }, resumeUserIndex: source?.index,
      sourceCreatedAt: source?.created_at, expectedConversationVersion: state.conversationVersion });
    if (state.conversationId === conversationId && document.activeElement === document.body
      && !exploration?.focusApproval(run.id) && !prompt.disabled) prompt.focus({ preventScroll: true });
    return true;
  }

  function approvalRevision(run) {
    return run?.pending_change_review?.approval_revision ?? run?.pending_approval?.revision;
  }

  async function stopWorkRun({ conversationId, run }) {
    const waiting = run.status === 'waiting_approval';
    const boundary = saved => JSON.stringify([resumeBoundary(saved || {}), approvalRevision(saved), saved?.pending_change_review?.proposal_revision]);
    const isCurrent = () => !isGenerating() && !resumePreparations.has(conversationId) && !state.conversationLoading && state.conversationId === conversationId
      && !discardingRuns.has(conversationId) && boundary(waiting ? state.approvalRun : state.pausedRun) === boundary(run);
    if (!isCurrent()) return;
    const viewVersion = state.conversationLoadVersion;
    const conversationVersion = state.conversationVersion;
    if (!await showActionDialog({ title: waiting ? 'Discard this run?' : 'Discard this paused run?',
      description: waiting ? `End this run and unlock the composer. The pending ${run.pending_change_review ? 'edit' : 'read'} is cancelled. Saved work and reported usage stay available.`
        : 'Remove this run’s resume checkpoint and unlock the composer. Saved work and reported usage stay available. This run cannot be resumed after discarding.',
      confirmLabel: 'Discard run', danger: true })) return;
    if (!isCurrent() || viewVersion !== state.conversationLoadVersion || conversationVersion !== state.conversationVersion) {
      if (state.conversationId === conversationId) toast('The saved run changed. Review it before discarding.', 'warning');
      return;
    }
    discardingRuns.add(conversationId);
    updateComposerState();
    try {
      const response = await fetch(`/api/work-runs/${encodeURIComponent(run.id)}/stop`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          conversation_id: conversationId, expected_conversation_version: conversationVersion,
          expected_execution_revision: run.execution_revision,
          ...(waiting ? { expected_approval_revision: approvalRevision(run) }
            : { expected_checkpoint_revision: run.checkpoint_revision })
        }), signal: AbortSignal.timeout(12000)
      });
      if (!response.ok) throw new Error((await readResponseError(response)).message);
    } catch (error) {
      if (state.conversationId === conversationId && viewVersion === state.conversationLoadVersion) {
        toast(error.message || 'Could not confirm the saved run state. Reopen this conversation before continuing.', 'warning');
      }
    } finally {
      try {
        if (state.conversationId === conversationId && !state.conversationLoading && viewVersion === state.conversationLoadVersion) {
          await openConversation(conversationId, true);
        }
      } finally {
        discardingRuns.delete(conversationId);
        if (state.conversationId === conversationId) updateComposerState();
      }
    }
  }

  async function prepareExploration({ conversationId, source }) {
    if (hasSavedWait()) return toast(waitMessage(), 'info');
    if (isGenerating() || state.conversationLoading || messageEditor) return toast('Finish the current response or message edit before preparing a new request.', 'info');
    const viewVersion = state.conversationLoadVersion;
    const isCurrent = () => {
      if (isGenerating() || state.conversationId !== conversationId || viewVersion !== state.conversationLoadVersion || !source) return false;
      const message = [...chat.querySelectorAll('.message.user')].find(element => Number(element.dataset.messageIndex) === source.index);
      const metadata = message && messageMetadata.get(message);
      return metadata?.created_at === source.created_at && metadata?.content === source.content;
    };
    if (!isCurrent()) return toast('The original question is no longer available in this conversation branch.', 'info');
    const replacesDraft = prompt.value.trim() && prompt.value !== source.content;
    if (!await showActionDialog({ title: 'Prepare a new request?',
      description: 'Copy this question to the composer and turn on Explore project. You can reuse attachments from the original message. Review the composer and press Send when ready.'
        + (replacesDraft ? ' This replaces your current message draft.' : ''),
      confirmLabel: 'Prepare', danger: Boolean(replacesDraft) }) || !isCurrent()) return;
    if (!await exploration.enableExplore(isCurrent) || !isCurrent()) return;
    prompt.value = source.content;
    autoResize();
    onDraftChange();
    prompt.focus();
    toast('Request prepared with Explore project. Review the current settings and press Send when ready.', 'info');
  }

  async function regenerateResponse({ userIndex, content, sourceCreatedAt, hasFollowing }) {
    if (isGenerating() || resumePreparations.has(state.conversationId) || state.conversationLoading || hasSavedWait() || !state.conversationId || messageEditor) return;
    const conversationId = state.conversationId;
    const version = state.conversationVersion;
    const viewVersion = state.conversationLoadVersion;
    if (!await showActionDialog({ title: 'Regenerate response?',
      description: (hasFollowing ? 'Once successful, the new response will replace this response and remove all following messages.'
        : 'Once successful, the new response will replace this response.')
        + ' Uses the attachments saved with the original message.'
        + ` ${exploration?.describeSelection() || 'Work tools are off for this response.'}`,
      confirmLabel: 'Regenerate', danger: hasFollowing })) return;
    if (isGenerating() || resumePreparations.has(conversationId) || state.conversationLoading || hasSavedWait()
      || messageEditor || state.conversationId !== conversationId || state.conversationVersion !== version || state.conversationLoadVersion !== viewVersion) return;
    // The server keeps the original branch until regeneration completes successfully.
    const previousReplyCreatedAt = messageMetadata.get([...chat.querySelectorAll('.message.user, .message.assistant')][userIndex + 1])?.created_at;
    [...chat.querySelectorAll('.message.user, .message.assistant')].slice(userIndex + 1).forEach((message) => {
      disposeMessageDisclosures(message);
      message.remove();
    });
    sendMessage({ prompt: content, regenerateMessageIndex: userIndex, sourceCreatedAt, appendUser: false,
      preserveDraft: true, expectedConversationVersion: state.conversationVersion, previousReplyCreatedAt });
  }

  async function recoverResponse(recovery) {
    if (isGenerating() || resumePreparations.has(state.conversationId) || state.conversationLoading || hasSavedWait() || messageEditor || recovery.used || !state.conversationId) return;
    const conversationId = state.conversationId;
    const version = state.conversationVersion;
    const viewVersion = state.conversationLoadVersion;
    const calls = Number.isSafeInteger(recovery.summary_call_limit) ? recovery.summary_call_limit : 'the configured number of';
    if (!await showActionDialog({ title: 'Summarize once and retry?',
      description: `Use ${nameInText(recovery.profile_name, 'the failed connection')} to summarize older complete turns. This can make up to ${calls} paid summary calls and one paid reply request. Reuse the failed request's question, workspace, and attachments, and preserve its latest complete turn. The summary is used only for this attempt. Automatic memory and saved memory stay unchanged.${recovery.replaces_following ? ' If successful, the new response replaces the selected response and removes all following messages.' : ''}`,
      confirmLabel: 'Allow summary & retry', danger: recovery.replaces_following === true })) return;
    if (isGenerating() || resumePreparations.has(conversationId) || state.conversationLoading || hasSavedWait() || messageEditor
      || state.conversationId !== conversationId || state.conversationVersion !== version || state.conversationLoadVersion !== viewVersion || recovery.used) return;
    recovery.used = true;
    const messages = [...chat.querySelectorAll('.message.user, .message.assistant')];
    const recoveryUserIndex = Number.isSafeInteger(recovery.user_index) && recovery.user_index >= 0 ? recovery.user_index : undefined;
    const sourceCreatedAt = messageMetadata.get(messages[recoveryUserIndex])?.created_at;
    const previousReplyCreatedAt = messageMetadata.get(messages[recoveryUserIndex + 1])?.created_at;
    if (recoveryUserIndex !== undefined) {
      messages.slice(recoveryUserIndex + 1).forEach(message => {
        disposeMessageDisclosures(message);
        message.remove();
      });
    }
    sendMessage({ prompt: 'Recover failed request', recoveryId: recovery.id, operationId: crypto.randomUUID(),
      appendUser: false, preserveDraft: true, recoveryUserIndex, sourceCreatedAt, previousReplyCreatedAt });
  }

  function init() {
    observeChatGutter(chat);

    $('#new-chat').onclick = newChat;

    send.onclick = () => {
      if (send.disabled) return;
      if (isGenerating()) return visibleRequest()?.cancel?.();
      if (state.pausedRun) return resumeWorkRun({ conversationId: state.conversationId, run: state.pausedRun, source: pausedSource() });
      return sendMessage();
    };
    pauseResponse.onclick = () => visibleRequest()?.pause?.();
    prompt.oninput = autoResize;
    document.addEventListener('text-size-change', autoResize);
    document.addEventListener('timezone-change', () => refreshMessageTimestamps(true));
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) footerDisclosure.finish();
      refreshMessageTimestamps();
    });
    window.addEventListener('focus', () => refreshMessageTimestamps());
    refreshMessageTimestamps();
    prompt.onkeydown = (event) => {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        sendMessage();
      }
    };
  }

  return { init, newChat, forgetRemovedConversations, prepareExploration, resumeWorkRun, decideWorkApproval, stopWorkRun, setPausedRun, setApprovalRun, updateComposerState, setUsageVisibility, setResponseUsageVisibility, renderUsageContent, usageFooter, isGenerating, getActiveRequest: visibleRequest, getPausedRun: () => state.pausedRun,
    setWorkspaceVersion(id, version, binding) {
      if (id !== state.conversationId || !Number.isSafeInteger(version)) return;
      state.conversationVersion = version;
      for (const message of chat.querySelectorAll('.message.user')) {
        const metadata = messageMetadata.get(message);
        if (!metadata?.attachment_sources?.some(source => source.source === 'workspace')) continue;
        metadata.attachment_workspace = binding;
        messageAttachments.get(message)?.setSources(metadata.attachment_sources, metadata.attachment_files, binding);
      }
    }
  };
}
