/* Navigate Settings categories, preserve disclosure state, and connect display and timezone preferences, app policy editing, and usage visibility. */

import { $, toast } from './ui.js';
import { createAppSettings } from './app-settings.js';
import { initializeFontSettings, initializeFontSizeSettings } from './font-settings.js';
import { createDisclosure } from './disclosure.js';
import { initializeTimezoneSettings } from './timezone.js';
import { initializeHelpPopovers } from './help-popovers.js';
import { initializeStorageDiagnostics } from './storage-diagnostics.js';
import { initializeStorageUsage } from './storage-usage.js';
import { initializeStorageCleanup } from './storage-cleanup.js';
import { initializeTokenizerSettings } from './tokenizer-settings.js';

const panelScrollPositions = new Map();

function panelScroller(panel) {
  return panel.querySelector('.settings-editor-body') || panel;
}

function initializeSettingsDisclosures() {
  const dialog = $('#settings-dialog');
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const disclosures = [...dialog.querySelectorAll('.settings-disclosure')].map(group => {
    const body = group.querySelector(':scope > .settings-disclosure-body');
    const header = group.querySelector(':scope > .settings-disclosure-header');
    const button = header.querySelector('.settings-disclosure-toggle');
    return { group, controller: createDisclosure(group, body, reducedMotion, { header, button }) };
  });
  dialog.addEventListener('settings-panel-change', () => {
    disclosures.filter(({ group }) => group.closest('.settings-panel').hidden).forEach(({ controller }) => controller.finish());
  });
  dialog.addEventListener('close', () => {
    if (!dialog.open) disclosures.forEach(({ controller }) => controller.finish());
  });
}

export function selectSettingsPanel(name, focus = false) {
  const tabs = [...document.querySelectorAll('[data-settings-tab]')];
  const selectedTab = tabs.find((tab) => tab.dataset.settingsTab === name);
  if (!selectedTab) return;

  tabs.forEach((tab) => {
    const selected = tab === selectedTab;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
    const panel = $(`#${tab.getAttribute('aria-controls')}`);
    if (!panel.hidden) panelScrollPositions.set(panel.id, panelScroller(panel).scrollTop);
    panel.hidden = !selected;
    if (selected) panelScroller(panel).scrollTop = panelScrollPositions.get(panel.id) || 0;
  });

  if (focus) selectedTab.focus();
  $('#settings-dialog').dispatchEvent(new CustomEvent('settings-panel-change', { detail: { name } }));
}

export function initializeSettings({ onConversationUsageVisibilityChange, onResponseUsageVisibilityChange, onConversationsRemoved, hasUnsavedProfileChanges, isProfileSaving }) {
  initializeFontSettings();
  initializeFontSizeSettings();
  initializeTimezoneSettings();
  initializeStorageDiagnostics($('#settings-dialog'));
  initializeStorageUsage($('#settings-dialog'));
  const canCloseStorageCleanup = initializeStorageCleanup($('#settings-dialog'));
  document.addEventListener('storage-cleanup-complete', event => {
    if (event.detail.kind === 'conversations') onConversationsRemoved(event.detail.removedIds);
  });
  initializeTokenizerSettings($('#settings-dialog'));
  initializeSettingsDisclosures();
  const help = initializeHelpPopovers($('#settings-dialog'));
  $('#settings-dialog').addEventListener('settings-panel-change', help.close);
  const appSettings = createAppSettings({ hasUnsavedProfileChanges, isProfileSaving });
  appSettings.init();
  const tabs = [...document.querySelectorAll('[data-settings-tab]')];
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => selectSettingsPanel(tab.dataset.settingsTab));
    tab.addEventListener('keydown', (event) => {
      let nextIndex;
      if (event.key === 'ArrowRight') nextIndex = (index + 1) % tabs.length;
      else if (event.key === 'ArrowLeft') nextIndex = (index - 1 + tabs.length) % tabs.length;
      else if (event.key === 'Home') nextIndex = 0;
      else if (event.key === 'End') nextIndex = tabs.length - 1;
      else if (['ArrowUp', 'ArrowDown'].includes(event.key)) {
        const columns = getComputedStyle(tab.parentElement).gridTemplateColumns.split(' ').length;
        if (columns >= tabs.length) return;
        const rows = Math.ceil(tabs.length / columns);
        const row = Math.floor(index / columns);
        const nextRow = (row + (event.key === 'ArrowDown' ? 1 : -1) + rows) % rows;
        nextIndex = Math.min(nextRow * columns + index % columns, tabs.length - 1);
      }
      else return;

      event.preventDefault();
      selectSettingsPanel(tabs[nextIndex].dataset.settingsTab, true);
    });
  });

  const usageToggle = $('#show-conversation-usage');
  usageToggle.checked = localStorage.getItem('helios.showConversationUsage') !== 'false';
  onConversationUsageVisibilityChange(usageToggle.checked);
  usageToggle.addEventListener('change', () => {
    localStorage.setItem('helios.showConversationUsage', String(usageToggle.checked));
    onConversationUsageVisibilityChange(usageToggle.checked);
  });

  const responseToggle = $('#show-response-usage');
  const responseKey = 'helios.showResponseUsage';

  function restoreResponseUsage() {
    try { responseToggle.checked = localStorage.getItem(responseKey) !== 'false'; }
    catch { responseToggle.checked = true; }
    onResponseUsageVisibilityChange(responseToggle.checked);
  }

  restoreResponseUsage();
  responseToggle.addEventListener('change', () => {
    onResponseUsageVisibilityChange(responseToggle.checked);
    try { localStorage.setItem(responseKey, String(responseToggle.checked)); }
    catch { toast('Your browser could not save the response usage preference. It applies for this session only.', 'error'); }
  });
  window.addEventListener('storage', event => {
    if (event.key === responseKey || event.key === null) restoreResponseUsage();
  });
  return { beforeDialogClose: appSettings.beforeDialogClose, canCloseStorageCleanup };
}
