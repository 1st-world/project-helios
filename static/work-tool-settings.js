/* Own applied work-tool settings, modal drafts, and guarded dismissal. */

import { $, setStatusMessage, setText, toast } from './ui.js';
import { showActionDialog } from './dialogs.js';
import { initializeHelpPopovers } from './help-popovers.js';
import { createFieldValidation } from './field-validation.js';

const fields = [
  ['work-tools-call-limit', 'max_model_calls'],
  ['work-tools-time-target', 'elapsed_time_target_seconds'],
  ['work-tools-cost-target', 'cost_goal_usd']
];

export function createWorkToolSettings({ getWorkspace, isGenerating, editsEnabled = () => false }) {
  const dialog = $('#work-tools-settings-dialog');
  const form = $('#work-tools-settings-form');
  const approval = $('#work-tools-read-approval');
  const policy = $('#work-tools-change-policy');
  const refreshLimit = $('#work-tools-refresh-limit');
  const validation = createFieldValidation(form, updateValidity);
  initializeHelpPopovers(dialog);
  let applied = {};
  let readApproval = 'automatic';
  let changePolicy = 'refresh_evidence';
  let draftPolicy = changePolicy;
  let automaticLimit = 1;
  let opener = null;

  function effectivePolicy(value) {
    return value === 'refresh_and_replan' && !editsEnabled() ? 'refresh_evidence' : value;
  }

  function refreshEnabled() {
    return approval.value !== 'ask' && draftPolicy !== 'pause_for_review';
  }

  function hasChanges() {
    if (approval.value !== readApproval || (approval.value !== 'ask' && effectivePolicy(draftPolicy) !== effectivePolicy(changePolicy))) return true;
    if (refreshEnabled() && (refreshLimit.validity.badInput || refreshLimit.valueAsNumber !== automaticLimit)) return true;
    return fields.some(([id, key]) => {
      const input = $(`#${id}`);
      const value = input.value === '' ? undefined : input.valueAsNumber;
      return input.validity.badInput || value !== applied[key];
    });
  }

  function updateApplyButton() {
    $('#apply-work-tools-settings').disabled = isGenerating() || !hasChanges();
  }

  function policyHint(ask, value) {
    if (ask) return 'Work pauses when results become outdated. Reading again requires your approval.';
    if (value === 'pause_for_review') return 'Pause when results become outdated. Resume to refresh and continue.';
    if (value === 'refresh_and_replan') {
      return 'Recheck results and replan changes blocked by conflicts. New proposals require approval. Additional model calls may incur charges.';
    }
    return editsEnabled()
      ? 'Recheck outdated results. Conflicting file changes pause work. Additional model calls may incur charges.'
      : 'Recheck outdated results and continue. Additional model calls may incur charges.';
  }

  function updateState() {
    const busy = isGenerating();
    const visiblePolicy = effectivePolicy(draftPolicy);
    for (const [id] of fields) $(`#${id}`).disabled = busy;
    approval.disabled = busy;
    const ask = approval.value === 'ask';
    $('#work-tools-replan').hidden = !editsEnabled();
    policy.value = ask ? 'pause_for_review' : visiblePolicy;
    policy.disabled = busy || ask;
    const showRefreshLimit = refreshEnabled();
    refreshLimit.disabled = busy || !showRefreshLimit;
    const refreshRow = refreshLimit.closest('.work-tools-setting');
    if (refreshRow) refreshRow.hidden = !showRefreshLimit;
    setText($('#work-tools-change-policy-hint'), policyHint(ask, visiblePolicy));
    validation.refresh();
    updateApplyButton();
    const status = $('#work-tools-settings-status');
    const message = busy ? 'Settings are read-only while a response is being generated.' : '';
    setStatusMessage(status, message, 'info');
    $('#work-tools-workspace').textContent = getWorkspace().root || 'No Workspace connected. Choose one from the sidebar to use project tools.';
  }

  function restoreDraft() {
    validation.reset();
    approval.value = readApproval;
    draftPolicy = changePolicy;
    refreshLimit.value = String(automaticLimit);
    for (const [id, key] of fields) {
      const value = applied[key];
      $(`#${id}`).value = value == null ? '' : String(value);
    }
    updateState();
  }

  function integerRange(value) {
    return value > Number.MAX_SAFE_INTEGER
      ? `Enter a whole number no greater than ${Number.MAX_SAFE_INTEGER.toLocaleString()}`
      : 'Enter a whole number of at least 1';
  }

  function updateValidity() {
    refreshLimit.setCustomValidity('');
    if (refreshEnabled() && (!Number.isSafeInteger(refreshLimit.valueAsNumber) || refreshLimit.valueAsNumber < 1)) {
      refreshLimit.setCustomValidity(`${integerRange(refreshLimit.valueAsNumber)}.`);
    }
    for (const [id, key] of fields) {
      const input = $(`#${id}`);
      input.setCustomValidity('');
      const modelCallLimit = key === 'max_model_calls';
      if (input.validity.badInput || (input.value !== '' && (!Number.isFinite(input.valueAsNumber) || input.valueAsNumber <= 0
          || (modelCallLimit && !Number.isSafeInteger(input.valueAsNumber))))) {
        const range = modelCallLimit ? integerRange(input.valueAsNumber) : 'Enter a number greater than 0';
        input.setCustomValidity(`${range}, or leave blank for ${modelCallLimit ? 'no limit' : 'no target'}.`);
      }
    }
  }

  function beforeDialogClose() {
    if (!hasChanges()) return true;
    return showActionDialog({ title: 'Discard Work tools changes?',
      description: 'Discard your unapplied changes to Work tools settings?',
      confirmLabel: 'Discard changes', cancelLabel: 'Keep editing', danger: true });
  }

  function open({ focusLimits = false, returnFocus = null } = {}) {
    if (dialog.open) return;
    const popover = $('#work-tools');
    const active = document.activeElement;
    opener = returnFocus || (active && active !== document.body && !popover?.contains?.(active) ? active : null);
    popover.open = false;
    restoreDraft();
    dialog.showModal();
    if (focusLimits && !isGenerating()) $('#work-tools-call-limit').focus();
  }

  $('#work-tools-settings').onclick = () => open({ returnFocus: $('#work-tools-trigger') });
  form.addEventListener('input', updateApplyButton);
  form.addEventListener('change', ({ target }) => {
    if (target === policy && !policy.disabled) draftPolicy = policy.value;
    if (target === approval || target === policy) updateState();
    else updateApplyButton();
  });
  form.onsubmit = event => {
    event.preventDefault();
    if (isGenerating() || !hasChanges() || !validation.showErrors()) return;
    applied = Object.fromEntries(fields.map(([id, key]) => [key, $(`#${id}`).valueAsNumber])
      .filter(([, value]) => Number.isFinite(value)));
    readApproval = approval.value;
    if (readApproval !== 'ask' && effectivePolicy(draftPolicy) !== effectivePolicy(changePolicy)) {
      changePolicy = effectivePolicy(draftPolicy);
    }
    if (refreshEnabled()) automaticLimit = refreshLimit.valueAsNumber;
    dialog.close();
    toast('Work tools settings applied.', 'success');
  };
  document.addEventListener('workspace-change', updateState);
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    restoreDraft();
    const target = opener && opener.isConnected !== false ? opener : $('#work-tools-trigger');
    opener = null;
    target?.focus({ preventScroll: true });
  });
  restoreDraft();

  function workspaceChangePolicy() {
    return readApproval === 'ask' ? 'pause_for_review' : effectivePolicy(changePolicy);
  }

  function limits() {
    const goals = { ...applied };
    if (workspaceChangePolicy() !== 'pause_for_review' && automaticLimit !== 1) goals.automatic_refresh_limit = automaticLimit;
    return goals;
  }

  return { limits, readApproval: () => readApproval, workspaceChangePolicy, beforeDialogClose, updateState, open };
}
