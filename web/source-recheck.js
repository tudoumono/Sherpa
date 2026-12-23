'use strict';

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

const jobStatusLabels = {
  queued: '順番待ち', running: '実行中', completed: '完了', failed: '失敗', incomplete: '未確認',
  ok: '成功', ng: '失敗', skipped: '未実施',
};

function recoveryPanel(out, result, graph = false) {
  const {status, message, stages, nodes, edges, files} = result;
  const element = (name, ...children) => {
    const el = document.createElement(name);
    el.append(...children);
    return el;
  };
  out.textContent = '';
  out.hidden = status === 'idle';
  out.dataset.recoveryState = status;
  if (out.hidden) return;
  const done = graph ? result.rebuilt : result.verified;
  const task = graph ? 'グラフ再構築' : '原本の再照合';
  const mcp = graph ? 'MCP検索' : 'MCP全文検索';
  const badge = element('span', '（' + (jobStatusLabels[status] || status) + '）');
  const title = done ? task + '（完了）・' + mcp : task;
  const head = element('strong', title, badge);
  if (status === 'running' || status === 'queued') {
    const indicator = element('span');
    indicator.className = 'spinner spinner-sm';
    head.className = 'ui-progress-label';
    const progress = element('div', indicator, head);
    progress.className = 'ui-progress';
    if (message) {
      const detail = element('span', message);
      detail.className = 'ui-progress-detail';
      progress.append(detail);
    }
    out.append(progress);
  } else {
    out.append(head);
    if (message) out.append(element('p', message));
  }
  if (nodes != null && edges != null) out.append(element('small', `ノード ${nodes.toLocaleString()} 件・関係 ${edges.toLocaleString()} 件`));
  if (files != null) out.append(element('small', `原本 ${files.toLocaleString()} 件`));
  if (!stages?.length) return;
  const list = element('ol');
  for (const stage of stages) {
    const state = jobStatusLabels[stage.status] || stage.status;
    const item = element('li', element('b', stage.label), element('span', '（' + state + '）'), element('div', stage.detail || ''));
    item.dataset.step = stage.status;
    list.append(item);
  }
  out.append(element('details', element('summary', '段階別の確認結果'), list));
}

function confirmSourceRecheck(row, result) {
  return confirm(`「${row.querySelector('.nm').textContent}」\n${result.root_path}\n公開先　データ${result.slot}\n`
    + `現在の除外などの規則（${result.rule_count} 件）を含む読み取り条件で、公開時の原本すべての場所と内容（ハッシュ値）を照合します。追加した資料や別フォルダへのコピーは新たに登録しません。\n`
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
    if (start) {
      out.hidden = false;
      recoveryPanel(out, {status:'running', message:'公開先と読み取り条件を確認中…'});
    }
    let result = await Sherpa.api('GET', url, undefined, {timeoutMs:10000});
    if (!active()) return;
    const busy = ['queued', 'running'].includes(result.status);
    if (!busy && (!result.token || !result.slot || result.rule_count == null || !result.root_path)) {
      throw new Error(result.message || '公開先と読み取り条件を確認してください。');
    }
    if (start && button.expectedToken && result.token !== button.expectedToken) {
      out.hidden = false;
      out.dataset.recoveryState = 'incomplete';
      out.textContent = '公開先または読み取り条件が変わりました。全文検索の動作確認をもう一度実行してください。';
      button.hidden = true;
      return;
    }
    if (start && !busy && confirmSourceRecheck(row, result)) {
      out.hidden = false;
      out.textContent = '原本の再照合を依頼しています…';
      button.onStart?.();
      result = await Sherpa.api('POST', url, {token: result.token}, {timeoutMs:15000});
      if (!active()) return;
    }
    if (result.status === 'idle' && button.tracking) {
      throw new Error('実行記録が見つかりません。動作確認で現在の状態を確認してください。');
    }
    recoveryPanel(out, result);
    if (button.readOnly) button.hidden = true;
    if (trackRecovery(button, result, () => active() && watchSourceRecheck(button))) return;
  } catch (e) {
    if (!active()) return;
    out.hidden = false;
    out.dataset.recoveryState = 'incomplete';
    out.textContent = `原本の再照合を確認できません。 ${e.message}`;
    button.hidden = false;
    button.onRetry?.();
    button.dataset.retry = '1';
    button.textContent = '再照合の状況を再確認';
  }
  button.disabled = false;
}

function sourceRecheckControl(target) {
  const row = document.createElement('div');
  row.className = 'ops-source-recheck';
  row.dataset.wid = target.world;
  const name = document.createElement('strong');
  name.className = 'nm';
  name.textContent = target.world;
  const button = document.createElement('button');
  button.type = 'button';
  button.dataset.sourceRecheck = target.world;
  button.expectedToken = target.token;
  button.textContent = '原本を再照合';
  const out = document.createElement('div');
  out.dataset.recheckStatus = '';
  out.setAttribute('role', 'status');
  button.onclick = () => watchSourceRecheck(button, !button.dataset.retry && !button.readOnly);
  button.onStart = () => { target.resume = true; };
  button.recovered = () => { button.hidden = true; target.can_start = false; };
  row.append(button, ' 対象 ', name, '　索引の再取り込み・埋め込みなし', out);
  if (target.resume) {
    button.tracking = true;
    button.readOnly = target.can_start === false;
    button.disabled = true;
    queueMicrotask(() => watchSourceRecheck(button));
  }
  return row;
}
