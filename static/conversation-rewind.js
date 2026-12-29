/* Review a saved prompt and its file changes before submitting one inclusive rewind. */

import { bindDialogBackdrop } from './dialogs.js';
import { createDisclosure } from './disclosure.js';
import { refreshIcons, setStatusIcon, setStatusMessage } from './ui.js';
import { renderWorkDiff } from './work-proposal-review.js';

const reasons = {
  unverified_turn: 'A message has no verified turn ID.',
  unverified_history: 'The saved work history is incomplete.',
  unresolved_write: 'A file change still needs recovery.',
  other_write: 'Another write affects these files.',
  entry_changed: 'A file or its location has changed.',
  file_changed: 'A file or its location has changed.',
  entry_unavailable: 'A file or its parent folder could not be checked.',
  history_changed: 'The file history changed during review.',
  workspace_changed: 'The original Workspace is unavailable or has changed.',
  workspace_required: 'The original Workspace is unavailable or has changed.',
  protected_path: 'A file path is protected by Workspace rules.',
  ignored_path: 'A file path is excluded by Workspace ignore rules.',
  hidden_path: 'A file path is excluded by hidden-file rules.',
  linked_path: 'A file or parent folder uses an unsupported link.',
  checkpoint_unavailable: 'A saved original is unavailable.',
  proposal_diff_limit: 'The changes exceed the review limit.'
};

const previewActions = { create: 'Create', edit: 'Restore', delete: 'Delete' };
const receiptOperations = { create: 'Create file', edit: 'Edit file', delete: 'Delete file', rename: 'Rename file', restore: 'Restore file' };
const receiptStatuses = {
  applied: 'Applied',
  unchanged: 'Unchanged',
  conflicted: 'Conflict',
  needs_recovery: 'Needs recovery',
  pending: 'Pending'
};
let activeRewind = false;

