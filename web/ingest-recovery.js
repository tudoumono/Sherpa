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

function trackRecovery(button, result, again) {
  if (['queued', 'running'].includes(result.status)) {
    button.tracking = true;
    setTimeout(again, 3000);
    return true;
  }
  if (button.tracking && (result.verified || result.rebuilt || button.refreshAfterJob)) button.recovered?.();
  button.tracking = false;
  return false;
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

const jobStatusLabels = {
  queued: '順番待ち', running: '実行中', completed: '完了', failed: '失敗', incomplete: '未確認',
  ok: '成功', ng: '失敗', skipped: '未実施',
};

function jobStageText(lines, stages) {
  const labels = jobStatusLabels;
  for (const stage of stages || []) {
    lines.push(`${stage.label}（${labels[stage.status] || stage.status}）${stage.detail || ''}`);
  }
  return lines.join('\n');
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

function sourceRecheckText(result) {
  const { status, message, verified, files, stages } = result;
  if (status === 'idle') return '';
  const labels = jobStatusLabels;
  const lines = [verified
    ? `原本の再照合（完了）・MCP全文検索（${labels[status] || status}）`
    : `原本の再照合（${labels[status] || status}）`];
  if (message) lines.push(message);
  if (files != null) lines.push(`原本 ${files.toLocaleString()} 件`);
  return jobStageText(lines, stages);
}

function confirmSourceRecheck(row, result) {
  return confirm(`「${row.querySelector('.nm').textContent}」\n${result.root_path}\n公開先　データ${result.slot}\n`
    + `現在の除外などの規則（${result.rule_count} 件）を含む読み取り条件で、対象の原本をすべて読み、ハッシュ値を照合します。\n`
    + 'すべて一致した場合だけ記録を更新し、MCPで全文検索を確認します。全文検索（ES）の更新や埋め込みの作成は行いません。\n'
    + 'この読み取り条件を承認して再照合しますか？');
}

async function watchSourceRecheck(button, start = false) {
  if (!button?.isConnected || (start && button.disabled)) return;
  const request = Symbol();
  button.recheckRequest = request;
  const active = () => button.isConnected && button.recheckRequest === request;
  const row = button.closest('[data-wid]');
  const out = row.querySelector('[data-recheck-status]');
  const url = `/worlds/${encodeURIComponent(button.dataset.sourceRecheck)}/source-recheck`;
  button.disabled = true;
  delete button.dataset.retry;
  button.textContent = '原本を再照合';
  try {
    let result = await api('GET', url);
    if (!active()) return;
    const busy = ['queued', 'running'].includes(result.status);
    if (!busy && (!result.token || !result.slot || result.rule_count == null || !result.root_path)) {
      throw new Error(result.message || '公開先と読み取り条件を確認してください。');
    }
    if (start && !busy && confirmSourceRecheck(row, result)) {
      out.hidden = false;
      out.textContent = '原本の再照合を依頼しています…';
      result = await api('POST', url, {token: result.token});
      if (!active()) return;
    }
    out.textContent = sourceRecheckText(result);
    out.hidden = !out.textContent;
    if (trackRecovery(button, result, () => active() && watchSourceRecheck(button))) return;
  } catch (e) {
    if (!active()) return;
    out.hidden = false;
    out.textContent = `原本の再照合を確認できません。 ${e.message}`;
    button.onRetry?.();
    button.dataset.retry = '1';
    button.textContent = '再照合の状況を再確認';
  }
  button.disabled = false;
}
