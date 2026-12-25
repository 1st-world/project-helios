/* Describe saved and live work outcomes without treating goals, cancellation, or interruption as provider failures. */

import { describeRequestError } from './chat-feedback.js';
import { formatTimestamp } from './timezone.js';
import { nameInText } from './ui.js';

const activeStates = new Set(['preparing', 'model', 'tools', 'ready']);
const writeResultLabels = new Map([
  ['pending', 'Write result pending'], ['applied', 'Edit applied'], ['unchanged', 'File unchanged'],
  ['conflicted', 'Write conflict'], ['needs_recovery', 'Write recovery required'], ['unavailable', 'Write result unavailable']
]);

export function writeResultLabel(result) {
  if (result?.status === 'applied') {
    if (result.operation === 'create') return 'File created';
    if (result.operation === 'delete') return 'File deleted';
    if (result.operation === 'rename') return 'File renamed';
  }
  return result?.status === 'needs_recovery' && result.recovery_required === false
    ? 'Write restriction lifted' : writeResultLabels.get(result?.status);
}

export function writeRecoveryNeeded(result) {
  return result?.status === 'pending' || result?.recovery_required === true;
}

const goalOutcomes = {
  exploration_call_limit: ['Model call limit reached', 'The model call limit was reached before a final answer was saved. The limit includes the final answer call.'],
  exploration_time_target: ['Time target reached', 'Work stopped between steps after reaching the active time target. Paused time is excluded. An in-flight call was allowed to finish. No final answer was saved.'],
  exploration_cost_goal: ['Cost target reached', 'Work stopped between steps after the recorded estimated cost reached the target. This target is not a billing cap. No final answer was saved.'],
  exploration_cost_unknown: ['Cost estimate incomplete', 'Further work stopped because cost records were incomplete and a cost target was set. Missing cost is not treated as zero. No final answer was saved.']
};
const compatibilityReasons = new Set(['exploration_protocol_error', 'exploration_reasoning_unavailable', 'exploration_empty_response', 'exploration_unknown_tool']);
const workspaceEvidenceMessages = new Map([
  ['refresh_limit', 'Workspace evidence changed again after the automatic refresh. Review the Workspace before preparing a new request.'],
  ['saved_input_unavailable', 'The saved Workspace input could not be used to refresh this run. Prepare a new request to continue.'],
  ['workspace_changed_after_write', 'The file change was applied. Helios could not confirm the Workspace evidence afterward. Review the Workspace before preparing a new request.']
]);
const workspacePauseMessages = new Map([
  ['workspace_changed', 'The Workspace changed. Resume to refresh the information used for this run.'],
  ['workspace_changed_before_write', 'The Workspace changed before the approved changes could start. Helios skipped them. Resume to reassess the work. New changes need your approval.'],
  ['workspace_changed_after_write', 'The Workspace changed during a group of file changes. Helios kept the completed changes and skipped the rest. Resume to reassess the remaining work. New changes need your approval.'],
  ['refresh_limit', 'The Workspace changed again after the automatic refresh limit was reached. Resume to refresh once and continue.']
]);

export const WORK_ACTION_LABELS = {
  'work-settings': 'Review limits & targets', 'prepare-request': 'Prepare new request',
  'resume-run': 'Resume', 'stop-run': 'Discard run',
  'approve-read': 'Approve read', 'deny-read': 'Deny read',
  'review-edit': 'Review changes',
  connections: 'Connection settings', usage: 'Review usage', limits: 'Review input budget',
  attachments: 'Review attachments', workspace: 'Review workspace'
};

