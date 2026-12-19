'use strict';

// ===== OpenAI 互換 API の接続先（本家／Azure OpenAI／その他 OpenAI 互換） =====

function selectedOpenaiEndpointKind() {
  const el = document.querySelector('#openai-endpoint-radios input[data-openai-endpoint-kind]:checked');
  return el ? el.dataset.openaiEndpointKind : 'openai';
}

function renderOpenaiEndpointRadios(oe) {
  const wrap = $('openai-endpoint-radios');
  if (!wrap) return;
  const kinds = ['openai', 'azure'];
  const current = (oe.effective || {}).kind || 'openai';
  if (current === 'custom') kinds.push(current);
  wrap.innerHTML = kinds.map((k) => {
    const meta = OPENAI_ENDPOINT_KIND_LABELS[k] || { label: k };
    const checked = k === current ? ' checked' : '';
    return `<label class="cloud-provider-row">`
      + `<input type="radio" name="openai-endpoint-kind" data-openai-endpoint-kind="${esc(k)}"${checked}>`
      + `<span><span class="arm-t">${esc(meta.label)}</span></span></label>`;
  }).join('');
}

// 「OpenAI 本家」選択時は base URL 等の詳細欄を隠す（本家以外を選んだときだけ必要な設定のため）。
function updateOpenaiEndpointFieldsVisibility() {
  const fields = $('openai-endpoint-fields');
  if (fields) fields.hidden = selectedOpenaiEndpointKind() === 'openai';
}

// 埋め込みのデプロイ名欄は「使えるモデル」（model_catalog.openai.embed）の値の唯一の表示先。
// どちらの面で編集しても _mcState が単一の真実源のため、変更時はこの関数で表示を同期する。
function syncEmbedDeploymentField() {
  const el = $('openai-endpoint-embed-deployment');
  if (el) el.value = ((_mcState.openai || {}).embed || {}).default || '';
}

function renderOpenaiEndpoint(oe) {
  oe = oe || {};
  renderOpenaiEndpointRadios(oe);
  const cfg = oe.configured || {};
  const baseUrl = $('openai-endpoint-base-url');
  if (baseUrl) baseUrl.value = cfg.base_url || '';
  const authHeader = $('openai-endpoint-auth-header');
  if (authHeader) authHeader.value = cfg.auth_header || 'bearer';
  const apiVersion = $('openai-endpoint-api-version');
  if (apiVersion) apiVersion.value = cfg.api_version || '';
  syncEmbedDeploymentField();
  updateOpenaiEndpointFieldsVisibility();
  const res = $('openai-endpoint-test-res');
  if (res) { res.className = 'tres muted'; res.textContent = ''; }
}

// 保存（collectOpenaiEndpoint）と接続テストが共有する pending 生成処理。フォームの現在値を返す。
// 「本家」選択時は他の3項目を含めない（llm.py は kind=openai なら無視する契約）。
function collectOpenaiEndpointPending() {
  const kind = selectedOpenaiEndpointKind();
  const pending = { openai_endpoint_kind: kind };
  if (kind !== 'openai') {
    pending.openai_base_url = (($('openai-endpoint-base-url') || {}).value || '').trim();
    pending.openai_auth_header = ($('openai-endpoint-auth-header') || {}).value || 'bearer';
    pending.openai_api_version = (($('openai-endpoint-api-version') || {}).value || '').trim();
  }
  return pending;
}

// 接続先が render() 時点の基準値から変わっているか。認証ヘッダ・APIバージョンは #openai-endpoint-fields の外にあるため、値そのものを比較する。
function openaiEndpointChanged() {
  const kind = selectedOpenaiEndpointKind();
  if (kind !== _openaiEndpointBaseline.kind) return true;
  if (kind === 'openai') return false;   // 本家選択時は他の3項目を見ない（常に無視される値のため）
  const base = (($('openai-endpoint-base-url') || {}).value || '').trim();
  const auth = ($('openai-endpoint-auth-header') || {}).value || 'bearer';
  const ver = (($('openai-endpoint-api-version') || {}).value || '').trim();
  return base !== _openaiEndpointBaseline.base_url || auth !== _openaiEndpointBaseline.auth_header
    || ver !== _openaiEndpointBaseline.api_version;
}

function collectOpenaiEndpoint(body) {
  if (!openaiEndpointChanged()) return;
  const pending = collectOpenaiEndpointPending();
  body.openai_endpoint_kind = pending.openai_endpoint_kind;
  if (pending.openai_endpoint_kind === 'openai') return;   // 他の3項目は触らない（現在の保存値を維持）
  body.openai_base_url = pending.openai_base_url || null;
  body.openai_auth_header = pending.openai_auth_header;
  body.openai_api_version = pending.openai_api_version || null;
}

// 埋め込みのデプロイ名欄の編集確定（'change'）時の反映先は model_catalog（openai/embed）。
// 表の直接編集と同じ規約（default が allowed に無ければ先頭へ足す）で _mcState を更新し、表の表示も追従させる。
function applyEmbedDeploymentFieldEdit() {
  const el = $('openai-endpoint-embed-deployment');
  if (!el) return;
  const value = (el.value || '').trim();
  const cur = (_mcState.openai || {}).embed || { allowed: [], default: '' };
  if (value === (cur.default || '')) return;   // 変化なし
  const allowed = value && !(cur.allowed || []).includes(value) ? [value, ...(cur.allowed || [])] : (cur.allowed || []);
  _mcState.openai = _mcState.openai || {};
  _mcState.openai.embed = { allowed, default: value };
  _mcTouched.add('openai/embed');
  if (_mcCloudProvider === 'openai') renderModelCatalogTable();
}
