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

function jobStageText(lines, stages) {
  const labels = jobStatusLabels;
  for (const stage of stages || []) {
    lines.push(`${stage.label}（${labels[stage.status] || stage.status}）${stage.detail || ''}`);
  }
  return lines.join('\n');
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
    if (start) {
      out.hidden = false;
      out.textContent = '公開先と読み取り条件を確認中…';
    }
    let result = await Sherpa.api('GET', url, undefined, {timeoutMs:10000});
    if (!active()) return;
    const busy = ['queued', 'running'].includes(result.status);
    if (!busy && (!result.token || !result.slot || result.rule_count == null || !result.root_path)) {
      throw new Error(result.message || '公開先と読み取り条件を確認してください。');
    }
    if (start && button.expectedToken && result.token !== button.expectedToken) {
      out.hidden = false;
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
    out.textContent = sourceRecheckText(result);
    if (button.readOnly) button.hidden = true;
    out.hidden = !out.textContent;
    if (trackRecovery(button, result, () => active() && watchSourceRecheck(button))) return;
  } catch (e) {
    if (!active()) return;
    out.hidden = false;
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
