'use strict';

const keyFeatures = { convert: '文書変換', search: '資料検索', doc: '原本ダウンロード', codex: 'AI調査' };
const keyWorlds = $('ek-issue-form').elements.namedItem('ek-worlds');
const keyHooks = document.querySelector('#hooks');
const isKeyAdmin = !!keyWorlds;
const keyBase = new URL(isKeyAdmin ? '../ext/v1/admin/keys' : '../ext/v1/keys', location.href).pathname;
let keyLimit = [];
let migrationLimit = [];
let _extKeys = [];
let _ekListGen = 0;
const keyView = { page: 0, column: '', direction: 1 };

function grantText(values) {
  return values == null ? '移行待ち' : values.map(v => keyFeatures[v]).join('、') || '権限なし';
}

function drawFeatures(id, allowed, checked = []) {
  $(id).innerHTML = Object.entries(keyFeatures).map(([key, name]) => {
    const disabled = !allowed.includes(key);
    return `<label><input type="checkbox" value="${key}" ${disabled ? 'disabled' : ''}
      ${checked.includes(key) ? 'checked' : ''}>${name}${disabled ? '<small>管理者により制限</small>' : ''}</label>`;
  }).join('');
}

function selectedFeatures(id) {
  return Array.from($(id).querySelectorAll('input:checked:not(:disabled)'), input => input.value);
}

function extKeyStatus(row) {
  if (row.revoked_at) return { cls: 'ek-revoked', label: '失効済み' };
  if (Date.parse(row.expires_at) <= Date.now()) return { cls: 'ek-expired', label: '期限切れ' };
  return { cls: 'ek-active', label: '有効' };
}

function keySummary(r) {
  return [
    r.label + ' (' + r.key_prefix + ')',
    '発行者　' + r.created_by + ' ' + (r.display_name || ''),
    '作成日　' + Sherpa.fmtDateTime(r.created_at),
    '機能　' + grantText(r.permissions),
    '対象フォルダ　' + (r.allowed_worlds?.join(', ') ?? 'アクセス可能な全て'),
    '期限　' + (r.expires_at ? Sherpa.fmtDateTime(r.expires_at) : '無期限'),
    '1日あたりの上限　' + (r.daily_quota ?? '無制限'),
    'Webhook　' + (r.webhook_host || (r.webhook ? '登録済み' : '未登録')),
  ].join('\n');
}

function needsMigration(row) {
  return isKeyAdmin && row.permissions === null && extKeyStatus(row).cls === 'ek-active';
}

function migrateKey(row) {
  if (!needsMigration(row)) return;
  const dialog = document.createElement('dialog');
  dialog.className = 'key-migration';
  dialog.innerHTML = `<h3>既存キーの権限を設定</h3><p></p>
    <div id="migration-options"></div>
    ${row.webhook ? '<label><input type="checkbox" id="migration-notify">取り込み通知専用（API機能を許可しない）</label>' : ''}
    <p>キーと通知先は変わりません。確定後、この操作は繰り返せません。</p>
    <button class="btn-ghost mini" type="button">キャンセル</button>
    <button class="btn-primary" type="button" disabled>権限を確定</button>`;
  dialog.querySelector('p').textContent = keySummary(row);
  document.body.append(dialog);
  const options = $('migration-options');
  drawFeatures(options.id, row.owner_uid ? migrationLimit : Object.keys(keyFeatures));
  const [cancel, save] = dialog.querySelectorAll('button');
  const notify = dialog.querySelector('#migration-notify');
  const refresh = () => {
    options.inert = !!notify?.checked;
    save.disabled = !notify?.checked && !selectedFeatures(options.id).length;
  };
  if (notify) notify.onchange = refresh;
  options.onchange = refresh;
  cancel.onclick = () => dialog.close();
  dialog.onclose = () => dialog.remove();
  save.onclick = async () => {
    const permissions = notify?.checked ? [] : selectedFeatures(options.id);
    if (!permissions.length && !notify?.checked) return;
    const choice = notify?.checked ? '取り込み通知専用' : grantText(permissions);
    if (!confirm(row.label + ' の権限を確定しますか？\n' + choice)) return;
    const body = {revision: row.revision, permissions};
    if (notify?.checked) body.webhook_only = true;
    save.disabled = true;
    dialog.close();
    try {
      await Sherpa.api('POST', keyBase + '/' + row.id + '/migrate', body);
    } catch (error) {
      window.alert(error.message + ' 一覧で移行状況を確認してください。');
    }
    await loadExtKeys();
  };
  dialog.showModal();
}

