'use strict';

// ===== 収集・差分判定 =====
function collectArms() {
  return Array.from(document.querySelectorAll('#arms-list input[data-arm]:checked'))
    .map((el) => el.dataset.arm);
}
function armsChanged() {
  return JSON.stringify([...collectArms()].sort()) !== JSON.stringify(_armsBaseline);
}

// 選択中の旧形式変換バックエンド（none|libreoffice）。ラジオは常に1つ選択されている。
function collectLegacy() {
  const el = document.querySelector('#legacy-radios input[data-legacy]:checked');
  return el ? el.dataset.legacy : null;
}
function legacyChanged() {
  return collectLegacy() !== _legacyBaseline;
}

// 視覚読み取りの VLM 設定を収集（provider/model/cloud_allowed）。
function collectVlm() {
  const provider = ($('vlm-provider') || {}).value || 'ollama';
  const model = (($('vlm-model') || {}).value || '').trim();
  const cloud_allowed = !!($('vlm-cloud-allowed') || {}).checked;
  const out = { provider, cloud_allowed };
  if (model) out.model = model;   // 空なら送らない＝既定モデルへ（未設定扱い）
  return out;
}
function vlmChanged() {
  if (!_vlmBaseline) return false;
  const current = collectVlm();
  return current.provider !== _vlmBaseline.provider
    || (current.model || '') !== (_vlmBaseline.model || '')
    || current.cloud_allowed !== _vlmBaseline.cloud_allowed;
}

// rag.md の LLM 成形トグル。真偽で比較し、PUT では "on"/"off" 文字列に変換して送る。
function ragLlmRenderChanged() {
  return !!($('rag-llm-render') || {}).checked !== _ragLlmRenderBaseline;
}
function extKeysAllowedChanged() {
  return !!($('ext-keys-user-allowed') || {}).checked !== _extKeysAllowedBaseline;
}
function extKeysQuotaChanged() {
  return (($('ext-keys-user-quota-default') || {}).value || '').trim() !== _extKeysQuotaBaseline;
}
function extKeysCodexProviderChanged() {
  return _val('ext-codex-default-provider') !== _extKeysCodexProviderBaseline;
}

function collectSettingsPatch(extKeysAllowedNow, codexSessionRetentionDays, embedParallel) {
  const body = logSettings.patch();
  if (armsChanged()) body.arms_enabled = collectArms();   // 触っていない・元に戻していれば送らない
  // 旧形式変換も値が変わったときだけ送る（none も明示的な選択として送る）。
  if (legacyChanged()) { const lb = collectLegacy(); if (lb) body.legacy_backend = lb; }
  if (vlmChanged()) body.vlm = collectVlm();
  if (ragLlmRenderChanged()) body.rag_llm_render = ($('rag-llm-render') || {}).checked ? 'on' : 'off';
  collectCloud(body); collectOcrSwitch(body);
  collectOpenaiEndpoint(body);
  // 使えるモデルを変えたときだけ送る。全置換の契約のため buildModelCatalogBody で組み立てる（_mcState をそのまま送らない）。
  // 埋め込みデプロイ名欄の編集も _mcState に反映済み。
  if (mcCatalogChanged()) body.model_catalog = buildModelCatalogBody();
  if (extKeysAllowedChanged()) body.user_api_keys_allowed = extKeysAllowedNow;
  if (keyLimitChanged()) body.user_api_keys_permissions = selectedFeatures('key-ceiling');
  if (extKeysQuotaChanged()) {
    const v = ($('ext-keys-user-quota-default') || {}).value;
    body.user_api_keys_daily_quota_default = v === '' ? null : Number(v);
  }
  if (extKeysCodexProviderChanged()) {
    const v = _val('ext-codex-default-provider');
    // 破損状態を示す一時的な選択肢が選ばれていたら送らない。空（自動）は未設定へ戻す。
    if (v !== _RESEARCH_PROVIDER_INVALID) body.codex_default_model_provider = v === '' ? null : v;
  }
  collectDepthProfile(body);   // 調べる深さの基準値（変わった項目だけ送る）
  if (embedProviderChanged()) {
    body.embed_provider = $('embed-provider').value || null;
  }
  if (embedOllamaUrlChanged()) {
    body.ollama_embed_url = $('embed-ollama-url').value.trim() || null;
  }
  if (codexModeChanged()) {
    body.codex_mode = $('codex-mode').value || null;
  }
  if (codexSessionRetentionDaysChanged()) {
    body.codex_session_retention_days = codexSessionRetentionDays.value === ''
      ? null : Number(codexSessionRetentionDays.value);
  }
  if (embedParallelChanged()) {
    body.embed_parallel = embedParallel.value === '' ? null : Number(embedParallel.value);
  }
  collectEmbedTuning(body);
  if (embedDimChanged()) {
    body.embed_dim = $('embed-dim').value === '' ? null : Number($('embed-dim').value);
  }
  collectChatMaxTurns(body);   // 同時実行の上限（変わった項目だけ送る）
  collectWorkspace(body);   // 個人ファイルの上限・保持日数（変わった項目だけ送る）
  if (chatExamplesChanged()) body.chat_examples = collectChatExamples();   // チャットの質問例
  collectAgenticBudget(body);   // ツール結果1件あたりの予算（変わった項目だけ送る）
  applyNullPlan(body);   // 「既定に戻す」で欄を既定にした固定中の項目は null で解除する
  return body;
}

