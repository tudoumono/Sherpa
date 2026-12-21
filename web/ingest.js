// 資料画面: 「資料フォルダの登録・取り込み」と「取り込み状況の確認」の統合画面。
//   資料フォルダ（登録フォーム＋登録済み一覧・状態の欄・差分/更新/削除）＝このファイル。共通の短縮名（$・esc・api ほか）もここで定める（先に読む）
//   取り込み状況（文書一覧・状態・フォルダツリー・全文検索・原本DL）＝ingest-status.js、画面の初期化＝ingest-init.js（タブの切り替えは ingest-tabs.js）
// 設計: docs/design/rag.md「更新と削除」
// 専門用語は出さず状態3つに集約。XSS: 全データ esc()・インラインハンドラ無し（委譲）。API は相対パス。
'use strict';

const $ = Sherpa.$, esc = Sherpa.esc, api = Sherpa.api, getJSON = Sherpa.getJSON, analyzerLabel = Sherpa.analyzerLabel;   // 共通ユーティリティ（nav.js）

// 読み込み中表示（既存の .loading-inline/spinner 流儀）。
const _LOADING_INLINE = '<div class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>読み込み中...</span></div>';

// =====================================================================
// 上: 資料フォルダ（登録・一覧）。専門用語ゼロ。
// フォルダを「選んで」追加／ファイルの状態を更新／今すぐ更新／削除。パスは手入力させず picker で選ぶ。
// =====================================================================

// /worlds 取得の共有: 初期ロード時の loadList と下段セレクタ初期化の同時多発フェッチを1本化する。
// 同じ tick 内の複数呼び出しは同一 Promise を返す（結果はキャッシュしない＝完了後の呼び出しは必ず新規フェッチ＝mutation 後も古いデータを掴まない）。
let _worldsInFlight = null;
function fetchWorldsShared() {
  if (!_worldsInFlight) {
    _worldsInFlight = api('GET', '/worlds')
      .then((d) => d.worlds || [])
      .finally(() => { _worldsInFlight = null; });
  }
  return _worldsInFlight;
}

// ---- 登録中のフォルダ（単一World・登録済みなら1件だけ表示） ----
// 資料フォルダは全体で1本。未登録なら登録カード、登録済みなら現在のフォルダと操作（ファイルの状態を更新／今すぐ更新／削除）だけを出す。
async function loadList() {
  $('list').setAttribute('aria-busy', 'true');
  $('list').innerHTML = '<div class="loading" role="status" style="padding:14px 0"><span class="spinner spinner-sm"></span><span>資料フォルダを読み込んでいます...</span></div>';
  try {
    const ws = await fetchWorldsShared();
    const w = ws[0] || null;
    const ids = new Set(ws.map((x) => x.world_id));
    for (const wid of _statusAlerts.keys()) if (!ids.has(wid)) _statusAlerts.delete(wid);
    renderNoticeCenter();
    $('regcard').hidden = !!w;                          // 登録済みなら登録フォームは出さない
    $('currentcard').hidden = !w;
    document.dispatchEvent(new CustomEvent('publication-folder', {detail: w?.world_id}));
    $('tabarea').hidden = !w;                           // 未登録のときはタブごと隠す
    if (!w) {
      $('list').innerHTML = '';
      return;
    }
    loadResolveSettings(w.world_id);
    $('list').innerHTML = `<div class="row" data-wid="${esc(w.world_id)}" data-path="${esc(w.root_path)}">`
      + `<div class="rowmain"><span class="nm">${esc(w.label || w.world_id)}</span>`
      + `<span class="pth" title="${esc(w.root_path)}">${esc(w.root_path)}</span>`
      + `<button class="btn-ghost mini" data-file-state="${esc(w.world_id)}" title="フォルダの中の増減だけを一覧に反映します（検索の準備はしません）">ファイル一覧を更新</button>`
      + `<button class="btn-primary mini" data-refresh="${esc(w.world_id)}" title="変更があったファイルを取り込み直します">資料を取り込む</button>`
      + `<button class="btn-ghost mini" data-graph-rebuild="${esc(w.world_id)}" disabled>グラフのみ再構築</button>`
      + `<button class="btn-ghost mini" data-source-recheck="${esc(w.world_id)}" disabled>復元した原本を再照合</button>`
      + `<button class="btn-ghost mini" data-rag-rules="${esc(w.world_id)}" title="AI が読みやすく整えた検索用データを、AI を使わない元の形へ戻します">AIで整える前の形に戻す</button>`
      + `<button class="btn-ghost mini danger" data-del="${esc(w.world_id)}" title="検索用データのみ削除（元のフォルダ・ファイルは消えません）">登録解除</button></div>`
      + `<div class="rowstat" data-graph-status role="status" style="white-space:pre-line;overflow-wrap:anywhere" hidden></div>`
      + `<div class="rowstat" data-recheck-status role="status" style="white-space:pre-line;overflow-wrap:anywhere" hidden></div>`
      + `<div class="rowstat" data-stat="${esc(w.world_id)}"><span class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>状況を確認中...</span></span></div></div>`;
    watchGraphRebuild($('list').querySelector('[data-graph-rebuild]'));
    watchSourceRecheck($('list').querySelector('[data-source-recheck]'));
    loadStat(w.world_id);                               // 入った件数/未対応/グラフ
  } catch (e) {
    $('list').innerHTML = `<div class="danger">登録情報を取得できません: ${esc(e.message)}</div>`;
    $('currentcard').hidden = false;
  } finally {
    $('list').setAttribute('aria-busy', 'false');
  }
}

