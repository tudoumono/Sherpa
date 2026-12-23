'use strict';
(() => {
const {esc} = Sherpa;
const short = rev => rev ? esc(rev.slice(0, 8)) : '未確認';
const note = text => '<p class="plugin-note">' + text + '</p>';
const chip = (text, same = false) => '<span class="plugin-chip' + (same ? ' same' : '') + '">' + esc(text) + '</span>';

function match(item, status) {
  if (item.worker_error) return item.error ? '両方で読み込み失敗' : '回答側で読み込み失敗';
  if (item.error || !item.revision) return 'Web で読み込み失敗';
  if (status !== 'ok') return '未確認';
  if (!item.worker_revision) return '回答側に未反映';
  return item.revision === item.worker_revision ? '同じ版' : '版が異なります';
}

function workerMessage(status) {
  if (status === 'ok') return '';
  if (status === 'busy') return '別の確認が進行中です。少し待ってから再読み込みしてください。';
  if (status === 'timeout') return '回答ワーカーから時間内に返事がありません。稼働状況を確認してください。';
  return '回答ワーカーの定義を確認できません。稼働状況を確認し、再読み込みしてください。';
}

function baseline(item) {
  if (!item.revision || item.revision_error) return '比較できません';
  if (!item.enabled_revision) return '比較記録なし';
  return item.enabled_revision === item.revision ? '有効化時と一致' : '有効化後に変更あり';
}

function inventory(items, status, index) {
  if (!items.length) return '<section class="adm-box">プラグインが見つかりません。配置先の各フォルダに manifest.json と prompt.md を置いて再読み込みしてください。</section>';
  const rows = items.map((item, i) => {
    const result = match(item, status);
    const enabled = item.enabled !== false;
    const blocked = !enabled && result !== '同じ版';
    const formats = item.outputs?.map(o => o.format.toUpperCase()).join('・');
    return `<tr class="${index === i ? 'selected' : ''}">
      <td><button aria-pressed="${index === i}">${esc(item.name || item.id)}</button></td>
      <td>${esc(item.action || '—')}</td><td>${esc(item.error ? '—' : formats || 'チャット本文')}</td>
      <td>${chip(result, result === '同じ版')}</td><td><code>${short(item.revision)}</code><br>${chip(baseline(item), !!item.revision && item.enabled_revision === item.revision)}</td>
      <td>${enabled ? '有効' : '無効'}</td>
      <td><button class="btn-secondary mini" data-toggle ${blocked ? 'disabled title="両方で同じ版を確認すると有効にできます"' : ''}>
        ${enabled ? '無効にする' : '有効にする'}</button></td></tr>`;
  });
  return `<section class="adm-box plugin-list">
    <div class="adm-row"><h2>プラグイン一覧　<small>${items.length} 件</small></h2>
    <small>名前を選ぶと、下に定義を表示します。</small></div>
    <table class="adm-table"><thead><tr><th>プラグイン名</th><th>チャットのボタン</th>
    <th>出力</th><th>Web と回答ワーカー</th><th>Web の版</th><th>設定</th><th>操作</th></tr></thead>
    <tbody>${rows.join('')}</tbody></table></section>`;
}

function simpleObject(schema) {
  const obj = schema.type === 'array' ? schema.items : schema;
  const common = ['type', 'description', 'title', '$schema', '$id', '$defs', 'examples', '$comment'];
  const plain = (s, keys) => s && Object.keys(s).every(key => common.includes(key) || keys.includes(key));
  if (schema !== obj && !plain(schema, ['minItems', 'maxItems', 'items', 'uniqueItems'])) return null;
  if (!plain(obj, ['properties', 'required', 'additionalProperties']) || obj.type !== 'object' ||
      !obj.properties || Object.values(obj.properties).includes(false) || obj.required?.some(key => !Object.hasOwn(obj.properties, key))) return null;
  return obj;
}

function fieldType(field) {
  const names = new Map([['string', '文字列'], ['array', '配列'], ['integer', '整数'], ['number', '数値'],
    ['boolean', '真偽値'], ['object', 'オブジェクト'], ['null', 'null']]);
  if (field.type === 'array' && field.items?.type === 'string') return '文字列の配列';
  return names.get(field.type) || '定義参照';
}

function schemaPanel(output) {
  const obj = simpleObject(output.schema);
  const raw = '<details' + (obj ? '' : ' open') + '><summary>schema.json の全文を見る</summary><pre>' +
    esc(output.schema_text || JSON.stringify(output.schema, null, 2)) + '</pre></details>';
  if (!obj) return raw;
  const fields = Object.entries(obj.properties).map(([key, field]) =>
    `<tr><td><code>${esc(key)}</code></td><td>${esc(field.description || field.title || '—')}</td>
      <td>${fieldType(field)}</td><td>${chip(obj.required?.includes(key) ? '必須' : '任意')}</td></tr>`);
  const warning = obj.additionalProperties === false
    ? note('<b>定義にない項目は保存できません。</b>新しい項目を出力するには、サーバーの schema.json にも項目を追加してください。') : '';
  return warning + `<div class="adm-row"><h3>${output.schema.type === 'array' ? '配列の各要素の項目' : '項目'}</h3>
    <small>必須 ${obj.required?.length || 0} 件</small>
    <button class="btn-secondary mini plugin-info" data-view="prompt">指示文を確認 →</button></div>
    <table class="adm-table"><thead><tr><th>JSON のキー</th><th>内容</th><th>型</th><th>保存条件</th></tr></thead>
    <tbody>${fields.join('')}</tbody></table>` + raw;
}

function promptPanel(item, output) {
  return `<h3>AI に渡す追加指示</h3>
    <p class="plugin-help">Web が読み込んだ定義を表示しています。共通指示、利用者の質問、過去の送信記録は含みません。</p>
    <pre>${esc(item.prompt)}</pre>` +
    (output ? '<h3>Slouch が自動で付け加える保存条件</h3><pre>' + esc(output.instructions) + '</pre>' : '') +
    '<button class="btn-secondary mini" data-copy>追加指示を全文コピー</button>';
}

function revisionPanel(item, status) {
  const worker = status !== 'ok' ? '未確認' : item.worker_revision || '読み込まれていません';
  return `<table class="adm-table"><thead><tr><th>読み込み先</th><th>版</th></tr></thead>
    <tbody><tr><td>Web（受付）</td><td><code>${esc(item.revision || '読み込み失敗')}</code></td></tr>
    <tr><td>前回の有効化時</td><td><code>${esc(item.revision_error ? '比較記録が不正です' : item.enabled_revision || '比較記録なし')}</code></td></tr>
    <tr><td>回答ワーカー（生成）</td><td><code>${esc(worker)}</code></td></tr></tbody></table>
    <p class="plugin-help">管理画面で有効にしたときの定義・指示文・出力設定と、現在の Web の内容を比べます。変更の有無だけを示し、変更者や正当性は判定しません。再読み込みでは比較記録を更新しません。</p>`;
}

function details(container, item, status, state) {
  const available = item.revision && !item.error;
  const json = item.outputs?.find(o => o.format === 'json');
  const tabs = [];
  if (available && json) tabs.push(['schema', 'JSON の出力定義']);
  if (available) tabs.push(['prompt', 'AI に渡す指示文']);
  tabs.push(['revision', '読み込み状況']);
  if (!tabs.some(([id]) => id === state.tab)) state.tab = tabs[0][0];
  const output = item.outputs?.find(o => o.format === state.format) || item.outputs?.[0];
  const selector = state.tab === 'prompt' && item.outputs.length > 1
    ? '<label>出力形式 <select>' + item.outputs.map(o => '<option' + (o === output ? ' selected' : '') +
      '>' + esc(o.format.toUpperCase()) + '</option>').join('') + '</select></label>' : '';
  const mismatch = status === 'ok' && available && match(item, status) !== '同じ版';
  container.innerHTML = `<div class="adm-row"><h2>${esc(item.name || item.id)}　<small>${esc(item.id)}</small></h2>
    <small>Web の版　${short(item.revision)}</small></div>
    <div class="plugin-tabs">${tabs.map(([id, label]) =>
      `<button data-view="${id}" aria-pressed="${state.tab === id}">${label}</button>`).join('')}</div>` +
    (item.error ? note(esc(item.error)) : '') +
    (item.worker_error ? note(esc(item.worker_error)) : '') +
    (mismatch && !item.worker_error ? note('回答ワーカーに同じ定義が反映されていません。両方の配置先とファイルを確認してください。') : '') +
    selector + (state.tab === 'schema' ? schemaPanel(json) : state.tab === 'prompt'
      ? promptPanel(item, output) : revisionPanel(item, status));
  const redraw = () => details(container, item, status, state);
  container.querySelectorAll('[data-view]').forEach(button => button.onclick = () => {
    state.tab = button.dataset.view;
    if (state.tab === 'prompt' && json) state.format = 'json';
    redraw();
    container.querySelector('.plugin-tabs [aria-pressed=true]').focus({preventScroll:true});
  });
  const select = container.querySelector('select');
  if (select) select.onchange = () => { state.format = item.outputs[select.selectedIndex].format; redraw(); };
  const copy = container.querySelector('[data-copy]');
  if (copy) copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText((output || item).full_prompt);
      copy.textContent = 'コピーしました';
    } catch { copy.textContent = 'コピーできません。本文を選択してください。'; }
  };
}