export function describeWorkRun(run = {}) {
  const reason = run.failure?.code || run.reason;
  const code = typeof reason === 'string' ? reason : '';
  const state = (label, tone, message = '', actions = [], details = []) => ({ label, tone, message, actions, details });
  const neutral = (label, icon, message, actions, details) => ({ ...state(label, 'neutral', message, actions, details), icon });
  if (activeStates.has(run.status)) return run.cancellationRequested
    ? state('Stopping', 'neutral', 'Stop was requested. Waiting for in-flight work to close; recorded usage is retained.')
    : run.pause_requested || run.pauseRequested
      ? state('Pause requested', 'neutral', 'The current step will finish before this run pauses. Usage and active time continue until the pause is saved.')
    : state('In progress', 'neutral');
  if (run.status === 'waiting_approval') {
    const revision = run.pending_approval?.revision;
    const expires = run.pending_change_review?.approval_expires_at ?? run.approval_expires_at;
    const details = Number.isFinite(Date.parse(expires))
      ? [`Review by ${formatTimestamp(expires)}.`] : [];
    if (run.pending_change_review) {
      return { ...state('File change approval required', 'info',
        'Review the proposed changes before Helios applies them to the Workspace.', ['review-edit', 'stop-run'], details), icon: 'shield' };
    }
    const canDecide = run.action && Number.isSafeInteger(revision) && revision > 0;
    return { ...state('Read approval required', 'info',
      canDecide ? 'Approve this read once or deny it to skip the rest of this batch. Work can continue with the decision.'
        : 'The pending read details are unavailable. Reopen this conversation to review them.',
      canDecide ? ['approve-read', 'deny-read', 'stop-run'] : ['stop-run'], details), icon: 'shield' };
  }
  if (run.status === 'paused') {
    const details = ['Resume starts the next step and may make further paid model calls. Recorded calls, cost and active time remain cumulative; paused time is excluded.'];
    if (run.last_handoff_failure) {
      const failure = describeRequestError({ ...run.failure, code: run.last_handoff_failure });
      const refreshing = run.execution_segments?.at(-1)?.kind === 'refresh';
      const action = refreshing ? 'Workspace continuation' : 'model change';
      details.unshift(`The ${action} was not completed${failure.title === 'Request failed' ? '' : ` (${failure.title})`}. The previous checkpoint is preserved. Review usage before retrying or choosing another model.`);
    }
    if (Number.isFinite(Date.parse(run.pause_expires_at))) details.push(`Resume is available until ${formatTimestamp(run.pause_expires_at)}. Work never resumes automatically.`);
    const limit = run.goals?.automatic_refresh_limit;
    if (run.pause_reason === 'refresh_limit' && Number.isSafeInteger(limit) && Number.isSafeInteger(run.automatic_refresh_count)) {
      details.unshift(`Automatic refreshes used: ${run.automatic_refresh_count} of ${limit}. Resume does not reset this limit.`);
    }
    const message = workspacePauseMessages.get(run.pause_reason)
      ?? `Work paused between complete steps${run.profile?.name ? ` on ${nameInText(run.profile.name)}` : ''}. No model call or tool is running. Choose a model in the composer to continue, or discard this run before sending another message. Resume checks the saved question, connection, Workspace and files.`;
    return neutral('Paused', 'pause', message,
      run.resume_available === false ? ['stop-run'] : ['resume-run', 'stop-run'], details);
  }
  if (run.status === 'completed') {
    const completed = run.adopted
      ? state('Completed', 'neutral')
      : state('Completed · answer outside current branch', 'neutral', 'This completed attempt is not the saved answer in the current conversation branch. Its recorded work is retained; no answer is adopted automatically.', ['prepare-request']);
    return { ...completed, iconTone: 'success' };
  }
  if (code === 'pause_expired') return neutral('Resume window expired', 'hourglass',
    'This paused run expired without resuming. Saved work and usage are retained. Prepare a new request to continue working.', ['prepare-request']);
  if (code === 'approval_expired') return neutral('Approval expired', 'hourglass',
    'Completed work and recorded usage are still available. Prepare a new request to continue.', ['prepare-request']);
  if (code === 'approval_action_changed') return state('Approval target changed', 'warning',
    'The reviewed action changed before it could run. Saved activity and usage are still available.', ['prepare-request']);
  if (code === 'project_write_needs_recovery') return state('Write result unconfirmed', 'warning',
    'Helios stopped because it could not confirm an approved Workspace write. Expand the file action in Work process to see the result and any recovery options.');
  if (run.status === 'unavailable' || !['failed', 'stopped', 'cancelled', 'interrupted'].includes(run.status)) {
    return state('Saved state unavailable', 'warning', 'The saved outcome could not be confirmed. Review recorded usage before starting another request.', ['usage']);
  }
  if (run.status === 'cancelled') return neutral('Request cancelled', 'circle-x',
    'The request was cancelled or disconnected before a final answer was saved. Recorded work and usage are retained. This attempt is not resumed automatically.', ['prepare-request']);
  if (run.status === 'interrupted') return state('Run interrupted', 'warning',
    'The app stopped before this attempt finished. Its recorded work is retained, but the last call may have incomplete usage. Review usage before preparing a new request.', ['usage', 'prepare-request']);
  if (Object.hasOwn(goalOutcomes, code)) {
    const [label, message] = goalOutcomes[code];
    const goal = {
      exploration_call_limit: ['max_model_calls', 'Model call limit', ''],
      exploration_time_target: ['elapsed_time_target_seconds', 'Time target', 's'],
      exploration_cost_goal: ['cost_goal_usd', 'Cost target', ' USD'],
      exploration_cost_unknown: ['cost_goal_usd', 'Cost target', ' USD']
    }[code];
    const value = run.goals?.[goal[0]];
    const details = typeof value === 'number' && Number.isFinite(value) && value > 0
      ? [`${goal[1]}: ${value}${goal[2]}`] : [];
    return state(label, 'warning', message, ['work-settings', 'prepare-request'], details);
  }
  if (['input_policy_blocked', 'context_preflight_blocked'].includes(code)) return state('Input check blocked', 'warning',
    'The estimated input exceeded the selected budget before the next model call. Review the input budget or prepare a smaller request. This is a local check, not a confirmed provider rejection.', ['limits', 'prepare-request']);
  if (code === 'resume_evidence_changed') {
    const message = workspaceEvidenceMessages.get(run.failure?.evidence_issue)
      ?? 'Helios could not confirm the files or search results used by this work. Review the Workspace before preparing a new request.';
    return neutral('Workspace evidence changed', 'info', message, ['workspace', 'prepare-request']);
  }
  if (['authority_changed', 'conversation_changed', 'context_recovery_unavailable', 'resume_context_changed'].includes(code)) return neutral('Context changed', 'info',
    'The conversation or tool context changed. Further work stopped; this attempt is not resumed automatically. Review the current input and tool settings before preparing a new request.', ['workspace', 'prepare-request']);
  const localToolFailure = code === 'project_tool_unavailable' || code.startsWith('mcp_');
  if (code.startsWith('provider_') || localToolFailure || code === 'request_failed' || code === 'connection_not_configured') {
    const fallback = localToolFailure ? 'Explore project could not complete its local session. Review Workspace availability before preparing a new request.'
      : 'The model provider did not complete this request. Recorded work and usage are retained.';
    const feedback = describeRequestError({ ...run.failure, code }, fallback);
    const actions = feedback.actions.filter(action => Object.hasOwn(WORK_ACTION_LABELS, action));
    return state(feedback.title, 'error', feedback.message, [...new Set([...actions, 'prepare-request'])], feedback.details);
  }
  if (compatibilityReasons.has(code)) return state('Model response incompatible', 'error',
    'The model response could not be used for the selected tools. Review deployment compatibility before trying again. Recorded work and usage are retained; no automatic retry was made.', ['connections', 'usage', 'prepare-request']);
  return run.status === 'stopped'
    ? neutral('Run stopped', 'circle-stop', 'This attempt stopped before a final answer was saved. Review its work process before preparing a new request.', ['work-settings', 'prepare-request'])
    : state('Run failed', 'error', 'This attempt could not finish. Recorded work and usage are retained; no automatic retry was made.', ['usage', 'connections', 'prepare-request']);
}

export function workStepStatus(status) {
  const labels = { completed: 'Completed', failed: 'Failed', stopped: 'Stopped', cancelled: 'Cancelled', interrupted: 'Interrupted',
    in_progress: 'In progress', pending: 'Pending', superseded: 'Not executed', approval_denied: 'Denied',
    skipped_after_denial: 'Skipped after denial', skipped_after_group_pause: 'Skipped on pause', skipped_after_workspace_change: 'Skipped after Workspace change' };
  return Object.hasOwn(labels, status) ? labels[status] : 'Status unavailable';
}