function createNode(tag, text = null, className = '') {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function append(parent, tag, text = null, className = '') {
  const child = createNode(tag, text, className);
  parent.append(child);
  return child;
}

function createInfoCallout(message) {
  const callout = createNode('div', null, 'info-callout');
  const icon = createNode('i');
  icon.dataset.lucide = 'info';
  icon.setAttribute('aria-hidden', 'true');
  callout.append(icon, createNode('p', message));
  return callout;
}

function createStatusCallout(title, tone, message, { icon, iconTone = tone } = {}) {
  const callout = createNode('section', null, 'status-callout');
  callout.dataset.tone = tone;
  const heading = createNode('h3', title, 'status-callout-title');
  setStatusIcon(heading, iconTone, icon);
  callout.append(heading);
  if (message) callout.append(createNode('p', message, 'status-callout-message'));
  return callout;
}

function hasFilePreview(plan) {
  return plan.state === 'ready' && typeof plan.revision === 'string' && plan.revision.trim().length > 0
    && Array.isArray(plan.changes) && plan.changes.length > 0 && plan.changes.every(change =>
      typeof change?.path === 'string' && change.path && typeof change.restore_path === 'string' && change.restore_path
      && Object.hasOwn(previewActions, change.operation)
      && Number.isSafeInteger(change.added_lines) && change.added_lines >= 0
      && Number.isSafeInteger(change.removed_lines) && change.removed_lines >= 0
      && Array.isArray(change.hunks) && (change.hunks.length || !change.added_lines && !change.removed_lines));
}

function buildFilePreview(changes) {
  return changes.map(change => {
    const details = createNode('details', null, 'rewind-file-details');
    const summary = createNode('summary', null, 'rewind-file-summary');
    const copy = createNode('div', null, 'rewind-file-summary-copy');
    const operation = createNode('span', previewActions[change.operation], 'rewind-file-op');
    operation.dataset.operation = change.operation;
    const pathText = change.path === change.restore_path ? change.path : `${change.path} → ${change.restore_path}`;
    const path = createNode('span', pathText, 'rewind-file-path');
    path.title = pathText;
    path.dir = 'ltr';
    const totals = createNode('span', null, 'rewind-file-totals');
    totals.append(
      createNode('span', `+${change.added_lines}`, 'rewind-file-added'),
      createNode('span', `−${change.removed_lines}`, 'rewind-file-removed')
    );
    copy.append(operation, path, totals);
    const chevron = createNode('i', null, 'rewind-file-chevron');
    chevron.dataset.lucide = 'chevron-down';
    chevron.setAttribute('aria-hidden', 'true');
    summary.append(copy, chevron);

    const body = createNode('div', null, 'rewind-file-body');
    if (change.current_bom !== change.restore_bom) {
      append(body, 'p', change.restore_bom ? 'Add UTF-8 BOM' : 'Remove UTF-8 BOM', 'rewind-file-meta');
    }
    if (change.hunks.length) body.append(renderWorkDiff(change.hunks));
    else append(body, 'p', 'No text changes.', 'rewind-file-meta');

    details.append(summary, body);
    return { details, body };
  });
}

function showFiles(container, scope, plan, disclosures) {
  const none = !plan || (plan.state === 'none' && Array.isArray(plan.changes) && plan.changes.length === 0);
  let previews = null;
  if (!none && hasFilePreview(plan)) {
    try {
      previews = buildFilePreview(plan.changes);
    } catch {
      previews = null;
    }
  }
  const ready = previews !== null;
  const section = createNode('section', null, 'rewind-files-section');
  const row = createNode('div', null, 'rewind-switch-row');
  const copy = createNode('div', null, 'rewind-switch-copy');
  const label = createNode('span', 'Revert file changes', 'rewind-switch-label');
  label.id = 'rewind-revert-label';
  const helpText = ready ? 'Workspace files will stay unchanged.'
    : none ? 'No verified Workspace file changes to revert. Workspace files will stay unchanged.'
      : 'File restoration is unavailable. Workspace files will stay unchanged.';
  const help = createNode('small', helpText);
  help.id = 'rewind-revert-help';
  copy.append(label, help);

  const toggle = createNode('input', null, 'rewind-file-switch');
  toggle.id = 'rewind-revert-files';
  toggle.type = 'checkbox';
  toggle.setAttribute('role', 'switch');
  toggle.setAttribute('aria-labelledby', label.id);
  toggle.setAttribute('aria-describedby', help.id);
  toggle.disabled = !ready;
  toggle.onchange = () => {
    help.textContent = toggle.checked
      ? 'Helios restores the files below before removing turns. If restoration stops, some files may already have changed.'
      : 'Workspace files will stay unchanged.';
  };
  row.append(copy, toggle);
  section.append(row);

  if (none) {
    container.append(section);
    return { toggle, ready: false };
  }

  if (!ready) {
    const why = (Array.isArray(plan.reasons) ? plan.reasons : []).map(reason => reasons[reason] || `File verification failed (${reason}).`);
    const callout = createStatusCallout('File restoration unavailable', 'warning', why.join(' ') || 'The file preview is incomplete.');
    if (scope.paths.length) {
      const paths = createNode('ul', null, 'rewind-path-list');
      for (const path of scope.paths) {
        const item = createNode('li');
        item.append(createNode('code', path));
        paths.append(item);
      }
      callout.append(paths);
    }
    section.append(callout);
    container.append(section);
    refreshIcons(section);
    return { toggle, ready: false };
  }

  const list = createNode('div', null, 'rewind-file-list');
  for (const { details, body } of previews) {
    list.append(details);
    disclosures.push(createDisclosure(details, body));
  }
  section.append(list);
  container.append(section);
  refreshIcons(section);
  return { toggle, ready: true };
}

function showReceipt(container, receipt) {
  if (!receipt || typeof receipt !== 'object') return;
  const completed = receipt.state === 'completed';
  const title = completed ? 'File restoration completed'
    : receipt.state === 'interrupted' ? 'File restoration interrupted'
      : `File restoration (${receipt.state})`;
  const callout = createStatusCallout(title, completed ? 'neutral' : 'warning', null, {
    iconTone: completed ? 'success' : 'warning'
  });
  const steps = Array.isArray(receipt.steps) ? receipt.steps : [];
  if (steps.length) {
    const list = createNode('ul', null, 'rewind-receipt-steps');
    for (const step of steps) {
      const item = createNode('li');
      const status = receiptStatuses[step?.status] || step?.status || 'Unknown';
      const operation = receiptOperations[step?.operation] || step?.operation || 'Change';
      const paths = Array.isArray(step?.paths) ? step.paths.join(' → ') : '';
      item.append(createNode('span', `${status} · ${operation}`), createNode('code', paths));
      list.append(item);
    }
    callout.append(list);
  }
  container.append(callout);
  refreshIcons(callout);
}

export async function confirmRewind({ url, version, message, isCurrent, restore, opener: trigger = null, onPreloadChange }) {
  if (activeRewind || document.querySelector('dialog:modal')) return;
  activeRewind = true;
  let preloading = true;
  onPreloadChange?.(true);
  const opener = trigger || document.activeElement;
  const disclosures = [];
  const dialog = document.createElement('dialog');
  dialog.className = 'settings-dialog rewind-dialog';
  dialog.setAttribute('aria-labelledby', 'rewind-title');
  dialog.innerHTML = `
    <div class="dialog-heading"><div><i data-lucide="undo-2" aria-hidden="true"></i><h2 id="rewind-title">Undo to this point</h2></div><button class="dialog-close" type="button" aria-label="Close Undo to this point" title="Close Undo to this point"><i data-lucide="x" aria-hidden="true"></i></button></div>
    <div class="rewind-body" role="region" aria-label="Undo details" tabindex="0"><div class="rewind-review" aria-live="polite"></div></div>
    <div class="dialog-footer">
      <p class="dialog-footer-status" role="alert"></p>
      <div class="dialog-actions"><div class="dialog-actions-right"><button type="button" class="quiet" data-rewind-cancel aria-label="Cancel" title="Cancel"><i data-lucide="x" aria-hidden="true"></i><span class="dialog-action-label">Cancel</span></button><button type="button" class="danger-btn" data-rewind-confirm aria-label="Undo" title="Undo" disabled><i data-lucide="undo-2" aria-hidden="true"></i><span class="dialog-action-label">Undo</span></button></div></div>
    </div>
  `;
  const heading = dialog.querySelector('#rewind-title');
  const closeButton = dialog.querySelector('.dialog-close');
  const bodyRegion = dialog.querySelector('.rewind-body');
  const review = dialog.querySelector('.rewind-review');
  const error = dialog.querySelector('[role="alert"]');
  const cancel = dialog.querySelector('[data-rewind-cancel]');
  const confirm = dialog.querySelector('[data-rewind-confirm]');
  const cancelLabel = cancel.querySelector('.dialog-action-label');
  const confirmLabel = confirm.querySelector('.dialog-action-label');
  refreshIcons(dialog);

  const controller = new AbortController();
  let opened = false;
  const dismiss = () => {
    if (cancel.disabled) return;
    controller.abort();
    dialog.close();
  };
  cancel.onclick = closeButton.onclick = dismiss;
  dialog.oncancel = event => {
    event.preventDefault();
    dismiss();
  };
  bindDialogBackdrop(dialog, dismiss);
  let resolveClosed;
  const closed = new Promise(resolve => { resolveClosed = resolve; });
  dialog.onclose = () => {
    activeRewind = false;
    for (const disclosure of disclosures.splice(0)) disclosure.destroy();
    dialog.remove();
    if (opener?.isConnected && !opener.disabled) opener.focus({ preventScroll: true });
    resolveClosed();
  };

  function finishPreload() {
    if (!preloading) return;
    preloading = false;
    onPreloadChange?.(false);
  }

  function cleanupBeforeOpen() {
    finishPreload();
    activeRewind = false;
    for (const disclosure of disclosures.splice(0)) disclosure.destroy();
    resolveClosed();
  }

  function openDialog() {
    finishPreload();
    // Wait until review data is ready so the modal opens once at its final size.
    if (opened || !isCurrent() || document.querySelector('dialog:modal')) {
      cleanupBeforeOpen();
      return false;
    }
    opened = true;
    document.body.append(dialog);
    dialog.showModal();
    bodyRegion.scrollTop = 0;
    cancel.focus();
    return true;
  }

  function showCloseOnly() {
    confirm.remove();
    cancel.disabled = closeButton.disabled = false;
    cancelLabel.textContent = 'Close';
    cancel.title = 'Close';
    cancel.setAttribute('aria-label', 'Close');
    if (opened) cancel.focus();
  }

  async function post(endpoint, body) {
    if (!isCurrent()) throw new Error('The conversation changed. Open it again before using Undo.');
    const signal = opened ? controller.signal : AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]);
    const response = await fetch(url + endpoint, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body), signal
    });
    let data = null;
    try {
      data = await response.json();
    } catch {
      if (response.ok) {
        throw new Error(endpoint
          ? 'Could not read the review response. Try again.'
          : 'Could not confirm the result. Check the saved conversation and Workspace files before trying again.');
      }
    }
    if (!response.ok) {
      const detail = data && typeof data === 'object' ? (data.detail ?? data) : null;
      if (detail && typeof detail === 'object' && detail.rewind) {
        for (const disclosure of disclosures.splice(0)) disclosure.destroy();
        review.replaceChildren();
        showReceipt(review, detail.rewind);
      }
      if (detail?.code === 'rewind_file_plan_changed') throw new Error('The files changed. Review them again before using Undo.');
      const detailMessage = typeof detail === 'string' ? detail : detail?.message;
      throw new Error(detailMessage || 'Could not complete Undo. Check the conversation and files before trying again.');
    }
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
      throw new Error(endpoint
        ? 'Could not read the review response. Try again.'
        : 'Could not confirm the result. Check the saved conversation and Workspace files before trying again.');
    }
    return data;
  }

  function fail(failure) {
    if (controller.signal.aborted) return;
    setStatusMessage(error, failure?.message || 'Could not complete Undo. Check the conversation and files before trying again.', 'error');
    showCloseOnly();
  }

  try {
    const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(message.content));
    const target = {
      expected_conversation_version: version, turn_id: message.turn_id ?? null, created_at: message.created_at,
      content_sha256: Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('')
    };
    const scope = await post('-review', target);
    if (!Number.isSafeInteger(scope.turn_count) || scope.turn_count < 1
      || typeof scope.revision !== 'string' || !scope.revision.trim()
      || !['none', 'changes', 'unknown'].includes(scope.file_state) || !Array.isArray(scope.paths)) {
      throw new Error('The review is incomplete. Reopen the conversation and try again.');
    }
    const request = { ...target, expected_revision: scope.revision };
    const plan = scope.file_state === 'none' ? null
      : scope.file_state === 'unknown' ? { state: 'blocked', reasons: scope.reasons, changes: [] }
        : await post('-file-plan', request);
    review.replaceChildren();
    const guidance = createInfoCallout('Undo covers verified Helios changes only. Commands and external changes are outside its scope.');
    review.append(guidance);
    refreshIcons(guidance);
    append(
      review, 'p',
      `Removing ${scope.turn_count} turn${scope.turn_count === 1 ? '' : 's'} (this message and everything after it) replaces your current draft and attachments with the selected message. Nothing will be sent.`,
      'rewind-summary'
    );
    const shown = showFiles(review, scope, plan, disclosures);
    const fileToggle = shown.toggle;
    let fileRevision;
    if (shown.ready) fileRevision = plan.revision;
    confirm.disabled = false;
    confirm.onclick = async () => {
      if (confirm.disabled) return;
      confirm.disabled = cancel.disabled = closeButton.disabled = true;
      confirmLabel.textContent = 'Working…';
      confirm.title = 'Working…';
      confirm.setAttribute('aria-label', 'Working…');
      if (fileToggle) fileToggle.disabled = true;
      setStatusMessage(error, '', null);
      try {
        const body = { ...request, replace_draft: true };
        if (fileToggle?.checked) {
          body.operation_id = crypto.randomUUID();
          body.expected_file_revision = fileRevision;
        }
        const result = await post('', body);
        for (const disclosure of disclosures.splice(0)) disclosure.destroy();
        review.replaceChildren();
        if (result.rewind) showReceipt(review, result.rewind);
        if (!result.draft) throw new Error('Undo was already submitted. Reopen the conversation to see the saved result.');
        if (typeof result.draft.content !== 'string' || !Array.isArray(result.draft.attachment_sources)) {
          throw new Error('Undo completed, but the draft response could not be read. Reopen the conversation to see the saved result.');
        }
        const missing = Array.isArray(result.draft.unavailable_indices) ? result.draft.unavailable_indices : [];
        if (missing.length) {
          const notice = createStatusCallout(
            'Some attachments could not be restored', 'warning',
            `Unavailable attachments skipped (original positions): ${missing.map(index => index + 1).join(', ')}. Check your draft before sending.`
          );
          review.append(notice);
          refreshIcons(notice);
        }
        await restore(result);
        cancel.disabled = closeButton.disabled = false;
        if (!review.childElementCount) return dismiss();
        heading.textContent = 'Message returned to draft';
        closeButton.title = 'Close Message returned to draft';
        closeButton.setAttribute('aria-label', closeButton.title);
        bodyRegion.scrollTop = 0;
        showCloseOnly();
      } catch (failure) {
        fail(failure instanceof TypeError || failure?.name === 'TypeError'
          ? new Error('Could not confirm the result. Check the saved conversation and Workspace files before trying again.')
          : failure);
      }
    };
    if (!openDialog()) return closed;
  } catch (failure) {
    review.replaceChildren();
    fail(failure instanceof TypeError || failure?.name === 'TypeError'
      ? new Error('Could not check the saved conversation. Check the connection and try again.')
      : failure);
    if (!openDialog()) return closed;
  }
  return closed;
}