function keyRow(r) {
  const status = extKeyStatus(r);
  const escape = Sherpa.esc;
  const date = Sherpa.fmtDateTime;
  const issuer = r.owner_uid ? r.owner_uid + '（本人発行）' : r.created_by;
  const rotate = r.can_rotate && status.cls === 'ek-active';
  return `<tr><td>${escape(r.label)}<br><code>${escape(r.key_prefix)}</code>${isKeyAdmin && r.allowed_worlds ? '<br>' + escape(r.allowed_worlds.join(', ')) : ''}</td>
    ${isKeyAdmin ? '<td>' + escape(issuer) + '<br>' + escape(r.display_name || '') + '</td>' : ''}
    <td class="key-grants">${escape(grantText(r.permissions))}</td>
    <td><span class="ek-badge ${status.cls}">${status.label}</span></td>
    <td>${r.last_used_at ? escape(date(r.last_used_at)) : '未使用'}</td>
    <td>${Number(r.call_count)}</td>
    <td>${r.expires_at ? escape(date(r.expires_at)) : '無期限'}</td>
    <td><button class="btn-ghost mini" data-detail="${r.id}">詳細</button>
    ${needsMigration(r) ? '<button class="btn-ghost mini" data-migrate="' + r.id + '">権限を設定</button>' : ''}
    ${rotate ? '<button class="btn-ghost mini" data-rotate="' + r.id + '">再発行</button>' : ''}
    ${r.revoked_at ? '' : '<button class="btn-ghost mini ek-danger" data-ek-revoke="' + r.id + '">失効</button>'}</td></tr>`;
}

const keyColumns = {
  label: '連携名', created_by: '発行者', permissions: '許可した機能', status: '状態',
  last_used_at: '最終利用', call_count: '呼出数（30日）', expires_at: '期限'
};

function keySortValue(row, column) {
  if (column === 'permissions') return grantText(row.permissions);
  if (column === 'status') return extKeyStatus(row).label;
  if (column.endsWith('_at')) return Date.parse(row[column]) || 0;
  if (column === 'call_count') return Number(row[column]);
  return row[column];
}

function filterKeys(rows, query, issuer, view) {
  const normalize = s => (s || '').normalize('NFKC').toLowerCase();
  const term = normalize(query.trim());
  const filtered = rows.filter(r => (!issuer || r.created_by === issuer) &&
    [r.label, r.key_prefix, r.created_by, r.display_name].some(v => normalize(v).includes(term)));
  if (!view.column) return filtered;
  const compare = new Intl.Collator('ja', { numeric: true }).compare;
  return filtered.sort((a, b) => {
    const x = keySortValue(a, view.column), y = keySortValue(b, view.column);
    return view.direction * (typeof x === 'number' ? x - y : compare(x, y));
  });
}

function drawKeyPage() {
  const source = $('migration-only')?.checked ? _extKeys.filter(needsMigration) : _extKeys;
  const rows = filterKeys(source, $('key-query').value, $('key-issuer').value, keyView);
  const last = Math.max(0, Math.ceil(rows.length / 10) - 1);
  keyView.page = Math.max(0, Math.min(last, keyView.page));
  const start = keyView.page * 10;
  const columns = Object.entries(keyColumns).filter(([id]) => isKeyAdmin || id !== 'created_by');
  const headers = columns.map(([id, title]) => {
    const arrow = keyView.column !== id ? '' : keyView.direction === 1 ? ' ↑' : ' ↓';
    return `<th><button type="button" data-sort="${id}">${title + arrow}</button></th>`;
  }).join('');
  $('key-results').innerHTML = rows.length ? `<table class="ek-table"><thead><tr>${headers}<th>操作</th></tr></thead>
    <tbody>${rows.slice(start, start + 10).map(keyRow).join('')}</tbody></table>` : '該当するキーはありません。';
  $('key-total').textContent = `${rows.length} 件 / 全 ${_extKeys.length} 件　${keyView.page + 1} / ${last + 1} ページ`;
  $('key-prev').disabled = !keyView.page;
  $('key-next').disabled = keyView.page >= last;
}

