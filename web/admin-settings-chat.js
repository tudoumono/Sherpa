'use strict';

// 「チャットと個人ファイル」タブ。接続設定と独立して描画・リセットする。
function renderChatTab(view) {
  renderChatMaxTurns(view.chat_max_turns);
  renderWorkspace(view.workspace);
  renderChatExamples(view.chat_examples);
}

// 同時実行の上限（chat_max_turns）。renderDepthProfile/collectDepthProfile/depthProfileChanged と同じ流儀。「チャットと個人ファイル」タブのカード。
function renderChatMaxTurns(cmt) {
  cmt = cmt || {};
  _chatMaxTurnsBaseline = {};
  _CHAT_MAX_TURNS_FIELDS.forEach(({ view, put, id }) => {
    const info = cmt[view] || {};
    const input = $(id);
    if (input) input.value = info.configured != null ? info.configured : '';
    _chatMaxTurnsBaseline[put] = info.configured != null ? String(info.configured) : '';
    const hint = $(id + '-hint');
    if (hint) {
      hint.textContent = info.configured != null
        ? `この値で固定中です（既定値: ${info.default}）。`
        : `未設定です（組み込みの既定 ${info.effective} が適用されます）。`;
    }
  });
}
function collectChatMaxTurns(body) {
  _CHAT_MAX_TURNS_FIELDS.forEach(({ put, id }) => {
    const v = (($(id) || {}).value || '').trim();
    if (v !== (_chatMaxTurnsBaseline[put] || '')) body[put] = v === '' ? null : Number(v);
  });
}
function chatMaxTurnsChanged() {
  return _CHAT_MAX_TURNS_FIELDS.some(({ put, id }) =>
    ((($(id) || {}).value || '').trim()) !== (_chatMaxTurnsBaseline[put] || ''));
}
// validateDepthProfileInputs と同じ流儀。
function validateChatMaxTurnsInputs() {
  const errors = [];
  _CHAT_MAX_TURNS_FIELDS.forEach(({ id, label }) => {
    const el = $(id);
    if (!el) return;
    const raw = (el.value || '').trim();
    if (raw === '') return;
    const n = Number(raw);
    const lo = Number(el.min), hi = Number(el.max);
    if (!Number.isFinite(n) || !Number.isInteger(n) || n < lo || n > hi) {
      errors.push(`${label}は${lo}〜${hi}の整数で指定してください`);
    }
  });
  return errors;
}

// 個人ファイル（workspace）。renderChatMaxTurns と同じ流儀（表示単位は MB／日）。
function renderWorkspace(ws) {
  ws = ws || {};
  _workspaceBaseline = {};
  _WORKSPACE_FIELDS.forEach(({ view, put, id, unit, unitLabel }) => {
    const info = ws[view] || {};
    const shown = info.configured != null ? Math.round(info.configured / unit) : '';
    const input = $(id);
    if (input) input.value = shown;
    _workspaceBaseline[put] = shown === '' ? '' : String(shown);
    const hint = $(id + '-hint');
    if (hint) {
      const dflt = Math.round(info.default / unit);
      hint.textContent = info.configured != null
        ? `この値で固定中です（既定値: ${dflt}${unitLabel}）。`
        : `未設定です（組み込みの既定 ${Math.round(info.effective / unit)}${unitLabel} が適用されます）。`;
    }
  });
}
function collectWorkspace(body) {
  _WORKSPACE_FIELDS.forEach(({ put, id, unit }) => {
    const v = (($(id) || {}).value || '').trim();
    if (v !== (_workspaceBaseline[put] || '')) body[put] = v === '' ? null : Math.round(Number(v) * unit);
  });
}
function workspaceChanged() {
  return _WORKSPACE_FIELDS.some(({ put, id }) =>
    ((($(id) || {}).value || '').trim()) !== (_workspaceBaseline[put] || ''));
}
function validateWorkspaceInputs() {
  const errors = [];
  _WORKSPACE_FIELDS.forEach(({ id, label, unitLabel }) => {
    const el = $(id);
    if (!el) return;
    const raw = (el.value || '').trim();
    if (raw === '') return;
    const n = Number(raw);
    const lo = Number(el.min), hi = Number(el.max);
    if (!Number.isFinite(n) || !Number.isInteger(n) || n < lo || n > hi) {
      errors.push(`${label}は${lo}〜${hi}（${unitLabel}）の整数で指定してください`);
    }
  });
  return errors;
}

// チャット画面のクイック入力例（chat_examples）。「チャットと個人ファイル」タブのカード。
function renderChatExamples(ce) {
  ce = ce || {};
  const configured = ce.configured;
  const enabledInput = $('chat-examples-enabled');
  const itemsInput = $('chat-examples-items');
  const enabled = configured != null ? (configured.enabled !== false) : true;
  const items = configured != null ? (configured.items || []) : [];
  if (enabledInput) enabledInput.checked = enabled;
  if (itemsInput) itemsInput.value = items.join('\n');
  _chatExamplesBaseline = { enabled, items };
  const status = $('chat-examples-status');
  if (status) {
    status.textContent = configured != null
      ? `固定中です（${(ce.effective || []).length ? (ce.effective || []).length + '件を表示' : '非表示'}）。`
      : `未設定です（組み込みの既定 ${(ce.default || []).length}例が表示されます）。`;
  }
}
function _collectChatExamplesItems() {
  return (($('chat-examples-items') || {}).value || '').split('\n')
    .map((s) => s.trim()).filter((s) => s !== '');
}
function collectChatExamples() {
  return { enabled: !!($('chat-examples-enabled') || {}).checked, items: _collectChatExamplesItems() };
}
function chatExamplesChanged() {
  const enabledNow = !!($('chat-examples-enabled') || {}).checked;
  const itemsNow = _collectChatExamplesItems();
  return enabledNow !== _chatExamplesBaseline.enabled
    || JSON.stringify(itemsNow) !== JSON.stringify(_chatExamplesBaseline.items);
}
