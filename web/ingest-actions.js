'use strict';

function setIngestActions(world_id, actions) {
  const row = document.querySelector(`[data-wid="${world_id}"]`);
  if (!row || !actions) return;
  const selectors = {
    recount: `[data-recount="${world_id}"]`, file_state: `[data-file-state="${world_id}"]`, refresh: `[data-refresh="${world_id}"]`,
    rag_regenerate_rules: `[data-rag-rules="${world_id}"]`, delete: `[data-del="${world_id}"]`,
    reconvert: `[data-reconvert-wid="${world_id}"]`,
  };
  let reason = '';
  for (const [action, selector] of Object.entries(selectors)) {
    const state = actions[action];
    if (!state) continue;
    row.querySelectorAll(selector).forEach((button) => {
      button.disabled = !state.allowed;
      if (!state.allowed && state.reason) button.title = state.reason;
    });
    if (!state.allowed && state.reason && !reason) reason = state.reason;
  }
  let note = row.querySelector('.action-lock-note');
  if (reason && !note) {
    note = document.createElement('div'); note.className = 'action-lock-note';
    row.querySelector('.rowmain').insertAdjacentElement('afterend', note);
  }
  if (note) { note.textContent = reason; note.hidden = !reason; }
}

// 登録ボタン（`pickbtn`）は行ボタンと違い world_id に紐付かない（登録前は資料フォルダがまだ無い）ため、`loadStat` が集計した「実行中の world_id 集合」で管理する。
// 登録処理は長時間かかりうる（グローバル advisory lock の下で実行される）ため、実行中に別の登録を投げると完了までブロックされる。
const _runningWorldIds = new Set();
const _statusAlerts = new Map();
let _workerAlerts = [];
function renderNoticeCenter() {
  const el = $('workerbanner');
  if (!el) return;
  const messages = [..._workerAlerts, ...[..._statusAlerts.values()].flat()];
  const unique = [...new Set(messages.filter(Boolean))];
  el.innerHTML = unique.length
    ? `<b>注意</b><ul style="margin:4px 0 0;padding-left:20px">${unique.map((m) => `<li>${esc(m)}</li>`).join('')}</ul>`
    : '';
  el.hidden = unique.length === 0;
}
function _updatePickbtnState() {
  const b = $('pickbtn');
  if (!b) return;
  const busy = _runningWorldIds.size > 0;
  b.disabled = busy;
  b.title = busy ? '取り込みの実行中は登録できません' : '';
}

async function loadStat(world_id) {                   // 各行の状況を非同期で表示（実行中は自己ポーリング）
  const el = document.querySelector(`[data-stat="${world_id}"]`);
  if (!el) return;
  try {
    const s = await api('GET', `/worlds/${encodeURIComponent(world_id)}/status`);
    const detailOpen = !!el.querySelector('details.adv[open]');   // 読み直しで詳細（失敗の一覧）を閉じない
    el.innerHTML = summaryNote(s, world_id);
    if (detailOpen) { const d = el.querySelector('details.adv'); if (d) d.open = true; }
    setIngestActions(world_id, s.actions);
    _statusAlerts.set(world_id, statusAlertMessages(s));
    renderNoticeCenter();
    const running = s.ingest_active === true;
    if (running) _runningWorldIds.add(world_id);
    else if (_runningWorldIds.delete(world_id) && embeddedFolders && $('version').value === world_id) {
      await load();
      if (!$('tab-setup').hidden) $('chk-btn').click();
    }
    _updatePickbtnState();
    if (running) { loadWorkerBanner(); setTimeout(() => loadStat(world_id), 3000); }   // 実行中の間だけ数秒間隔で追跡
  } catch (e) {
    if (e && e.status === 404) {          // 削除完了＝world 行自体が消えた（一覧側の表示を戻す）
      _runningWorldIds.delete(world_id);
      _statusAlerts.delete(world_id);
      renderNoticeCenter();
      _updatePickbtnState();
      reloadAll();
      return;
    }
    el.innerHTML = `<span class="muted">状況を取得できません: ${esc(e.message)}</span>`;
    // 404 以外の一時的な失敗（ネットワーク瞬断等）でポーリングを止めると、実行中と分かっている world_id が `_runningWorldIds` に残ったまま更新されず、pickbtn が「取り込み実行中」で固まる。
    // 既知の実行中 world だけ同じ3秒間隔で継続する（恒久的な失敗を無限リトライしない）。
    if (_runningWorldIds.has(world_id)) { loadWorkerBanner(); setTimeout(() => loadStat(world_id), 3000); }
  }
}


