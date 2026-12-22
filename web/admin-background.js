'use strict';

const createAdminBackground = ({ request, h, button, bytes, stamp, status, table, diagnostic }) => {
  const notices = document.getElementById('admin-background');
  const pages = { system: '#checks', model: '#profiles', disk: '#resources' };
  const titles = { system: 'システムの動作確認', model: 'モデルの動作確認', disk: 'ディスクの計測' };
  const states = { running: '実行中', cancelling: '中止を受け付けました', completed: '終了',
    cancelled: '中止しました', interrupted: '中断しました', failed: '失敗しました' };
  const active = run => ['running', 'cancelling'].includes(run?.state);
  const count = run => run.results.length + ' / ' + run.total + ' 件';
  const latest = { system: null, model: null, disk: null };
  const finished = new Set();
  const pending = new Set();
  const warning = h('p');
  const closed = new Map();
  let current, timer, foldedRun, revision = 0;

  for (const kind of Object.keys(latest)) {
    try {
      closed.set(kind, sessionStorage.getItem('admin.closed.' + kind));
    } catch { /* 保存できない場合は画面内だけで保持する。 */ }
  }

  function setClosed(run, hide) {
    closed.set(run.kind, hide ? run.run_id : null);
    try {
      const key = 'admin.closed.' + run.kind;
      if (hide) sessionStorage.setItem(key, run.run_id);
      else sessionStorage.removeItem(key);
    } catch { /* 保存できない場合も表示を切り替える。 */ }
    if (current?.kind === run.kind) render();
  }

  const labels = {ng: '失敗', incomplete: '未完了', skipped: '未実施', ok: '成功'};
  const resultLabel = (state, failures) => {
    const label = labels[state] || '未実施';
    return state === 'ng' && failures?.length ? label + '（' + failures.join('・') + '）' : label;
  };

  function summary(rows, disk = false) {
    const counts = {ng: 0, incomplete: 0, skipped: 0, ok: 0};
    for (const row of rows) {
      const key = disk ? (row.bytes == null ? 'incomplete' : 'ok') : row.status;
      counts[Object.hasOwn(counts, key) ? key : 'incomplete']++;
    }
    const used = Object.keys(counts).filter(key => counts[key]);
    const names = disk ? {incomplete: '未計測', ok: '計測済み'} : labels;
    return { tone: used[0], text: used.map(key => names[key] + ' ' + counts[key] + '件').join(' ・ ') };
  }

  function outcome(run) {
    const { tone, text } = summary(run.results, run.kind === 'disk');
    const state = run.state === 'completed' ? '' : states[run.state];
    const severity = run.state === 'failed' ? 'ng' :
      tone === 'ng' || tone === 'incomplete' ? tone :
      active(run) ? 'running' : run.state === 'completed' ? tone : 'skipped';
    return { severity, title: [state, text].filter(Boolean).join('　') || '結果なし' };
  }

  function notify() {
    const links = [];
    for (const [kind, run] of Object.entries(latest)) {
      if (current?.kind === kind && current.panel.isConnected) {
        finished.delete(kind);
        continue;
      }
      if (!active(run) && !finished.has(kind)) continue;
      const { severity, title } = outcome(run);
      const link = h('a', (run.model ? run.connection + ' / ' + run.model : titles[kind]) + '　' + title + '（' + count(run) + '）');
      link.dataset.outcome = severity;
      link.href = run.tool_id ? '#tool-settings' : pages[kind];
      link.className = 'adm-btn';
      if (active(run)) {
        links.push(link);
      } else {
        const dismiss = button('通知を閉じる', () => {
          finished.delete(kind);
          notify();
        });
        dismiss.className = 'adm-btn';
        dismiss.setAttribute('aria-label', titles[kind] + 'の通知を閉じる');
        const group = h('div', link, dismiss);
        group.className = 'adm-row';
        links.push(group);
      }
    }
    notices.replaceChildren(...links);
    if (warning.textContent) notices.append(warning);
  }

  function results(run) {
    if (run.kind === 'disk') {
      return table(['対象', '使用量'], run.results.map(r => [r.label, bytes(r.bytes)]));
    }
    const order = ['ng', 'incomplete', 'skipped', 'ok'];
    const rows = [...run.results].sort((a, b) => order.indexOf(a.status) - order.indexOf(b.status));
    return table(['確認項目', '結果', '所要時間', '詳細'], rows.map(r => [
      h('div', r.label, h('small', r.id)), status(r), r.elapsed_ms + ' ms',
      diagnostic(r, true)]));
  }

  async function cancel(run, control, error) {
    if (!confirm(titles[run.kind] + 'を中止しますか？\n処理中の項目が終わるまで時間がかかることがあります。完了した結果は残ります。')) return;
    control.disabled = true;
    try {
      const result = await request('background/' + encodeURIComponent(run.run_id) + '/cancel', {});
      if (latest[run.kind] === run) update(result);
      else refresh();
    } catch (err) {
      error.textContent = err.message;
      control.disabled = false;
      refresh();
    }
  }

  function paint(panel, run) {
    panel.replaceChildren();
    const hidden = run && !active(run) && closed.get(run.kind) === run.run_id;
    if (current.reopen) current.reopen.hidden = !hidden;
    panel.hidden = !run || hidden;
    if (panel.hidden) return;
    if (panel.dataset.toolSettings && run.tool_id && run.state === 'completed' && run.results.length === 1) {
      const row = run.results[0];
      const heading = h('div', status(row), h('span', stamp(run.started_at) + '　' + row.elapsed_ms + ' ms'),
        button('結果を閉じる', () => setClosed(run, true)));
      heading.className = 'adm-row';
      heading.setAttribute('role', 'status');
      panel.append(heading, h('div', diagnostic(row, true)));
      return;
    }
    const title = run.kind === 'model' ? run.connection + ' / ' + run.model : titles[run.kind];
    const outcomeInfo = outcome(run);
    const badge = h('strong', outcomeInfo.title);
    badge.dataset.outcome = outcomeInfo.severity;
    const heading = h('div', h('h2', title), badge, h('span', count(run)));
    heading.className = 'adm-row';
    heading.setAttribute('role', 'status');
    panel.append(heading);
    const foldable = run.kind === 'system' && !panel.dataset.toolSettings;
    const folded = foldable && foldedRun === run.run_id;
    if (foldable && (active(run) || folded)) {
      const toggle = button(folded ? '結果を開く' : '結果を折りたたむ', () => {
        foldedRun = folded ? null : run.run_id;
        paint(panel, run);
        panel.querySelector('button')?.focus({preventScroll: true});
      });
      toggle.setAttribute('aria-expanded', String(!folded));
      heading.append(toggle);
    }
    if (active(run) && !folded) {
      const progress = h('progress');
      progress.max = run.total;
      progress.value = run.results.length;
      progress.setAttribute('aria-label', titles[run.kind] + 'の進捗');
      panel.append(progress);
    } else if (!active(run)) {
      heading.append(button('結果を閉じる', () => setClosed(run, true)));
    }
    const error = h('div', run.error || '');
    error.setAttribute('role', 'alert');
    if (folded) {
      if (run.state === 'running') {
        const stop = button('中止する', () => cancel(run, stop, error));
        heading.append(stop);
      }
      panel.append(error);
      return;
    }
    panel.append(h('small', '開始 ' + stamp(run.started_at) +
      (run.finished_at ? '　終了 ' + stamp(run.finished_at) : '')));
    if (active(run)) {
      if (run.current) panel.append(h('p', '処理中　' + run.current));
      if (run.state === 'running') {
        const control = button('中止する', () => cancel(run, control, error));
        panel.append(h('p', '別の画面に移っても処理は続きます。', control));
      }
    }
    panel.append(error);
    if (run.results.length) {
      const rows = results(run);
      panel.append(run.results.length > 6 && !active(run) && !['ng', 'incomplete'].includes(outcomeInfo.severity)
        ? h('details', h('summary', '確認結果を見る'), rows) : rows);
    }
  }

  function render(changes) {
    if (current && !current.panel.isConnected) current = null;
    notify();
    if (!current?.panel.isConnected) return;
    const { kind, panel, toggle, reload } = current;
    if (!changes || changes.includes(kind)) paint(panel, latest[kind]);
    const busy = k => pending.has(k) || active(latest[k]);
    toggle(kind === 'disk' ? busy('disk') : busy('system') || busy('model'), latest[kind]);
    const ended = changes?.filter(k => k !== 'disk' && latest[k] && !active(latest[k]));
    if (ended?.length) reload?.(ended);
  }

  function apply(data, submitted = false) {
    const changes = [];
    for (const [kind, run] of Object.entries(data)) {
      if (!Object.hasOwn(latest, kind) || JSON.stringify(latest[kind]) === JSON.stringify(run)) continue;
      if (!run || active(run)) finished.delete(kind);
      else if (submitted || active(latest[kind])) finished.add(kind);
      latest[kind] = run;
      changes.push(kind);
    }
    const missing = data.unavailable?.map(kind => titles[kind]).join('、');
    if (submitted || changes.length || warning.textContent || missing) {
      if (!submitted) warning.textContent = missing ? missing + 'の記録を取得できません。自動で再確認します。' : '';
      render(changes);
    }
  }

  function schedule() {
    clearTimeout(timer);
    if (Object.values(latest).some(active) || warning.textContent) {
      timer = setTimeout(refresh, warning.textContent ? 5000 : 1500);
    }
  }

  async function refresh() {
    const ticket = ++revision;
    clearTimeout(timer);
    try {
      const data = await request('background');
      if (ticket === revision) apply(data);
    } catch {
      if (ticket === revision) {
        warning.textContent = '処理状況を取得できません。自動で再確認します。';
        notify();
      }
    }
    if (ticket === revision) schedule();
  }

  function update(run) {
    revision++;
    apply({ [run.kind]: run }, true);
    schedule();
  }

  async function start(kind, send) {
    pending.add(kind);
    render([]);
    try {
      const run = await send();
      pending.delete(kind);
      update(run);
    } catch (error) {
      pending.delete(kind);
      render([]);
      refresh();
      throw error;
    }
  }

  function watch(kind, panel, toggle, reload) {
    if (!panel.isConnected) return;
    panel.className = 'adm-box admin-ops ops-progress';
    current = { kind, panel, toggle, reload };
    if (kind === 'disk') {
      current.reopen = button('前回の計測結果を表示', () => setClosed(latest.disk, false));
      panel.before(current.reopen);
    }
    render();
    if (kind === 'model' && latest.model && !active(latest.model)) reload?.(['model']);
    refresh();
  }

  function init() {
    window.addEventListener('hashchange', () => { if (!current?.panel.isConnected) render(); });
    window.addEventListener('pageshow', event => { if (event.persisted) refresh(); });
    document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
    if (!current) refresh();
  }
  return { init, watch, start, summary, resultLabel };
};
