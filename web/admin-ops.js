(() => {
  'use strict';
  const h = (tag, ...children) => {
    const node = document.createElement(tag);
    node.append(...children);
    return node;
  };
  const button = (label, action) => {
    const btn = h('button', label);
    btn.type = 'button';
    btn.className = 'btn-ghost mini';
    btn.onclick = action;
    return btn;
  };
  const bytes = n => {
    if (n == null) return '未計測';
    const i = Math.max(0, Math.min(4, Math.floor(Math.log2(n || 1) / 10)));
    return (n / 1024 ** i).toFixed(i ? 1 : 0) + ' ' + ['B', 'KiB', 'MiB', 'GiB', 'TiB'][i];
  };
  const pct = n => n == null ? '未計測' : n + ' %';
  const stamp = t => new Date(t).toLocaleString('ja-JP');
  const status = (row, worker = false) => {
    const workerLabel = {ok:'正常', ng:'異常', incomplete:'未確認', skipped:'対象外'}[row.status];
    const node = h('strong', worker ? workerLabel || '未確認' : background.resultLabel(row.status));
    if (!worker) node.dataset.outcome = row.status;
    node.dataset.state = row.status;
    return node;
  };
  const table = (headers, rows) => h('table',
    h('thead', h('tr', ...headers.map(x => h('th', x)))),
    h('tbody', ...rows.map(row => h('tr', ...row.map(x => h('td', x))))));
  async function request(path, body) {
    const res = await fetch('/admin/ops/' + path, body ? {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body),
    } : {cache:'no-store', signal:AbortSignal.timeout(15000)});
    if (!res.ok) {
      const data = await res.json().catch(() => null);
      throw Object.assign(new Error(typeof data?.detail === 'string' ? data.detail : '取得できません（HTTP ' + res.status + '）'), {status: res.status});
    }
    return res.json();
  }
  function stageList(stages) {
    const list = h('ol');
    list.className = 'ops-stages';
    for (const step of stages) {
      const line = h('li', status(step), h('strong', step.label), h('div', step.detail));
      line.dataset.step = step.status;
      list.append(line);
    }
    return list;
  }
  function diagnostic(row, endpoints = false, expand = true, recovery = null) {
    const text = [row.reason, row.note, ...(endpoints ? [row.host, row.route] : [])].filter(Boolean).join(' ・ ');
    if (!row.stages?.length) return text || (endpoints ? '—' : '');
    const stop = row.stages.find(step => step.status === 'ng') ||
      row.stages.find(step => step.status === 'incomplete') ||
      (row.status === 'skipped' && row.stages.find(step => step.status === 'skipped'));
    const summary = '段階別の確認結果' + (stop ? '　' + stop.label + 'で' + background.resultLabel(stop.status) : '');
    const details = h('details', h('summary', summary), stageList(row.stages));
    details.className = 'ops-diagnostic';
    details.open = expand && row.status !== 'ok';
    const box = h('div');
    if (text) {
      const info = h('div', text);
      if (row.stages.some(step => step.detail === row.reason)) {
        const update = () => {
          info.textContent = details.open ?
            [row.note, ...(endpoints ? [row.host, row.route] : [])].filter(Boolean).join(' ・ ') : text;
        };
        details.ontoggle = update;
        update();
      }
      box.append(info);
    }
    if (recovery) details.append(recovery);
    box.append(details);
    return box;
  }
  const background = createAdminBackground({ request, h, button, bytes, stamp, status, table, diagnostic });

  function panel(root) {
    const view = h('div', '取得中…');
    view.className = 'admin-ops';
    root.replaceChildren(view);
    return view;
  }
  function usage(label, n, detail) {
    const card = h('section', h('b', label), h('strong', pct(n)));
    if (n != null) {
      const bar = h('meter');
      bar.max = 100;
      bar.value = n;
      bar.setAttribute('aria-label', label);
      card.append(bar);
    }
    card.append(h('small', detail));
    return card;
  }
  function serverCards(s) {
    const cards = h('div', usage('CPU', s.cpu_pct, '全コア合計を100%として計測'));
    cards.className = 'ops-cards';
    for (const [key, name] of [['memory','メモリ'], ['swap','スワップ'], ['disk','ディスク']]) {
      const used = s[key + '_used'], total = s[key + '_total'];
      const card = usage(name, total && used != null ? Math.round(100 * used / total) : null,
        total === 0 ? '未構成' : bytes(used) + ' / ' + bytes(total));
      if (key === 'swap' && s.swap_io.seconds != null) {
        card.append(h('small', '直近' + s.swap_io.seconds + '秒　読込 ' + bytes(s.swap_io.read) + '・書込 ' + bytes(s.swap_io.write)));
      }
      cards.append(card);
    }
    return cards;
  }
  let resourceSample, resourceRequest;
  const sampleInterval = 30000;

  function measureResources() {
    if (!resourceRequest) {
      resourceRequest = request('resources').then(data => {
        resourceSample = { data, received: Date.now() };
        return data;
      }).finally(() => { resourceRequest = null; });
    }
    return resourceRequest;
  }

  async function resources(root) {
    const view = panel(root), content = h('div'), message = h('p'), disk = h('div');
    const error = h('p');
    const measure = button('ディスクの内訳を計測', async () => {
      if (!confirm('解析結果・OCR・稼働記録を走査します。資料が多いと数分かかる場合があります。開始しますか？')) return;
      error.textContent = '計測を依頼しています…';
      try {
        await background.start('disk', () => request('disk', {}));
        error.textContent = '';
      } catch (err) { error.textContent = err.message; }
    });
    let timer;
    const refreshNow = button('今すぐ更新', refresh);
    view.replaceChildren(refreshNow, message, content, h('h3', 'Slouch のディスク使用量'), measure, error, disk);
    background.watch('disk', disk, busy => { measure.disabled = busy; });
    function render(d) {
      const a = d.app;
      message.textContent = stamp(d.at) + ' 計測　30秒ごとに更新';
      content.replaceChildren(h('h3', 'サーバー全体'), serverCards(d.server),
        h('small', 'ディスクは稼働記録を置くファイルシステムの使用量です。'),
        h('h3', 'Slouch の使用量'), h('p', 'CPU ' + pct(a.cpu_pct) + '　メモリ ' + bytes(a.memory_used) + '　スワップ ' + bytes(a.swap_used)),
        h('small', '検出できたホストプロセスの合計です。共有メモリは重複を含みます。コンテナや別サーバーは含みません。'),
        table(['プロセス', 'PID', 'メモリ', 'CPU', 'スワップ'], d.processes.map(p =>
          [p.label, p.pid, bytes(p.memory_used), pct(p.cpu_pct), bytes(p.swap_used)])),
        h('h3', 'ワーカーの状態'), table(['対象','判定','稼働状況'], d.workers.map(w => [w.label, status(w, true), w.reason])));
    }
    async function refresh() {
      if (!view.isConnected || !root.contains(view)) return;
      clearTimeout(timer);
      refreshNow.disabled = true;
      message.replaceChildren(adminLoading(resourceSample ?
        stamp(resourceSample.data.at) + ' の結果を表示中。使用量を更新しています…' :
        'サーバー全体と Slouch の使用量を計測しています…'));
      try {
        const data = await measureResources();
        if (view.isConnected) render(data);
      } catch (err) {
        if (err.status === 401 || err.status === 403) {
          resourceSample = null;
          content.replaceChildren();
        }
        message.textContent = err.message + (resourceSample ?
          '　表示中の値は ' + stamp(resourceSample.data.at) + ' の計測結果です。' : '');
      } finally {
        refreshNow.disabled = false;
        if (view.isConnected) timer = setTimeout(refresh, sampleInterval);
      }
    }
    if (resourceSample) {
      render(resourceSample.data);
      const remaining = sampleInterval - (Date.now() - resourceSample.received);
      if (!resourceRequest && remaining > 0 && remaining <= sampleInterval) {
        timer = setTimeout(refresh, remaining);
        return;
      }
    }
    await refresh();
  }
  const paths = {api:'Web アプリ', mcp:'検索・読み取り（MCP）', ingest:'取り込みワーカー', codex:'Codex', worker:'ワーカー', ocr:'OCR ワーカー', tools:'Codex の作業環境'};
  function report(run, selected) {
    const results = selected.size ? run.results.filter(r => selected.has(r.id)) : run.results;
    const save = results => {
      Sherpa.downloadBlob(new Blob([JSON.stringify({...run, results}, null, 2)], {type:'application/json'}),
                          'checks-' + run.run_id + '.json');
    };
    const marker = run.settings_changed === true ? '設定変更前' : run.settings_changed === false ? '過去の実行' : '実行時点';
    const labels={version:'バージョン',cloud_provider:'クラウド',codex_default_model_provider:'回答の既定',
      openai_endpoint_kind:'接続方式',openai_base_url:'クラウド接続先',ollama_url:'Ollama',
      ollama_embed_url:'埋め込み用 Ollama',embed_provider:'埋め込み',embed_dim:'次元数',ocr_enabled:'OCR',
      legacy_backend:'旧形式の変換',mcp:'MCP',elasticsearch:'全文検索',neo4j:'関係グラフ'};
    const scope=!run.conditions.source?'実行元の記録なし':run.conditions.source==='model'?'モデル登録での確認':'システムの動作確認';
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
      background.checkReport(run, results, items => table(['確認 ID','接続先','結果','所要時間','失敗段階','詳細'], items.map(r =>
        [r.id, r.host || '—', status(r), r.elapsed_ms == null ? '—' : r.elapsed_ms + ' ms', r.failed_stage || '—', diagnostic(r, true)])), {}, save));
    }, {once:true});
    return details;
  }
  let snapshot, sequence = 0;
  async function openChecks(root, build) {
    const view = panel(root), content = h('div'), notice = h('div');
    content.className = 'admin-ops';
    notice.setAttribute('role', 'status');
    view.replaceChildren(notice, content);
    let update;
    function display(data) {
      if (update) update(data);
      else update = build(content, data, refresh);
    }
    async function refresh() {
      if (!view.isConnected) return;
      const ticket = ++sequence;
      notice.replaceChildren(adminLoading(snapshot ?
        '前回の情報を表示中です。最新の状態を確認しています…' : '確認項目を読み込んでいます…'));
      try {
        const data = await request('checks');
        if (!view.isConnected || ticket !== sequence) return;
        snapshot = data;
        display(data);
        notice.textContent = data.warning || "";
      } catch (err) {
        if (!view.isConnected || ticket !== sequence) return;
        if (err.status === 401 || err.status === 403) {
          snapshot = update = null;
          content.replaceChildren();
        }
        notice.replaceChildren(snapshot ? '更新できませんでした。前回の情報を表示しています。' : '確認項目を取得できませんでした。',
          button('再取得', refresh));
      }
    }
    if (snapshot) display(snapshot);
    await refresh();
  }

  const ocrScope = 'OCR の見本はワーカーが社内で読み取ります。外部 AI への送信・課金はありません。登録資料の読み取り（pdf_page_ocr）と待機中のジョブは対象外です。';
  const groups = [
    ['Elasticsearch ・ 全文検索', ['api.elasticsearch','ingest.elasticsearch','ingest.store_roundtrip_es','mcp.tools_es']],
    ['Neo4j ・ つながりの検索', ['api.neo4j','ingest.neo4j','ingest.store_roundtrip_graph','mcp.tools_graph']],
    ['PostgreSQL ・ 会話とユーザーの保存', ['api.postgres','ingest.postgres','api.store_roundtrip_postgres','ingest.store_roundtrip_postgres']],
    ['意味検索と埋め込み', ['api.embed','ingest.embed','ingest.store_roundtrip_vector','mcp.tools_embed']],
    ['MCP ・ 資料の一覧と読み取り', ['mcp.tools_list','mcp.tools_docs','mcp.tools_read','mcp.tools_office']],
    ['回答モデルと画像入力', ['codex','worker.answer','worker.answer_loop']],
    ['取り込み・ファイル変換・文字認識', ['ingest.convert','worker.ingest','worker.ocr','ocr.image','ocr.pdf']],
    ['Codex の作業環境', ['api.sandbox']],
    ['図とグラフの作成', ['tools.dot','tools.mmdc','tools.matplotlib']],
    ['データ処理とコード検索', ['tools']],
  ];
  function checkGroups(list) {
    const remaining = new Set(list);
    const sections = [];
    for (const [label, keys] of groups) {
      const items = [...remaining].filter(c => keys.includes(c.id) || keys.includes(c.path));
      if (!items.length) continue;
      items.forEach(c => remaining.delete(c));
      items.sort((a,b) => keys.indexOf(a.id) - keys.indexOf(b.id));
      sections.push([label, items]);
    }
    if (remaining.size) sections.push(['その他', [...remaining]]);
    return sections;
  }

  function checks(view, data, refresh) {
    const message = h('p'), selected = new Set(), rows = h('div'), history = h('div');
    message.setAttribute('role', 'status');
    const selection = h('div');
    const paid = h('input');
    paid.type = 'checkbox';
    const run = button('選択した項目を確認', async () => {
      if (!selected.size) { message.textContent = '確認項目を選んでください。'; return; }
      const chosen=data.checks.filter(c=>selected.has(c.id));
      const note=[chosen.length+' 件を実行します。',...chosen.map(c=>paths[c.path]+' ・ '+c.label)];
      if(chosen.some(c=>c.path==='ocr'))note.push(ocrScope);
      if(chosen.some(c=>c.temporary_write))note.push('確認用データの一時書き込みと削除を行います。');
      if(chosen.some(c=>c.id==='codex.codex_tools'))note.push('本番の資料一覧を取得し、設定中の回答モデルに渡すことがあります。');
      if(chosen.some(c=>c.may_charge))note.push(paid.checked?'外部 AI への送信と料金が発生する場合があります。':'有料の確認は除きます。');
      if(!confirm(note.join('\n')))return;
      message.textContent = '確認を依頼しています…';
      try {
        const body = {ids:[...selected], include_paid:paid.checked};
        await background.start('system', () => request('checks?background=true', body));
        message.textContent = '';
        progress.scrollIntoView({ block: 'nearest' });
      } catch (err) { message.textContent = err.message; }
    });
    function toggle(busy) {
      if (run.disabled === busy) return;
      run.disabled = paid.disabled = busy;
      for (const btn of [...shortcuts.children, ...tabs]) btn.disabled = busy;
      render();
    }
    function renderHistory() {
      const ids = selected.size ? selected : new Set(data.checks.map(c => c.id));
      history.replaceChildren(...data.history.filter(r => !selected.size || r.results.some(x => ids.has(x.id))).slice(0, 30).map(r => report(r, ids)));
    }
    function render() {
      const list = data.checks.filter(item => item.group === tab);
      run.textContent=selected.size?'選択した '+selected.size+' 件を確認':'選択した項目を確認';
      function itemRow(c) {
        const box = h('input');
        box.type = 'checkbox';
        box.checked = selected.has(c.id);
        box.disabled = run.disabled || c.enabled === false;
        box.setAttribute('aria-label', c.label);
        box.onchange = () => { if (box.checked) selected.add(c.id); else selected.delete(c.id); run.textContent=selected.size?'選択した '+selected.size+' 件を確認':'選択した項目を確認'; renderHistory(); };
        const last = data.history.find(r => r.conditions.source === 'system' && r.results.some(x => x.id === c.id));
        const recorded = last?.results.find(x => x.id === c.id);
        const result = recorded && c.path === 'ocr' ? {...recorded, note:null} : recorded;
        const past = !last ? '未実行' : last.settings_changed === true ? '設定変更前・再確認してください'
          : last.settings_changed === null ? '旧記録・設定未照合' : status(result);
        const repair = c.id === 'mcp.tools_es' && last && data.source_recheck?.run_id === last.run_id
          ? sourceRecheckControl(data.source_recheck) : null;
        return [box, paths[c.path], h('div', c.label, h('small', c.id)),
          [c.may_charge && '有料の場合あり', c.temporary_write && '一時書込・削除'].filter(Boolean).join('・') || '—',
          c.enabled === false ? '無効・確認対象外' : result ? h('div', past, h('small', stamp(last.started_at)), h('small', result.host || ''), diagnostic(result, false, tab !== '機能別', repair)) : '未実行'];
      }
      const headers = ['選択','実行元','確認項目','送信・書き込み','前回の記録'];
      if (tab === '機能別') {
        const open = new Map([...rows.querySelectorAll('.ops-group')].map(d => [d.dataset.group, d.open]));
        function mark(items, only, clear) {
          if (only) selected.clear();
          for (const c of items) if (c.enabled !== false) clear ? selected.delete(c.id) : selected.add(c.id);
          render();
        }
        const all = button('機能別をすべて選択', () => mark(list, true, false));
        const clear = button('選択をすべて解除', () => mark([], true, false));
        all.disabled = clear.disabled = run.disabled;
        selection.replaceChildren(all, clear);
        rows.replaceChildren(...checkGroups(list).map(([label, items], index) => {
          const available = items.filter(c => c.enabled !== false);
          const count = h('span');
          const choose = button('', event => {
            event.preventDefault();
            mark(available, false, available.every(c => selected.has(c.id)));
          });
          const only = button('このグループだけ', event => {
            event.preventDefault();
            mark(available, true, false);
          });
          choose.disabled = only.disabled = run.disabled || !available.length;
          const grid = table(['選択','確認項目','前回の記録'], items.map(c => {
            const [box, origin, , risk, past] = itemRow(c);
            const info = h('label', c.label, h('small', origin + (risk === '—' ? '' : ' ・ ' + risk)));
            box.id = 'check-' + c.id;
            info.htmlFor = box.id;
            return [box, info, past];
          }));
          for (const row of [...grid.tBodies[0].rows]) {
            const diagnostic = row.querySelector('.ops-diagnostic');
            if (!diagnostic) continue;
            const cell = h('td', diagnostic);
            cell.colSpan = 3;
            const label = row.querySelector('label');
            label.id = label.htmlFor + '-label';
            cell.setAttribute('aria-labelledby', label.id);
            cell.className = 'ops-check-detail';
            row.after(h('tr', cell));
          }
          const section = h('details', h('summary', h('strong', label), count, choose, only), grid);
          if (items.some(c => c.path === 'ocr')) grid.before(h('p', ocrScope));
          section.className = 'ops-group';
          section.dataset.group = label;
          const problems = section.querySelectorAll('tbody > tr > td:last-child > div > [data-outcome="ng"],tbody > tr > td:last-child > div > [data-outcome="incomplete"]').length;
          section.open = open.get(label) ?? (index === 0 || problems > 0);
          function update() {
            const marked = available.filter(c => selected.has(c.id)).length;
            count.textContent = items.length + '件' + (problems ? '　要確認 ' + problems + '件' : '') + (marked ? '　選択中 ' + marked + '件' : '');
            count.classList.toggle('ops-problem', problems > 0);
            choose.textContent = marked && marked === available.length ? '選択解除' : '全選択';
          }
          section.onchange = update;
          update();
          return section;
        }));
      } else {
        selection.replaceChildren();
        rows.replaceChildren(table(headers, list.map(itemRow)));
      }
      renderHistory();
    }
    let tab = '総合';
    const description = h('p');
    const tabs = [...new Set(data.checks.map(c => c.group))].map(name => button(name, () => {
      if (run.disabled) return;
      tab = name;
      description.textContent = {
        '総合':'保存済みのモデルで本番の MCP 窓口から資料一覧を取得できるか確認します。架空資料での回答照合は「機能別」にあります。',
        '機能別':'MCP は先頭の資料フォルダの公開データからサンプルを確認します。チャットで選んだ全資料の確認ではありません。ファイル変換は架空の文書を設定先へ送ります。',
        '縮退':'確認用の道具が障害を返した後、Codex が架空資料を読み、回答できるかを調べます。稼働中のサービスは停止しません。',
      }[name];
      selected.clear();
      for (const item of tabs) item.setAttribute('aria-pressed', String(item.textContent === name));
      render();
    }));
    function batch(includeAI) {
      if(run.disabled)return;
      selected.clear();
      for(const item of data.checks)if(item.enabled!==false&&(includeAI||!item.may_charge))selected.add(item.id);
      paid.checked=includeAI;
      render();
      run.click();
    }
    const shortcuts=h('div',button('AI 送信なしの項目を実行',()=>batch(false)),button('すべて実行',()=>batch(true)));
    shortcuts.className='adm-row';
    const progress = h('div');
    const actions = h('div', selection, h('label', paid, ' 有料の経路を含める'), run, message);
    actions.className = 'ops-check-actions';
    view.replaceChildren(progress, shortcuts,h('nav', ...tabs), description, h('p', '前回の記録は実行時点の結果です。設定変更後は再確認してください。'),
      actions, rows, h('h3', '実行履歴（直近30回・選択項目で絞り込み）'), history);
    if (tabs.length) tabs[0].click();
    else {
      shortcuts.hidden = actions.hidden = true;
      description.textContent = '実行できる確認項目がありません。';
      renderHistory();
    }
    background.watch('system', progress, toggle, refresh);
    return latest => {
      data = latest;
      for (const id of selected) {
        if (!data.checks.some(c => c.id === id && c.enabled !== false)) selected.delete(id);
      }
      render();
    };
  }
  const toolSettings = createToolSettings({request, h, button, status, stamp, background, diagnostic});
  window.AdminOps = {stageList, diagnostic, resources, checks:root=>openChecks(root, checks),
    'tool-settings':root=>openChecks(root, toolSettings), background, measureResources};
})();
