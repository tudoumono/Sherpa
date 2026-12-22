'use strict';
const $ = Sherpa.$;
const publicBase = new URL('../', location.href);
const endpoint = new URL('ext/v1/', publicBase);

function selectDirection(inbound) {
  $('inbound').hidden = !inbound;
  $('outbound').hidden = inbound;
  $('show-api').setAttribute('aria-pressed', String(inbound));
  $('show-hooks').setAttribute('aria-pressed', String(!inbound));
}

async function showSchema() {
  $('routes').innerHTML = Sherpa.progressHTML({label:'APIの仕様を読み込んでいます'});
  try {
    const schema = await Sherpa.api('GET', endpoint.pathname + 'keys/openapi.json', undefined, {timeoutMs:15000});
    $('routes').replaceChildren();
    schema.servers = [{url: publicBase.href.replace(/\/$/, '')}];
    for (const [path, methods] of Object.entries(schema.paths)) {
      for (const [method, item] of Object.entries(methods)) {
        if (!['post', 'get'].includes(method)) continue;
        const route = document.createElement('div');
        route.className = 'route';
        const code = document.createElement('code');
        code.textContent = method.toUpperCase() + ' ' + path.replace(/^\/ext\/v1/, '');
        route.append(code, item.summary || item.operationId);
        $('routes').append(route);
      }
    }
    $('download-schema').onclick = () => {
      Sherpa.downloadBlob(new Blob([JSON.stringify(schema, null, 2)], {type: 'application/json'}),
                          'slouch-openapi.json');
    };
    $('download-schema').disabled = false;
  } catch {
    $('routes').textContent = '仕様を取得できませんでした。ページを再読み込みしてください。';
  }
}

async function initIntegrations() {
  try {
    const settings = await Sherpa.api('GET', publicBase.pathname + 'settings', undefined, {timeoutMs:15000});
    if (!settings.user_api_keys_allowed) {
      $('unavailable').hidden = false;
      return;
    }
    $('ek-quota').placeholder = '既定 ' + settings.user_api_keys_daily_quota_default + ' 件';
    $('integration-body').hidden = $('ext-keys-card').hidden = false;
    $('endpoint').textContent = endpoint.href.slice(0, -1);
    $('copy-endpoint').onclick = () => _ekCopyTextTo($('endpoint').textContent, $('copied'));
    $('show-api').onclick = () => selectDirection(true);
    $('show-hooks').onclick = () => selectDirection(false);
    $('issue-hook').onclick = () => {
      openExtKeyModal();
      $('ek-hook-options').open = true;
    };
    $('download-schema').disabled = true;
    await Promise.all([showSchema(), loadExtKeys()]);
  } catch {
    $('unavailable').textContent = '外部連携の設定を取得できませんでした。';
    $('unavailable').hidden = false;
  }
}

document.addEventListener('keydown', event => {
  if (!$('ek-overlay').classList.contains('open')) return;
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') event.preventDefault();
  if (event.key === 'Escape') closeExtKeyModal();
});
document.addEventListener('DOMContentLoaded', () => initIntegrations().finally(Sherpa.beginLoading()));
