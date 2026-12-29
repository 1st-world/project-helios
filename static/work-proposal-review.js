/* Render saved file changes and review one exact Workspace decision across all its operations. */

import { $, setRefreshBusy, setStatusIcon, setStatusMessage, setText } from './ui.js';
import { showActionDialog } from './dialogs.js';
import { formatMessageTimestamp, formatTimestamp } from './timezone.js';

const states = {
  ready: ['Target verified', 'success', 'The Workspace file and source reply matched when this review opened.'],
  stale: ['Target changed', 'warning', 'The saved diff is available for reference.'],
  unavailable: ['Target could not be verified', 'warning', 'The saved diff is available for reference.'],
  historical: ['Historical proposal', 'neutral', 'The source reply is outside the current conversation branch.']
};
const staleReasons = {
  workspace_changed: 'The Workspace binding or its read settings changed.',
  access_changed: 'The access rules for the target changed.',
  file_changed: 'The target file changed after this diff was saved.',
  path_changed: 'The original path no longer identifies the saved target.'
};
const changes = { added: ['+', 'Added'], removed: ['−', 'Removed'], context: ['', 'Unchanged'] };
const endings = { lf: 'LF', crlf: 'CRLF', cr: 'CR', none: 'No newline' };

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (className) element.className = className;
  return element;
}

export function renderWorkDiff(hunks) {
  if (!Array.isArray(hunks) || !hunks.length) throw new Error('Missing saved diff');
  const region = node('div', null, 'work-diff');
  region.setAttribute('role', 'region');
  region.setAttribute('aria-label', 'Changed lines');
  const table = node('table');
  const headerGroup = table.createTHead();
  headerGroup.className = 'sr-only';
  const head = headerGroup.insertRow();
  for (const name of ['Before', 'After', 'Change', 'Text', 'Ending']) {
    const title = node('th', name);
    title.scope = 'col';
    head.append(title);
  }
  for (const hunk of hunks) {
    let { old_start_line: before, new_start_line: after } = hunk;
    const { old_line_count: beforeCount, new_line_count: afterCount, lines } = hunk;
    if (![before, after, beforeCount, afterCount].every(Number.isSafeInteger)
      || before < 1 || after < 1 || beforeCount < 0 || afterCount < 0 || !Array.isArray(lines)) throw new Error('Invalid saved hunk');
    const endBefore = before + beforeCount;
    const endAfter = after + afterCount;
    const body = table.createTBody();
    const header = node('th', `@@ −${before},${beforeCount} +${after},${afterCount} @@`, 'work-diff-hunk');
    header.scope = 'rowgroup';
    header.colSpan = 5;
    body.insertRow().append(header);
    for (const { kind, text, ending } of lines) {
      if (!Object.hasOwn(changes, kind) || !Object.hasOwn(endings, ending) || typeof text !== 'string') throw new Error('Invalid saved line');
      const [symbol, label] = changes[kind];
      const row = body.insertRow();
      row.dataset.change = kind;
      const marker = node('span', symbol);
      marker.setAttribute('aria-hidden', 'true');
      const change = node('td', null, 'work-diff-marker');
      change.append(marker, node('span', label, 'sr-only'));
      const code = node('td', null, 'work-diff-text');
      code.append(node('code', text));
      row.append(node('td', kind === 'added' ? '' : before++, 'work-diff-number'),
        node('td', kind === 'removed' ? '' : after++, 'work-diff-number'), change, code,
        node('td', endings[ending], 'work-diff-ending'));
    }
    if (before !== endBefore || after !== endAfter) throw new Error('Incomplete saved hunk');
  }
  region.append(table);
  return region;
}

function fitProposalPath(path) {
  const fullPath = path.title;
  path.textContent = fullPath;
  if (path.scrollHeight <= path.clientHeight) return;

  const segments = new Intl.Segmenter().segment(fullPath);
  const starts = Array.from(segments, segment => segment.index);
  let start = 1;
  let end = starts.length;
  while (start < end) {
    const middle = Math.floor((start + end) / 2);
    path.textContent = `…${fullPath.slice(starts[middle])}`;
    if (path.scrollHeight > path.clientHeight) start = middle + 1;
    else end = middle;
  }
  path.textContent = `…${fullPath.slice(starts[start] ?? fullPath.length)}`;
}

function refreshSavedTime(time) {
  setText(time, formatTimestamp(time.dateTime));
  time.title = formatMessageTimestamp(time.dateTime)?.detail || '';
}

const operations = { edit: 'Edit file', create: 'Create file', delete: 'Delete file', rename: 'Rename file' };
const recordedDecisions = new Map([
  ['approve', 'Change approved'], ['deny', 'Change denied'], ['reassess', 'Change superseded'],
  [null, 'No decision recorded']
]);