function snapshot(items) {
  return new Map(items.map(item => {
    const output = item.outputs?.find(o => o.format === 'json');
    const obj = output ? simpleObject(output.schema) : null;
    return [item.id, {name:item.name, worker_error:item.worker_error, revision:item.revision, required:obj ? obj.required || [] : null}];
  }));
}

function changes(before, items, status) {
  const current = snapshot(items);
  const addedKeys = [];
  let added = 0, changed = 0, missing = 0, unavailable = 0;
  for (const [id, item] of current) {
    const prior = before.get(id);
    if (!item.revision) { unavailable++; continue; }
    if (item.worker_error) unavailable++;
    if (!prior?.revision) { added++; continue; }
    if (item.revision === prior.revision) continue;
    changed++;
    if (prior.required && item.required) {
      const keys = item.required.filter(key => !prior.required.includes(key));
      if (keys.length) addedKeys.push(item.name + ' の新しい必須項目「' + keys.join('」「') + '」');
    }
  }
  for (const id of before.keys()) if (!current.has(id)) missing++;
  const delta = [[changed,'定義変更'],[added,'追加・復旧'],[missing,'一覧から除外'],[unavailable,'読み込み失敗']]
    .filter(([count]) => count).map(([count,label]) => label + ' ' + count + ' 件').join('・') ||
    'Web の定義に変更はありません。';
  const unconfirmed = status !== 'ok' || items.some(item => match(item, status) !== '同じ版');
  const summary = '前回との比較　' + delta + (unconfirmed ? '　全件の一致を確認できていません。' : '');
  return [summary, ...addedKeys].join('　');
}

