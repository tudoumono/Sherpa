'use strict';

const createAdminAIConnections = ({ esc, option, box, panel, submit, input, fold }) => {
  const BRACES = 'M8 4C5 4 7 11 4 12c3 1 1 8 4 8M16 4c3 0 1 7 4 8-3 1-1 8-4 8';
  // 並びは種類順の表示順。
  const ICONS = { OpenAI: BRACES, 'Azure OpenAI': BRACES, クラウド: BRACES,
    Ollama: 'M12 3l8 4.5v9L12 21l-8-4.5v-9zM4 7.5l8 4.5 8-4.5M12 12v9',
    Infinity: 'M8 8.5c-5 0-5 7 0 7 4 0 4-7 8-7 5 0 5 7 0 7-4 0-4-7-8-7z' };
  const KINDS = { openai: 'OpenAI', azure: 'Azure OpenAI' };
  // 保存した指定の利用先名（infinity_connections.py の _USES）。検索データでの使用と分ける。
  const PLANNED = ['次回の検索データ作成（埋め込み）', '再ランキングの割り当て'];
  let sortBy = 'kind';

  const isInfinity = (a, addr) => a.connections[addr]?.kind === 'infinity';
  const protocol = (a, addr) => addr === 'cloud' ? KINDS[a.cloud_endpoint?.kind] || 'クラウド' :
    isInfinity(a, addr) ? 'Infinity' : 'Ollama';
  const target = (a, addr) => addr === 'cloud' ? a.cloud_endpoint?.base_url || '' : addr;
  const kindLabel = kind => '<svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
    'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="' + ICONS[kind] + '"/></svg>' + esc(kind);

  function removeControl(a, addr) {
    const plan = a.removals?.[addr];
    if (!plan) return '';
    return '<button name="remove" formnovalidate' + (plan.reason ? ' disabled' : '') + '>削除</button>' +
      (plan.reason ? '<small class="ai-remove-reason">' + esc(plan.reason) + '</small>' : '');
  }

  function usage(a, addr, failed = false) {
    const labels = (a.uses || []).filter(row => row[0] === addr).map(row => row[3]);
    if (a.chat_default?.[0] === addr) labels.push('チャットの既定');
    for (const m of a.connections[addr].models) if (m.audience && m.label) labels.push('調べ方「' + m.label + '」');
    const join = list => esc([...new Set(list)].join('、'));
    const names = join(labels);
    const unknown = failed || a.indices?.some(i => i.unavailable) ? '検索索引での使用は未確認' :
      a.indices === null ? '検索索引での使用を確認中' : '';
    if (isInfinity(a, addr)) {
      const planned = join(labels.filter(label => PLANNED.includes(label)));
      const used = join(labels.filter(label => !PLANNED.includes(label)));
      return [used && '<b>使用中</b><br>' + used, planned && '<b>割り当てを保存済み</b><br>' + planned,
        !used && (unknown || (planned ? '現在の検索には使っていません' : '割り当てなし'))].filter(Boolean).join('<br>');
    }
    return names ? '<b>使用中</b><br>' + names : unknown || '未使用';
  }

  function keyFields(a, addr) {
    if (!isInfinity(a, addr)) return '';
    if (!addr.startsWith('https://')) return '<small>http:// の接続先には API キーを登録できません。</small>';
    const saved = a.infinity_key_set?.includes(addr);
    return input('secret', '専用 API キー（' + (saved ? '登録済み・空欄で維持' : '未登録') + '）', '',
      'type="password" autocomplete="new-password"') + (saved ? box('clear', '保存したキーを削除する', false) : '');
  }

  function connectionRow(a, addr, url, centralKey) {
    const c = a.connections[addr];
    const kind = protocol(a, addr);
    const auth = addr === 'cloud' ? '中央 API キー（' + (centralKey ? '登録済み' : '未登録') + '）' :
      a.infinity_key_set?.includes(addr) ? '専用 API キー（登録済み）' : 'なし';
    return `<form data-action="edit" data-addr="${esc(addr)}" data-kind="${kind}" data-name="${esc(c.name)}" class="ai-row">
      <div><strong>${esc(c.name)}</strong><span class="ai-kind">${kindLabel(kind)}</span></div>
      <span>${esc(url)}<br>認証 ${auth} ・ ${c.models.length}モデル</span>
      <span data-usage>${usage(a, addr)}</span>
      <details class="ai-method"><summary aria-label="${esc(c.name)} を編集">編集</summary>
        ${addr === 'cloud' ? '<small>接続先の種類・URL・キーは、下の「クラウド」で変更します。</small>' : ''}
        ${input('name', '表示名', c.name, 'required maxlength="80"')}${keyFields(a, addr)}
        ${submit('変更を保存')} <span data-remove>${removeControl(a, addr)}</span></details>
      <button name="probe" formnovalidate>接続確認</button><output></output></form>`;
  }

  function cloudForm(s, e) {
    if (e.kind === 'custom') return '<p>旧接続先を使用中です。移行までは保存値を維持します。</p>';
    const saved = s.cloud.openai_key_set;
    return `<form data-action="cloud"><label>種類<select name="kind">${option('openai', 'OpenAI', e.kind)}
      ${option('azure', 'Azure OpenAI', e.kind)}</select></label>
      <div data-azure ${e.kind === 'azure' ? '' : 'hidden'}>
      ${input('url', '接続先 URL', e.kind === 'azure' ? e.base_url : '')}
      ${input('version', 'API バージョン', e.api_version)}
      <label>認証<select name="auth">${['api-key', 'bearer'].map(v => option(v, v, e.auth_header)).join('')}</select></label></div>
      ${input('secret', '中央 API キー（' + (saved ? '登録済み・空欄で維持' : '未登録') + '）', '', 'type="password" autocomplete="new-password"')}
      ${saved ? box('clear', '保存したキーを削除する', false) : ''}
      <button name="preview">保存前に接続確認</button>
      ${submit('クラウドの接続先を保存')}<output></output></form>`;
  }

  function addForm() {
    return `<form data-action="add" class="ai-row">${input('name', '表示名', '', 'required maxlength="80"')}
      <label>通信方式<select name="kind">${option('infinity', 'Infinity（埋め込み・再ランキング）')}
        ${option('ollama', 'Ollama（チャット・埋め込み）')}</select></label>
      ${input('url', '接続先 URL', '', 'required type="url" placeholder="http://search.example:7997"')}
      <div data-infinity>${input('secret', '専用 API キー（任意・https:// の接続先だけ）', '', 'type="password" autocomplete="new-password"')}
        <small>URL はポート番号まで入力します。登録後に「接続確認」を押してください。</small></div>
      ${submit('登録')}<button name="preview" formnovalidate hidden>保存前に接続確認</button><output></output></form>
      <p>同じホストでも、ポートが違えば別の接続先として登録できます。中央 API キーは送りません。登録しても、使用中のモデルは変わりません。</p>`;
  }

  function connections(s, a) {
    const e = { ...s.openai_endpoint.effective, ...a.cloud_endpoint };
    const rows = Object.keys(a.connections).map(addr =>
      connectionRow(a, addr, addr === 'cloud' ? e.base_url : addr, s.cloud.openai_key_set)).join('');
    const registered = rows ? `<label>並び順<select data-sort-connections>
      ${option('kind', '種類順（通信方式）', sortBy)}${option('name', '表示名順', sortBy)}</select></label>
      <div data-connection-list>${rows}</div>` : '<p>登録済みの接続先はありません。</p>';
    return panel('登録済みの接続先', registered,
      '「編集」で表示名と専用 API キーの変更や、接続先の削除ができます。使用中の接続先は、先に割り当てを変更してください。') +
      panel('クラウド', fold('種類・URL・キーを変更', cloudForm(s, e)),
        '中央の接続先は1件です。接続先を変更するときは、新しいキーを入力してください。') +
      panel('接続先を追加', fold('新しい接続先を入力', addForm()));
  }

  function arrange(list) {
    const rows = [...list.querySelectorAll('form')].sort((x, y) =>
      x.dataset.name.localeCompare(y.dataset.name, 'ja', { numeric: true }));
    list.dataset.connectionList = sortBy;
    if (sortBy === 'name') return list.replaceChildren(...rows);
    list.replaceChildren(...Object.keys(ICONS).flatMap(kind => {
      const group = rows.filter(row => row.dataset.kind === kind);
      if (!group.length) return [];
      const heading = document.createElement('h4');
      heading.className = 'ai-kind';
      heading.innerHTML = kindLabel(kind) + '<small>' + group.length + '件</small>';
      return [heading, ...group];
    }));
  }

  function bindConnections(view) {
    const list = view.querySelector('[data-connection-list]');
    if (!list) return;
    const sort = view.querySelector('[data-sort-connections]');
    // 並べ替えを未保存の変更として扱わせない。
    sort.oninput = event => event.stopPropagation();
    sort.onchange = () => {
      sortBy = sort.value;
      arrange(list);
    };
    arrange(list);
  }

  function showAddKind(form) {
    const infinity = form.elements.kind.value === 'infinity';
    form.querySelector('[data-infinity]').hidden = !infinity;
    form.elements.secret.disabled = !infinity;
    form.elements.preview.hidden = infinity;
    form.elements.url.placeholder = infinity ? 'http://search.example:7997' : 'http://localhost:11434';
  }

  function refreshConnections(view, a, failed = false) {
    for (const cell of view.querySelectorAll('[data-remove]')) {
      cell.innerHTML = removeControl(a, cell.closest('form').dataset.addr);
    }
    for (const cell of view.querySelectorAll('[data-usage]')) {
      cell.innerHTML = usage(a, cell.closest('form').dataset.addr, failed);
    }
  }

  return { connections, bindConnections, showAddKind, refreshConnections, protocol, target, isInfinity };
};
