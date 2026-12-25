/* Describe shared context settings, memory states, and structured request feedback for the interface. */

export const PREFLIGHT_HELP = {
  warn: 'Warns when estimated input exceeds the selected limits and allows the request to continue.',
  block: 'Stops requests when estimated input exceeds the selected limits.',
  off: 'Skips input budget checks. Output limits, attachment checks, and memory settings still apply.'
};

export function describeMemoryState(policy) {
  if (policy?.use_saved_summaries === false && policy?.enabled) return 'Original history · Automatic summaries inactive';
  if (policy?.use_saved_summaries) {
    if (policy.state === 'needs_info') return 'Saved summaries allowed · New summaries need setup';
    if (policy.reason === 'threshold_disabled') return 'Saved summaries allowed · Summary trigger is 0';
    if (policy.generation_enabled === false) return 'Saved summaries allowed · New summaries inactive';
  }
  if (policy?.generation_enabled && policy?.background_enabled === false) return 'Generation allowed · Background checks off';
  const states = {
    ready: 'Ready · Automatic summaries allowed',
    needs_info: 'New summaries need deployment information',
    stopped: 'Stopped · New summaries unavailable'
  };
  return states[policy?.state] || (policy?.reason === 'threshold_disabled'
    ? 'Paused · Summary trigger is 0' : 'Off · Original history will be sent');
}

function cleanText(value) {
  return typeof value === 'string' ? value.trim() : '';
}

function tokenLimit(value, label) {
  return Number.isSafeInteger(value) && value >= 0 ? `${label}: ${value.toLocaleString()} tokens` : '';
}

const PROVIDER_TITLES = {
  connection_not_configured: 'Connection needs setup',
  provider_authentication_failed: 'Provider authentication failed',
  provider_permission_denied: 'Provider access denied',
  provider_resource_not_found: 'Provider resource or API route not found',
  provider_deployment_not_found: 'Deployment not found',
  provider_throttled: 'Provider request throttled',
  provider_quota_exceeded: 'Provider quota limit reported',
  provider_timeout: 'Provider request timed out',
  provider_connection_failed: 'Provider connection failed',
  provider_unavailable: 'Provider unavailable',
  provider_invalid_request: 'Provider rejected the request',
  provider_output_limit_reached: 'Response reached the output limit',
  provider_content_filtered: 'Request or response filtered',
  provider_response_incomplete: 'Response incomplete',
  provider_response_empty: 'Response contains no text',
  provider_stream_interrupted: 'Response stream interrupted',
  provider_error: 'Provider request failed',
};

const PROJECT_TOOL_OUTCOMES = {
  mcp_startup_failed: ['Explore project could not start', 'The local project tool server could not start.'],
  mcp_startup_timeout: ['Explore project startup timed out', 'The local project tool server did not start in time.'],
  mcp_tool_timeout: ['Explore project tool timed out', 'The local project tool call did not finish in time.'],
  mcp_tool_contract_changed: ['Explore project tool contract mismatch', 'The local project tool contract does not match this app.'],
  mcp_server_exited: ['Explore project tool server disconnected', 'The local project tool server disconnected unexpectedly.']
};

function recoveryActions(code) {
  if (code.startsWith('handoff_')) return ['model', 'connections', 'usage'];
  if (code.startsWith('conversation_profile_')) return ['model', 'connections'];
  if (['connection_not_configured', 'provider_authentication_failed', 'provider_permission_denied', 'provider_resource_not_found', 'provider_deployment_not_found'].includes(code)) return ['connections'];
  if (['provider_throttled', 'provider_quota_exceeded', 'provider_timeout', 'provider_connection_failed', 'provider_unavailable', 'provider_stream_interrupted', 'provider_error', 'request_failed'].includes(code)) return ['usage', 'connections'];
  if (code === 'provider_context_length_exceeded') return ['question', 'attachments', 'connections'];
  if (code === 'provider_invalid_request') return ['question', 'attachments', 'connections'];
  if (code === 'provider_output_limit_reached') return ['question', 'output', 'connections'];
  if (code === 'provider_content_filtered') return ['question', 'usage', 'connections'];
  if (['provider_response_incomplete', 'provider_response_empty'].includes(code)) return ['question', 'usage'];
  if (code === 'context_preflight_blocked') return ['question', 'limits'];
  if (['approval_unavailable', 'edit_approval_unavailable', 'project_write_platform_unsupported'].includes(code)) return ['workspace'];
  if (code.startsWith('attachment_')) return ['attachments', 'connections'];
  if (code === 'context_recovery_unavailable') return ['question', 'usage'];
  return [];
}