// ---- 削除 ----
async function removeWorld(world_id) {
  const w = (await fetchWorldsShared()).find((x) => x.world_id === world_id) || {};
  if (!confirm(`「${(w.label || world_id)}」の登録を解除します。\n\n`
    + `削除されるのは Slouch の検索用データと資料どうしの関係だけです。\n`
    + `元の Windows フォルダとファイルは一切消えません。\n\n`
    + `削除すると、別のフォルダを登録できるようになります。よろしいですか？`)) return;
  $('listmsg').innerHTML = '<span class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>削除を受け付けています...</span></span>';
  try {
    // 削除も即受付・派生物wipeは背景で継続する。行の「削除中」表示は loadStat のポーリングが示し、完了（world 行が消えて status が 404 になる）を検知すると一覧を自動で再同期する。
    const res = await api('DELETE', `/worlds/${encodeURIComponent(world_id)}`);
    $('listmsg').innerHTML = `✓ ${esc(res.note)}`;
    reloadAll();
  } catch (e) {
    $('listmsg').innerHTML = `<span class="danger">削除できません: ${esc(e.message)}</span>`;
  }
}

// ---- 今すぐ更新（変更検知して再取り込み）----
async function refresh(world_id) {
  $('listmsg').innerHTML = '';
  if (!await confirmDiskSpace($('listdisk'), { world_id })) return;
  $('listmsg').innerHTML = '<span class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>取り込みを受け付けています...</span></span>';
  try {
    // 更新は即受付・再取り込みは背景で継続する。進捗・完了は行のポーリング（loadStat）が示す。
    const res = await api('POST', `/worlds/${encodeURIComponent(world_id)}/refresh`);
    $('listmsg').innerHTML = `✓ ${esc(res.note)}`;
    // 更新受付後は下段も再同期し、対象の資料フォルダの状況を表示する。
    reloadAll(world_id);
  } catch (e) {
    $('listmsg').innerHTML = `<span class="danger">取り込みを開始できません: ${esc(e.message)}</span>`;
  }
}

// ---- ファイルの状態を更新（フォルダを歩いて増減だけを一覧に反映・検索の準備はしない）----
// 歩くのは背景で行うので、同じ依頼を繰り返して結果を取りに来る。最初の依頼だけ start を付けて前の結果を捨てる。
const _FILE_STATE_POLL_MS = 1500;
const _FILE_STATE_MAX_WAIT_MS = 12 * 60 * 1000;   // サーバーの歩く期限（10 分）と猶予（1 分）より少し長い
let _fileStateBusy = false;
async function fileState(world_id) {
  if (_fileStateBusy) return;
  _fileStateBusy = true;
  const out = $('rowdiff'), url = `/worlds/${encodeURIComponent(world_id)}/file-state`;
  $('listmsg').innerHTML = '';
  out.innerHTML = '<span class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>フォルダを確認中...</span></span>';
  try {
    let d = await api('POST', url, { start: true }, { timeoutMs: 10000 });
    const giveUpAt = Date.now() + _FILE_STATE_MAX_WAIT_MS;
    while (d.state === 'scanning') {
      if (Date.now() > giveUpAt) { out.innerHTML = '<span class="danger">確認が終わりませんでした。時間をおいてやり直してください</span>'; return; }
      out.innerHTML = '<span class="loading-inline" role="status"><span class="spinner spinner-sm"></span>'
        + `<span>フォルダを確認中${d.scanned ? `（${esc(d.scanned)} 件確認済み）` : ''}</span></span>`;
      await new Promise((r) => setTimeout(r, _FILE_STATE_POLL_MS));
      d = await api('POST', url, {}, { timeoutMs: 10000 });
    }
    if (d.state !== 'ready') { out.innerHTML = `<span class="danger">${esc(d.message || '確認できませんでした')}</span>`; return; }
    renderDiff(out, { ...d, registered: true, indexed: d.total - (d.added_total || 0) });
    if (d.skipped_new_total && !d.added_total && !d.changed_total && !d.removed_total) {
      out.innerHTML = `<div class="diffsum">一覧に載せていない新しいファイルが ${esc(d.skipped_new_total)} 件あります。「資料を取り込む」で取り込みます</div>`;
      return;
    }
    out.insertAdjacentHTML('beforeend', '<div class="muted" style="margin-top:6px">一覧に反映しました。意味での検索と影響の分析に使うには「資料を取り込む」を押してください。'
      + (d.changed_total ? '内容が変わったファイルは一覧の行には出していません。' : '') + `${d.note ? esc(d.note) : ''}</div>`);
    if (d.added_total || d.removed_total) load();
  } catch (e) {
    out.innerHTML = `<span class="danger">ファイル一覧を更新できません: ${esc(e.message)}</span>`;
  } finally {
    _fileStateBusy = false;
  }
}