function validRecordedReview(review) {
  const { decision, approval_group: group, approval_revision: revision } = review;
  if (review.status !== 'recorded' || !recordedDecisions.has(decision)) return false;
  if (group === undefined) return decision !== null;
  return Boolean(group && group.decision === decision
    && Number.isSafeInteger(revision) && revision > 0 && group.approval_revision === revision
    && Number.isSafeInteger(group.member_index) && Number.isSafeInteger(group.member_count)
    && group.member_count >= 2 && group.member_index >= 1 && group.member_index <= group.member_count);
}

function reviewFields(entries) {
  const fields = node('dl', null, 'proposal-review-fields');
  for (const [label, description] of entries) {
    const field = node('div');
    field.append(node('dt', label), description);
    fields.append(field);
  }
  return fields;
}

function reviewPath(value, paths) {
  if (typeof value !== 'string' || !value) throw new Error('Missing file path');
  const path = node('span', value, 'proposal-review-path');
  path.title = value;
  path.dir = 'ltr';
  path.setAttribute('aria-hidden', 'true');
  paths.push(path);
  const file = node('dd');
  file.append(path, node('span', value, 'sr-only'));
  return file;
}

function renderOperation(item, position, paths) {
  const { operation, added_lines: added, removed_lines: removed, hunks, byte_count: bytes } = item;
  if (typeof operation !== 'string' || !Object.hasOwn(operations, operation) || !Array.isArray(hunks)
    || ![added, removed].every(value => Number.isSafeInteger(value) && value >= 0)
    || (operation !== 'edit' && (!Number.isSafeInteger(bytes) || bytes < 0))) throw new Error('Invalid change');

  const rename = operation === 'rename';
  const wholeFile = operation === 'create' || operation === 'delete';
  const fields = [[rename ? 'From' : 'File', reviewPath(item.path, paths)]];
  if (rename) fields.push(['To', reviewPath(item.destination, paths)]);
  const section = node('section', null, 'proposal-operation');
  section.append(node('h3', position + operations[operation]), reviewFields(fields));
  const summary = node('p', null, 'proposal-review-totals');
  section.append(summary);
  if (wholeFile && (typeof item.has_bom !== 'boolean' || (operation === 'create' ? removed : added))) {
    throw new Error('Invalid file contents');
  }
  if (rename || (wholeFile && bytes === 0)) {
    if (added || removed || hunks.length || item.has_bom) throw new Error('Unexpected diff');
    summary.append(node('span', rename ? 'Contents unchanged' : 'Empty file'));
  } else {
    const lines = hunks.flatMap(hunk => hunk.lines);
    if ((!added && !removed) || lines.filter(line => line.kind === 'added').length !== added
      || lines.filter(line => line.kind === 'removed').length !== removed) throw new Error('Incomplete diff');
    summary.append(node('span', `${added} added`, 'proposal-review-added'),
      node('span', `${removed} removed`, 'proposal-review-removed'));
    section.append(renderWorkDiff(hunks));
  }
  if (operation !== 'edit') summary.append(node('span', bytes.toLocaleString() + (bytes === 1 ? ' byte' : ' bytes')));
  if (item.has_bom) summary.append(node('span', 'UTF-8 with BOM'));
  return section;
}

function reviewStatus(review, group) {
  if (review.status === 'recorded') {
    return [recordedDecisions.get(review.decision), 'neutral', review.decision === null
      ? 'This change was not approved or applied. This saved review is read-only.'
      : 'This is the original review. Work process shows the recorded outcome.'];
  }
  if (review.status !== 'waiting_approval') return Object.hasOwn(states, review.status) ? states[review.status] : states.unavailable;
  const message = group
    ? 'Approval applies all verified changes in order. Completed changes remain if work stops. Denial skips the group and the rest of this batch.'
    : 'Approval applies the verified change directly to the Workspace. Denial skips it and the rest of this batch.';
  const cost = 'Work may incur additional model charges.';
  return review.workspace_changed === true
    ? ['Workspace changed', 'warning', `Reassess to replace the whole proposal. ${message} ${cost}`]
    : ['Awaiting your decision', 'info', `${message} ${cost}`];
}