// ===== 保存 =====
async function save() {
  // 埋め込みデプロイ名欄は保存直前にも確定させる（フォーカスが残ったまま保存した場合の安全網）。
  applyEmbedDeploymentFieldEdit();
  // 調べる深さの基準値は範囲外の値を送る前に弾く。
  const depthProfileErrors = validateDepthProfileInputs();
  const chatMaxTurnsErrors = validateChatMaxTurnsInputs();
  const agenticBudgetErrors = validateAgenticBudgetInputs();
  const workspaceErrors = validateWorkspaceInputs();
  const rangeErrors = depthProfileErrors.concat(chatMaxTurnsErrors).concat(agenticBudgetErrors).concat(workspaceErrors).concat(logSettings.errors());
  const codexSessionRetentionDays = $('codex-session-retention-days');
  if (!codexSessionRetentionDays.checkValidity()) rangeErrors.push('Codex の会話セッションを保存する日数は0以上の整数で指定してください');
  const embedParallel = $('embed-parallel');
  if (!embedParallel.checkValidity()) rangeErrors.push('埋め込みの同時送信数は1〜16の整数で指定してください');
  if (EMBED_TUNING.some(({ id }) => !$(id).checkValidity())) rangeErrors.push('埋め込みの待ち時間は10〜600秒、件数は1〜200の整数で指定してください');
  if (rangeErrors.length) {
    $('msg').innerHTML = `<span class="danger">${esc(rangeErrors.join('／'))}</span>`;
    return;
  }
  const extKeysAllowedNow = $('ext-keys-user-allowed').checked;
  // 保存もキー削除待ちの世代を進める: この保存の応答が先に _view へ入るため、古い削除応答で巻き戻さない。
  _invalidateCloudKeyClear();
  $('save').disabled = true;
  $('msg').innerHTML = '<span class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>保存中...</span></span>';
  const body = collectSettingsPatch(extKeysAllowedNow, codexSessionRetentionDays, embedParallel);
  const ocrTurnedOn = body.ocr_enabled === true;   // 切→入のときだけ送られる
  try {
    if (!logSettings.confirmReduction(body) || !await confirmKeyImpact(body)) {
      $('msg').textContent = '保存を取り消しました';
      return;
    }
    const view = await api('PUT', '/admin/settings', body, {webhookBefore:_webhookAllowlistBaseline, logsBefore:logSettings.before(body)});
    render(view);
    await loadExtKeys();   // OFF 保存で一括失効された可能性があるため一覧も再取得する
    $('msg').innerHTML = '<span class="ok">✓ 保存しました</span>' + (ocrTurnedOn
      ? '<span class="hint"> 画像の文字の読み取りは、「今すぐ更新」を押すと、止めていた間の分から始まります。</span>' : '');
  } catch (e) {
    $('msg').innerHTML = `<span class="danger">${esc(e.message)}</span>`;
  } finally {
    $('save').disabled = false;
  }
}