// ---- 取り込み前のディスク容量の見積もり（警告だけ。足りなくても「それでも始める」で進める）----
// 見積もりは背景で数えるので、同じ依頼を繰り返して結果を取りに来る。十分なら確認なしでそのまま始め、警告があるときだけ利用者に確かめる。
// 見積もりの失敗・応答なしは取り込みを妨げない（そのまま始める）。
const _DISK_POLL_MS = 1500, _DISK_SKIP_AFTER_MS = 5000;
let _diskBusy = false;
function confirmDiskSpace(box, body) {
  if (_diskBusy) return Promise.resolve(false);
  _diskBusy = true;
  return new Promise((resolve) => {
    let done = false, timer = null;
    const t0 = Date.now();
    const finish = (go) => { if (done) return; done = true; clearTimeout(timer); _diskBusy = false; resolve(go); };
    const actions = (items) => {
      const el = document.createElement('div');
      el.className = 'dact';
      items.forEach(([label, cls, go]) => {
        const b = document.createElement('button');
        b.className = cls; b.textContent = label;
        b.addEventListener('click', () => { if (!go) box.hidden = true; finish(go); });
        el.appendChild(b);
      });
      box.appendChild(el);
    };
    const counting = (d) => {
      const waited = Date.now() - t0 >= _DISK_SKIP_AFTER_MS;
      box.hidden = false; box.className = 'diskbox';
      box.innerHTML = '<span class="loading-inline" role="status"><span class="spinner spinner-sm"></span>'
        + `<span>取り込みに必要なディスクの空きを確かめています...${d.scanned ? `（${esc(d.scanned)} 件を数えました）` : ''}</span></span>`;
      actions(waited ? [['待たずに始める', 'btn-ghost mini', true], ['やめる', 'btn-ghost mini', false]]
                     : [['やめる', 'btn-ghost mini', false]]);
    };
    const result = (d) => {
      const warn = d.status === 'short' || d.status === 'tight';
      box.hidden = false; box.className = 'diskbox' + (d.status === 'short' ? ' short' : warn ? ' warn' : '');
      const lines = (d.lines || []).map((l) => `<div class="dline ${esc(l.status)}">${esc(l.text)}</div>`).join('');
      if (d.unchanged) {
        box.innerHTML = '<div class="dline">変更されたファイルは見つかりませんでした（追加のディスクはほぼ要りません）</div>';
      } else {
        const head = `<div class="dline">${esc(d.files)} 件を取り込む見込みです${d.changed_files != null ? `（うち変更・追加 ${esc(d.changed_files)} 件）` : ''}</div>`;
        const tail = warn ? '<div class="dline">このまま始めると、途中でディスクが足りなくなって止まるおそれがあります。空きを増やしてからの取り込みをおすすめします。</div>' : '';
        const valve = '<div class="dline">取り込み中に全文検索や検索用データの置き場の空きが10GBを切ると、安全のため取り込みを途中で止めます。</div>';
        box.innerHTML = head + lines + tail + valve;
      }
      if (warn) { actions([['それでも始める', 'btn-primary mini', true], ['やめる', 'btn-ghost mini', false]]); return; }
      finish(true);
    };
    const poll = async () => {
      if (done) return;
      let d;
      try { d = await api('POST', '/worlds/disk-estimate', body, { timeoutMs: 10000 }); }
      catch (e) { box.hidden = true; return finish(true); }
      if (done) return;
      if (d.state === 'counting') { counting(d); timer = setTimeout(poll, _DISK_POLL_MS); return; }
      if (d.state === 'failed') { box.hidden = false; box.className = 'diskbox'; box.textContent = d.message || ''; return finish(true); }
      result(d);
    };
    poll();
  });
}

