/* Open a run's exact saved proposal revision and render its diff as inert text. */

import { $, setRefreshBusy, setStatusIcon, setStatusMessage, setText } from './ui.js';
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

function renderProposal(review) {
  const fields = node('dl', null, 'proposal-review-fields');
  const path = node('span', review.path, 'proposal-review-path');
  path.title = review.path;
  path.dir = 'ltr';
  path.setAttribute('aria-hidden', 'true');
  const file = node('dd');
  file.append(path, node('span', review.path, 'sr-only'));
  const time = node('time');
  time.dateTime = review.created_at;
  refreshSavedTime(time);
  const saved = node('dd');
  saved.append(time);
  for (const [label, description] of [['Workspace', node('dd', review.workspace_name)], ['File', file],
    ['Revision', node('dd', review.revision)], ['Saved', saved]]) {
    const field = node('div');
    field.append(node('dt', label), description);
    fields.append(field);
  }

  const status = node('section', null, 'status-callout');
  const [label, tone, message] = Object.hasOwn(states, review.status) ? states[review.status] : states.unavailable;
  status.dataset.tone = tone === 'warning' ? 'warning' : 'neutral';
  const heading = node('h3', label, 'status-callout-title');
  setStatusIcon(heading, tone, tone === 'neutral' ? 'history' : undefined);
  const reason = review.status === 'stale' && Object.hasOwn(staleReasons, review.reason) ? staleReasons[review.reason] : '';
  status.append(heading, node('p', reason ? `${reason} ${message}` : message, 'status-callout-message'));

  const summary = node('p', null, 'proposal-review-totals');
  summary.append(node('span', `${review.added_lines} added`, 'proposal-review-added'),
    node('span', `${review.removed_lines} removed`, 'proposal-review-removed'));
  return [fields, status, summary, renderWorkDiff(review.hunks)];
}

export function createWorkProposalReview() {
  const dialog = $('#work-proposal-dialog');
  const body = $('#work-proposal-body');
  const target = $('#work-proposal-content');
  const feedback = $('#work-proposal-feedback');
  const error = $('#work-proposal-error');
  const reload = $('#reload-work-proposal');
  const pathObserver = new ResizeObserver(([{ target: path }]) => {
    if (dialog.open && target.contains(path)) fitProposalPath(path);
  });
  let active = null;

  async function open(conversationId, runId, revision, opener, reloading = false) {
    active?.controller.abort();
    const controller = new AbortController();
    active = { conversationId, runId, revision, controller, opener };
    pathObserver.disconnect();
    if (!reloading) {
      feedback.hidden = true;
      const loading = node('p', 'Loading saved proposal…');
      setStatusIcon(loading, 'running');
      target.replaceChildren(loading);
      if (!dialog.open) dialog.showModal();
      body.scrollTop = 0;
    }
    setRefreshBusy(reload, reloading);
    body.setAttribute('aria-busy', 'true');
    const url = `/api/conversations/${encodeURIComponent(conversationId)}/work-runs/${encodeURIComponent(runId)}/proposal?revision=${revision}`;
    let failure = 'Could not load the saved proposal.';
    try {
      const response = await fetch(url, { signal: controller.signal });
      if (!response.ok) {
        if (response.status === 404) failure = 'This saved proposal revision is no longer available.';
        if (response.status === 409) failure = 'The saved proposal could not be verified.';
        throw new Error(failure);
      }
      failure = 'The saved proposal could not be verified.';
      const review = await response.json();
      if (active?.controller !== controller || !dialog.open) return;
      if (review.run_id !== runId || review.revision !== revision || typeof review.path !== 'string'
        || ![review.added_lines, review.removed_lines].every(value => Number.isSafeInteger(value) && value >= 0)) {
        throw new Error(failure);
      }
      target.replaceChildren(...renderProposal(review));
      feedback.hidden = true;
      const path = target.querySelector('.proposal-review-path');
      fitProposalPath(path);
      pathObserver.observe(path);
      if (reloading && [reload, document.body].includes(document.activeElement)) dialog.querySelector('.dialog-close').focus();
    } catch {
      if (active?.controller !== controller || !dialog.open) return;
      target.replaceChildren();
      feedback.hidden = false;
      setStatusMessage(error, failure, 'error');
    } finally {
      if (active?.controller === controller) {
        setRefreshBusy(reload, false);
        body.setAttribute('aria-busy', 'false');
      }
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
    const { conversationId, runId, revision, opener } = active;
    return open(conversationId, runId, revision, opener, true);
  };
  document.addEventListener('timezone-change', () => {
    const time = target.querySelector('time');
    if (time) refreshSavedTime(time);
  });
  document.fonts?.addEventListener('loadingdone', () => {
    const path = target.querySelector('.proposal-review-path');
    if (dialog.open && path) fitProposalPath(path);
  });
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    const opener = active?.opener;
    active?.controller.abort();
    active = null;
    pathObserver.disconnect();
    target.replaceChildren();
    feedback.hidden = true;
    body.removeAttribute('aria-busy');
    if (opener?.isConnected) opener.focus({ preventScroll: true });
  });
  return { open, selectConversation };
}