// ---- 件数の数え直し（`corpus_docs.scan_report` を明示的にやり直す唯一の実走査）----
async function recount(world_id) {
  const el = document.querySelector(`[data-stat="${world_id}"]`);
  if (el) el.innerHTML = '<span class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>件数を数え直しています...</span></span>';
  try {
    await api('POST', `/worlds/${encodeURIComponent(world_id)}/recount`);
  } catch (e) {
    if (el) el.innerHTML = `<span class="danger">件数を数え直せません: ${esc(e.message)}</span>`;
    return;
  }
  loadStat(world_id);
}

// ---- 読み取り直し（失敗一覧の1件だけ・即受付で背景実行）----
async function reconvertFile(world_id, rel, btn) {
  if (!confirm(`「${rel}」を読み取り直します。\n\nこの資料だけを読み取り直し、検索と資料どうしの関係へ反映します（ほかの資料は読み取り直しません）。続けますか？`)) return;
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'やり直し中…';
  }
  try {
    // 即受付・読み取り直しは背景で続く。進み具合と終わったあとの一覧（直ったものは消える）は loadStat のポーリングが示す。
    await api('POST', `/worlds/${encodeURIComponent(world_id)}/reconvert`, { rel });
  } catch (e) {
    $('listmsg').innerHTML = `<span class="danger">読み取り直せません: ${esc(e.message)}</span>`;
    if (btn) {
      btn.disabled = false;
      btn.textContent = 'やり直す';
    }
    return;
  }
  loadStat(world_id);
}

// ---- AI で整える前の形へ戻す（管理操作）----
async function regenerateRagRules(world_id) {
  const w = (await fetchWorldsShared()).find((x) => x.world_id === world_id) || {};
  if (!confirm(`「${w.label || world_id}」の検索用データを、AI を使わない元の形（規則版）へ作り直します。\n`
    + `AI が読みやすく整えた版は消えます（AI 成形は無効化していない限り、後で改めて作られることがあります）。続けますか？`)) return;
  $('listmsg').innerHTML = '<span class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>AI で整える前の形へ戻す操作を受け付けています...</span></span>';
  try {
    // 即受付・作り直しは背景で継続する。進捗・完了は行のポーリング（loadStat）が示す。
    const res = await api('POST', `/worlds/${encodeURIComponent(world_id)}/rag_regenerate_rules`, {});
    $('listmsg').innerHTML = `✓ ${esc(res.note)}`;
    reloadAll(world_id);
  } catch (e) {
    $('listmsg').innerHTML = `<span class="danger">AI で整える前の形へ戻せません: ${esc(e.message)}</span>`;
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
    if (result.status === 'queued' || result.status === 'running') {
      setTimeout(() => active() && watchGraphRebuild(button), 3000);
      return;
    }
  } catch (e) {
    if (!active()) return;
    out.hidden = false;
    const step = method === 'POST' ? '受付結果' : '状況';
    out.textContent = `グラフ再構築の${step}を確認できません。 ${e.message}`;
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
  button.textContent = '復元した原本を再照合';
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
    if (['queued', 'running'].includes(result.status)) {
      setTimeout(() => active() && watchSourceRecheck(button), 3000);
      return;
    }
  } catch (e) {
    if (!active()) return;
    out.hidden = false;
    out.textContent = `原本の再照合を確認できません。 ${e.message}`;
    button.dataset.retry = '1';
    button.textContent = '再照合の状況を再確認';
  }
  button.disabled = false;
}