// ---- 追加 ----
let _chosen = null;            // 追加フォーム用に選んだフォルダ path
function setChosen(p) {
  _chosen = p || null;
  $('chosen').innerHTML = '選択中のフォルダ: <b>' + (p ? esc(p) : '（未選択）') + '</b>';
  $('regbtn').disabled = !p;
  $('diffbtn').disabled = !p;
  $('diffout').innerHTML = '';                       // フォルダを変えたら前の差分結果は消す
  if (p && !$('label').value.trim()) $('label').value = p.split('/').filter(Boolean).pop() || '';
}

async function register() {
  if (!_chosen) return;
  const path = _chosen, label = $('label').value.trim();
  $('regmsg').textContent = ''; $('regbtn').disabled = true; $('diffout').innerHTML = '';
  if (!await confirmDiskSpace($('regdisk'), { path })) { $('regbtn').disabled = !_chosen; return; }
  try {
    // 登録は即受付・取り込みは背景で継続する（`run_id`/`joined` のみ返る）。完了状況は下段（取り込み状況）の行が数秒間隔でポーリングして表示する（`loadStat` 参照）。
    const res = await api('POST', '/worlds', { path, label: label || null });
    $('regmsg').innerHTML = `✓ ${esc(res.note)}`;
    // 受付直後は資料フォルダ行がまだ `GET /worlds` に現れない（背景で作成中）ため、受付応答の `world_id` で楽観的なプレースホルダ行を即時表示する。
    // 実際の行（操作ボタン付き）は、行が現れ次第 `reloadAll` の `loadList()` が上書きする。
    showOptimisticRegisteredRow(res.world_id, label || path.split('/').filter(Boolean).pop() || res.world_id, path);
    setChosen(null); $('label').value = '';
    trackNewRegistration(res.world_id, res.run_id);
  } catch (e) {
    $('regmsg').innerHTML = `<span class="danger">取り込めません: ${esc(e.message)}</span>`;
    $('regbtn').disabled = !_chosen;
  }
}

function showOptimisticRegisteredRow(worldId, label, path) {
  $('regcard').hidden = true;
  $('currentcard').hidden = false;
  $('tabarea').hidden = false;
  $('list').innerHTML = `<div class="row" data-wid="${esc(worldId)}" data-path="${esc(path)}">`
    + `<div class="rowmain"><span class="nm">${esc(label)}</span>`
    + `<span class="pth" title="${esc(path)}">${esc(path)}</span></div>`
    + `<div class="rowstat" data-stat="${esc(worldId)}"><span class="loading-inline" role="status">`
    + `<span class="spinner spinner-sm"></span><span>取り込み中…（登録処理を開始しています）</span></span></div></div>`;
}

