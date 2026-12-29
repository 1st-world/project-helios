/* Manage Work tool selection and display live and saved runs. Page run activity and open recorded tool results. */

import { $, refreshIcons, setRefreshBusy, setStatusIcon, setStatusMessage, toast } from './ui.js';
import { showActionDialog } from './dialogs.js';
import { renderExplorationEvidence } from './work-explore-evidence.js';
import { createDisclosure } from './disclosure.js';
import { modelCallMetadata, workRunMetadata } from './response-usage.js';
import { createResponseFooter } from './response-footer.js';
import { createResponseProgress, memoryWaitingLabel, workProgressLabel } from './response-progress.js';
import { createReasoningSummary, renderReasoningText } from './reasoning-summary.js';
import { describeWorkRun, workStepStatus, writeRecoveryNeeded, writeResultLabel, WORK_ACTION_LABELS } from './work-run-status.js';

const toolLabels = {
  helios_project_list_files: 'List files',
  helios_project_search_filename: 'Search filenames',
  helios_project_search_text: 'Search text',
  helios_project_read_file: 'Read file',
  helios_project_edit_file: 'Edit file',
  helios_project_create_file: 'Create file',
  helios_project_rename_file: 'Rename file',
  helios_project_delete_file: 'Delete file'
};
const toolIcons = {
  helios_project_list_files: 'folder',
  helios_project_search_filename: 'file-search',
  helios_project_search_text: 'search',
  helios_project_read_file: 'file-text',
  helios_project_edit_file: 'pencil',
  helios_project_create_file: 'file-plus',
  helios_project_rename_file: 'file-pen-line',
  helios_project_delete_file: 'file-minus'
};
const activeStates = new Set(['preparing', 'model', 'tools', 'ready']);
const dormantStates = new Set(['paused', 'waiting_approval']);
const mutatingActions = new Set(['approve-read', 'deny-read', 'resume-run', 'stop-run', 'prepare-request']);
const workScopeLabels = new Map([['workspace', 'Current workspace'], ['working_copy', 'Working copy only']]);

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function approvalRevision(run) {
  if (run?.status !== 'waiting_approval') return undefined;
  return run.pending_change_review?.approval_revision ?? run.pending_approval?.revision;
}

function approvalFields(run, previous) {
  const waiting = run?.status === 'waiting_approval' ? run : {};
  const { pending_approval, pending_change_review } = waiting;
  const revision = pending_approval?.revision;
  let action;
  if (!pending_change_review && Number.isSafeInteger(revision) && revision > 0) {
    action = Object.hasOwn(waiting, 'action') ? waiting.action
      : waiting.id === previous?.id && revision === approvalRevision(previous) ? previous.action : undefined;
  }
  return { pending_approval, pending_change_review, action };
}

