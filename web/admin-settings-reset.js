'use strict';

// ===== タブ単位「既定に戻す」=====
// 欄を既定の値にするだけで確定は「保存」。欄を既定にしても save が null を送らない（固定中が残る）項目だけ _nullPlan に持ち、
// 保存時に欄が既定のままの項目だけ null を送る。API キー欄は対象外。
let _nullPlan = [];   // { tab, key, isDefault }。保存が成功した render() で空にする

function _planNull(tab, key, isDefault) {
  _nullPlan = _nullPlan.filter((p) => p.key !== key);
  _nullPlan.push({ tab, key, isDefault });
}
function _clearNullPlan(tab) {
  _nullPlan = _nullPlan.filter((p) => p.tab !== tab);
}
function nullPlanActive(tab) {
  return _nullPlan.some((p) => p.tab === tab && p.isDefault());
}
function applyNullPlan(body) {
  _nullPlan.forEach((p) => { if (p.isDefault()) body[p.key] = null; });
}

function _setVal(id, v) { const el = $(id); if (el) el.value = v; }
function _setChecked(id, v) { const el = $(id); if (el) el.checked = !!v; }
function _val(id) { return (($(id) || {}).value || '').trim(); }

function _markResetDone(resEl) {
  const el = $(resEl);
  if (el) { el.className = 'tres muted'; el.textContent = '既定の値を入れました。下の「保存」で確定します'; }
  refreshTabDots();
}

// 使えるモデルのセルを組み込み既定へ戻す（保存時 buildModelCatalogBody が既定と同じセルを外す）。
function _mcResetCell(provider, usage) {
  const b = (_mcBuiltin[provider] || {})[usage];
  if (!b) return;
  _mcState[provider] = _mcState[provider] || {};
  _mcState[provider][usage] = JSON.parse(JSON.stringify(b));
  _mcTouched.add(provider + '/' + usage);
}

function resetProviderTab() {
  const view = _view || {};
  _clearNullPlan('provider');
  const radios = document.querySelectorAll('#cloud-provider-radios input[data-cloud-provider]');
  if (radios.length) {
    radios.forEach((r) => { r.checked = r.dataset.cloudProvider === 'openai'; });
    _cloudProviderTouched = true;
  }
  if ((view.cloud || {}).provider_raw != null) _planNull('provider', 'cloud_provider', () => selectedCloudProvider() === 'openai');
  _setChecked('web-search-allowed', false);
  // 未設定のときの表示値は既定の接続先そのもの。固定中のときだけ空にして、保存で既定へ戻す。
  _setVal('cloud-ollama-url', _cloudBaseline.ollamaUrl === 'http://localhost:11434' ? _cloudBaseline.ollamaUrl : '');
  _setVal('cloud-ollama-allowlist', '');
  _setVal('webhook-allowlist', '');
  _setVal('embed-provider', '');
  _setVal('embed-ollama-url', '');
  const kind = document.querySelector('#openai-endpoint-radios input[data-openai-endpoint-kind="openai"]');
  if (kind) kind.checked = true;
  _setVal('openai-endpoint-base-url', '');
  _setVal('openai-endpoint-auth-header', 'bearer');
  _setVal('openai-endpoint-api-version', '');
  updateOpenaiEndpointFieldsVisibility();
  const cfg = (view.openai_endpoint || {}).configured || {};
  if (cfg.kind) _planNull('provider', 'openai_endpoint_kind', () => selectedOpenaiEndpointKind() === 'openai');
  if (cfg.base_url) _planNull('provider', 'openai_base_url', () => _val('openai-endpoint-base-url') === '');
  if (cfg.auth_header) {
    _planNull('provider', 'openai_auth_header', () => (_val('openai-endpoint-auth-header') || 'bearer') === 'bearer');
  }
  if (cfg.api_version) _planNull('provider', 'openai_api_version', () => _val('openai-endpoint-api-version') === '');
  _mcResetCell('openai', 'embed');
  syncEmbedDeploymentField();
  renderModelCatalogTable();
  _markResetDone('tab-reset-res-provider');
}

function _resetChatExamplesFields() {
  _clearNullPlan('chat');
  _setChecked('chat-examples-enabled', true);
  _setVal('chat-examples-items', '');
  const ce = (_view || {}).chat_examples || {};
  if (ce.configured != null) {
    _planNull('chat', 'chat_examples', () => !!($('chat-examples-enabled') || {}).checked && _collectChatExamplesItems().length === 0);
  }
}

function resetChatTab() {
  _CHAT_MAX_TURNS_FIELDS.forEach(({ id }) => _setVal(id, ''));
  _WORKSPACE_FIELDS.forEach(({ id }) => _setVal(id, ''));
  _resetChatExamplesFields();
  _markResetDone('tab-reset-res-chat');
}

