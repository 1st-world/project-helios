/* Review and resolve the exact saved Workspace write from Work process. */

import { $, formatSize, setRefreshBusy, setStatusMessage, setText } from './ui.js';
import { showActionDialog } from './dialogs.js';
import { formatMessageTimestamp, formatTimestamp } from './timezone.js';
import { writeRecoveryNeeded, writeResultLabel } from './work-run-status.js';

const reasons = new Map([
  ['write_interrupted', 'The write was interrupted before Helios could record its outcome.'],
  ['original_parked', 'The original is available and its destination is vacant.'],
  ['publication_target_occupied', 'Another entry occupies the destination.'],
  ['vacancy_verified', 'The destination is still vacant.'],
  ['creation_stage_unverified', 'Helios could not verify the temporary file for creation.'],
  ['deletion_verified', 'The file was removed and the original is available for restoration.'],
  ['original_metadata_unverified', 'Helios could not verify the original file’s metadata.'],
  ['rename_verified', 'The original file is at the new path.'],
  ['rename_original_unverified', 'Helios could not verify the original file at either path.'],
  ['rename_source_occupied', 'Another entry occupies the original path.'],
  ['restoration_verified', 'The original file is back at its recorded path.'],
  ['parked_original_unverified', 'Helios could not verify the stored original.'],
  ['workspace_changed', 'The saved Workspace binding or its read settings changed.'],
  ['workspace_unavailable', 'The Workspace is unavailable.'],
  ['access_changed', 'The access rules for the file changed.'],
  ['path_changed', 'The file path no longer identifies the original directory entry.'],
  ['target_unverified', 'Helios could not verify the file at the recorded path.'],
  ['target_differs', 'The file differs from the recorded original and replacement.'],
  ['base_verified', 'The current file matches the original.'],
  ['replacement_verified', 'The current file matches the approved replacement.'],
  ['replacement_identity_unverified', 'Helios could not verify the identity of the replacement.'],
  ['replacement_metadata_unverified', 'Helios could not verify the replacement file’s metadata.']
]);

const decisionConflicts = new Map([
  ['project_write_recovery_changed', 'The write or file changed. Reload the review before trying again.'],
  ['workspace_request_in_progress', 'Recovery did not start because the Workspace is in use. Reload the review after the current request finishes.'],
  ['conversation_request_in_progress', 'Recovery did not start because another request is running in this conversation. Reload the review after it finishes.']
]);

const confirmations = {
  restore: {
    title: 'Restore original?',
    confirmLabel: 'Restore original',
    description: 'The stored original will be put back at its recorded path if the destination is still vacant.'
  },
  acknowledge: {
    title: 'Lift write restriction?',
    confirmLabel: 'Lift restriction',
    description: 'Check the affected paths in the Workspace before confirming. Helios will keep their current state and allow future writes.'
  }
};