function renderExtKeysList(rows) {
  _extKeys = rows;
  const wrap = $('ext-keys-list');
  const query = $('key-query')?.value || '', issuer = $('key-issuer')?.value || '';
  const pending = rows.filter(needsMigration).length;
  const only = $('migration-only')?.checked;
  wrap.innerHTML = `${pending ? '<label><input id="migration-only" type="checkbox"> 移行待ちのみ表示（全 ' + pending + ' 件）</label>' : ''}
    <div class="key-tools"><input id="key-query" type="search" aria-label="キーを検索" placeholder="連携名・発行者・識別部分">
    <select id="key-issuer" aria-label="発行者" ${isKeyAdmin ? '' : 'hidden'}><option value="">すべての発行者</option></select></div>
    <div id="key-results" style="overflow:auto"></div>
    <div class="key-tools"><span id="key-total" role="status"></span><button class="btn-ghost mini" id="key-prev">前へ</button>
    <button class="btn-ghost mini" id="key-next">次へ</button></div>`;
  for (const uid of new Set(rows.map(r => r.created_by))) $('key-issuer').add(new Option(uid, uid));
  if (pending) {
    $('migration-only').checked = !!only;
    $('migration-only').onchange = () => {
      $('key-query').value = $('key-issuer').value = '';
      keyView.page = 0;
      drawKeyPage();
    };
  }
  $('key-query').value = query;
  $('key-issuer').value = issuer;
  $('key-query').oninput = $('key-issuer').onchange = () => { keyView.page = 0; drawKeyPage(); };
  $('key-prev').onclick = () => { keyView.page--; drawKeyPage(); };
  $('key-next').onclick = () => { keyView.page++; drawKeyPage(); };
  drawKeyPage();
  if (keyHooks) {
    keyHooks.textContent = rows.filter(r => r.webhook).map(r =>
      `${r.label}（${r.key_prefix}）　${r.webhook_host || '登録済み'}　${extKeyStatus(r).label}`
    ).join('\n') || '通知先は登録されていません。';
  }
}

$('ext-keys-list').addEventListener('click', event => {
  const {sort, detail, rotate, migrate} = event.target.dataset;
  if (sort) {
    keyView.direction = keyView.column === sort ? -keyView.direction : 1;
    keyView.column = sort;
    keyView.page = 0;
    drawKeyPage();
  }
  const row = _extKeys.find(r => String(r.id) === (detail || rotate || migrate));
  if (row && migrate) migrateKey(row);
  if (row && detail) window.alert(keySummary(row));
  if (row && rotate) rotateKey(row);
});

async function loadExtKeys() {
  const generation = ++_ekListGen;
  if (!$('ext-keys-list').firstElementChild) {
    $('ext-keys-list').innerHTML = Sherpa.progressHTML({label:'キー一覧を読み込んでいます'});
  }
  try {
    const data = await Sherpa.api('GET', keyBase, undefined, {timeoutMs:15000});
    if (generation !== _ekListGen) return;
    migrationLimit = data.user_api_keys_permissions || [];
    keyLimit = isKeyAdmin ? Object.keys(keyFeatures) : migrationLimit;
    renderExtKeysList(data.keys);
    $('ext-key-issue-open').disabled = false;
    if (keyHooks) keyHooks.parentElement.querySelector('button').disabled = false;
  } catch (error) {
    if (generation !== _ekListGen) return;
    $('ext-keys-list').textContent = 'キー一覧を読み込めませんでした　' + error.message;
    $('ext-key-issue-open').disabled = true;
    if (keyHooks) {
      keyHooks.textContent = '';
      keyHooks.parentElement.querySelector('button').disabled = true;
    }
  }
}