function renderProposal(review, memberCount, paths) {
  const group = memberCount !== undefined;
  if (group && (!Number.isSafeInteger(memberCount) || memberCount < 2 || !Array.isArray(review.operations)
    || review.operations.length !== memberCount)) throw new Error('Incomplete group');
  if (!group && review.operations !== undefined) throw new Error('Unexpected group');
  const items = group ? review.operations : [{ operation: 'edit', ...review }];
  const time = node('time');
  time.dateTime = review.created_at;
  refreshSavedTime(time);
  const saved = node('dd');
  saved.append(time);
  const entries = [['Workspace', node('dd', review.workspace_name)], ['Revision', node('dd', review.revision)], ['Saved', saved]];
  if (group) {
    const counts = Object.entries({ create: 'creation', edit: 'edit', rename: 'rename', delete: 'deletion' }).map(([kind, label]) => {
      const count = items.filter(item => item.operation === kind).length;
      return count ? `${count} ${label}${count === 1 ? '' : 's'}` : null;
    });
    entries.push(['Changes', node('dd', counts.filter(Boolean).join(' · '))]);
  }
  const fields = reviewFields(entries);

  const status = node('section', null, 'status-callout');
  const [label, tone, message] = reviewStatus(review, group);
  status.dataset.tone = tone === 'success' ? 'neutral' : tone;
  const heading = node('h3', label, 'status-callout-title');
  const icon = review.status === 'waiting_approval' && tone === 'info' ? 'shield' : tone === 'neutral' ? 'history' : undefined;
  setStatusIcon(heading, tone, icon);
  const reason = review.status === 'stale' && Object.hasOwn(staleReasons, review.reason) ? staleReasons[review.reason] : '';
  status.append(heading, node('p', reason ? `${reason} ${message}` : message, 'status-callout-message'));

  return [fields, status, ...items.map((item, index) => {
    const position = group ? { member_index: index + 1, member_count: memberCount } : review.approval_group;
    const prefix = position ? `${position.member_index} of ${position.member_count} · ` : '';
    return renderOperation(item, prefix, paths);
  })];
}

