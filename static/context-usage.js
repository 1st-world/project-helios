/* Estimate draft and paused input and match live input counts to their model calls. */

import { $, setStatusMessage, setText } from './ui.js';

const draftDelay = 1500;

export function createContextUsage({ getWorkspace, getModelSelection, getAttachments, getPausedRun }) {
  const details = $('#context-usage');
  const prompt = $('#prompt');
  const trigger = details.querySelector('summary');
  const readout = details.querySelector('.context-usage-readout');
  const primary = readout.querySelector('strong');
  const secondary = readout.querySelector('p');
  const scope = details.querySelector('.context-usage-scope');
  const savedScope = scope.textContent;
  const number = new Intl.NumberFormat();
  const percent = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 });
  let identity;
  let key;
  let draftText;
  let attachmentKey;
  let timer;
  let pending;
  let estimate;
  let requestContext;
  let pausedPreview = false;
  let composing = false;
  let lastEdit = -Infinity;

  function isRequestWorkspace(workspace) {
    return requestContext && (requestContext.conversationId != null
      ? requestContext.conversationId === workspace.conversationId
      : workspace.conversationId == null && requestContext.sessionId === workspace.sessionId);
  }

  function render(status = '', busy = false, tone = busy ? 'running' : null) {
    const active = isRequestWorkspace(getWorkspace());
    const call = active ? requestContext.call : null;
    if (call) {
      status = '';
      busy = false;
      tone = null;
    }
    const input = call ?? estimate;
    const reported = call?.reportedInput;
    const tokens = reported ?? input?.estimated_input_tokens;
    const capacity = input?.declared_model_input_limit;
    const hasTokens = Number.isSafeInteger(tokens) && tokens >= 0;
    const hasCapacity = Number.isSafeInteger(capacity) && capacity >= 0;
    const ratio = hasTokens && hasCapacity && capacity > 0 ? tokens / capacity : null;
    const formatted = ratio === null ? '' : ratio > 0 && ratio < 0.001 ? `<${percent.format(0.001)}` : percent.format(ratio);
    details.dataset.level = !hasTokens || !hasCapacity ? 'unknown' : tokens > capacity ? 'over' : 'known';
    details.style.setProperty('--context-used', hasTokens && hasCapacity
      ? String(capacity > 0 ? Math.min(100, ratio * 100) : 100) : '0');
    const name = formatted ? `Context usage: ${formatted} used` : 'Context usage';
    trigger.setAttribute('aria-label', name);
    trigger.title = name;
    const count = hasTokens ? `${reported == null ? 'About ' : ''}${number.format(tokens)}` : '';
    primary.hidden = !hasTokens;
    setText(primary, formatted ? `${formatted} used` : hasTokens ? `${count} input tokens` : '');
    const detail = hasTokens && capacity === 0
      ? 'The model limits leave no room for input.'
      : hasTokens && hasCapacity
      ? `${count} / ${number.format(capacity)} input tokens`
      : hasTokens ? 'Model input limit is unknown.' : 'Input count unavailable.';
    setStatusMessage(secondary, status || detail, status ? tone : null);
    if (call?.finished) setText(scope, reported != null
      ? 'Input reported by the Provider for the latest model call.' : 'Estimated input for the latest model call.');
    else if (active) setText(scope, 'Estimated input for the current model call.');
    else if (pausedPreview || estimate?.scope === 'resume') {
      const detail = estimate?.workspace_refreshed ? 'Includes refreshed Workspace evidence.'
        : estimate?.pending_tool_results ? 'Pending tool results can add tokens.' : '';
      setText(scope, `Estimated input to resume this work.${detail ? ` ${detail}` : ''}`);
    }
    else setText(scope, savedScope);
    readout.setAttribute('aria-busy', String(busy));
  }

  function updateCall(request, event) {
    if (requestContext?.request !== request) return;
    if (event.type === 'start') {
      const workspace = getWorkspace();
      const wasActive = isRequestWorkspace(workspace);
      requestContext.conversationId = event.conversation_id;
      if (wasActive || isRequestWorkspace(workspace)) refresh({ force: true });
      return;
    }
    if (!event.call_id) return;
    const call = requestContext.call;
    if (event.type === 'call_context') {
      requestContext.call = event;
    } else if (call?.call_id === event.call_id) {
      const tokens = event.usage?.input_tokens;
      requestContext.call = { ...call, finished: true, reportedInput: Number.isSafeInteger(tokens) && tokens >= 0 ? tokens : null };
    } else return;
    if (isRequestWorkspace(getWorkspace())) render();
  }

  function cancelEstimate() {
    clearTimeout(timer);
    pending?.abort();
    pending = null;
  }

  function setRequest(request) {
    const workspace = getWorkspace();
    const wasActive = isRequestWorkspace(workspace);
    const { conversationId, sessionId } = workspace;
    requestContext = request ? { request, conversationId, sessionId, call: null } : null;
    if (request || wasActive) refresh({ force: true });
  }

  function refresh({ force = false, immediate = false } = {}) {
    const workspace = getWorkspace();
    const model = getModelSelection();
    const nextIdentity = JSON.stringify([workspace.conversationId, workspace.sessionId]);
    const profileId = model.ready && !model.saving && model.conversationId === workspace.conversationId ? model.profile?.id : null;
    const currentPause = getPausedRun();
    const paused = currentPause?.conversation_id === workspace.conversationId ? currentPause : null;
    const nextKey = JSON.stringify([nextIdentity, workspace.revision, profileId, model.signature,
      paused?.id, paused?.execution_revision, paused?.checkpoint_revision]);
    const text = paused ? '' : prompt.value.trim();
    const attachments = paused ? [] : getAttachments();
    const nextAttachments = JSON.stringify(attachments);
    if (!force && key === nextKey && draftText === text && attachmentKey === nextAttachments) return;
    if (identity !== undefined && identity !== nextIdentity) details.open = false;
    identity = nextIdentity;
    if (key !== nextKey) estimate = null;
    key = nextKey;
    draftText = text;
    attachmentKey = nextAttachments;
    pausedPreview = Boolean(paused);
    cancelEstimate();
    if (isRequestWorkspace(workspace)) {
      estimate = null;
      render('Preparing model input…', true);
      return;
    }
    if (!workspace.sessionId || !Number.isSafeInteger(workspace.revision) || model.saving) {
      render('Preparing context estimate…', true);
    } else if (!profileId) {
      render('Choose a model to estimate context.');
    } else if (!composing || immediate || paused) {
      render(estimate ? '' : 'Estimating context…', true);
      const payload = {
        conversation_id: workspace.conversationId,
        workspace_revision: workspace.revision,
        workspace_session_id: workspace.sessionId,
        profile_id: profileId,
        ...(paused ? { paused_run_id: paused.id } : { prompt: text, attachment_sources: attachments }),
      };
      if (immediate) void load(payload);
      else timer = setTimeout(load, paused ? 180 : Math.max(180, draftDelay - (performance.now() - lastEdit)), payload);
    }
  }

  async function load(payload) {
    const request = new AbortController();
    pending = request;
    try {
      const response = await fetch('/api/context/estimate', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload), signal: request.signal,
      });
      const data = await response.json();
      if (pending !== request) return;
      if (!response.ok) {
        estimate = null;
        const message = typeof data.detail === 'string' ? data.detail : data.detail?.message;
        render(message || 'Could not estimate context. Reopen to try again.', false, response.status === 409 ? 'warning' : 'error');
        return;
      }
      estimate = data;
      render();
    } catch {
      if (pending !== request) return;
      estimate = null;
      render('Could not estimate context. Reopen to try again.', false, 'error');
    } finally {
      if (pending === request) pending = null;
    }
  }

  details.addEventListener('toggle', () => {
    if (details.open) refresh({ force: true, immediate: true });
  });
  prompt.addEventListener('compositionstart', () => {
    composing = true;
    cancelEstimate();
  });
  prompt.addEventListener('compositionend', () => {
    composing = false;
    lastEdit = performance.now();
    refresh({ force: true });
  });
  prompt.addEventListener('input', event => {
    if (composing || event.isComposing) return;
    lastEdit = performance.now();
    refresh();
  });

  return { refresh, updateCall, setRequest };
}