export function createWorkRuns({
  getWorkspace, chooseWorkspace, getLimits = () => ({}), getReadApproval = () => 'automatic',
  getWorkspaceChangePolicy = () => 'refresh_evidence', proposalReview, writeRecovery,
  onAction = () => {}, renderContent = render => render(), onPausedChange = () => {},
  onApprovalChange = () => {}, onSelectionChange = () => {}
}) {
  const tools = $('#work-tools');
  const switches = new Map([...tools.querySelectorAll('input[data-work-tool]')].map(input => {
    const description = document.getElementById(input.getAttribute('aria-describedby'));
    return [input.dataset.workTool, { input, description, hint: description?.textContent,
      label: document.getElementById(input.getAttribute('aria-labelledby'))?.textContent }];
  }));
  const toolSettings = $('#work-tools-settings');
  const evidence = $('#exploration-evidence-dialog');
  const evidenceBody = $('#exploration-evidence-body');
  const evidenceFeedback = $('#exploration-evidence-feedback');
  const evidenceError = $('#exploration-evidence-error');
  const evidenceReload = $('#reload-exploration-evidence');
  const region = node('section', null, 'exploration-history exploration-records');
  region.setAttribute('aria-label', 'Work history');
  const otherRunsDetails = node('details', null, 'exploration-history-disclosure');
  const otherRunsSummary = node('summary', null, 'exploration-history-summary');
  const historyHeading = node('span', 'Other runs', 'exploration-history-title');
  const historyCount = node('span', '', 'exploration-history-count');
  const historyChevron = node('i', null, 'exploration-history-chevron');
  historyChevron.setAttribute('data-lucide', 'chevron-down');
  historyChevron.setAttribute('aria-hidden', 'true');
  otherRunsSummary.append(historyHeading, historyCount, historyChevron);
  const otherRunsBody = node('div', null, 'exploration-history-body');
  const historyHint = node('p', 'These saved attempts have no matching question or answer in the current conversation.', 'exploration-history-hint');
  const otherRunsList = node('div', null, 'exploration-history-list');
  otherRunsBody.append(historyHint, otherRunsList);
  otherRunsDetails.append(otherRunsSummary, otherRunsBody);
  let otherRunsDisclosure = null;
  const cards = new Map();
  let messageTargets = [];
  let renderAnchor = null;
  let focusedControl = null;
  let conversationId = null;
  let generation = 0;
  let busy = false;
  let composerLocked = false;
  let pageLoading = false;
  let approvalRefreshPending = false;
  let nextBefore = null;
  let historyController = null;
  let evidenceController = null;
  let evidenceOpener = null;
  let evidenceDisclosures = [];
  let historyVisibility = true;
  let refreshTimer = null;
  let historyError = null;
  let historyMore = null;
  let historyRetry = null;
  let historyPaged = false;
  let runStateRevision = 0;
  let savedChoice = { enabled: [], revision: 0 };
  let choiceScope = null;
  let pendingChoice = null;

  function updateChoice() {
    const enabled = savedChoice.enabled;
    const inherited = new Map((savedChoice.effective || []).filter(tool => tool.required_by?.length)
      .map(tool => [tool.id, tool]));
    let count = 0;
    for (const [id, control] of switches) {
      const { input, description, hint } = control;
      const included = inherited.get(id);
      input.checked = enabled.includes(id) || Boolean(included);
      input.disabled = composerLocked || busy || !getWorkspace().sessionId || Boolean(included);
      input.setAttribute('aria-disabled', String(input.disabled || pendingChoice !== null));
      if (description) {
        if (included) {
          const parents = included.required_by.map(parent => switches.get(parent)?.label || parent);
          const scope = workScopeLabels.get(included.scope);
          description.textContent = `Included by ${parents.join(', ')}${scope ? ` · ${scope}` : ''}`;
        } else {
          description.textContent = hint;
        }
      }
      if (input.checked) count++;
    }
    const badge = $('#work-tools-count');
    badge.textContent = String(count);
    badge.hidden = count === 0;
    $('#work-tools-trigger').setAttribute('aria-label', count
      ? `Work tools: ${count} ${count === 1 ? 'tool' : 'tools'} enabled` : 'Work tools: no tools enabled');
    tools.classList.toggle('tools-selected', count > 0);
    cards.forEach(updateActionControls);
  }

  function actionDisabled(card, action) {
    return busy || Boolean(card.pendingMutation || card.pendingActions?.has(action));
  }

  function updateActionControls(card) {
    card.controls?.forEach(control => { control.disabled = actionDisabled(card, control.dataset.workAction); });
  }

  function workScope() {
    const { sessionId, revision } = getWorkspace();
    return sessionId ? `${sessionId}:${revision}` : null;
  }

  function restoreSelection(data) {
    const previousScope = choiceScope;
    const previous = savedChoice;
    const scope = workScope();
    if (scope !== choiceScope) {
      choiceScope = scope;
      pendingChoice = null;
      savedChoice = { enabled: [], revision: 0 };
    }
    if (Number.isSafeInteger(data?.revision) && data.revision >= savedChoice.revision && Array.isArray(data.enabled)) {
      const effective = data.effective === undefined && data.revision === savedChoice.revision
        ? savedChoice.effective : data.effective;
      savedChoice = { ...data, effective };
    }
    updateChoice();
    if (choiceScope !== previousScope || savedChoice.revision !== previous.revision) onSelectionChange();
  }

  async function selection() {
    while (pendingChoice) {
      if (!await pendingChoice.task) throw new Error('Could not confirm the Work tools selection. Review it before sending.');
    }
    const selected = { work_tools: [...savedChoice.enabled], expected_work_tools_revision: savedChoice.revision };
    if (!savedChoice.enabled.some(id => id === 'explore_project' || id === 'edit_project_files')) {
      return selected;
    }
    const workspace = getWorkspace();
    if (!workspace.root || workspace.revision == null || !workspace.sessionId) throw new Error('Choose a Workspace to use project tools.');
    const goals = getLimits();
    if (Object.keys(goals).length) selected.exploration_limits = goals;
    if (getReadApproval() === 'ask') selected.project_read_approval = 'ask';
    selected.workspace_change_policy = getWorkspaceChangePolicy();
    return selected;
  }

  async function saveSelection(id, checked, isCurrent = () => true) {
    const initialScope = workScope();
    while (pendingChoice) {
      if (pendingChoice.id === id && pendingChoice.checked === checked) return pendingChoice.task;
      const previous = pendingChoice;
      const ok = await previous.task;
      if (!ok || workScope() !== initialScope || !isCurrent()) return false;
    }
    if (checked && id === 'explore_project' && savedChoice.enabled.includes('edit_project_files')) return true;
    if (checked === savedChoice.enabled.includes(id)) return true;
    const enabled = checked ? [...savedChoice.enabled, id] : savedChoice.enabled.filter(tool => tool !== id);
    const workspace = getWorkspace();
    const scope = workScope();
    const expectedRevision = savedChoice.revision;
    const pending = { id, checked, task: null };
    pendingChoice = pending;
    pending.task = Promise.resolve().then(async () => {
      try {
        if (pendingChoice !== pending || workScope() !== scope) return false;
        const response = await fetch('/api/work-tools/selection', {
          method: 'PUT', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            conversation_id: workspace.conversationId,
            workspace_revision: workspace.revision,
            workspace_session_id: workspace.sessionId,
            enabled, expected_revision: expectedRevision, include_effective: true
          })
        });
        const data = await response.json().catch(() => null);
        if (pendingChoice !== pending || workScope() !== scope) return false;
        if (!response.ok || !data) {
          if (data?.detail?.work_tools) {
            restoreSelection({ ...data.detail.work_tools, effective: data.detail.effective_work_tools });
          }
          throw new Error(data?.detail?.message || 'Could not save Work tools.');
        }
        restoreSelection(data);
        return true;
      } catch (error) {
        if (pendingChoice === pending) toast(error.message || 'Could not save Work tools.', 'error');
        return false;
      } finally {
        if (pendingChoice === pending) {
          pendingChoice = null;
          updateChoice();
        }
      }
    });
    updateChoice();
    return pending.task;
  }

  function describeSelection() {
    if (pendingChoice) return 'Work tools are being saved. This response will use the confirmed selection.';
    const selected = [...switches.values()]
      .filter(({ input }) => input.checked)
      .map(({ input, label }) => label?.trim() || input.dataset.workTool);
    if (!selected.length) return 'Work tools are off for this response.';
    if (selected.length === 1) return `${selected[0]} is selected for this response.`;
    const summary = selected.length === 2
      ? `${selected[0]} and ${selected[1]}`
      : `${selected.slice(0, -1).join(', ')}, and ${selected.at(-1)}`;
    return `${summary} are selected for this response.`;
  }

  async function json(url, signal, label = 'Saved work') {
    const response = await fetch(url, { signal });
    if (!response.ok) throw new Error(`${label} could not be loaded (HTTP ${response.status}).`);
    return response.json();
  }

  function base(id = conversationId) {
    return `/api/conversations/${encodeURIComponent(id)}/work-runs`;
  }

  function button(label, action) {
    const control = node('button', label, 'quiet-btn');
    control.type = 'button';
    control.onclick = action;
    return control;
  }

  function workProcessButton(label, iconName, action) {
    const control = button(null, async () => {
      if (control.disabled) return;
      setRefreshBusy(control, true);
      try {
        await action(control);
      } finally {
        setRefreshBusy(control, false);
      }
    });
    control.classList.add('action-with-progress');
    for (const name of [iconName, 'loader-circle']) {
      const icon = node('i');
      icon.dataset.lucide = name;
      icon.setAttribute('aria-hidden', 'true');
      control.append(icon);
    }
    control.append(node('span', label));
    refreshIcons(control);
    return control;
  }

  function attach() {
    if (!region.isConnected) $('#chat').append(region);
  }

  function renderHistoryUpdate(render, paginating) {
    if (paginating) render();
    else renderContent(render, { bottomThreshold: 1 });
  }

  function linkedMessage(card) {
    const answers = messageTargets.filter(message => message.role === 'assistant' && message.run_id === card.run.id);
    if (answers.length > 1) return null;
    if (answers.length === 1 && answers[0].element.isConnected) {
      const source = messageTargets.find(message => message.index === answers[0].index - 1 && message.role === 'user');
      if (source) card.sourceIdentity = { index: source.index, created_at: source.created_at, content: source.content };
      return answers[0].element;
    }
    const live = card.targets;
    if (card.run.adopted && live?.assistant?.isConnected) return live.assistant;
    if (live?.user?.isConnected) return live.user;
    const index = card.run.message_link?.user_index;
    const source = messageTargets.find(message => message.index === index && message.role === 'user');
    if (!source?.element.isConnected) return null;
    // A new question can reuse the same index after rewind.
    if (card.sourceIdentity && (card.sourceIdentity.index !== source.index
        || card.sourceIdentity.created_at !== source.created_at || card.sourceIdentity.content !== source.content)) return null;
    card.sourceIdentity = { index: source.index, created_at: source.created_at, content: source.content };
    return source.element;
  }

  function resultAnchor(card, question) {
    const source = messageTargets.find(message => message.element === question);
    const answer = source && messageTargets.find(message => message.role === 'assistant' && message.index === source.index + 1);
    if (!answer?.element.isConnected) return question;
    const started = Date.parse(card.run.started_at);
    const saved = Date.parse(answer.created_at);
    return started >= saved || (!Number.isFinite(started - saved) && card.run.kind === 'regeneration') ? answer.element : question;
  }

  function placeCards() {
    const positions = new Map();
    let unmatchedCount = 0;
    const ordered = [...cards.values()].sort((left, right) =>
      (Date.parse(left.run.started_at) || Infinity) - (Date.parse(right.run.started_at) || Infinity));
    for (const card of ordered) {
      const message = linkedMessage(card);
      let destination;
      const answering = card.showingAnswer && card.targets?.assistant?.isConnected;
      const ordinary = !card.presentingWork && activeStates.has(card.run.status) && card.targets?.assistant?.isConnected;
      if (card.hasAnswer && message || answering || ordinary) {
        destination = (answering || ordinary ? card.targets.assistant : message).querySelector('.message-body');
        if (ordinary) card.targets.assistant.hidden = false;
      } else {
        if (card.targets?.assistant && activeStates.has(card.run.status)) card.targets.assistant.hidden = true;
        ensureResult(card);
        destination = card.result.querySelector('.message-body');
        if (message) {
          const anchor = resultAnchor(card, message);
          const previous = positions.get(anchor) || anchor;
          if (previous.nextSibling !== card.result) $('#chat').insertBefore(card.result, previous.nextSibling);
          positions.set(anchor, card.result);
        } else {
          unmatchedCount++;
          if (card.result.parentElement !== otherRunsList) otherRunsList.append(card.result);
        }
      }
      if (card.details.parentElement !== destination) {
        const focused = document.activeElement;
        const hadFocus = focused && (card.details.contains(focused) || card.result?.contains(focused));
        destination.insertBefore(card.details, destination.firstChild);
        if (hadFocus) focused.focus({ preventScroll: true });
      }
      placeProposalReview(card, destination);
      if (card.progressView && !card.presentingWork && card.details.hidden) {
        card.summaryView.setProgress(null);
        const footer = [...destination.children].find(element => element.classList.contains('message-footer')) || null;
        destination.insertBefore(card.progressView.el, footer);
      }
      if (card.hasAnswer && card.result) {
        card.resultMetadata.destroy();
        card.result.remove();
        card.result = null;
        card.resultMetadata = null;
        card.outcomeHost = null;
      } else if (card.result) card.result.hidden = Boolean(answering || ordinary);
    }
    if (unmatchedCount) {
      historyCount.textContent = String(unmatchedCount);
      attach();
      if (!otherRunsDetails.isConnected) {
        region.append(otherRunsDetails);
        otherRunsDisclosure ||= createDisclosure(otherRunsDetails, otherRunsBody);
        refreshIcons(otherRunsSummary);
      }
    } else {
      otherRunsDisclosure?.finish(false);
      otherRunsDetails.remove();
      attach();
    }
  }

  function placeProposalReview(card, destination) {
    const revision = card.run.proposal_revision;
    if (!proposalReview || card.run.status !== 'completed' || !Number.isSafeInteger(revision) || revision < 1) {
      card.proposalButton?.remove();
      return;
    }
    card.proposalButton ||= workProcessButton('Review proposal', 'file-diff', control => {
      if (!control.isConnected || cards.get(card.run.id) !== card || !conversationId) return;
      return proposalReview.open(conversationId, card.run.id, card.run.proposal_revision, control);
    });
    card.proposalButton.setAttribute('aria-haspopup', 'dialog');
    card.proposalButton.setAttribute('aria-controls', 'work-proposal-dialog');
    card.proposalButton.classList.add('work-proposal-trigger');
    if (card.proposalButton.parentElement !== destination) {
      const footer = [...destination.children].find(element => element.classList.contains('message-footer')) || null;
      destination.insertBefore(card.proposalButton, footer);
    }
  }

  function ensureResult(card) {
    if (card.result) return;
    card.result = node('article', null, 'message work-result');
    card.result.dataset.runId = card.run.id;
    card.result.setAttribute('aria-label', 'App work result');
    const avatar = node('div', null, 'avatar');
    const icon = node('i');
    icon.setAttribute('data-lucide', 'workflow');
    icon.setAttribute('aria-hidden', 'true');
    avatar.append(icon);
    const body = node('div', null, 'message-body');
    card.outcomeHost = node('section', null, 'exploration-result exploration-records');
    const footer = node('div', null, 'message-footer');
    body.append(card.outcomeHost, footer);
    card.result.append(avatar, body);
    card.resultMetadata = createResponseFooter(footer, { timeLabel: 'Run started', onResize() { renderContent(() => {}); } });
    card.resultMetadata.update(workRunMetadata(card.run));
    card.resultMetadata.setUsageVisibility(historyVisibility);
    refreshIcons(card.result);
  }

  function sourceMessage(card) {
    const owner = linkedMessage(card);
    const target = messageTargets.find(message => message.element === owner);
    if (!target) return null;
    return target.role === 'user' ? target : messageTargets.find(message => message.role === 'user' && message.index === target.index - 1) || null;
  }

  function renderApprovalDetails(run) {
    const { name, arguments: args = {} } = run.action;
    const details = node('dl', null, 'work-approval-details');
    const add = (label, value) => {
      if (value == null || value === '') return;
      const item = node('div');
      item.append(node('dt', label), node('dd', value));
      details.append(item);
    };
    add('Action', toolLabels[name]);
    add('Workspace', run.workspace_name);
    add('Target', args.path && args.path !== '.' ? args.path : 'Workspace root');
    if (name === 'helios_project_read_file') {
      const start = args.start_line ?? 1;
      const count = args.line_count ?? 200;
      add('Requested lines', `${start}–${start + count - 1}`);
    }
    add('Search text', args.query);
    if (args.filename) {
      add('Filenames', [args.filename, ...(args.alternatives || [])].join('\n'));
      add('Match', args.match || 'exact');
    }
    if (name !== 'helios_project_read_file') add('Page size', args.page_size ?? (name === 'helios_project_list_files' ? 100 : 20));
    return details;
  }

  function renderOutcome(card) {
    card.hasAnswer = card.run.adopted === true && linkedMessage(card)?.classList.contains('assistant');
    const outcome = describeWorkRun({ ...card.run, adopted: card.hasAnswer });
    card.details.dataset.tone = outcome.tone;
    if (!activeStates.has(card.run.status)) {
      card.summaryView?.setProgress(null);
      card.progressView?.destroy();
      card.progressView = null;
      for (const step of card.stepData.values()) {
        if (step.status === 'in_progress') updateStep(card, { ...step, status: 'interrupted' });
      }
    }
    if (card.hasAnswer) {
      card.outcome?.remove();
      card.outcome = null;
      card.outcomeSignature = null;
      card.controls = [];
      return;
    }
    if (activeStates.has(card.run.status)) {
      card.outcome?.remove();
      card.outcome = null;
      card.outcomeSignature = null;
      card.controls = [];
      card.progressView ||= createResponseProgress({ startedAt: card.targets?.startedAt ?? card.run.started_at,
        label: card.run.cancellationRequested ? 'stopping' : card.run.pauseRequested || card.run.pause_requested ? 'pausing' : card.phase || 'Preparing request' });
      card.progressView.update(card.run.cancellationRequested ? 'stopping' : card.run.pauseRequested || card.run.pause_requested ? 'pausing' : card.phase || 'Preparing request');
      card.summaryView.setProgress(card.details.hidden ? null : card.progressView);
      if (card.result) {
        card.resultMetadata.update(workRunMetadata(card.run));
        card.resultMetadata.setUsageVisibility(historyVisibility);
      }
      return;
    }
    ensureResult(card);
    card.result.dataset.tone = outcome.tone;
    card.resultMetadata.update(workRunMetadata(card.run));
    card.resultMetadata.setUsageVisibility(historyVisibility);
    const source = sourceMessage(card);
    const actions = outcome.actions.filter(action => (!['prepare-request', 'resume-run'].includes(action) || source)
      && (action !== 'review-edit' || proposalReview));
    const waiting = card.run.status === 'waiting_approval';
    const signature = JSON.stringify([outcome, card.phase, actions, source?.index, source?.created_at, source?.content,
      waiting && card.run.pending_approval?.revision, waiting && card.run.action, waiting && card.run.pending_change_review]);
    if (signature === card.outcomeSignature) return;
    const section = card.outcome || node('section', null, 'exploration-run-outcome status-callout');
    const focusedAction = section.contains(document.activeElement) && document.activeElement.dataset.workAction;
    section.dataset.tone = outcome.tone;
    const heading = node('h4', card.phase || outcome.label, 'status-callout-title');
    setStatusIcon(heading, outcome.iconTone ?? outcome.tone, outcome.icon);
    section.replaceChildren(node('p', waiting ? 'Work tools' : 'App work result', 'exploration-outcome-source status-callout-source'), heading,
      node('p', outcome.message || 'Work is in progress. A final answer has not been saved yet.', 'status-callout-message'));
    if (waiting && card.run.action) section.append(renderApprovalDetails(card.run));
    if (outcome.details.length) section.append(node('p', outcome.details.join('\n'), 'exploration-outcome-details status-callout-details'));
    const controls = node('div', null, 'exploration-outcome-actions status-callout-actions');
    card.controls = actions.map(action => {
      const control = button(WORK_ACTION_LABELS[action], async () => {
        if (actionDisabled(card, action) || !card.result?.isConnected || cards.get(card.run.id) !== card) return;
        const currentSource = sourceMessage(card);
        if (['prepare-request', 'resume-run'].includes(action) && !currentSource) return;
        card.pendingActions ||= new Set();
        card.pendingActions.add(action);
        const mutates = mutatingActions.has(action);
        if (mutates) card.pendingMutation = true;
        updateActionControls(card);
        try {
          const context = { conversationId, run: card.run, source: currentSource };
          if (action === 'review-edit') {
            control.setAttribute('aria-busy', 'true');
            try {
              await proposalReview.openPending(context, control, (decision, onStart) =>
                onAction('decide-edit', { ...context, decision, onStart }), () => loadPage());
            } finally {
              control.setAttribute('aria-busy', 'false');
            }
          } else if (action === 'work-settings') {
            await onAction(action, { ...context, returnFocus: control });
          } else await onAction(action, context);
        }
        catch { if (cards.get(card.run.id) === card) toast('Unable to open this action. Please try again.', 'error'); }
        finally {
          card.pendingActions.delete(action);
          if (mutates) card.pendingMutation = false;
          updateActionControls(card);
        }
      });
      control.dataset.workAction = action;
      if (action === 'review-edit') {
        control.classList.add('action-with-progress');
        control.setAttribute('aria-haspopup', 'dialog');
        control.setAttribute('aria-controls', 'work-proposal-dialog');
        control.textContent = '';
        for (const name of ['file-diff', 'loader-circle']) {
          const icon = node('i');
          icon.dataset.lucide = name;
          icon.setAttribute('aria-hidden', 'true');
          control.append(icon);
        }
        control.append(node('span', WORK_ACTION_LABELS[action]));
        refreshIcons(control);
      }
      control.disabled = actionDisabled(card, action);
      controls.append(control);
      return control;
    });
    if (card.controls.length) section.append(controls);
    if (!source && outcome.actions.includes('prepare-request')) {
      section.append(node('p', 'The original question cannot be verified in this conversation branch. Start a new request from the composer.', 'exploration-outcome-note status-callout-details'));
    }
    card.outcome = section;
    card.outcomeSignature = signature;
    if (section.parentElement !== card.outcomeHost) card.outcomeHost.append(section);
    if (focusedAction) card.controls.find(control => control.dataset.workAction === focusedAction)?.focus({ preventScroll: true });
  }

  function updateCard(card) {
    const hadTools = card.presentingWork;
    card.hasTools ||= card.run.has_tool_activity === true || (card.run.has_tool_activity == null && !card.live);
    const process = card.hasTools || card.run.has_approval_activity || card.run.status === 'waiting_approval' || card.run.execution_segments?.length > 1;
    card.summaryView.setWork(process);
    card.steps.hidden = !process;
    if (!process) {
      const saved = messageTargets.find(message => message.role === 'assistant' && message.run_id === card.run.id);
      const parts = !card.live && saved ? saved.reasoning_summary || []
        : card.stepData.size ? [...card.stepData.values()].flatMap(step => step.reasoning_summary || []) : [];
      card.summaryView.update(parts);
    } else if (!hadTools) card.summaryView.update([]);
    card.presentingWork = process;
    renderOutcome(card);
    orderSteps(card);
  }

  function loadVisibleActivity(card) {
    const needsSummary = !card.presentingWork && !card.live && !card.hasAnswer;
    if (!card.loading && !card.loaded && (card.presentingWork && card.details.open || needsSummary)) loadActivity(card);
  }

  function orderSteps(card) {
    if (!card.stepsDirty) return;
    card.stepsDirty = false;
    const ordered = [...card.stepViews.values()].sort((left, right) =>
      (left.position ?? Infinity) - (right.position ?? Infinity));
    const groups = [];
    const byStatus = new Map();
    let previous;
    for (const view of ordered) {
      const { step, position } = view;
      const sameTool = step.kind === 'tool' && step.name && step.response_id && previous?.step.kind === 'tool'
        && step.name === previous.step.name && step.response_id === previous.step.response_id
        && step.segment_id === previous.step.segment_id
        && (position == null || previous.position == null || position === previous.position + 1);
      // Anchor each status at its first call within the consecutive tool steps.
      if (!sameTool) byStatus.clear();
      const status = step.approval_outcome || step.status;
      if (!byStatus.has(status)) {
        const group = [];
        byStatus.set(status, group);
        groups.push(group);
      }
      byStatus.get(status).push(view);
      previous = view;
    }

    const focused = document.activeElement;
    let focusTarget = card.steps.contains(focused) ? focused : null;
    const rows = groups.map(group => {
      const [leader] = group;
      if (leader.step.kind === 'tool') {
        const grouped = group.length > 1;
        const status = workStepStatus(leader.step.approval_outcome || leader.step.status);
        const headingStatus = grouped ? `${group.length} ${status}` : status;
        if (leader.status.textContent !== headingStatus) leader.status.textContent = headingStatus;
        const results = [];
        group.forEach((view, index) => {
          if (view.heading === focused) focusTarget = leader.heading;
          if (view.receipt) results.push(view.receipt);
          if (view.resultButton) {
            const label = grouped ? `Open saved result ${index + 1}` : 'Open saved result';
            const text = view.resultButton.querySelector('span');
            if (text.textContent !== label) text.textContent = label;
            results.push(view.resultButton);
          }
          if (view.recoveryButton) {
            const label = grouped ? `Review recovery ${index + 1}` : 'Review recovery';
            const text = view.recoveryButton.querySelector('span');
            if (text.textContent !== label) text.textContent = label;
            results.push(view.recoveryButton);
          }
        });
        const focusOnResult = results.includes(focused);
        if (grouped && !leader.grouped) leader.stepController.finish(focusOnResult);
        else if (focusOnResult && !leader.stepDetails.open) leader.stepController.finish(true);
        leader.grouped = grouped;
        results.forEach((result, index) => {
          if (leader.body.children[index] !== result) leader.body.insertBefore(result, leader.body.children[index] || null);
        });
        while (leader.body.children.length > results.length) leader.body.children[results.length].remove();
        leader.body.hidden = !results.length;
      }
      return leader.row;
    });
    const retained = new Set(rows);
    for (const view of ordered) {
      if (!retained.has(view.row)) view.row.remove();
    }
    rows.forEach((row, index) => {
      if (card.steps.children[index] !== row) card.steps.insertBefore(row, card.steps.children[index] || null);
    });
    if (focusTarget?.isConnected && document.activeElement !== focusTarget) focusTarget.focus({ preventScroll: true });
    if (card.followStepsBottom) card.body.scrollTop = card.body.scrollHeight;
  }

  function appendStep(card, step, position) {
    card.empty?.remove();
    card.empty = null;
    const key = stepKey(step, position);
    const signature = JSON.stringify([step.name, step.status, step.approval_outcome, step.record, step.result_available,
      step.reasoning_summary, step.intermediate_text, step.write_result, step.edit_review_available]);
    card.stepData.set(key, step);
    let view = card.stepViews.get(key);
    if (!card.stepsDirty) {
      card.stepsDirty = true;
      card.followStepsBottom = card.live && card.details.open && card.body.scrollHeight - card.body.scrollTop - card.body.clientHeight <= 32;
    }
    if (view) {
      if (position != null) view.position = position;
      view.step = step;
      if (view.signature === signature) return;
    }
    if (!view) {
      const row = node('div', null, 'exploration-step');
      const stepDetails = node('details', null, 'exploration-step-disclosure');
      stepDetails.open = activeStates.has(card.run.status) && !card.answering;
      const heading = node('summary', null, 'exploration-step-heading');
      const status = node('span', null, 'exploration-step-status');
      const title = node('strong');
      const icon = node('i');
      icon.setAttribute('data-lucide', step.kind === 'model' ? 'bot' : toolIcons[step.name] || 'wrench');
      icon.setAttribute('aria-hidden', 'true');
      title.append(icon, node('span', step.kind === 'model' ? 'Model call' : toolLabels[step.name] || 'Unsupported tool'));
      const toggle = node('i', null, 'exploration-step-toggle');
      toggle.setAttribute('data-lucide', 'chevron-down');
      toggle.setAttribute('aria-hidden', 'true');
      heading.append(title, status, toggle);
      const body = node('div', null, 'exploration-step-body');
      stepDetails.append(heading, body);
      row.append(stepDetails);
      card.steps.append(row);
      view = { row, stepDetails, body, heading, status, position, step };
      view.stepController = createDisclosure(stepDetails, body);
      if (step.kind === 'model') {
        view.content = node('div', null, 'exploration-model-content');
        view.parts = new Map();
        body.append(view.content);
      }
      card.stepViews.set(key, view);
    }
    if (step.kind === 'model') {
      view.status.textContent = workStepStatus(step.status);
      renderModelContent(view, step);
      renderCallFooter(view, step, card.run);
      updateStepBody(view);
    } else {
      const write = step.write_result;
      const receipt = writeResultLabel(write);
      if (receipt) {
        view.receipt ||= node('p', null, 'field-hint');
        const path = write.destination ? `${write.path} → ${write.destination}` : write.path;
        view.receipt.textContent = path ? `${receipt} · ${path}` : receipt;
      } else {
        view.receipt?.remove();
        view.receipt = null;
      }
      const canOpen = (step.edit_review_available && proposalReview) || (step.result_available && !step.approval_outcome);
      if (canOpen && !view.resultButton) {
        const open = workProcessButton('Open saved result', 'file-text', control => {
          const current = card.stepData.get(key);
          if (current.edit_review_available && proposalReview) {
            return proposalReview.openRecorded(conversationId, card.run.id, evidenceQuery(current), control);
          }
          return openEvidence(card.run.id, current, control);
        });
        open.setAttribute('aria-haspopup', 'dialog');
        view.resultButton = open;
        view.body.append(open);
      } else if (!canOpen) {
        view.resultButton?.remove();
        view.resultButton = null;
      }
      if (writeRecovery && writeRecoveryNeeded(write)) {
        if (!view.recoveryButton) {
          view.recoveryButton = workProcessButton('Review recovery', 'history', () => openWriteRecovery(card, key));
          view.recoveryButton.setAttribute('aria-haspopup', 'dialog');
          view.recoveryButton.setAttribute('aria-controls', 'work-write-recovery-dialog');
        }
      } else {
        view.recoveryButton?.remove();
        view.recoveryButton = null;
      }
    }
    view.signature = signature;
    refreshIcons(view.row);
  }

  function renderCallFooter(view, step, run) {
    if (!view.metadata) {
      view.footer = node('div', null, 'message-footer exploration-call-footer');
      view.body.append(view.footer);
      view.metadata = createResponseFooter(view.footer, {
        timeLabel: 'Model call started', onResize() { renderContent(() => {}); }
      });
    }
    const meta = modelCallMetadata(step, run);
    view.pendingUsage = step.status === 'in_progress' && !step.record?.usage;
    view.metadata.update(meta);
    view.metadata.setUsageVisibility(historyVisibility && !view.pendingUsage);
    view.hasMetadata = Boolean(meta.profile_name || meta.deployment || meta.created_at);
    view.footer.hidden = !view.hasMetadata && (!historyVisibility || view.pendingUsage);
  }

  function updateStepBody(view) {
    view.body.hidden = !view.summary && !view.output && (!view.footer || view.footer.hidden);
  }

  function beginAnswer(card) {
    if (card.answering) return;
    card.answering = true;
    if (card.details.contains(document.activeElement)) card.details.querySelector('summary').focus({ preventScroll: true });
    card.summaryView.answerStarted();
    card.stepViews.forEach(view => {
      view.metadata?.finish();
      view.stepController.finish(false);
    });
  }

  function renderModelContent(view, step) {
    const retained = new Set();
    const parts = (step.reasoning_summary || []).filter(part => part.text?.trim());
    if (parts.length && !view.summary) {
      const section = node('section', null, 'exploration-model-section');
      const content = node('div', null, 'exploration-model-parts');
      section.append(node('p', 'Reasoning summary', 'exploration-content-label'), content);
      view.summary = { section, content };
      view.content.insertBefore(section, view.content.firstChild);
    }
    for (const [position, part] of parts.entries()) {
      const key = JSON.stringify([part.item_id, part.summary_index]);
      retained.add(key);
      let partView = view.parts.get(key);
      if (!partView) {
        partView = { el: node('div', null, 'reasoning-summary-content') };
        view.parts.set(key, partView);
      }
      if (partView.text !== part.text) {
        partView.el.innerHTML = renderReasoningText(part.text);
        partView.text = part.text;
      }
      if (view.summary.content.children[position] !== partView.el) view.summary.content.insertBefore(partView.el, view.summary.content.children[position] || null);
    }
    for (const [key, partView] of view.parts) {
      if (retained.has(key)) continue;
      partView.el.remove();
      view.parts.delete(key);
    }
    if (!parts.length) {
      view.summary?.section.remove();
      view.summary = null;
    }
    if (step.intermediate_text?.trim()) {
      if (!view.output) {
        const section = node('section', null, 'exploration-model-section');
        const content = node('div', null, 'exploration-model-output reasoning-summary-content');
        section.append(node('p', 'Model message', 'exploration-content-label'), content);
        view.output = { section, content };
        view.content.append(section);
      }
      if (view.output.text !== step.intermediate_text) {
        view.output.content.innerHTML = renderReasoningText(step.intermediate_text);
        view.output.text = step.intermediate_text;
      }
    } else {
      view.output?.section.remove();
      view.output = null;
    }
  }

  function updateStep(card, step) {
    const key = stepKey(step);
    // Activity pages assign durable order when earlier steps arrive after live updates.
    appendStep(card, { ...card.stepData.get(key), ...step });
  }

  function stepKey(step, position = '') {
    return JSON.stringify([step.segment_id || '', step.kind, step.kind === 'tool' ? step.response_id : '', step.call_id ?? position]);
  }

  function clearEvidence() {
    evidenceDisclosures.forEach(controller => controller.destroy());
    evidenceDisclosures = [];
    $('#exploration-evidence-content').replaceChildren();
    evidenceFeedback.hidden = true;
    evidenceReload.onclick = null;
  }

  function evidenceQuery(step) {
    const query = new URLSearchParams({ response_id: step.response_id, call_id: step.call_id });
    if (step.segment_id) query.set('segment_id', step.segment_id);
    return query;
  }

  function openWriteRecovery(card, key) {
    const id = conversationId;
    const step = card.stepData.get(key);
    const view = card.stepViews.get(key);
    if (!id || !view?.recoveryButton?.isConnected || cards.get(card.run.id) !== card) return;
    return writeRecovery.open({
      conversationId: id, runId: card.run.id, query: evidenceQuery(step), result: step.write_result,
      opener: view.recoveryButton,
      fallbackFocus: () => {
        if (view.resultButton?.isConnected) return view.resultButton;
        return view.heading.isConnected ? view.heading : card.details.querySelector('summary');
      },
      onResult(result) {
        const current = card.stepData.get(key);
        if (conversationId !== id || cards.get(card.run.id) !== card || !current
            || JSON.stringify(current.write_result) === JSON.stringify(result)) return;
        card.activityRevision = (card.activityRevision || 0) + 1;
        renderContent(() => {
          updateStep(card, { ...current, write_result: result });
          updateCard(card);
        });
      }
    });
  }

  async function openEvidence(runId, step, opener, reloading = false) {
    if (reloading && evidenceReload.disabled) return;
    evidenceController?.abort();
    if (!reloading) clearEvidence();
    const controller = new AbortController();
    evidenceController = controller;
    evidenceOpener = opener;
    const target = $('#exploration-evidence-content');
    setRefreshBusy(evidenceReload, reloading);
    evidenceBody.setAttribute('aria-busy', 'true');
    const id = conversationId;
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]);
      const result = await json(`${base(id)}/${encodeURIComponent(runId)}/evidence?${evidenceQuery(step)}`, signal, 'Saved result');
      if (controller !== evidenceController || id !== conversationId) return;
      if (reloading && [evidenceReload, document.body].includes(document.activeElement)) evidenceBody.focus();
      evidenceFeedback.hidden = true;
      renderExplorationEvidence(target, result, step.name);
      refreshIcons(target);
      for (const details of target.querySelectorAll('.evidence-details')) {
        evidenceDisclosures.push(createDisclosure(details, details.querySelector('.evidence-details-body')));
      }
    } catch (error) {
      if (error.name !== 'AbortError' && controller === evidenceController && id === conversationId) {
        clearEvidence();
        evidenceFeedback.hidden = false;
        setStatusMessage(evidenceError, error.message, 'error');
        evidenceReload.onclick = () => openEvidence(runId, step, opener, true);
      }
    } finally {
      if (controller === evidenceController) {
        setRefreshBusy(evidenceReload, false);
        evidenceBody.setAttribute('aria-busy', 'false');
        if (!evidence.open) {
          if ($('dialog:modal')) {
            clearEvidence();
            evidenceController = null;
            evidenceOpener = null;
          } else {
            evidence.showModal();
            evidenceBody.scrollTop = 0;
          }
        }
      }
    }
  }

  async function loadActivity(card, offset = 0, trigger = null) {
    if (card.loading) return;
    const renderPage = render => renderHistoryUpdate(render, offset > 0);
    card.loading = true;
    const loading = !trigger && (offset > 0 || !card.stepViews.size) ? node('p', 'Loading work process…') : null;
    if (loading) {
      setStatusIcon(loading, 'running');
      renderPage(() => {
        card.more?.remove();
        card.error?.remove();
        card.body.append(loading);
      });
    }
    const version = generation;
    const revision = card.activityRevision || 0;
    const token = {};
    card.activityToken = token;
    card.loadingNode = loading;
    try {
      const data = await json(`${base()}/${encodeURIComponent(card.run.id)}?offset=${offset}`, historyController?.signal, 'Work process');
      if (version !== generation || card.activityToken !== token || revision !== (card.activityRevision || 0)) return;
      const approvalChanged = approvalRevision(card.run) !== approvalRevision(data.run);
      // An in-flight history page may still contain the previous approval.
      if (approvalChanged) runStateRevision++;
      renderPage(() => {
        loading?.remove();
        card.run = { ...card.run, ...data.run, usage: data.usage, ...approvalFields(data.run, card.run) };
        if (approvalChanged && card.run.status === 'waiting_approval') onApprovalChange(conversationId, card.run);
        updateCard(card);
        card.sourceIdentity = null;
        placeCards();
        data.steps.forEach((step, index) => {
          const current = card.stepData.get(stepKey(step, offset + index));
          appendStep(card, card.live && current ? { ...step, ...current, record: step.record || current.record } : step, offset + index);
        });
        updateCard(card);
        placeCards();
        if (offset === 0 && !card.stepViews.size && !data.steps.length && data.next_offset == null && !activeStates.has(card.run.status)) {
          card.empty = node('p', 'No model or tool steps were recorded.', 'exploration-activity-empty');
          card.steps.append(card.empty);
        }
        const replaceMore = data.next_offset !== card.nextOffset || card.error?.isConnected;
        card.error?.remove();
        if (data.next_offset == null) card.more?.remove();
        else if (replaceMore || card.more?.parentElement !== card.body) {
          card.more?.remove();
          card.more = workProcessButton('Show more steps', 'list-plus', control => loadActivity(card, data.next_offset, control));
          card.body.append(card.more);
        }
      });
      card.nextOffset = data.next_offset;
      card.loaded = true;
      if (approvalChanged) {
        if (pageLoading) approvalRefreshPending = true;
        else loadPage();
      }
    } catch (error) {
      if (error.name !== 'AbortError' && version === generation && card.activityToken === token && revision === (card.activityRevision || 0)) {
        renderPage(() => {
          loading?.remove();
          card.more?.remove();
          card.error?.remove();
          card.more = workProcessButton(offset === 0 ? 'Reload steps' : 'Retry loading more steps', 'refresh-cw',
            control => loadActivity(card, offset, control));
          card.error = node('p', error.message);
          setStatusIcon(card.error, 'error');
          card.body.append(card.error, card.more);
        });
      }
    } finally {
      if (loading?.isConnected) renderPage(() => loading.remove());
      if (card.activityToken === token) {
        card.loading = false;
        card.loadingNode = null;
        if (version === generation && revision !== (card.activityRevision || 0) && card.details.open) loadActivity(card);
      }
    }
  }

  function addCard(run, live = false, targets = null) {
    if (cards.has(run.id)) {
      const card = cards.get(run.id);
      if (targets) card.targets = targets;
      if (run.status !== card.run.status || approvalRevision(run) !== approvalRevision(card.run)
        || run.usage?.expected_calls !== card.run.usage?.expected_calls) {
        card.activityRevision = (card.activityRevision || 0) + 1;
        card.loaded = false;
      }
      card.run = !live && !activeStates.has(card.run.status) && activeStates.has(run.status)
        && !(dormantStates.has(card.run.status) && run.execution_revision > card.run.execution_revision)
        ? { ...card.run, ...run, ...approvalFields(card.run),
          status: card.run.status, adopted: card.run.adopted, reason: card.run.reason, failure: card.run.failure }
        : { ...(live ? card.run : {}), ...run, ...approvalFields(run, card.run),
          cancellationRequested: activeStates.has(run.status) && card.run.cancellationRequested,
          pauseRequested: activeStates.has(run.status) && (run.pause_requested || !live && card.run.pauseRequested) };
      card.sourceIdentity = null;
      if (live) card.live = true;
      if (!activeStates.has(card.run.status)) {
        card.phase = null;
        card.live = false;
      }
      updateCard(card);
      placeCards();
      loadVisibleActivity(card);
      return card;
    }
    const summaryView = createReasoningSummary();
    const details = summaryView.el;
    details.classList.add('exploration-run');
    details.dataset.runId = run.id;
    const body = summaryView.content;
    body.classList.add('exploration-records');
    const steps = node('div', null, 'exploration-steps');
    body.append(steps);
    const card = { details, body, steps, summaryView, run: { ...run, ...approvalFields(run) }, live, targets, hasTools: false,
      stepViews: new Map(), stepData: new Map(), loaded: false, loading: false, disclosure: summaryView };
    details.addEventListener('toggle', () => loadVisibleActivity(card));
    cards.set(run.id, card);
    updateCard(card);
    placeCards();
    refreshIcons(details);
    loadVisibleActivity(card);
    return card;
  }

  async function loadPage(before = null) {
    if (!conversationId || pageLoading) return;
    const renderPage = render => renderHistoryUpdate(render, before != null);
    pageLoading = true;
    const version = generation;
    const revisions = new Map([...cards].map(([id, card]) => [id, card.activityRevision || 0]));
    const stateRevision = runStateRevision;
    const status = before != null || !cards.size ? node('p', 'Loading work history…') : null;
    if (status) setStatusIcon(status, 'running');
    renderPage(() => {
      if (before != null) historyMore?.remove();
      historyRetry?.remove();
      historyError?.remove();
      if (status) region.append(status);
    });
    try {
      const data = await json(`${base()}${before == null ? '' : `?before=${before}`}`, historyController.signal, 'Work history');
      if (version !== generation) return;
      renderPage(() => {
        status?.remove();
        const currentPage = stateRevision === runStateRevision;
        const pending = data.approval_run;
        [...data.runs].reverse().forEach(run => {
          const card = cards.get(run.id);
          if (run.id === pending?.id) return;
          if ((dormantStates.has(run.status) || dormantStates.has(card?.run.status)) && !currentPage) return;
          if (dormantStates.has(run.status) && card?.live && activeStates.has(card.run.status)
              && revisions.get(run.id) !== (card.activityRevision || 0)) return;
          addCard(run);
        });
        if (currentPage && Object.hasOwn(data, 'paused_run')) {
          onPausedChange(conversationId, data.paused_run);
        }
        if (currentPage && Object.hasOwn(data, 'approval_run')) {
          if (pending) addCard(pending);
          onApprovalChange(conversationId, pending);
          if (before == null) {
            for (const card of cards.values()) {
              if (card.run.status !== 'waiting_approval' || card.run.id === pending?.id) continue;
              card.loaded = false;
              loadActivity(card);
            }
          }
        }
        if (before != null || !historyPaged) nextBefore = data.next_before;
        if (before != null) historyPaged = true;
        if (nextBefore != null && historyMore?.parentElement !== region) {
          historyMore = button('Show older runs', () => loadPage(nextBefore));
          region.prepend(historyMore);
        } else if (nextBefore == null) historyMore?.remove();
      });
    } catch (error) {
      if (error.name !== 'AbortError' && version === generation) {
        historyError = node('p', error.message);
        setStatusIcon(historyError, 'error');
        historyRetry = button(before == null ? 'Reload work history' : 'Retry loading older runs', () => loadPage(before));
        renderPage(() => {
          status?.remove();
          region.append(historyError, historyRetry);
        });
      }
    } finally {
      if (status?.isConnected) renderPage(() => status.remove());
      if (version === generation) {
        pageLoading = false;
        clearTimeout(refreshTimer);
        if (approvalRefreshPending) {
          approvalRefreshPending = false;
          loadPage();
        } else if ([...cards.values()].some(card => activeStates.has(card.run.status))) refreshTimer = setTimeout(() => loadPage(), 1500);
        else {
          const deadlines = [...cards.values()].filter(card => dormantStates.has(card.run.status))
            .map(card => Date.parse(card.run.pause_expires_at || card.run.approval_expires_at)).filter(Number.isFinite);
          if (deadlines.length) refreshTimer = setTimeout(() => loadPage(), Math.max(1500, Math.min(...deadlines) - Date.now()));
        }
      }
    }
  }

  function prepareRender() {
    const focused = document.activeElement;
    focusedControl = [...cards.values()].some(card => focused && (card.details.contains(focused)
      || card.proposalButton === focused || card.result?.contains(focused))) ? focused : null;
    const viewport = $('#chat').getBoundingClientRect();
    const visible = [...cards.values()].find(card => {
      const bounds = (card.result || card.details).getBoundingClientRect();
      return (card.result || card.details.open) && bounds.bottom > viewport.top && bounds.top < viewport.bottom;
    });
    renderAnchor = visible ? { card: visible, top: (visible.result || visible.details).getBoundingClientRect().top } : null;
    otherRunsDisclosure?.finish();
    cards.forEach(card => {
      card.resultMetadata?.finish();
      card.stepViews.forEach(view => { view.metadata?.finish(); view.stepController.finish(); });
      card.disclosure.finish();
    });
  }

  function restorePosition({ preserveScroll = false } = {}) {
    const anchor = renderAnchor && (renderAnchor.card.result || renderAnchor.card.details);
    if (preserveScroll && anchor?.isConnected) {
      $('#chat').scrollTop += anchor.getBoundingClientRect().top - renderAnchor.top;
    }
    if (focusedControl?.isConnected) focusedControl.focus({ preventScroll: true });
    renderAnchor = null;
    focusedControl = null;
  }

  function show(id, messages = [], pausedRun = null, approvalRun = null) {
    const sameConversation = id && id === conversationId;
    generation++;
    approvalRefreshPending = false;
    clearTimeout(refreshTimer);
    historyController?.abort();
    historyController = new AbortController();
    if (!sameConversation) {
      proposalReview?.selectConversation(id);
      writeRecovery?.selectConversation(id);
      evidenceController?.abort();
      evidenceController = null;
      evidenceOpener = null;
      clearEvidence();
      if (evidence.open) evidence.close();
      cards.forEach(card => {
        card.progressView?.destroy();
        card.stepViews.forEach(view => { view.metadata?.destroy(); view.stepController.destroy(); });
        card.resultMetadata?.destroy();
        card.disclosure.destroy();
        card.proposalButton?.remove();
        card.result?.remove();
      });
      cards.clear();
      otherRunsDisclosure?.finish(false);
      otherRunsList.replaceChildren();
      region.replaceChildren();
      nextBefore = null;
      historyPaged = false;
      renderAnchor = null;
      focusedControl = null;
    } else {
      otherRunsDisclosure?.finish();
      cards.forEach(card => {
        card.resultMetadata?.finish();
        card.stepViews.forEach(view => { view.metadata?.finish(); view.stepController.finish(); });
        card.disclosure.finish();
        card.activityToken = null;
        card.loadingNode?.remove();
        card.loading = false;
        if (card.loaded && card.nextOffset != null && card.more?.parentElement !== card.body) {
          card.more = workProcessButton('Show more steps', 'list-plus', control => loadActivity(card, card.nextOffset, control));
          card.body.append(card.more);
        }
      });
    }
    conversationId = id;
    messageTargets = messages;
    if (pausedRun?.status === 'paused') addCard(pausedRun);
    if (approvalRun?.status === 'waiting_approval') addCard(approvalRun);
    cards.forEach(card => {
      card.run.adopted = messages.some(message => message.role === 'assistant' && message.run_id === card.run.id);
      updateCard(card);
    });
    pageLoading = false;
    if (id) {
      placeCards();
      loadPage();
      cards.forEach(loadVisibleActivity);
    } else region.remove();
  }

  function updateProgress(event, targets) {
    if (!event.run_id) return;
    if (['start', 'paused', 'approval_required', 'error', 'done'].includes(event.type)) runStateRevision++;
    if (event.type === 'start') {
      onPausedChange(event.conversation_id, null);
      onApprovalChange(event.conversation_id, null);
      if (conversationId !== event.conversation_id) show(event.conversation_id);
      const previous = cards.get(event.run_id);
      if (dormantStates.has(previous?.run.status)) {
        previous.progressView?.destroy();
        previous.progressView = null;
        previous.summaryView.finish(true);
      }
      addCard({ ...(previous ? {} : { has_tool_activity: false, goals: {}, profile: {} }), ...event.run, id: event.run_id,
        status: 'preparing', pause_requested: false }, true, targets);
      attach();
    }
    if (event.type === 'approval_required' && event.run?.status === 'waiting_approval') {
      addCard(event.run, false, targets);
      onApprovalChange(conversationId, event.run);
      loadPage();
      return;
    }
    const card = cards.get(event.run_id);
    if (!card) return;
    if (event.type === 'start' || (event.type === 'memory_preparation' && event.phase === 'ready')) {
      card.memorySource = event.memory_source || event.source;
      card.phase = card.memorySource ? memoryWaitingLabel(card.memorySource) : null;
    }
    if (event.type === 'start') card.activeTool = null;
    const segmentId = event.segment_id || card.run.execution_segment_id;
    if (event.type === 'work_progress' && event.phase === 'tool_progress') {
      const tool = card.activeTool;
      const key = stepKey({ ...event, kind: 'tool', segment_id: segmentId });
      const { processed, unit } = event.progress || {};
      if (!card.live || card.run.cancellationRequested || tool?.key !== key || tool.name !== event.name
        || !Number.isSafeInteger(processed) || processed <= tool.processed || !['bytes', 'files'].includes(unit)) return;
      tool.processed = processed;
      card.phase = workProgressLabel(event);
      if (!card.run.pauseRequested && !card.run.pause_requested) card.progressView?.update(card.phase);
      return;
    }
    if (targets) card.targets = targets;
    if (['work_progress', 'work_usage', 'error', 'done', 'paused'].includes(event.type)) {
      card.activityRevision = (card.activityRevision || 0) + 1;
      card.loaded = false;
    }
    if (event.type === 'work_progress') {
      card.activeTool = null;
      if (event.phase !== 'model') card.memorySource = null;
      card.phase = card.memorySource ? memoryWaitingLabel(card.memorySource) : workProgressLabel(event, card.run.goals);
      card.loaded = false;
      if (event.phase === 'workspace_refreshed') {
        card.run.automatic_refresh_count = event.automatic_refresh_count;
        card.run.execution_segment_id = segmentId;
        card.run.execution_revision = event.execution_revision;
        card.run.execution_segments = event.execution_segments;
      }
      if (event.phase === 'model' && event.call_id) {
        card.currentCallId = event.call_id;
        updateStep(card, { kind: 'model', segment_id: segmentId, call_id: event.call_id, status: 'in_progress' });
      } else if (event.call_id && ['tool', 'tool_completed'].includes(event.phase)) {
        card.hasTools = true;
        const step = { kind: 'tool', segment_id: segmentId, call_id: event.call_id, response_id: event.response_id,
          name: event.name, status: event.phase === 'tool' ? 'in_progress' : event.failed ? 'failed' : 'completed',
          result_available: event.phase === 'tool_completed' && !event.approval_outcome,
          ...(event.approval_outcome ? { approval_outcome: event.approval_outcome } : {}),
          ...(event.edit_review_available ? { edit_review_available: true } : {}),
          ...(event.write_result ? { write_result: event.write_result } : {}) };
        if (event.phase === 'tool') card.activeTool = { key: stepKey(step), name: event.name, processed: 0 };
        updateStep(card, step);
      }
    }
    if (['work_output', 'work_usage', 'reasoning_summary', 'delta'].includes(event.type)) card.memorySource = null;
    if (event.type === 'work_output') {
      if (event.delta || event.text) card.phase = card.presentingWork ? workProgressLabel(event) : 'Receiving response';
      const previous = card.stepData.get(stepKey({ kind: 'model', segment_id: segmentId, call_id: event.call_id }));
      updateStep(card, { kind: 'model', segment_id: segmentId, call_id: event.call_id, response_id: event.response_id || previous?.response_id,
        status: previous?.status || 'in_progress',
        intermediate_text: event.text ?? `${previous?.intermediate_text || ''}${event.delta || ''}` });
    }
    if (event.type === 'work_usage') {
      card.phase = workProgressLabel(event);
      card.loaded = false;
      if (event.call_id) updateStep(card, { kind: 'model', segment_id: segmentId, call_id: event.call_id, status: 'completed', record: { usage: event.usage, profile: event.profile } });
      loadPage();
    }
    if (event.type === 'run_usage') card.run.usage = event.usage;
    if (event.type === 'reasoning_summary') {
      updateStep(card, { kind: 'model', segment_id: segmentId, call_id: event.call_id,
        reasoning_summary: event.parts || [] });
      card.phase = event.parts?.some(part => part.status === 'in_progress') ? workProgressLabel(event) : 'Waiting for model';
    }
    if (event.type === 'delta') {
      card.phase = workProgressLabel(event);
      beginAnswer(card);
      card.showingAnswer = true;
      if (card.targets?.assistant) card.targets.assistant.hidden = false;
    }
    if (event.type === 'cancel_requested') {
      card.run.cancellationRequested = true;
      card.phase = null;
    }
    if (event.type === 'pause_requested') {
      card.run.pauseRequested = true;
      card.phase = null;
    }
    if (event.type === 'pause_failed') {
      card.run.pauseRequested = false;
      card.run.pause_requested = false;
      card.phase = null;
    }
    if (event.type === 'paused') {
      card.activeTool = null;
      Object.assign(card.run, event.run, approvalFields(), { status: 'paused', adopted: false,
        usage: event.usage || event.run?.usage || card.run.usage,
        resume_available: event.run?.resume_available ?? event.resume_available ?? true,
        cancellationRequested: false, pauseRequested: false, pause_requested: false });
      card.phase = null;
      card.live = false;
      card.showingAnswer = false;
      onPausedChange(conversationId, card.run);
    }
    if (event.type === 'error' || event.type === 'done') {
      if (event.type === 'done') beginAnswer(card);
      const status = event.run_status || (event.type === 'done' ? 'completed' : 'failed');
      const waiting = status === 'waiting_approval' ? event.run ?? card.run : null;
      Object.assign(card.run, event.run, approvalFields(waiting, card.run), { status });
      if (event.response_metadata?.execution_segments) card.run.execution_segments = event.response_metadata.execution_segments;
      card.run.adopted = event.type === 'done';
      if (event.response_metadata?.has_tool_activity === true) card.hasTools = true;
      card.run.usage = event.run_usage || card.run.usage;
      card.run.cancellationRequested = false;
      card.run.pauseRequested = false;
      card.run.pause_requested = false;
      card.showingAnswer = false;
      if (event.type === 'error') {
        card.run.reason = event.code;
        card.run.failure = event;
      }
      card.phase = null;
      card.live = false;
      if (card.run.status === 'paused') onPausedChange(conversationId, card.run);
      onApprovalChange(conversationId, card.run.status === 'waiting_approval' ? card.run : null);
      if (event.type === 'error') {
        for (const step of card.stepData.values()) {
          if (step.kind !== 'model') continue;
          updateStep(card, { ...step, reasoning_summary: step.reasoning_summary?.map(part =>
            part.status === 'in_progress' ? { ...part, status: 'incomplete' } : part) });
        }
      }
    }
    updateCard(card);
    placeCards();
    loadVisibleActivity(card);
  }

  async function enableProjectTool(id, isCurrent = () => true) {
    if (busy || !isCurrent()) return false;
    if (!getWorkspace().root) {
      updateChoice();
      tools.open = false;
      const accepted = await showActionDialog({ title: 'Choose a workspace?',
        description: `${switches.get(id).label} needs a workspace. Would you like to choose one?`,
        confirmLabel: 'Choose workspace' });
      if (!accepted || busy || !isCurrent() || !await chooseWorkspace() || busy || !isCurrent()) return false;
    }
    tools.open = false;
    return saveSelection(id, true, () => !busy && isCurrent());
  }

  tools.addEventListener('change', async event => {
    const input = event.target;
    const id = input.dataset?.workTool;
    if (switches.get(id)?.input !== input) return;
    if (pendingChoice || input.disabled) return updateChoice();
    if (input.checked && !getWorkspace().root) {
      const sessionId = getWorkspace().sessionId;
      await enableProjectTool(id, () => getWorkspace().sessionId === sessionId);
      updateChoice();
      if (getWorkspace().sessionId === sessionId) $('#work-tools-trigger').focus({ preventScroll: true });
    } else await saveSelection(id, input.checked);
  });

  document.addEventListener('timezone-change', () => cards.forEach(updateCard));
  document.addEventListener('workspace-change', event => restoreSelection(event.detail.workTools));
  window.addEventListener('focus', () => {
    if ([...cards.values()].some(card => card.run.status === 'waiting_approval')) loadPage();
  });
  evidence.addEventListener('close', () => {
    if (evidence.open) return;
    evidenceController?.abort();
    evidenceController = null;
    clearEvidence();
    if (evidenceOpener?.isConnected) evidenceOpener.focus({ preventScroll: true });
  });
  updateChoice();
  refreshIcons();

  return {
    selection, restoreSelection, show, prepareRender, restorePosition,
    editsEnabled: () => savedChoice.enabled.includes('edit_project_files'),
    enableExplore: isCurrent => enableProjectTool('explore_project', isCurrent),
    refreshTimestamps() {
      cards.forEach(card => {
        card.resultMetadata?.refreshTimestamp();
        card.stepViews.forEach(view => view.metadata?.refreshTimestamp());
      });
    },
    progress(event, targets) { renderContent(() => updateProgress(event, targets)); },
    focusApproval(runId) {
      const approve = cards.get(runId)?.controls?.find(control => ['approve-read', 'review-edit'].includes(control.dataset.workAction));
      if (!approve || approve.disabled) return false;
      approve.focus();
      return true;
    },
    describeSelection,
    setGenerating(value) { busy = value; updateChoice(); },
    setComposerLocked(value) {
      if (composerLocked === value) return;
      composerLocked = value;
      toolSettings.disabled = value;
      updateChoice();
    },
    setUsageVisibility(value) {
      historyVisibility = value;
      cards.forEach(card => {
        updateCard(card);
        card.stepViews.forEach(view => {
          if (!view.metadata) return;
          view.metadata.finish();
          view.metadata.setUsageVisibility(value && !view.pendingUsage);
          view.footer.hidden = !view.hasMetadata && (!value || view.pendingUsage);
          updateStepBody(view);
        });
      });
    }
  };
}