// 未登録フォルダの新規登録は資料フォルダ行自体が背景で作られるため、受付直後は通常の /worlds 一覧・status に現れない。
// 行が現れるまでは受付 run（run_id）を /ingest/runs で追跡し、現れたら通常の reloadAll/loadStat のポーリングへ切り替える。
// 行が現れないまま run が terminal（failed）に達した場合は登録失敗として表示する。
async function trackNewRegistration(worldId, runId) {
  try {
    const ws = await fetchWorldsShared();
    if (ws.some((w) => w.world_id === worldId)) {
      reloadAll(worldId);
      return;
    }
    const { run: mark } = await api('GET', `/ingest/runs/mark?world=${encodeURIComponent(worldId)}&run_id=${runId}`);
    const run = mark && mark.status !== 'extracting' && mark.status !== 'queued' ? ((await api('GET', `/ingest/runs?world=${encodeURIComponent(worldId)}`)).runs || []).find((r) => r.id === runId) : null;
    if (run && run.status !== 'extracting' && run.status !== 'queued') {
      $('regmsg').innerHTML = run.failure_message
        ? `<span class="danger">${esc(run.failure_message)}</span>`
        : `<span class="danger">登録に失敗しました（状態: ${esc(run.status)}）。もう一度お試しください。</span>`;
      $('regbtn').disabled = !_chosen;
      reloadAll();
      return;
    }
    setTimeout(() => trackNewRegistration(worldId, runId), 3000);
  } catch (e) {
    $('regmsg').innerHTML = `<span class="danger">状況を確認できません: ${esc(e.message)}</span>`;
    reloadAll();
  }
}

// ---- 差分チェック（read-only・登録しない）----
function _difflist(title, arr, total) {
  if (!arr || !arr.length) return '';
  const n = total ?? arr.length, cap = 50, shown = arr.slice(0, cap).map((r) => `<li>${esc(r)}</li>`).join('');
  const more = n > cap ? `<div class="muted">…他 ${n - cap} 件</div>` : '';
  return `<div><b>${esc(title)}（${n}）</b><ul>${shown}</ul>${more}</div>`;
}
function renderDiff(el, d, where) {
  const a = d.added_total ?? (d.added || []).length, c = d.changed_total ?? (d.changed || []).length, r = d.removed_total ?? (d.removed || []).length;
  const head = where ? `<div class="muted" style="margin-bottom:6px">${esc(where)}</div>` : '';
  if (!a && !c && !r) {
    el.innerHTML = head + `<div class="diffsum">差分なし（取り込み済みと同じ ／ 現在 ${esc(d.total)} 件）</div>`
      + (d.registered ? '' : `<div class="difflist muted">※ まだ未登録のフォルダです。</div>`);
    return;
  }
  el.innerHTML = head
    + `<div class="diffsum"><span class="pill add">追加 ${a}</span><span class="pill chg">変更 ${c}</span>`
    + `<span class="pill del">削除 ${r}</span>現在 ${esc(d.total)} 件 / 取込済 ${esc(d.indexed)} 件</div>`
    + `<div class="difflist">${_difflist('追加', d.added, d.added_total)}${_difflist('変更', d.changed, d.changed_total)}${_difflist('削除', d.removed, d.removed_total)}</div>`
    + (d.registered ? '' : `<div class="difflist muted">※ 未登録。「このフォルダを登録」で ${a} 件を取り込みます。</div>`);
}

async function checkDiff() {                          // 追加カード: 選んだフォルダを登録せず確認
  if (!_chosen) return;
  $('diffout').innerHTML = '<span class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>差分を確認中...</span></span>';
  try {
    renderDiff($('diffout'), await api('POST', '/worlds/diff', { path: _chosen }));
  } catch (e) {
    $('diffout').innerHTML = `<span class="danger">差分を取得できません: ${esc(e.message)}</span>`;
  }
}