export function createWorkProposalReview() {
  const dialog = $('#work-proposal-dialog');
  const body = $('#work-proposal-body');
  const target = $('#work-proposal-content');
  const feedback = $('#work-proposal-feedback');
  const error = $('#work-proposal-error');
  const reload = $('#reload-work-proposal');
  const reloadLabel = $('#reload-work-proposal-label');
  const title = $('#work-proposal-title');
  const footer = $('#work-proposal-decisions');
  const reassess = $('#reassess-work-edit');
  const approve = $('#approve-work-edit');
  const deny = $('#deny-work-edit');
  const pathObserver = new ResizeObserver(entries => {
    for (const { target: path } of entries) {
      if (dialog.open && target.contains(path)) fitProposalPath(path);
    }
  });
  let active = null;

  async function load(reviewRequest, reloading = false) {
    active?.controller.abort();
    const controller = new AbortController();
    active = { ...reviewRequest, controller, verified: false };
    const { conversationId, runId, revision, approvalRevision, resultQuery, onInvalid } = reviewRequest;
    const pending = approvalRevision !== undefined;
    const deferOpen = Boolean(resultQuery && !reloading && !dialog.open);
    const label = pending ? 'Review changes' : resultQuery ? 'Saved change' : 'Saved proposal';
    const item = pending ? 'change review' : label.toLowerCase();
    setText(title, label);
    setText(reloadLabel, pending ? 'Reload review' : resultQuery ? 'Reload result' : 'Reload proposal');
    const close = dialog.querySelector('.dialog-close');
    close.title = `Close ${label}`;
    close.setAttribute('aria-label', close.title);
    body.setAttribute('aria-label', label);
    footer.hidden = !pending;
    reassess.hidden = true;
    reassess.disabled = approve.disabled = deny.disabled = true;
    pathObserver.disconnect();
    if (!reloading) {
      feedback.hidden = true;
      if (deferOpen) target.replaceChildren();
      else {
        const loading = node('p', `Loading ${item}…`);
        setStatusIcon(loading, 'running');
        target.replaceChildren(loading);
        if (!dialog.open) dialog.showModal();
        body.scrollTop = 0;
      }
    }
    setRefreshBusy(reload, reloading);
    body.setAttribute('aria-busy', 'true');
    const base = `/api/conversations/${encodeURIComponent(conversationId)}/work-runs/${encodeURIComponent(runId)}`;
    const url = resultQuery ? `${base}/evidence?${resultQuery}`
      : pending ? `${base}/change-review?approval_revision=${approvalRevision}&proposal_revision=${revision}`
        : `${base}/proposal?revision=${revision}`;
    let failure = `Could not load the ${item}.`;
    const paths = [];
    try {
      const signal = deferOpen ? AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]) : controller.signal;
      const response = await fetch(url, { signal });
      if (!response.ok) {
        if (pending && [404, 409].includes(response.status)) {
          failure = 'This change review is no longer available. Close it to see the current work status.';
          if (active?.controller === controller && dialog.open) onInvalid?.();
        } else if (response.status === 404) failure = resultQuery ? 'The saved change is unavailable.' : 'This saved proposal revision is no longer available.';
        else if (response.status === 409) failure = `The ${item} could not be verified.`;
        throw new Error(failure);
      }
      failure = `The ${item} could not be verified.`;
      const data = await response.json();
      const review = resultQuery ? data.edit_review : data;
      if (active?.controller !== controller || (!deferOpen && !dialog.open)) return;
      if (review?.run_id !== runId
        || (!resultQuery && review.revision !== revision)
        || (resultQuery && !validRecordedReview(review))
        || (!resultQuery && review.approval_group !== undefined)
        || (pending && (review.approval_revision !== approvalRevision || review.status !== 'waiting_approval'))) {
        throw new Error(failure);
      }
      target.replaceChildren(...renderProposal(review, reviewRequest.memberCount, paths));
      feedback.hidden = true;
      active.verified = pending;
      reassess.hidden = !pending || review.workspace_changed !== true;
      reassess.disabled = reassess.hidden;
      approve.disabled = deny.disabled = !pending;
      if (reloading && [reload, document.body].includes(document.activeElement)) close.focus();
    } catch {
      if (active?.controller !== controller || (!deferOpen && !dialog.open)) return;
      target.replaceChildren();
      feedback.hidden = false;
      setStatusMessage(error, failure, 'error');
    } finally {
      if (active?.controller === controller) {
        setRefreshBusy(reload, false);
        body.setAttribute('aria-busy', 'false');
        if (deferOpen) {
          if ($('dialog:modal')) {
            target.replaceChildren();
            active = null;
          } else {
            dialog.showModal();
            body.scrollTop = 0;
          }
        }
        if (active && dialog.open && feedback.hidden) {
          for (const path of paths) {
            fitProposalPath(path);
            pathObserver.observe(path);
          }
        }
      }
    }
  }

  function open(conversationId, runId, revision, opener) {
    return load({ conversationId, runId, revision, opener });
  }

  function openPending({ conversationId, run }, opener, onDecision, onInvalid) {
    const { approval_revision: approvalRevision, proposal_revision: revision, member_count: memberCount } = run.pending_change_review;
    return load({ conversationId, runId: run.id, approvalRevision, revision, memberCount, opener, onDecision, onInvalid });
  }

  function openRecorded(conversationId, runId, resultQuery, opener) {
    return load({ conversationId, runId, resultQuery, opener });
  }

  async function decide(decision) {
    const review = active;
    if (!dialog.open || !review?.verified) return;
    if (decision === 'reassess' && (reassess.hidden || reassess.disabled)) return;
    review.verified = false;
    reassess.disabled = approve.disabled = deny.disabled = true;
    try {
      if (decision === 'reassess') {
        const confirmed = await showActionDialog({
          title: 'Reassess changes?',
          description: 'Helios will skip all listed changes and the remaining actions in this batch, then ask the model to reconsider. Additional charges may apply. Any new changes will need your approval.',
          confirmLabel: 'Reassess', signal: review.controller.signal
        });
        if (active !== review || !dialog.open) return;
        if (!confirmed) {
          review.verified = true;
          reassess.disabled = approve.disabled = deny.disabled = false;
          reassess.focus();
          return;
        }
      }
      const accepted = await review.onDecision(decision, () => {
        if (active !== review || !dialog.open) return;
        review.submitted = true;
        dialog.close();
      });
      if (accepted === false && active === review && dialog.open) {
        feedback.hidden = false;
        setStatusMessage(error, 'The pending review changed. Close this review to see the current work status.', 'warning');
        review.onInvalid?.();
      }
    } catch {
      if (active !== review || !dialog.open || review.submitted) return;
      feedback.hidden = false;
      setStatusMessage(error, 'Could not submit the decision. Reload the review before trying again.', 'error');
      reload.focus();
    }
  }

  function selectConversation(conversationId) {
    if (!active || active.conversationId === conversationId) return;
    active.controller.abort();
    active = null;
    if (dialog.open) dialog.close();
  }

  reload.onclick = () => {
    if (!active || !dialog.open || reload.disabled) return;
    return load(active, true);
  };
  reassess.onclick = () => decide('reassess');
  approve.onclick = () => decide('approve');
  deny.onclick = () => decide('deny');
  document.addEventListener('timezone-change', () => {
    const time = target.querySelector('time');
    if (time) refreshSavedTime(time);
  });
  document.fonts?.addEventListener('loadingdone', () => {
    if (dialog.open) target.querySelectorAll('.proposal-review-path').forEach(fitProposalPath);
  });
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    const opener = active?.submitted ? null : active?.opener;
    active?.controller.abort();
    active = null;
    pathObserver.disconnect();
    target.replaceChildren();
    feedback.hidden = true;
    footer.hidden = true;
    body.removeAttribute('aria-busy');
    if (opener?.isConnected) opener.focus({ preventScroll: true });
  });
  return { open, openPending, openRecorded, selectConversation };
}
