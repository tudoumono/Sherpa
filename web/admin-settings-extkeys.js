// システム管理「外部連携」タブ（API キーの発行・一覧・失効）。
'use strict';

// ===== 外部連携（API キー）=====

function renderExtKeysToggle(extKeys) {
  const cb = $('ext-keys-user-allowed');
  if (cb) cb.checked = !!(extKeys && extKeys.user_api_keys_allowed);
  const quota = (extKeys && extKeys.daily_quota_default) || {};
  const input = $('ext-keys-user-quota-default');
  if (input) input.value = quota.configured != null ? quota.configured : '';
  const hint = $('ext-keys-user-quota-default-hint');
  if (hint) {
    const base = quota.configured != null
      ? `この値で固定中です（既定値: ${quota.effective}件）。`
      : `未設定です（組み込みの既定 ${quota.effective}件が適用されます）。`;
    // 今後の新規発行にのみ効く（発行済みキーの上限は発行時の値のまま）。
    hint.textContent = base + '変更は新規発行から適用されます（発行済みのキーの上限は変わりません）。';
  }
}

// Codex 調査の既定の接続先（自動／openai／ollama）。保存値がどれでもない場合は、select の一時的な選択肢とヒントでその旨を示す。
function renderCodexDefaultProvider(cdp) {
  cdp = cdp || {};
  const configured = cdp.configured == null ? '' : String(cdp.configured);
  const known = configured === '' || configured === 'openai' || configured === 'ollama';
  const sel = $('ext-codex-default-provider');
  if (sel) {
    let invalidOpt = sel.querySelector(`option[value="${_RESEARCH_PROVIDER_INVALID}"]`);
    if (!known) {
      if (!invalidOpt) {
        invalidOpt = document.createElement('option');
        invalidOpt.value = _RESEARCH_PROVIDER_INVALID;
        sel.insertBefore(invalidOpt, sel.firstChild);
      }
      invalidOpt.textContent = configured;
      sel.value = _RESEARCH_PROVIDER_INVALID;
    } else {
      if (invalidOpt) invalidOpt.remove();
      sel.value = configured;
    }
  }
  const hint = $('ext-codex-default-provider-hint');
  const invalid = $('ext-codex-default-provider-invalid');
  if (invalid) {
    invalid.hidden = known;
    if (!known) invalid.textContent = '保存されている値が正しくありません。自動・OpenAI・Ollama のどれかを選び直して保存してください。';
  }
  if (hint) {
    const label = (v) => (v === 'openai' ? 'OpenAI' : 'Ollama');
    if (!known) hint.textContent = '';
    else if (configured) hint.textContent = `${label(configured)} で固定中です。`;
    else hint.textContent = `自動で決めています（今は ${label(cdp.effective)}）。`;
  }
  _extKeysCodexProviderBaseline = known ? configured : _RESEARCH_PROVIDER_INVALID;
}

function renderExtKeysTab(view) {
  renderExtKeysToggle(view.ext_keys);
  drawFeatures('key-ceiling', Object.keys(keyFeatures), view.ext_keys?.user_api_keys_permissions || []);
  const extKeys = view.ext_keys || {};
  _extKeysAllowedBaseline = !!extKeys.user_api_keys_allowed;
  const quota = extKeys.daily_quota_default || {};
  _extKeysQuotaBaseline = quota.configured != null ? String(quota.configured) : '';
}

function keyLimitChanged() {
  const before = _view?.ext_keys?.user_api_keys_permissions || [];
  const now = selectedFeatures('key-ceiling');
  return now.length !== before.length || now.some(id => !before.includes(id));
}

async function confirmKeyImpact(body) {
  if (!('user_api_keys_allowed' in body) && !('user_api_keys_permissions' in body)) return true;
  const policy = {
    user_api_keys_allowed: body.user_api_keys_allowed ?? _extKeysAllowedBaseline,
    user_api_keys_permissions: body.user_api_keys_permissions ?? _view.ext_keys.user_api_keys_permissions ?? [],
  };
  const {impact_token, affected} = await api('POST', '/ext/v1/admin/keys/impact', policy);
  if (!impact_token || !Array.isArray(affected)) throw new Error('変更の影響を確認できませんでした。');
  body.impact_token = impact_token;
  if (!affected.length) return true;
  const lines = affected.map(r => r.label + '（' + r.created_by + ' / ' + r.key_prefix + '）　' +
    (r.revoked ? '失効　' : '') + '削除 ' + grantText(r.lost) + '　維持 ' + grantText(r.kept));
  const text = '影響を受けるキー ' + lines.length + ' 件。再許可しても自動復活しません。保存しますか？\n' + lines.join('\n');
  if (text.length < 500) return window.confirm(text);
  const dialog = document.createElement('dialog');
  dialog.innerHTML = '<p style="white-space:pre-wrap;overflow-wrap:anywhere"></p><form method="dialog"><button autofocus>キャンセル</button> <button value="save">保存する</button></form>';
  dialog.querySelector('p').textContent = text;
  document.body.append(dialog);
  return new Promise(resolve => {
    dialog.onclose = () => {
      dialog.remove();
      resolve(dialog.returnValue === 'save');
    };
    dialog.showModal();
  });
}
