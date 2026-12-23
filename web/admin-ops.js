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

  const checks = createOpsChecks({request, h, button, stamp, status, table, diagnostic, background});
  const toolSettings = createToolSettings({request, h, button, status, stamp, background, diagnostic});
  window.AdminOps = {stageList, diagnostic, resources, checks:root=>openChecks(root, checks),
    'tool-settings':root=>openChecks(root, toolSettings), background, measureResources};
})();