// ---- フォルダ選択モーダル（追加フォーム用）----
let _mode = null;   // {kind:'register'}
let _cur = '';                // 現在表示中のパス（''=トップ＝ドライブ一覧）

async function openPicker(mode) { _mode = mode; await showDir(mode.start || ''); $('ovl').classList.add('open'); }
function closePicker() { $('ovl').classList.remove('open'); _mode = null; }

async function showDir(path) {
  try {
    const d = await api('GET', '/fs/list?path=' + encodeURIComponent(path || ''));
    _cur = d.path || '';
    $('pickcur').textContent = _cur || 'ドライブを選択';
    $('upbtn').disabled = !_cur;          // トップでは上へ不可
    $('pchoose').disabled = !_cur;        // ドライブ一覧そのものは選べない
    const items = d.entries || [];
    $('pbody').innerHTML = items.length
      ? items.map((e) => `<div class="fitem" data-cd="${esc(e.path)}">📁 ${esc(e.name)}</div>`).join('')
      : '<div class="muted" style="padding:10px">サブフォルダはありません。「このフォルダにする」で確定できます。</div>';
    $('pbody').dataset.parent = d.parent || '';
  } catch (e) {
    // 失敗時は選択状態をリセット（古いパスで誤登録させない）。
    _cur = ''; $('pchoose').disabled = true; $('upbtn').disabled = true; $('pbody').dataset.parent = '';
    $('pickcur').textContent = '読み込めませんでした';
    $('pbody').innerHTML = `<div class="danger" style="padding:10px">${esc(e.message)}</div>`;
  }
}

function choose() {           // フォルダ選択の確定（追加フォーム用）
  if (!_cur) return;
  closePicker();
  setChosen(_cur);
}

// ---- 配線（委譲・インラインハンドラ無し）----
$('pickbtn').addEventListener('click', () => openPicker({ kind: 'register' }));
$('regbtn').addEventListener('click', register);
$('diffbtn').addEventListener('click', checkDiff);
document.addEventListener('publication-changed', event => {
  const button = $('list').querySelector('[data-graph-rebuild]');
  if (button?.dataset.graphRebuild !== event.detail) return;
  const out = button.closest('[data-wid]').querySelector('[data-graph-status]');
  out.hidden = true;
  out.textContent = '';
  button.closest('[data-wid]').querySelector('[data-recheck-status]').hidden = true;
  watchGraphRebuild(button);
  watchSourceRecheck($('list').querySelector('[data-source-recheck]'));
});
$('list').addEventListener('click', (e) => {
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
  const rr = e.target.closest('[data-rag-rules]'); if (rr) return regenerateRagRules(rr.dataset.ragRules);
  const fs = e.target.closest('[data-file-state]'); if (fs) return fileState(fs.dataset.fileState);
  const rf = e.target.closest('[data-refresh]'); if (rf) return refresh(rf.dataset.refresh);
  const dl = e.target.closest('[data-del]'); if (dl) return removeWorld(dl.dataset.del);
  const rc = e.target.closest('[data-recount]'); if (rc) return recount(rc.dataset.recount);
  const rv = e.target.closest('[data-reconvert-wid]'); if (rv) return reconvertFile(rv.dataset.reconvertWid, rv.dataset.rel, rv);
});
$('pbody').addEventListener('click', (e) => {
  const cd = e.target.closest('[data-cd]'); if (cd) return showDir(cd.dataset.cd);
});
$('upbtn').addEventListener('click', () => showDir($('pbody').dataset.parent || ''));
$('pchoose').addEventListener('click', choose);
$('pcancel').addEventListener('click', closePicker);
$('ovl').addEventListener('pointerdown', (e) => { if (e.button === 0 && e.target === $('ovl')) closePicker(); });
