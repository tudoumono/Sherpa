'use strict';

// 動作確認の画面。絞り込み、選択、実行、前回の結果、履歴を扱う。進捗の表示は admin-background.js が担う。
const createOpsChecks = ({request, h, button, stamp, status, table, diagnostic, background}) => {
  const {MODEL, USES, RESULTS, rowKey, matches, problem, grouped} = OpsCheckItems;
  const LIMIT = 100;
  const TABS = {
    '総合':'保存済みのモデルで本番の MCP 窓口から資料一覧を取得できるか確認します。架空資料での回答照合は「機能別」にあります。',
    [MODEL]:'登録した Infinity の接続先・モデル・用途の組ごとに、本番と同じ通信方法で架空の短文を送り、応答の中身まで確認します。「使用中」は公開中・待機中・構築中の検索データで使うモデル、「指定済み」は「検索設定」で保存したモデルです。クラウドと Ollama のモデルは「モデル登録」で確認します。',
    '機能別':'MCP は先頭の資料フォルダの公開データからサンプルを確認します。チャットで選んだ全資料の確認ではありません。ファイル変換は架空の文書を設定先へ送ります。',
    '縮退':'確認用の道具が障害を返した後、Codex が架空資料を読み、回答できるかを調べます。稼働中のサービスは停止しません。',
  };
  const paths = {api:'Web アプリ', mcp:'検索・読み取り（MCP）', ingest:'取り込みワーカー', codex:'Codex', worker:'ワーカー', ocr:'OCR ワーカー', tools:'Codex の作業環境'};
  const ocrScope = 'OCR の見本はワーカーが社内で読み取ります。外部 AI への送信・課金はありません。登録資料の読み取り（pdf_page_ocr）と待機中のジョブは対象外です。';
  const el = (tag, props, ...children) => Object.assign(h(tag, ...children), props);
  const relevant = item => item.in_use || item.assigned;
  const usage = item => [item.in_use ? '使用中' : item.in_use === null ? '使用状況は未確認' : !item.assigned && '登録のみ・未使用',
    item.assigned && '指定済み'];
  const resultName = key => key === 'stale' ? '要再確認（設定変更前・旧記録）' : background.resultLabel(key);

  function report(run, results) {
    const save = rows => {
      Sherpa.downloadBlob(new Blob([JSON.stringify({...run, results: rows}, null, 2)], {type:'application/json'}),
                          'checks-' + run.run_id + '.json');
    };
    const marker = run.settings_changed === true ? '設定変更前' : run.settings_changed === false ? '過去の実行' : '実行時点';
    const labels={version:'バージョン',cloud_provider:'クラウド',codex_default_model_provider:'回答の既定',
      openai_endpoint_kind:'接続方式',openai_base_url:'クラウド接続先',ollama_url:'Ollama',
      ollama_embed_url:'埋め込み用 Ollama',embed_provider:'埋め込み',embed_dim:'次元数',ocr_enabled:'OCR',
      legacy_backend:'旧形式の変換',mcp:'MCP',elasticsearch:'全文検索',neo4j:'関係グラフ'};
    const scope=!run.conditions.source?'実行元の記録なし':run.conditions.source==='model'?'モデルの個別確認':'システムの動作確認';
    const values=Object.entries(labels).filter(([k])=>run.conditions[k]!=null).map(([k,title])=>
      [title,typeof run.conditions[k]==='boolean'?(run.conditions[k]?'有効':'無効'):String(run.conditions[k])]);
    const state = { cancelled: '中止', interrupted: '中断', failed: '失敗' }[run.state];
    const outcome = background.summary(results);
    const badge = h('strong', outcome.text);
    badge.dataset.outcome = outcome.tone;
    const summary = [marker, state, run.connection, run.model, run.started_at && stamp(run.started_at), run.run_id];
    const details = h('details', h('summary', badge, '　', summary.filter(Boolean).join('　')));
    details.addEventListener('toggle', () => {
      if (!details.open) return;
      details.append(run.error || '',
      h('p',scope + (run.conditions.include_paid == null ? '' : run.conditions.include_paid ? ' ・ 有料経路を許可' : ' ・ 有料経路を除外')),
      h('details',h('summary','実行時の設定'),table(['項目','記録された値'],values)),
      background.checkReport(run, results, items => table(['確認項目','接続先','結果','所要時間','失敗段階','詳細'], items.map(r =>
        [r.target ? h('div', r.label, h('small', r.id)) : r.id, r.host || '—', status(r),
          r.elapsed_ms == null ? '—' : r.elapsed_ms + ' ms', r.failed_stage || '—', diagnostic(r, true)])), {}, save));
    }, {once:true});
    return details;
  }

  function historyView(redraw) {
    const only = el('input', {type:'checkbox', onchange:redraw});
    const runs = h('div');
    const node = el('section', {className:'ops-history'}, h('h3', '実行履歴（直近30回）'),
      h('label', only, ' 表示中の項目だけ'), runs);
    function draw(history, items, visible) {
      const keys = new Set(visible.map(item => item.key));
      const narrow = only.checked && items.length > 0;
      // 項目の結果が無いまま失敗した実行は、どの項目を表示していても隠さない。
      const shown = history.map(run => [run, narrow ? run.results.filter(row => keys.has(rowKey(row))) : run.results])
        .filter(([run, rows]) => rows.length || !run.results.length).slice(0, 30);
      runs.replaceChildren(...shown.map(([run, rows]) => report(run, rows)));
      if (!shown.length) runs.append(h('p', narrow ? '表示中の項目の記録はありません。' : '実行の記録はありません。'));
    }
    return {node, draw};
  }

  function filterBar(change) {
    const field = (key, label) => {
      const select = el('select', {onchange:() => change({[key]:select.value})});
      return {select, node:h('label', label, select)};
    };
    const category = field('category', '分類'), result = field('result', '前回の結果'), sort = field('sort', '並び順');
    sort.select.append(...Object.entries({category:'分類順', name:'名前順', failure:'失敗を優先'})
      .map(([value, label]) => el('option', {value}, label)));
    const reset = button('絞り込みを解除', () => {
      change({category:'', result:''});
      category.select.focus();
    });
    const count = h('span');
    count.setAttribute('role', 'status');
    const node = el('div', {className:'adm-row ops-filters'}, category.node, result.node, sort.node, reset, count);

    function draw(items, state) {
      const amount = (cat, res) => items.filter(item => matches(item, cat, res)).length;
      const option = (value, label, n) => el('option', {value}, label + '（' + n + '）');
      const names = new Map(items.map(item => [item.category, item.categoryName]));
      const categories = [...names].map(([key, name]) => option(key, name, amount(key, state.result)));
      const purposes = [...new Set(items.map(item => item.use).filter(Boolean))]
        .map(use => option('purpose:' + use, USES[use], amount('purpose:' + use, state.result)));
      category.select.replaceChildren(option('', 'すべて', amount('', state.result)), ...(purposes.length ?
        [el('optgroup', {label:'接続先'}, ...categories), el('optgroup', {label:'用途'}, ...purposes)] : categories));
      result.select.replaceChildren(option('', 'すべて', amount(state.category, '')),
        ...RESULTS.map(key => option(key, resultName(key), amount(state.category, key))));
      category.select.value = state.category;
      result.select.value = state.result;
      sort.select.value = state.sort;
      reset.disabled = !state.category && !state.result;
      count.textContent = items.length + '件中 ' + amount(state.category, state.result) + '件を表示';
    }
    return {node, draw};
  }

  function previous(item, recheck) {
    if (item.enabled === false) return h('div', '無効・確認対象外');
    if (!item.last) return h('div', '未実行');
    const {run, row, skippedAt} = item.last;
    const mark = run.settings_changed === true ? '設定変更前・再確認してください' :
      run.settings_changed === null ? '旧記録・設定未照合' : status(row);
    const repair = item.id === 'mcp.tools_es' && recheck?.run_id === run.run_id ? sourceRecheckControl(recheck) : null;
    const result = item.path === 'ocr' ? {...row, note:null} : row;
    return h('div', mark, h('small', stamp(run.started_at)), h('small', row.host || ''),
      skippedAt ? h('small', '直近の実行（' + stamp(skippedAt) + '）では未実施') : '',
      diagnostic(result, false, ['総合', '縮退'].includes(item.tab), repair));
  }

  function itemRows(item, recheck, pick) {
    const box = el('input', {type:'checkbox', id:item.domId, onchange:() => pick([item], box.checked)});
    box.dataset.item = item.key;
    const notes = item.tab === MODEL ? usage(item) :
      [paths[item.path], item.may_charge && '有料の場合あり', item.temporary_write && '一時書込・削除'];
    const label = el('label', {htmlFor:box.id, id:box.id + '-label'}, item.title, h('small', notes.filter(Boolean).join(' ・ ')));
    const past = previous(item, recheck);
    const rows = [h('tr', h('td', box), h('td', label), h('td', past))];
    const stages = past.querySelector('.ops-diagnostic');
    if (stages) {
      const cell = el('td', {colSpan:3, className:'ops-check-detail'}, stages);
      cell.setAttribute('aria-labelledby', label.id);
      rows.push(h('tr', cell));
    }
    return rows;
  }

  function confirmation(items, lead, includePaid) {
    const has = test => items.some(test);
    const note = [lead + items.length + ' 件を実行します。', ...items.map(item => item.tab === MODEL ?
      item.label + '　送信先 ' + item.connection : paths[item.path] + ' ・ ' + item.label)];
    if (has(item => item.tab === MODEL)) note.push('架空の短文だけを送ります。設定と公開中の検索データは変わりません。接続先の契約によっては費用が発生する場合があります。');
    if (has(item => item.path === 'ocr')) note.push(ocrScope);
    if (has(item => item.temporary_write)) note.push('確認用データの一時書き込みと削除を行います。');
    if (has(item => item.id === 'codex.codex_tools')) note.push('本番の資料一覧を取得し、設定中の回答モデルに渡すことがあります。');
    if (has(item => item.may_charge)) note.push(includePaid ? '外部 AI への送信と料金が発生する場合があります。' : '有料の確認は除きます。');
    return note.join('\n');
  }

  return function checks(view, data, refresh) {
    let items = OpsCheckItems.list(data), busy = false, tab, updates = [];
    const states = Object.fromEntries(Object.keys(TABS).map(name =>
      [name, {category:'', result:'', sort:'category', scope:name === MODEL ? 'used' : 'pick', selected:new Set()}]));
    const state = () => states[tab];
    const itemsOf = name => items.filter(item => item.tab === name);
    const usable = list => list.filter(item => item.enabled !== false);
    const visible = () => itemsOf(tab).filter(item => matches(item, state().category, state().result));
    const chosen = list => usable(list).filter(item => state().selected.has(item.key));

    const progress = h('div'), nav = h('nav'), description = h('p'), scopes = h('div'), list = h('div');
    const summary = h('p'), message = h('p');
    nav.setAttribute('aria-label', '確認の種類');
    message.setAttribute('role', 'status');
    const paid = el('input', {type:'checkbox'});
    const paidLabel = h('label', paid, ' 有料の経路を含める');
    const run = button('選択した項目を確認', () =>
      execute(chosen(visible()), '「' + tab + '」で選択し、表示中の ', paid.checked));
    const filters = filterBar(change => {
      Object.assign(state(), change);
      draw(!('sort' in change));
    });
    const history = historyView(drawHistory);

    async function execute(targets, lead, includePaid) {
      if (busy || !targets.length || !confirm(confirmation(targets, lead, includePaid))) return;
      const body = targets[0].tab === MODEL ?
        {models:targets.map(({connection, model, use}) => ({connection, model, use})), revision:data.models.revision, approved:true} :
        {ids:targets.map(item => item.id), include_paid:includePaid};
      message.textContent = '確認を依頼しています…';
      try {
        await background.start('system', () => request('checks?background=true', body));
        message.textContent = '';
        progress.scrollIntoView({ block: 'nearest' });
      } catch (err) {
        message.textContent = err.message;
        // 登録内容が変わっていたら、次は最新の一覧から選べるようにする。
        if (err.status === 409) refresh();
      }
    }

    const everything = includePaid => usable(items).filter(item => item.tab !== MODEL && (includePaid || !item.may_charge));
    const batches = [['AI 送信なしの項目を実行', false], ['すべて実行', true]].map(([label, includePaid]) => {
      const node = button(label, () => execute(everything(includePaid), '選択に関係なく、総合・機能別・縮退の ', includePaid));
      return {node, update() {
        const n = everything(includePaid).length;
        node.textContent = label + '（' + n + '件）';
        node.disabled = busy || !n;
      }};
    });
    const bulk = h('div', el('div', {className:'adm-row'}, ...batches.map(batch => batch.node),
      h('span', '総合・機能別・縮退が対象です。登録モデルは「モデル別」で確認します。')));

    function pick(targets, on, only = false) {
      state().scope = 'pick';
      if (only) state().selected.clear();
      for (const item of usable(targets)) state().selected[on ? 'add' : 'delete'](item.key);
      sync();
    }
    function applyScope() {
      const {scope} = state();
      if (scope !== 'pick') {
        state().selected = new Set(usable(itemsOf(tab)).filter(item => scope === 'all' || relevant(item)).map(item => item.key));
      }
    }

    function groupSection(rows, open) {
      const available = usable(rows), problems = rows.filter(problem).length;
      const count = h('span');
      count.classList.toggle('ops-problem', problems > 0);
      const choose = button('', event => {
        event.preventDefault();
        pick(available, chosen(rows).length < available.length);
      });
      const only = button('このグループだけ', event => {
        event.preventDefault();
        pick(available, true, true);
      });
      const title = h('strong', rows[0].categoryName);
      if (tab === MODEL) title.append(h('small', 'Infinity ・ ' + rows[0].category));
      const grid = table(['選択','確認項目','前回の記録'], []);
      grid.tBodies[0].append(...rows.flatMap(item => itemRows(item, data.source_recheck, pick)));
      const section = el('details', {className:'ops-group', open:open ?? problems > 0}, h('summary', title, count, choose, only), grid);
      if (rows.some(item => item.path === 'ocr')) grid.before(h('p', ocrScope));
      section.dataset.group = rows[0].category;
      updates.push(() => {
        const marked = chosen(rows).length;
        count.textContent = rows.length + '件' + (problems ? '　要確認 ' + problems + '件' : '') + (marked ? '　選択中 ' + marked + '件' : '');
        choose.textContent = marked && marked === available.length ? '選択解除' : '全選択';
        choose.disabled = only.disabled = busy || !available.length;
      });
      return section;
    }
    function drawList(resetOpen) {
      const kept = new Map(resetOpen ? [] : [...list.querySelectorAll('.ops-group')].map(node => [node.dataset.group, node.open]));
      const filtered = !!state().category || !!state().result;
      updates = [];
      list.replaceChildren(...grouped(visible(), state().sort).map((rows, index) =>
        groupSection(rows, kept.get(rows[0].category) ?? (filtered || index === 0 || undefined))));
      if (list.children.length) return;
      if (itemsOf(tab).length) list.append(h('p', '条件に合う項目はありません。「絞り込みを解除」ですべて表示します。'));
      else if (tab === MODEL) {
        list.append(h('p', '確認できる登録モデルはありません。',
          el('a', {href:'#connections'}, '接続先登録'), 'で Infinity の接続先を、',
          el('a', {href:'#profiles'}, 'モデル登録'), 'でモデルと用途を登録してください。'));
      }
    }
    function drawScopes() {
      if (tab !== MODEL) {
        scopes.replaceChildren(button('表示中をすべて選択', () => pick(visible(), true)),
          button('選択をすべて解除', () => pick([], true, true)));
        return;
      }
      const available = usable(itemsOf(tab));
      scopes.replaceChildren(...[['used', '使用中・指定済み（' + available.filter(relevant).length + '件）'],
        ['all', '登録済みすべて（' + available.length + '件）'], ['pick', '個別に選ぶ']].map(([scope, label]) => {
        const node = button(label, () => {
          if (scope === 'pick' && state().scope !== 'pick') state().selected.clear();
          state().scope = scope;
          applyScope();
          sync();
        });
        node.dataset.scope = scope;
        return node;
      }));
    }
    function drawHistory() { history.draw(data.history, items, tab ? visible() : []); }

    // 選択と実行状態だけを更新する。一覧を作り直さず、操作中のフォーカスと開閉を保つ。
    function sync() {
      batches.forEach(batch => batch.update());
      paid.disabled = busy;
      if (!tab) return;
      const byKey = new Map(items.map(item => [item.key, item]));
      for (const box of list.querySelectorAll('input[data-item]')) {
        box.checked = state().selected.has(box.dataset.item);
        box.disabled = busy || byKey.get(box.dataset.item).enabled === false;
      }
      updates.forEach(update => update());
      for (const node of scopes.children) {
        node.disabled = busy || !itemsOf(tab).length;
        if (node.dataset.scope) node.setAttribute('aria-pressed', String(node.dataset.scope === state().scope));
      }
      const targets = chosen(visible()), hidden = chosen(itemsOf(tab)).length - targets.length;
      run.disabled = busy || !targets.length || targets.length > LIMIT;
      run.textContent = targets.length ? '選択した ' + targets.length + ' 件を確認' : '選択した項目を確認';
      summary.textContent = busy ? '動作確認の実行中です。絞り込みと結果の確認は続けられます。' :
        [!targets.length && !hidden && itemsOf(tab).length && '確認する項目を選んでください。',
          hidden && '絞り込みで非表示の ' + hidden + '件は実行しません。',
          targets.length > LIMIT && '一度に確認できるのは ' + LIMIT + '件までです。絞り込むか、選択を減らしてください。',
        ].filter(Boolean).join(' ');
    }

    const actions = el('div', {className:'ops-check-actions'}, scopes, paidLabel, run, summary, message);
    const names = () => Object.keys(TABS).filter(name => itemsOf(name).length || (name === MODEL && data.models));
    function drawTabs() {
      const focused = nav.contains(document.activeElement);
      nav.replaceChildren(...names().map(name => {
        const problems = itemsOf(name).filter(problem).length;
        const node = button(name + (problems ? '　要確認 ' + problems + '件' : ''), () => {
          tab = name;
          message.textContent = '';
          applyScope();
          draw(true);
        });
        node.setAttribute('aria-pressed', String(name === tab));
        return node;
      }));
      if (focused) nav.querySelector('[aria-pressed=true]')?.focus();
    }
    function draw(resetOpen = false) {
      if (!names().includes(tab)) {
        tab = names()[0];
        if (tab) applyScope();
      }
      drawTabs();
      bulk.hidden = !items.some(item => item.tab !== MODEL) || !!tab && !!(state().category || state().result);
      filters.node.hidden = !tab || !itemsOf(tab).length;
      actions.hidden = !tab;
      paidLabel.hidden = tab === MODEL;
      description.textContent = tab ? TABS[tab] : '実行できる確認項目がありません。';
      if (tab) {
        const {category} = state();
        if (category && !itemsOf(tab).some(item => matches(item, category, ''))) state().category = '';
        filters.draw(itemsOf(tab), state());
        drawScopes();
        drawList(resetOpen);
      } else list.replaceChildren();
      drawHistory();
      sync();
    }

    view.replaceChildren(progress, bulk, nav, description,
      h('p', '前回の記録は実行時点の結果です。設定変更後は再確認してください。'), filters.node, actions, list, history.node);
    draw(true);
    background.watch('system', progress, value => {
      if (busy === value) return;
      busy = value;
      sync();
    }, refresh);
    return latest => {
      data = latest;
      items = OpsCheckItems.list(data);
      const keys = new Set(usable(items).map(item => item.key));
      for (const {selected} of Object.values(states)) {
        for (const key of selected) if (!keys.has(key)) selected.delete(key);
      }
      if (tab) applyScope();
      draw();
    };
  };
};