window.adminChatPlugins = async root => {
  root.classList.add('adm-plugins');
  document.querySelector('#sections a[aria-current]')?.scrollIntoView({block:'nearest'});
  const tools = document.getElementById('tools');
  tools.innerHTML = '<span></span><button class="btn-primary">定義を再読み込み</button>';
  const reload = tools.querySelector('button');
  const stamp = tools.querySelector('span');
  root.innerHTML = '<p class="plugin-help">Web と回答ワーカーの定義が一致すると有効にできます。有効にすると全利用者に表示されます。変更後はチャット画面を再読み込みしてください。</p><p class="plugin-help" data-directory></p>' +
    '<div role="status"></div><div class="plugin-results"></div>';
  const progress = root.querySelector('[role=status]');
  const results = root.querySelector('.plugin-results');
  let state = {}, previous;
  function show(items, status, index) {
    if (items[index]?.id !== state.id) state = {id:items[index]?.id};
    results.innerHTML = (status === 'ok' ? '' : note(esc(workerMessage(status)))) + inventory(items, status, index);
    if (!items.length) return;
    results.querySelectorAll('tbody tr').forEach((tr, i) => {
      tr.onclick = event => {
        if (event.target.closest('[data-toggle]')) refresh(items[i]);
        else show(items, status, i);
      };
    });
    const panel = document.createElement('section');
    panel.className = 'adm-box';
    results.append(panel);
    details(panel, items[index], status, state);
  }
  async function toggle(item) {
    const enabled = item.enabled === false;
    const payload = {id:item.id, revision:item.revision, enabled};
    try {
      const saved = await Sherpa.api('POST', '/admin/chat-plugins/toggle', payload, {timeoutMs:16000});
      if (saved.enabled === enabled) return {message:item.name + ' を' + (enabled ? '有効' : '無効') + 'にしました。'};
    } catch (error) {
      return {failed:true, message:'設定の変更を確認できません。' + (error.message || '')};
    }
    return {failed:true, message:'設定の変更を確認できません。'};
  }
  async function refresh(item) {
    if (reload.disabled || !root.isConnected) return;
    reload.disabled = true;
    stamp.textContent = '';
    results.replaceChildren();
    root.querySelector('[data-directory]').textContent = '';
    let action;
    try {
      if (item) {
        progress.replaceChildren(adminLoading('利用設定を変更しています…', false));
        action = await toggle(item);
        if (!root.isConnected) return;
      }
      progress.replaceChildren(adminLoading('Web と回答ワーカーの定義を確認しています…', false));
      const data = await Sherpa.api('POST', '/admin/chat-plugins/reload', {}, {timeoutMs:16000});
      if (!root.isConnected) return;
      progress.replaceChildren();
      root.querySelector('[data-directory]').textContent = data.directory
        ? '配置先　' + data.directory : '配置先が設定されていません。';
      show(data.items, data.worker_status, Math.max(0, data.items.findIndex(item => item.id === state.id)));
      if (previous) {
        const summary = document.createElement('div');
        summary.className = action?.failed ? 'plugin-note' : 'plugin-summary';
        summary.textContent = action?.message || changes(previous, data.items, data.worker_status);
        progress.append(summary);
      }
      previous = snapshot(data.items);
      stamp.textContent = '最終確認　' + new Date(data.checked_at).toLocaleTimeString('ja-JP');
    } catch {
      results.replaceChildren();
      progress.textContent = (action?.message || '') + '定義を確認できませんでした。接続と管理者権限を確認し、再読み込みしてください。';
    } finally { reload.disabled = false; }
  }
  reload.onclick = () => refresh();
  await refresh();
};
})();