export function createWorkWriteRecovery() {
  const dialog = $('#work-write-recovery-dialog');
  const close = $('#close-work-write-recovery');
  const body = $('#work-write-recovery-body');
  const file = $('#work-write-recovery-path');
  const outcome = $('#work-write-recovery-result');
  const detail = $('#work-write-recovery-detail');
  const checked = $('#work-write-recovery-checked');
  const time = checked.querySelector('time');
  const checkedLabel = $('#work-write-recovery-checked-label');
  const size = $('#work-write-recovery-size');
  const sizeLabel = $('#work-write-recovery-size-label');
  const status = $('#work-write-recovery-status');
  const announcement = $('#work-write-recovery-announcement');
  const reload = $('#reload-work-write-recovery');
  const buttons = new Map([
    ['recheck', $('#recheck-work-write')],
    ['restore', $('#restore-work-write')],
    ['acknowledge', $('#acknowledge-work-write')]
  ]);
  let active = null;

  function refreshTime() {
    if (checked.hidden) return;
    setText(time, formatTimestamp(time.dateTime));
    time.title = formatMessageTimestamp(time.dateTime)?.detail || '';
  }

  function renderProgress(view) {
    const { phase, action } = view;
    const busy = phase === 'loading' || phase === 'submitting';
    close.disabled = phase === 'submitting';
    body.setAttribute('aria-busy', String(busy));
    setRefreshBusy(reload, busy && action === 'reload', busy);
    for (const [name, button] of buttons) setRefreshBusy(button, busy && action === name, busy);
    let message = '';
    if (busy) {
      message = phase === 'submitting' ? 'Applying recovery action…' : 'Checking recovery options…';
      if (action === 'recheck') message = 'Rechecking write…';
    }
    setText(announcement, message);
  }

  function render(view) {
    const { result, review, error } = view;
    const path = result.destination ? `${result.path} → ${result.destination}` : result.path;
    setText(file, path);
    file.title = path;
    setText(outcome, writeResultLabel(result));
    time.dateTime = result.checked_at || '';
    checked.hidden = checkedLabel.hidden = !time.dateTime;
    refreshTime();
    const bytes = review?.current_file_bytes;
    size.hidden = sizeLabel.hidden = !Number.isSafeInteger(bytes) || bytes < 0;
    if (!size.hidden) setText(size, formatSize(bytes));
    const actions = review?.actions || [];
    const observedReason = review?.observed_reason;
    const reasonCode = observedReason || result.reason;
    let reason = reasons.get(reasonCode);
    if (actions.includes('acknowledge')) {
      const context = reason || 'Helios could not verify the recorded write.';
      if (review.entries?.length) {
        const entries = review.entries.map(entry => `${entry.path} (${entry.kind})`);
        reason = `${context} Check ${entries.join(', ')} before lifting the restriction.`;
        if (review.original_custody === 'present' && result.operation === 'create') {
          reason += ' Lifting the restriction removes the verified temporary file.';
        } else if (review.original_custody === 'present') {
          reason += ' Recovery data is still present and will be kept.';
        } else if (review.original_custody === 'missing') {
          reason += ' No recovery file was found.';
        }
      } else {
        reason = `${context} The current file is readable.`;
        if (result.operation === 'create') reason += ' Lifting the restriction removes the verified temporary file.';
      }
    } else if (result.status === 'needs_recovery' && !writeRecoveryNeeded(result)) {
      reason = '';
    } else if (actions.includes('recheck') && [
      'base_verified', 'replacement_verified', 'rename_verified', 'vacancy_verified', 'deletion_verified', 'restoration_verified'
    ].includes(observedReason)) {
      reason += ' Recheck the write to record this result.';
    }
    detail.hidden = !reason;
    setText(detail, reason || '');

    for (const [action, button] of buttons) button.hidden = !actions.includes(action);
    const waiting = Boolean(review && !actions.length && writeRecoveryNeeded(result));
    reload.hidden = !(error || waiting);
    if (error) setStatusMessage(status, error, 'error');
    else if (waiting) setStatusMessage(status, 'Recovery actions are currently unavailable. Reload the review after the write finishes.', 'info');
    else setStatusMessage(status, '', null);
    renderProgress(view);
  }

  function readResult(view, result) {
    const prior = view.result;
    if (!writeResultLabel(result) || result.path !== prior.path
      || result.operation !== prior.operation || result.destination !== prior.destination
      || result.undo_of !== prior.undo_of || result.id !== prior.id
      || result.approval_revision !== prior.approval_revision || result.proposal_revision !== prior.proposal_revision) {
      throw new Error('Unexpected write result');
    }
    view.result = result;
    view.onResult(result);
  }

  async function load(view) {
    view.phase = 'loading';
    if (dialog.open) renderProgress(view);
    try {
      const signal = AbortSignal.any([view.controller.signal, AbortSignal.timeout(30000)]);
      const response = await fetch(view.url, { signal });
      if (!response.ok) throw new Error('Recovery review unavailable');
      const review = await response.json();
      if (active !== view) return;
      if (!Array.isArray(review.actions) || !/^[a-f0-9]{64}$/.test(review.revision)) throw new Error('Invalid recovery review');
      readResult(view, review.result);
      view.review = review;
      view.error = '';
    } catch {
      if (active !== view) return;
      view.review = null;
      view.error = 'Could not load the recovery review.';
    } finally {
      if (active === view) {
        view.phase = 'idle';
        view.action = null;
        render(view);
      }
    }
  }

  async function decide(action) {
    const view = active;
    const review = view?.review;
    if (view?.phase !== 'idle' || !review?.actions.includes(action)) return;
    if (action !== 'recheck') {
      view.phase = 'confirming';
      const confirmation = confirmations[action];
      const removesStage = action === 'acknowledge' && view.result.operation === 'create'
        && (!review.entries?.length || review.original_custody === 'present');
      const accepted = await showActionDialog({
        ...confirmation, signal: view.controller.signal,
        description: removesStage ? `${confirmation.description} The verified temporary file will be removed.` : confirmation.description
      });
      if (active !== view) return;
      if (!accepted) {
        view.phase = 'idle';
        return;
      }
    }
    view.phase = 'submitting';
    view.action = action;
    renderProgress(view);
    let failure = 'Could not confirm the recovery result. Reload the review for the current state.';
    try {
      const response = await fetch(view.url, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, expected_revision: review.revision }),
        signal: AbortSignal.timeout(30000)
      });
      if (!response.ok) {
        if (response.status === 409) {
          const error = await response.json();
          failure = decisionConflicts.get(error?.detail?.code) ?? failure;
        }
        throw new Error('Recovery decision unavailable');
      }
      const data = await response.json();
      if (active !== view) return;
      readResult(view, data.result);
      view.review = null;
    } catch {
      if (active !== view) return;
      view.review = null;
      view.error = failure;
    }
    if (!view.error && writeRecoveryNeeded(view.result)) await load(view);
    else {
      view.phase = 'idle';
      view.action = null;
      render(view);
    }
    const button = buttons.get(action);
    if (active === view) (button.hidden ? (reload.hidden ? close : reload) : button).focus({ preventScroll: true });
  }

  async function open(context) {
    if (active || dialog.open) return;
    const { conversationId, runId, query } = context;
    const url = `/api/conversations/${encodeURIComponent(conversationId)}/work-runs/${encodeURIComponent(runId)}/write-recovery?${query}`;
    const view = { ...context, url, controller: new AbortController(), phase: 'idle', action: null, review: null, error: '' };
    active = view;
    await load(view);
    if (active !== view) return;
    if ($('dialog:modal')) {
      active = null;
      return;
    }
    dialog.showModal();
    body.scrollTop = 0;
    close.focus({ preventScroll: true });
  }

  function beforeDialogClose() {
    return active?.phase !== 'submitting' && active?.phase !== 'confirming';
  }

  function dismiss() {
    if (beforeDialogClose()) dialog.close();
  }

  function selectConversation(conversationId) {
    if (active && active.conversationId !== conversationId) {
      active.controller.abort();
      active = null;
      dialog.close();
    }
  }

  close.onclick = dismiss;
  reload.onclick = async () => {
    const view = active;
    if (view?.phase !== 'idle' || reload.hidden) return;
    view.action = 'reload';
    await load(view);
    if (active === view && reload.hidden) close.focus({ preventScroll: true });
  };
  for (const [action, button] of buttons) button.onclick = () => decide(action);
  document.addEventListener('timezone-change', refreshTime);
  dialog.addEventListener('close', () => {
    if (dialog.open || !active) return;
    const view = active;
    active = null;
    view.controller.abort();
    const focus = view.opener.isConnected ? view.opener : view.fallbackFocus();
    if (focus?.isConnected) focus.focus({ preventScroll: true });
  });
  return { open, selectConversation, beforeDialogClose };
}
