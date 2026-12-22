'use strict';

function showRecovery(world, live, busy) {
  const row = $('list').querySelector('[data-wid]');
  if (!row || row.dataset.wid !== world) return;
  const host = row.querySelector('[data-recovery]');
  const ready = !busy && live?.status === 'ready';
  const source = ready && live.source_recheck_needed === true;
  const graph = ready && !!live.id;
  const key = JSON.stringify([live?.id, source, graph, live?.graph_pending, live?.graph_format_mismatch, busy]);
  // 再照合で公開IDが変わっても、同じ公開先のMCP確認は最後まで追う。
  const tracking = [...host.querySelectorAll('button')].find(button => button.tracking);
  if (tracking && live && host.dataset.slot === live.slot &&
      (tracking.dataset.sourceRecheck || host.dataset.live === live.id)) {
    if (host.dataset.key !== key) {
      tracking.refreshAfterJob = true;
      tracking.closest('.folder-actions').hidden = !tracking.dataset.retry;
    }
    return;
  }
  if (host.dataset.key === key) return;
  host.dataset.live = live?.id || '';
  host.dataset.key = key;
  const result = host.querySelector('[data-finished]');
  host.replaceChildren();
  if (result && host.dataset.slot === live?.slot && !result.hasAttribute('data-graph-status')) {
    delete result.dataset.finished;
    if (source) result.removeAttribute('data-recheck-status');
    if (graph) result.removeAttribute('data-graph-status');
    host.append(result);
  }
  host.dataset.slot = live?.slot || '';
  const tip = busy ? '公開処理が終わるまでお待ちください。'
    : busy == null && !live ? '公開状態を確認できません。画面を更新してください。'
    : !graph ? '先に「資料を取り込む」で公開データを準備してください。'
    : live.graph_pending ? '前回の照合が未完了です。再構築をやり直してください。'
    : live.graph_format_mismatch ? '保存形式が古いため、グラフを作り直してください。'
    : '現在の資料から関係を作り直します。本文検索と埋め込みは更新しません。';
  const warning = graph && (live.graph_pending || live.graph_format_mismatch);
  const repair = source ? `<div class="folder-actions folder-repair">
    <div><b>原本の確認が必要です</b><p>公開時と読み取り条件が異なります。先に原本を再照合してください。埋め込みの再作成はありません。</p></div>
    <button class="btn-ghost" data-source-recheck="${esc(world)}" disabled>原本を再照合</button></div>` : '';
  host.insertAdjacentHTML('afterbegin', repair + `<div class="folder-actions individual-step graph-step">
    <span class="step-no">2</span><div><b>グラフ</b><p id="graph-tip" class="${warning ? 'graph-warning' : ''}">${tip}</p></div>
    <span class="no-cost">AI利用料なし</span>
    <button class="btn-secondary" data-graph-rebuild="${esc(world)}" aria-describedby="graph-tip" disabled>グラフのみ再構築</button></div>`);
  host.onclick = handleRecoveryClick;
  if (source) attachRecovery(host, 'recheck', '[data-source-recheck]', watchSourceRecheck);
  if (graph) attachRecovery(host, 'graph', '[data-graph-rebuild]', watchGraphRebuild);
}

function attachRecovery(host, type, selector, watch) {
  const button = host.querySelector(selector);
  const output = document.createElement('div');
  output.className = 'rowstat';
  output.setAttribute('role', 'status');
  output.setAttribute(`data-${type}-status`, '');
  output.hidden = true;
  host.append(output);
  button.onRetry = () => { button.closest('.folder-actions').hidden = false; };
  button.recovered = () => {
    output.dataset.finished = '1';
    button.closest('.folder-actions').hidden = true;
    delete host.dataset.key;
    document.dispatchEvent(new CustomEvent('publication-folder', {detail:host.closest('[data-wid]').dataset.wid}));
  };
  watch(button);
}

function handleRecoveryClick(e) {
  const recheck = e.target.closest('[data-source-recheck]');
  if (recheck && !recheck.disabled) return watchSourceRecheck(recheck, !recheck.dataset.retry);
  const graph = e.target.closest('[data-graph-rebuild]');
  if (graph && !graph.disabled) {
    if (graph.dataset.retry) return watchGraphRebuild(graph);
    const label = graph.closest('[data-wid]').querySelector('.nm').textContent;
    if (confirm(`「${label}」の公開中のグラフだけを作り直し、完了後に置き換えます。\n`
      + '原本に変更がある場合は、現在の原本から直接作成します。過去に変換・展開した資料の関係は含まれません。\n'
      + '全文検索（ES）の更新、埋め込みの作成、AI処理は行いません。完了後にMCPで検索を確認します。\n実行しますか？')) {
      return watchGraphRebuild(graph, 'POST');
    }
    return;
  }
}

async function watchGraphRebuild(button, method = 'GET') {
  if (!button.isConnected) return;
  const request = Symbol();
  button.graphReady = false;
  button.graphRequest = request;
  const active = () => button.isConnected && button.graphRequest === request;
  const out = button.closest('[data-wid]').querySelector('[data-graph-status]');
  const url = `/worlds/${encodeURIComponent(button.dataset.graphRebuild)}/graph-rebuild`;
  button.disabled = true;
  delete button.dataset.retry;
  button.textContent = 'グラフのみ再構築';
  if (method === 'POST') {
    out.hidden = false;
    recoveryPanel(out, {status:'queued', message:'グラフの再構築を依頼しています…'}, true);
  }
  try {
    const live = button.closest('[data-recovery]')?.dataset?.live;
    let body;
    if (method === 'POST' && live) {
      button.requestId = Array.from(crypto.getRandomValues(new Uint8Array(16)),
        n => n.toString(16).padStart(2, '0')).join('');
      body = {current_id: live, request_id: button.requestId};
    }
    let result = await api(method, url, body, {timeoutMs: 15000});
    if (!active()) return;
    if ((button.requestId && result.request_id !== button.requestId) ||
        (result.status === 'idle' && button.tracking)) {
      result = {status:'incomplete', message:'今回の実行記録を確認できません。実行状況を確認し、必要なら再実行してください。'};
      button.onRetry?.();
    }
    button.requestId = ['queued', 'running'].includes(result.status) ? result.request_id : null;
    recoveryPanel(out, result, true);
    if (trackRecovery(button, result, () => active() && watchGraphRebuild(button))) return;
  } catch (e) {
    if (!active()) return;
    out.hidden = false;
    const step = method === 'POST' ? '受付結果' : '状況';
    out.dataset.recoveryState = 'incomplete';
    out.textContent = `グラフ再構築の${step}を確認できません。 ${e.message}`;
    button.onRetry?.();
    button.dataset.retry = '1';
    button.textContent = '再構築の状況を再確認';
  }
  button.disabled = false;
  if (button.dataset.graphRebuild && !button.dataset.retry) {
    const row = button.closest('[data-wid]');
    button.graphReady = true;
    if (row?.dataset) button.disabled = !!row.dataset.updating || !!row.querySelector('[data-source-recheck]');
  }
}
