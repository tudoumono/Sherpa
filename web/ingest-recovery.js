'use strict';

function showRecovery(world, live, busy) {
  const row = $('list').querySelector('[data-wid]');
  if (!row || row.dataset.wid !== world) return;
  const host = row.querySelector('[data-recovery]');
  const ready = !busy && live?.status === 'ready';
  const source = ready && live.source_recheck_needed === true;
  const graph = ready && live.graph_format_mismatch === true;
  const key = JSON.stringify([live?.id, source, graph]);
  // 再照合で公開IDが変わっても、同じ公開先のMCP確認は最後まで追う。
  const tracking = [...host.querySelectorAll('button')].find(button => button.tracking);
  if (tracking && live && host.dataset.slot === live.slot &&
      (tracking.dataset.sourceRecheck || host.dataset.live === live.id)) {
    if (host.dataset.key !== key) {
      tracking.refreshAfterJob = true;
      host.querySelector('.folder-actions').hidden = !tracking.dataset.retry;
    }
    return;
  }
  if (host.dataset.key === key) return;
  host.dataset.live = live?.id || '';
  host.dataset.key = key;
  const result = host.querySelector('[data-finished]');
  host.replaceChildren();
  if (result && host.dataset.slot === live?.slot) {
    delete result.dataset.finished;
    if (source) result.removeAttribute('data-recheck-status');
    if (graph) result.removeAttribute('data-graph-status');
    host.append(result);
  }
  host.dataset.slot = live?.slot || '';
  if (!source && !graph) return;
  const reasons = [];
  if (source) reasons.push('公開時と原本の日時や読み取り条件が異なります。');
  if (graph) reasons.push('グラフの保存形式が現在のアプリと異なります。');
  if (source && graph) reasons.push('先に原本を再照合してください。');
  const actions = [];
  if (source) actions.push(`<button class="btn-ghost mini" data-source-recheck="${esc(world)}" disabled>原本を再照合</button>`);
  if (graph) actions.push(`<button class="btn-ghost mini" data-graph-rebuild="${esc(world)}" disabled>グラフのみ再構築</button>`);
  host.insertAdjacentHTML('afterbegin', `<div class="folder-actions"><b>要確認</b><div>${actions.join(' → ')}
    <span>埋め込みなし</span></div><p>${reasons.join('')}</p></div>`);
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
  button.onRetry = () => { host.querySelector('.folder-actions').hidden = false; };
  button.recovered = () => {
    output.dataset.finished = '1';
    host.replaceChildren(output);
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
    if (confirm(`「${label}」で公開中の資料からグラフ（Neo4j）だけを再構築し、自動で切り替えます。\n`
      + '全文検索（ES）の更新、埋め込みの作成、AI処理は行いません。完了後にMCPで検索を確認します。\n実行しますか？')) {
      return watchGraphRebuild(graph, 'POST');
    }
    return;
  }
}

function graphRebuildText(result) {
  const { status, message, rebuilt, nodes, edges, stages } = result;
  if (status === 'idle') return '';
  const labels = jobStatusLabels;
  const lines = [rebuilt
    ? `グラフ再構築（完了）・MCP検索（${labels[status] || status}）`
    : `グラフ再構築（${labels[status] || status}）`];
  if (message) lines.push(message);
  if (nodes != null && edges != null) lines.push(`ノード ${nodes.toLocaleString()} 件・関係 ${edges.toLocaleString()} 件`);
  return jobStageText(lines, stages);
}

async function watchGraphRebuild(button, method = 'GET') {
  if (!button.isConnected) return;
  const request = Symbol();
  button.graphRequest = request;
  const active = () => button.isConnected && button.graphRequest === request;
  const out = button.closest('[data-wid]').querySelector('[data-graph-status]');
  const url = `/worlds/${encodeURIComponent(button.dataset.graphRebuild)}/graph-rebuild`;
  button.disabled = true;
  delete button.dataset.retry;
  button.textContent = 'グラフのみ再構築';
  if (method === 'POST') {
    out.hidden = false;
    out.textContent = 'グラフの再構築を依頼しています…';
  }
  try {
    const result = await api(method, url);
    if (!active()) return;
    out.textContent = graphRebuildText(result);
    out.hidden = !out.textContent;
    if (trackRecovery(button, result, () => active() && watchGraphRebuild(button))) return;
  } catch (e) {
    if (!active()) return;
    out.hidden = false;
    const step = method === 'POST' ? '受付結果' : '状況';
    out.textContent = `グラフ再構築の${step}を確認できません。 ${e.message}`;
    button.onRetry?.();
    button.dataset.retry = '1';
    button.textContent = '再構築の状況を再確認';
  }
  button.disabled = false;
}