export function describeRequestError(payload, fallback = 'Request failed.', status = '') {
  const detail = payload?.detail ?? payload;
  let message = cleanText(detail);
  if (Array.isArray(detail)) {
    message = detail.map((item) => {
      const text = cleanText(item?.msg);
      const location = Array.isArray(item?.loc)
        ? item.loc.filter((part) => typeof part === 'string' || typeof part === 'number').join('.') : '';
      return text && location ? `${location}: ${text}` : text;
    }).filter(Boolean).join('; ');
  } else if (detail && typeof detail === 'object') {
    message = cleanText(detail.message);
  }

  const code = cleanText(detail?.code);
  const blocked = ['context_preflight_blocked', 'handoff_input_blocked', 'resume_refresh_input_blocked'].includes(code);
  const localToolFailure = code === 'project_tool_unavailable' || code.startsWith('mcp_');
  const localTool = Object.hasOwn(PROJECT_TOOL_OUTCOMES, code) ? PROJECT_TOOL_OUTCOMES[code] : null;
  let title = localTool?.[0] || (Object.hasOwn(PROVIDER_TITLES, code) ? PROVIDER_TITLES[code] : '') || (blocked ? 'Input check blocked'
    : code === 'provider_context_length_exceeded' ? 'Provider context limit exceeded'
    : code === 'context_recovery_unavailable' ? 'One-time recovery unavailable'
    : code === 'conversation_request_in_progress' ? 'Conversation request in progress'
    : code === 'work_context_unavailable' ? 'Saved work unavailable'
    : code === 'work_run_paused' ? 'Conversation paused'
    : code === 'work_run_waiting_approval' ? 'Conversation waiting for approval'
    : code === 'project_write_platform_unsupported' ? 'Edit files unavailable'
    : code === 'edit_approval_unavailable' ? 'File change approval unavailable'
    : code === 'approval_unavailable' ? 'Read approval unavailable'
    : code === 'approval_not_stale' ? 'No Workspace change detected'
    : code === 'approval_conflict' ? 'Pending approval changed'
    : code === 'approval_action_changed' ? 'Approval target changed'
    : code === 'approval_context_changed' ? 'Approval context changed'
    : code === 'conversation_profile_changed' ? 'Model selection changed'
    : code === 'conversation_profile_unavailable' ? 'Model profile unavailable'
    : code === 'conversation_profile_save_failed' ? 'Model selection not saved'
    : code === 'handoff_conflict' ? 'Saved continuation changed'
    : code === 'handoff_target_unavailable' ? 'Selected model unavailable'
    : code === 'handoff_memory_policy' ? 'Selected model memory permission'
    : code === 'handoff_target_changed' ? 'Selected model settings changed'
    : code === 'handoff_output_unusable' ? 'Model response incompatible'
    : code === 'resume_evidence_changed' ? 'Workspace evidence changed'
    : code === 'attachment_model_unsupported' ? 'Attachment unsupported by model'
    : localToolFailure ? 'Explore project unavailable'
    : code.startsWith('attachment_') ? 'Attachment request failed' : 'Request failed');
  if (detail?.phase === 'summary') title = `Memory summary: ${title}`;
  const details = [];
  const path = cleanText(detail?.path);
  if (path) details.push(`Affected file: ${path}`);
  if (Array.isArray(detail?.paths)) {
    const paths = [...new Set(detail.paths.map(cleanText).filter(Boolean))];
    if (paths.length) details.push(`Selected attachments: ${paths.join(', ')}`);
  }
  if (blocked) {
    details.push('The input check uses local estimates. This is not a confirmed rejection by the model.');
    details.push(tokenLimit(detail.input_budget ?? detail.assessment?.input_budget, 'Selected input budget'));
    details.push(tokenLimit(detail.declared_model_input_limit ?? detail.assessment?.declared_model_input_limit, 'Declared model input limit'));
  }
  if (code === 'provider_context_length_exceeded') {
    if (detail.recovery?.available === false && cleanText(detail.recovery.reason)) details.push(cleanText(detail.recovery.reason));
  }
  if (code.startsWith('provider_') || detail?.category === 'attachment') {
    const httpStatus = Number.isInteger(detail.http_status) && detail.http_status >= 100 && detail.http_status <= 599 ? detail.http_status : null;
    const requestId = /^[A-Za-z0-9._-]{1,256}$/.test(cleanText(detail.request_id)) ? cleanText(detail.request_id) : '';
    const retry = typeof detail.retry_after_seconds === 'number' && Number.isFinite(detail.retry_after_seconds) && detail.retry_after_seconds >= 0
      ? `${detail.retry_after_seconds.toLocaleString(undefined, { maximumFractionDigits: 3 })} seconds` : '';
    if (httpStatus !== null) details.push(`Provider HTTP status: ${httpStatus}`);
    if (requestId) details.push(`Request ID: ${requestId}`);
    if (retry) details.push(`Retry-after: ${retry}`);
    if (['failed', 'incomplete', 'cancelled', 'completed'].includes(detail.response_status)) details.push(`Provider response: ${detail.response_status}`);
    if (detail.phase === 'summary') details.push('The summary did not complete. No reply retry was started. Any recorded summary usage is retained.');
    details.push('No automatic retry was made.');
  }
  if (localToolFailure) details.push('Recorded work and usage are retained.', 'No automatic retry was made.');
  const statusAlreadyShown = status === `HTTP ${detail?.http_status}` && details.includes(`Provider HTTP status: ${detail?.http_status}`);
  if (status && !statusAlreadyShown) details.push(status);
  return { title, message: message || localTool?.[1] || fallback, details: details.filter(Boolean),
    ...(blocked || ['work_run_paused', 'work_run_waiting_approval', 'work_context_unavailable'].includes(code) || code.startsWith('handoff_') || code.startsWith('approval_') ? { tone: 'warning' } : {}),
    actions: localToolFailure ? ['workspace', 'usage'] : recoveryActions(code),
    ...(code === 'provider_context_length_exceeded' && detail.recovery?.available === true ? { recovery: detail.recovery } : {}) };
}

export function describeContextWarning(event, policy = null) {
  const details = [
    tokenLimit(policy?.estimated_input_tokens, 'Approximate input'),
    tokenLimit(policy?.input_budget, 'Selected input budget'),
    tokenLimit(policy?.declared_model_input_limit, 'Declared model input limit'),
    'Estimates may differ from provider-reported usage.',
  ].filter(Boolean);
  return {
    title: 'Input estimate warning',
    message: cleanText(event?.message) || 'The approximate input exceeds the selected input budget. Warning mode allows this request to continue.',
    details,
  };
}
