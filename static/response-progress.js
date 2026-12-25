/* Present observable request phases and elapsed time without estimating completion or model reasoning. */

const phaseLabels = {
  preparing: 'Preparing request',
  waiting: 'Waiting for model',
  receiving: 'Receiving response',
  finalizing: 'Finalizing response',
  stopping: 'Stopping',
  pausing: 'Pause requested · finishing current step',
  reasoning: 'Receiving reasoning summary',
  summarizing: 'Generating memory summary · Additional model call'
};
const toolProgress = {
  helios_project_list_files: 'Listing files',
  helios_project_search_filename: 'Searching filenames',
  helios_project_search_text: 'Searching project',
  helios_project_read_file: 'Reading file',
  helios_project_edit_file: 'Editing file',
  helios_project_create_file: 'Creating file',
  helios_project_rename_file: 'Renaming file',
  helios_project_delete_file: 'Deleting file'
};

export function memoryWaitingLabel(source) {
  if (source === 'original_history') return `${phaseLabels.waiting} · Using original history`;
  if (source === 'saved_summary' || source === 'new_summary') {
    return `${phaseLabels.waiting} · Using conversation memory`;
  }
  return phaseLabels.waiting;
}

export function workProgressLabel(event = {}, goals) {
  if (event.type === 'cancel_requested') return phaseLabels.stopping;
  if (event.type === 'pause_requested') return phaseLabels.pausing;
  if (event.type === 'reasoning_summary') return phaseLabels.reasoning;
  if (event.type === 'work_output') return 'Receiving model update';
  if (event.type === 'work_usage') return 'Processing model response';
  if (event.type === 'delta') return phaseLabels.finalizing;
  if (event.phase === 'model') return phaseLabels.waiting;
  if (event.phase === 'workspace_refreshed') {
    const used = event.automatic_refresh_count;
    const limit = goals?.automatic_refresh_limit;
    return Number.isSafeInteger(used) && used > 0 && Number.isSafeInteger(limit) && limit >= used
      ? `Workspace refreshed · ${used} of ${limit}` : 'Using updated Workspace evidence';
  }
  if (event.phase === 'tool_completed' && event.approval_outcome === 'skipped_after_workspace_change') return 'Workspace changed';
  if (event.phase === 'tool_completed') return event.failed ? 'Tool reported a problem' : 'Preparing next step';
  if (event.phase === 'tool' || event.phase === 'tool_progress') {
    const label = Object.hasOwn(toolProgress, event.name) ? toolProgress[event.name] : 'Running tool';
    const { processed, unit } = event.progress || {};
    if (!Number.isSafeInteger(processed) || processed < 1) return label;
    const count = processed.toLocaleString();
    if (unit === 'files') return `${label} · ${count} ${processed === 1 ? 'file' : 'files'} checked`;
    if (unit === 'bytes') return `${label} · ${count} ${processed === 1 ? 'byte' : 'bytes'} processed`;
    return label;
  }
  return phaseLabels.preparing;
}

export function createResponseProgress({ startedAt = Date.now(), label = phaseLabels.preparing } = {}) {
  const el = document.createElement('div');
  el.className = 'response-progress';
  const indicator = document.createElement('span');
  indicator.className = 'response-progress-indicator';
  indicator.setAttribute('aria-hidden', 'true');
  const status = document.createElement('span');
  status.className = 'response-progress-label';
  status.setAttribute('role', 'status');
  status.setAttribute('aria-live', 'polite');
  const clock = document.createElement('span');
  clock.className = 'response-progress-clock';
  clock.setAttribute('role', 'timer');
  clock.setAttribute('aria-live', 'off');
  clock.title = 'Elapsed time for this request';
  el.append(indicator, status, clock);
  const source = typeof startedAt === 'number' ? startedAt : Date.parse(startedAt);
  const initialElapsed = Number.isFinite(source) ? Math.max(0, Date.now() - source) : 0;
  const baseline = performance.now();
  let timer = null;
  let destroyed = false;

  function tick() {
    if (destroyed) return;
    const seconds = Math.floor((initialElapsed + Math.max(0, performance.now() - baseline)) / 1000);
    const minutes = Math.floor(seconds / 60);
    clock.textContent = `${minutes}:${String(seconds % 60).padStart(2, '0')}`;
    clock.setAttribute('aria-label', `Elapsed time: ${seconds} ${seconds === 1 ? 'second' : 'seconds'}`);
  }

  function pause() {
    if (timer != null) clearInterval(timer);
    timer = null;
  }

  function resume() {
    pause();
    if (destroyed || document.hidden) return;
    tick();
    timer = setInterval(tick, 1000);
  }

  function update(phase) {
    if (destroyed) return;
    const text = Object.hasOwn(phaseLabels, phase) ? phaseLabels[phase] : phase;
    if (status.textContent !== text) status.textContent = text;
    el.dataset.stopping = String(text === phaseLabels.stopping);
  }

  document.addEventListener('visibilitychange', resume);
  update(label);
  tick();
  resume();
  return { el, update,
    destroy() {
      if (destroyed) return;
      destroyed = true;
      pause();
      document.removeEventListener('visibilitychange', resume);
      el.remove();
    }
  };
}