function resetResearchTab() {
  _clearNullPlan('research');
  _DEPTH_BASE_FIELDS.forEach(({ id }) => _setVal(id, ''));
  _setVal('depth-base-codex-reasoning', '');
  _setVal('codex-mode', '');
  _setVal('codex-session-retention-days', '');
  _AGENTIC_BUDGET_FIELDS.forEach(({ id }) => _setVal(id, ''));
  _setVal('ext-codex-default-provider', '');
  if (((((_view || {}).ext_keys || {}).codex_default_model_provider) || {}).configured) {
    _planNull('research', 'codex_default_model_provider', () => _val('ext-codex-default-provider') === '');
  }
  _markResetDone('tab-reset-res-research');
}

function resetModelsTab() {
  // 保存時に既定と同じセルは外れ、全部外れれば model_catalog が null になる。
  const touched = new Set();
  [_mcState, _mcBuiltin, _mcConfiguredRaw || {}].forEach((cat) => {
    Object.keys(cat).forEach((provider) => Object.keys(cat[provider] || {}).forEach((usage) => touched.add(provider + '/' + usage)));
  });
  touched.forEach((key) => {
    const [provider, usage] = key.split('/');
    if ((_mcBuiltin[provider] || {})[usage]) _mcResetCell(provider, usage);
    else if (_mcState[provider]) delete _mcState[provider][usage];
    _mcTouched.add(key);
  });
  renderModelCatalogTable();
  syncEmbedDeploymentField();
  _markResetDone('tab-reset-res-models');
}

function resetIngestTab() {
  const view = _view || {};
  _clearNullPlan('ingest');
  _setVal('embed-parallel', '');
  _setVal('embed-dim', '');
  EMBED_TUNING.forEach(({ id }) => _setVal(id, ''));

  const arms = view.arms || {};
  const armsDefault = [...(arms.env_default || [])].sort();
  document.querySelectorAll('#arms-list input[data-arm]').forEach((el) => {
    el.checked = armsDefault.includes(el.dataset.arm);
  });
  if (arms.configured != null) {
    _planNull('ingest', 'arms_enabled', () => JSON.stringify([...collectArms()].sort()) === JSON.stringify(armsDefault));
  }

  const lb = view.legacy_backend;
  if (lb && Array.isArray(lb.options) && lb.options.length) {
    const legacyDefault = lb.default || 'none';
    document.querySelectorAll('#legacy-radios input[data-legacy]').forEach((el) => {
      el.checked = el.dataset.legacy === legacyDefault;
    });
    if (lb.configured != null) _planNull('ingest', 'legacy_backend', () => collectLegacy() === legacyDefault);
  }

  const vlm = view.vlm;
  if (vlm && vlm.effective) {
    const d = vlm.default || {};
    const defProvider = d.provider === 'openai' ? 'openai' : 'ollama';
    _setVal('vlm-provider', defProvider);
    _setVal('vlm-model', d.model || '');
    _setChecked('vlm-cloud-allowed', d.cloud_allowed);
    updateVlmKeyHint();
    updateVlmUrlHint();
    if (vlm.configured != null) {
      _planNull('ingest', 'vlm', () => {
        const cur = collectVlm();
        return cur.provider === defProvider && (!cur.model || cur.model === (d.model || ''))
          && cur.cloud_allowed === !!d.cloud_allowed;
      });
    }
  }

  const rr = view.rag_llm_render;
  if (rr) {
    _setChecked('rag-llm-render', rr.default);
    if (rr.configured != null) {
      _planNull('ingest', 'rag_llm_render', () => !!($('rag-llm-render') || {}).checked === !!rr.default);
    }
  }
  resetOcrSwitch(view);
  _markResetDone('tab-reset-res-ingest');
}

// 外部連携（API キー）タブ。利用者のキー発行の許可と呼び出し上限だけが対象。
function resetExtKeysTab() {
  _setChecked('ext-keys-user-allowed', false);
  drawFeatures('key-ceiling', Object.keys(keyFeatures));
  _setVal('ext-keys-user-quota-default', '');
  _markResetDone('tab-reset-res-extkeys');
}

const _TAB_RESET_HANDLERS = {
  provider: resetProviderTab, research: resetResearchTab, chat: resetChatTab, models: resetModelsTab,
  ingest: resetIngestTab, extkeys: resetExtKeysTab, logs: logSettings.reset,
};
document.querySelectorAll('[data-reset-tab]').forEach((b) => {
  const handler = _TAB_RESET_HANDLERS[b.dataset.resetTab];
  if (handler) b.addEventListener('click', handler);
});

// チャットの質問例カードだけの「未設定に戻す」。
const _chatExamplesReset = $('chat-examples-reset');
if (_chatExamplesReset) _chatExamplesReset.addEventListener('click', () => {
  _resetChatExamplesFields();
  _markResetDone('chat-examples-reset-res');
});
