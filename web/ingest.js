// 資料画面: 「資料フォルダの登録・取り込み」と「取り込み状況の確認」の統合画面。
//   資料フォルダ（登録フォーム＋登録済み一覧・状態の欄・差分/更新/削除）＝このファイル。共通の短縮名（$・esc・api ほか）もここで定める（先に読む）
//   取り込み状況（文書一覧・状態・フォルダツリー・全文検索・原本DL）と画面の初期化＝ingest-status.js（タブの切り替えは ingest-tabs.js）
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
    $('tabarea').hidden = !w;                           // 未登録のときはタブごと隠す
    if (!w) {
      $('list').innerHTML = '';
      return;
    }
    loadResolveSettings(w.world_id);
    $('list').innerHTML = `<div class="row" data-wid="${esc(w.world_id)}" data-path="${esc(w.root_path)}">`
      + `<div class="rowmain"><span class="nm">${esc(w.label || w.world_id)}</span>`
      + `<span class="pth" title="${esc(w.root_path)}">${esc(w.root_path)}</span>`
      + `<button class="btn-ghost mini" data-file-state="${esc(w.world_id)}" title="フォルダの中の増減だけを一覧に反映します（検索の準備はしません）">ファイルの状態を更新</button>`
      + `<button class="btn-primary mini" data-refresh="${esc(w.world_id)}" title="変更があったファイルを取り込み直します">今すぐ更新</button>`
      + `<button class="btn-ghost mini" data-rag-rules="${esc(w.world_id)}" title="AI が読みやすく整えた検索用データを、AI を使わない元の形へ戻します">AIで整える前の形に戻す</button>`
      + `<button class="btn-ghost mini danger" data-del="${esc(w.world_id)}" title="検索用データのみ削除（元のフォルダ・ファイルは消えません）">削除</button></div>`
      + `<div class="rowstat" data-stat="${esc(w.world_id)}"><span class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>状況を確認中...</span></span></div></div>`;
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

// ---- 取り込み状況の要約 ----
function summaryText(s) {
  if (!s) return '';
  const p = [`検索できる資料 ${esc(s.indexed)} 件`];
  if (s.office_md) p.push(`うち Office ${esc(s.office_md)} 件を読み取り済み`);
  if (s.skipped_office) p.push(`未対応 ${esc(s.skipped_office)} 件（PDF/旧形式）`);
  if (s.office_failed) p.push(`読み取り失敗 ${esc(s.office_failed)} 件`);
  // accepts() 全滅（担当アナライザは居たが内容判定で不採用）の内訳: 既存の資料種別に該当すれば「資料扱い」（indexed に含まれる）、該当しなければ「未対応」（skipped_other に含まれる）。
  if (s.analyzer_declined_as_document || s.analyzer_declined) {
    const declined = [];
    if (s.analyzer_declined_as_document) declined.push(`担当なし（資料扱い）${esc(s.analyzer_declined_as_document)} 件`);
    if (s.analyzer_declined) declined.push(`未対応 ${esc(s.analyzer_declined)} 件`);
    p.push(declined.join('／'));
  }
  if (s.skipped_other) p.push(`除外 ${esc(s.skipped_other)} 件`);
  // 本文が読めない（バイナリ・読み取り失敗・秘匿）ため grep/全文検索/精読のどれからも対象外にしたファイル数。
  // `scanned`/`skipped_other` と同じ資料フォルダ単位のキャッシュ値を使う（run 由来の値だと無変更の再同期後に表示が消える）。
  // `counts_as_of` が無い（件数未確認）ときは件数を出さない（実測でない 0 を「対象外 0 件」と誤解させない）。
  // 理由が判明している分（文字コード判別不能／バイナリ）だけ内訳をカッコ書きで添える（残りは秘匿/その他の未対応で、理由を出さない）。
  if (s.counts_as_of && s.unreachable_as_text) {
    const byReason = s.unreachable_by_reason || {};
    const parts = [];
    if (byReason.encoding_undetermined) parts.push(`文字コード判別不能 ${esc(byReason.encoding_undetermined)}`);
    if (byReason.binary) parts.push(`バイナリ ${esc(byReason.binary)}`);
    const detail = parts.length ? `（${parts.join('・')}）` : '';
    p.push(`本文が読めず対象外 ${esc(s.unreachable_as_text)} 件${detail}`);
  }
  // 「一部が化けている（要確認）」は対象外にしない別枠（`partial_extraction_suspected` と同型）。
  if (s.counts_as_of && s.encoding_partial_count) p.push(`一部が化けている（要確認） ${esc(s.encoding_partial_count)} 件`);
  p.push(`資料どうしの関係 ${esc(s.graph_nodes)} 件`);
  if (s.es_state === 'reflecting') p.push('本文検索へ反映中');
  else if (s.es_state === 'failed') {
    p.push(`本文検索への前回の反映に失敗${s.es_index_kept ? '・現在の検索結果は使えます' : ''}`);
  } else if (s.es_state === 'unavailable') { if (s.indexed > 0) p.push('本文検索を利用できません'); }
  else if (s.es_state === 'unknown') { if (s.indexed > 0) p.push('本文検索の状態を確認中'); }
  else if (s.es_chunks != null) p.push(`本文検索に登録済み ${esc(s.es_chunks)} 件`);
  return p.join(' ／ ');
}

function countsAsOfNote(wid) {
  return ` <button class="mini" data-recount="${esc(wid)}">件数を数え直す</button>`;
}

// 理由コード → 平文（`failure_reason_catalog` はサーバ側の単一の真実源）。未知コードは raw のまま出す。
function reasonInfo(catalog, code) {
  return (catalog && catalog[code]) || { label: code, advice: '' };
}

function stageSummaryHtml(stage) {
  if (!stage) return '';
  const lines = [];
  if (stage.office_md) {
    lines.push(`資料の読み取り: 完了 ${esc(stage.office_md.converted)} 件・失敗 ${esc(stage.office_md.failed)} 件・`
      + `未対応 ${esc(stage.office_md.unsupported)} 件`);
  }
  if (stage.es) {
    // 1 ファイルの読み取り直しでは、その資料の件数と検索全体の件数を分けて持つ。
    const esCount = stage.es.index_chunks != null
      ? `${esc(stage.es.index_chunks)} 件（読み取り直した資料 ${esc(stage.es.chunks)} 件）`
      : (stage.es.chunks != null ? esc(stage.es.chunks) + ' 件' : '-');
    lines.push(`本文検索への登録: ${esCount}`
      + (stage.es.error ? '（登録できませんでした）' : ''));
    // 資料が不変の更新はキャッシュ再利用のみで新規0件になる（費用が掛からないことの可視化）。
    // reused を記録していない古い取り込み結果は「取れない値」であって0件ではないため、0で埋めない。
    if (stage.es.embedded != null) {
      lines.push(stage.es.reused != null
        ? `意味で探すための情報: 再利用 ${esc(stage.es.reused)} 件・新規 ${esc(stage.es.embedded)} 件`
        : `意味で探すための情報: 新規 ${esc(stage.es.embedded)} 件`);
    }
  }
  if (stage.neo4j) {
    lines.push(`資料どうしの関係: 資料 ${esc(stage.neo4j.nodes)} 件・関係 ${esc(stage.neo4j.edges)} 件`
      + (stage.neo4j.duration_sec != null ? `（${esc(stage.neo4j.duration_sec)} 秒）` : ''));
  }
  return lines.length ? `<div class="ingest-stage"><b>各段の要約</b><ul>${lines.map((l) => `<li>${l}</li>`).join('')}</ul></div>` : '';
}

function failedFilesHtml(wid, ff, catalog, running) {
  if (!ff || !ff.items || !ff.items.length) return '';
  const rows = ff.items.map((it) => {
    // 実行中の読み取り直しの対象は「やり直し中…」、ほかの処理の実行中はボタンを押せなくする（終わると一覧を読み直す）。
    // 画像の読み取りの理由はこの操作では直らないため、ボタンを出さない。
    const action = running && running.rel === it.doc
      ? '<span class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>やり直し中…</span></span>'
      : (it.reason === 'ocr_unavailable' || it.reason === 'ocr_failed') ? ''
      : `<button class="mini" data-reconvert-wid="${esc(wid)}" data-rel="${esc(it.doc)}">やり直す</button>`;
    const info = reasonInfo(catalog, it.reason);
    const pp = it.pdf_pages;
    const pages = pp ? `<div class="muted" style="font-size:var(--text-caption)">画像で読んだ PDF（全 ${esc(pp.total)} ページ）: `
      + [pp.over_limit ? `上限のため ${esc(pp.over_limit)} ページは読まず` : '',
        pp.budget_cut ? `時間切れで ${esc(pp.budget_cut)} ページは読まず` : '',
        pp.unread ? `${esc(pp.unread)} ページは読み取れませんでした` : ''].filter(Boolean).join('・') + '</div>' : '';
    return `<li><span class="fname">${esc(it.doc)}</span> — ${esc(info.label)}${pages}`
      + (info.advice ? `<div class="muted" style="font-size:var(--text-caption)">${esc(info.advice)}</div>` : '')
      + `${action}</li>`;
  }).join('');
  const more = ff.truncated ? `<div class="muted">…他 ${esc(ff.total - ff.items.length)} 件</div>` : '';
  return `<div class="ingest-failed"><b>読み取り失敗 ${esc(ff.total)} 件</b><ul>${rows}</ul>${more}</div>`;
}

function partialSuspectedHtml(ps, advice) {
  if (!ps || !ps.items || !ps.items.length) return '';
  const rows = ps.items.map((it) => `<li>${esc(it.doc)}</li>`).join('');
  const more = ps.truncated ? `<div class="muted">…他 ${esc(ps.total - ps.items.length)} 件</div>` : '';
  return `<div class="ingest-partial"><b>抽出不完全の疑い（要確認） ${esc(ps.total)} 件</b>`
    + (advice ? `<div class="muted" style="font-size:var(--text-caption)">${esc(advice)}</div>` : '')
    + `<ul>${rows}</ul>${more}</div>`;
}

// 失敗一覧／各段の要約／抽出不完全の疑いを1つの折りたたみにまとめ、資料画面の各行の下に出す。何も無ければ折りたたみ自体を出さない。
function ingestDetailHtml(wid, s) {
  const body = stageSummaryHtml(s.stage_summary)
    + failedFilesHtml(wid, s.failed_files, s.failure_reason_catalog, s.running_progress)
    + partialSuspectedHtml(s.partial_extraction_suspected, s.partial_extraction_advice);
  if (!body) return '';
  return `<details class="adv"><summary>詳細を表示</summary>${body}</details>`;
}
// 実行中 run の逐次進捗（`running_progress`）。段の平文はサーバ側で確定済み（`stage_label`）。
// ステッパー表示: 済んだ段✓・いまの段▶（件数付き）・残りの段を1行に並べる。
// 段の並びはサーバの `runs.stage_progress.STAGE_LABELS` の取り込み系5段のミラー（未知の段は1行表示へフォールバック）。ラベルはステッパー用の短縮形（正式な平文は stage_label）。
const INGEST_STAGE_STEPS = [
  ['scanning', 'フォルダ確認'],
  ['office_md', '資料を読み取り中'],
  ['graph_build', '資料どうしの関係を確認中'],
  ['es_index', '検索できるように登録中'],
  ['finalize', '仕上げ'],
];
// 段の中の小さな段（`step_*`）の表示: 名前・件数・経過・最後に進んだ時刻。最後に進んでから INGEST_STEP_SLOW_MS 以上たったら、止まったと決めつけずに注意を出す。
const INGEST_STEP_SLOW_MS = 10 * 60 * 1000;
function spanText(ms) {
  const sec = Math.max(0, Math.floor(ms / 1000));
  if (sec < 60) return `${sec}秒`;
  if (sec < 3600) return `${Math.floor(sec / 60)}分`;
  return `${Math.floor(sec / 3600)}時間${Math.floor(sec % 3600 / 60)}分`;
}
function stepNote(p) {
  if (!p || !p.step_label) return '';
  const now = Date.now();
  const counts = p.step_total != null ? `${p.step_done != null ? p.step_done : 0}/${p.step_total}件`
    : (p.step_done ? `${p.step_done}件` : '');
  const started = Date.parse(p.step_started_at || '');
  const updated = Date.parse(p.updated_at || '');
  const parts = [`いまの作業: ${esc(p.step_label)}`];
  if (counts) parts.push(esc(counts));
  if (!isNaN(started)) parts.push(`経過 ${spanText(now - started)}`);
  if (!isNaN(updated)) parts.push(`最後に進んだのは ${spanText(now - updated)}前`);
  const slow = !isNaN(updated) && now - updated >= INGEST_STEP_SLOW_MS
    ? '<div class="muted">この段は時間がかかることがあります（ログ: make l）</div>' : '';
  return `<div class="muted" style="margin-top:3px">${parts.join('・')}</div>${slow}`;
}
function progressNote(s) {
  const p = s && s.running_progress;
  if (!p) return '';
  // total 不明の段（走査中）は件数のみ「N件確認済み」表示。
  const counts = (p.done != null && p.total != null) ? `（${esc(p.done)}/${esc(p.total)}）`
    : (p.done != null ? `（${esc(p.done)}件確認済み）` : '');
  const idx = INGEST_STAGE_STEPS.findIndex(([k]) => k === p.stage);
  if (idx < 0) {                                   // 未知の段（accepted/deleting 等）＝1行表示
    return `<div class="muted" style="margin-top:3px"><span class="loading-inline" role="status">`
      + `<span class="spinner spinner-sm"></span><span>${esc(p.stage_label)}${counts}</span></span></div>`
      + stepNote(p);
  }
  const steps = INGEST_STAGE_STEPS.map(([k, label], i) => {
    if (i < idx) return `<span class="step done">✓ ${esc(label)}</span>`;
    if (i === idx) return `<span class="step now" role="status"><span class="spinner spinner-sm"></span>${esc(label)}${counts}</span>`;
    return `<span class="step todo">${esc(label)}</span>`;
  }).join('<span class="step-arrow">→</span>');
  return `<div class="muted ingest-steps" style="margin-top:3px">${steps}</div>${stepNote(p)}`;
}

function lastCompletedHtml(s, wid) {
  if (!s.last_completed_at) {
    return '<div class="status-section"><b>最後に最後まで終わった取り込み</b><span>まだありません</span></div>';
  }
  const c = s.last_completed_counts;
  const counts = c
    ? `件数は ${esc(Sherpa.fmtDateTime(c.as_of))} 時点: 確認 ${esc(c.scanned)} 件・検索できる資料 ${esc(c.indexed)} 件・読み取り失敗 ${esc(c.office_failed)} 件`
    : '件数はまだ数えていません';
  return `<div class="status-section"><b>最後に最後まで終わった取り込み</b>`
    + `<span>${esc(Sherpa.fmtDateTime(s.last_completed_at))} に完了。${counts}</span>`
    + `${countsAsOfNote(wid)}</div>`;
}

function availableStateNote(s) {
  if (!s.counts_as_of) return '使える件数はまだ確認できません。「件数を数え直す」で確認できます。';
  if (s.scanned === 0) return '使える資料はまだありません。本文検索と資料どうしの関係の確認はできません。資料を置いて「今すぐ更新」を押してください。';
  if (s.indexed === 0) return '本文検索への登録はまだ終わっていません。文字として読める資料の本文を直接探すことはできます。';
  if (s.es_chunks === 0 || s.es_chunks == null) return '資料の本文を直接探すことはできます。本文検索の結果一覧はまだ準備中です。';
  return '';
}

function statusAlertMessages(s) {
  const out = [];
  if (s.last_failure_message) out.push(s.last_failure_retrying ? `${s.last_failure_message}。今の取り込みで作り直しています` : s.last_failure_message);
  const warns = s.last_run_warnings || [];
  if (s.last_run_status === 'failed' && !s.last_failure_message) {
    out.push('前回の取り込みは失敗しました（処理を最後まで終えられませんでした）');
  }
  if (warns.includes('rebind_rollback_failed')) out.push('変更前の状態に戻せませんでした。「今すぐ更新」で作り直してください');
  else if (warns.includes('rebind_failed_rolled_back')) out.push('変更前の状態を保持しています');
  if (warns.includes('es_unreachable')) out.push('本文検索につながらなかったため、いまは本文検索を使えません（資料の本文を直接探すことはできます）。資料の取り込みは済んでいます。本文検索が使えるようになれば、次の更新で元に戻ります');
  if (warns.includes('plugin_failed')) out.push('ソース資料の読み取りに失敗した部分があり、資料どうしの関係が一部欠けています。関係が見つからなくても、関係が無いとは言えません（取り込み直すまでこの状態が続きます）');
  if (warns.some(w => typeof w === 'string' && w.startsWith('office_md:'))) {
    out.push('前回の取り込みで Office 資料を読み取れませんでした。次の取り込みで再び試します');
  }
  const officeDocs = warns
    .filter(w => typeof w === 'string' && w.startsWith('office_md_blocked:'))
    .map((w) => w.slice('office_md_blocked:'.length).split('\t')[0]).filter(Boolean);
  if (officeDocs.length) out.push(`${officeDocs.join('・')} を読み取れませんでした`);
  const blockedDocs = (s.last_run_blocked || [])
    .filter((b) => b && b.reason === 'unreadable_code_file' && b.doc)
    .map((b) => b.doc);
  if (blockedDocs.length) out.push(`${blockedDocs.join('・')} を読み取れなかったため、取り込みを停止しました`);
  const failed = s.failed_files && Number.isInteger(s.failed_files.total)
    ? s.failed_files.total : (s.office_failed || 0);
  if (failed > 0) out.push(`読み取れなかった資料が ${failed} 件あります。「詳細を表示」で理由を確認してください`);
  if (s.resolve_settings_pending) out.push('資料の探し方の設定がまだ反映されていません。取り込みが終わってから「今すぐ更新」を押してください');
  return out;
}

function summaryNote(s, wid) {
  if (!s) return '';
  const hints = [];
  if (s.skipped_office) {
    const exts = Object.entries(s.skipped_ext || {})
      .filter(([k]) => /^\.(pdf|doc|xls|ppt)$/i.test(k))
      .map(([k, v]) => `${esc(k)} ${esc(v)}`).join('・');
    hints.push(`PDF・旧形式（${exts}）はまだ未対応です（今後対応）`);
  }
  if (s.office_failed) hints.push(`${esc(s.office_failed)} 件は読み取りに失敗しました（ファイル破損などの可能性）`);
  // 黙って落とした・粗くしたもの。件数だけで名前は出さない。
  for (const n of (s.ingest_notices || [])) {
    const t = INGEST_NOTICE_JA[n.code];
    if (t) hints.push(t(esc(n.count)));
  }
  if (s.graph_nodes === 0 && s.indexed > 0) {
    hints.push('資料どうしの関係はソース資料から確認します。文書だけのフォルダでは 0 件でも、文書は検索できます');
  }
  const note = hints.length ? `<div class="muted" style="margin-top:3px">※ ${hints.join('。')}</div>` : '';
  const detail = wid ? ingestDetailHtml(wid, s) : '';
  const availableNote = availableStateNote(s);
  const running = s.ingest_active
    ? `${progressNote(s)}<div class="muted">仕上げが終わるまで、上の完了時点の件数には反映されません。</div>`
    : '<span>ありません</span>';
  return `<div class="status-sections">${lastCompletedHtml(s, wid)}`
    + `<div class="status-section"><b>現在使える状態</b><span>${summaryText(s)}</span>`
    + `${availableNote ? `<div class="muted">${availableNote}</div>` : ''}${note}</div>`
    + `<div class="status-section"><b>進行中の取り込み</b>${running}</div>${ocrRemainingHtml(s.ocr_remaining)}</div>${detail}`;
}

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
    if (running) _runningWorldIds.add(world_id); else _runningWorldIds.delete(world_id);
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
  $('listmsg').innerHTML = '<span class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>今すぐ更新を受け付けています...</span></span>';
  try {
    // 更新は即受付・再取り込みは背景で継続する。進捗・完了は行のポーリング（loadStat）が示す。
    const res = await api('POST', `/worlds/${encodeURIComponent(world_id)}/refresh`);
    $('listmsg').innerHTML = `✓ ${esc(res.note)}`;
    // 更新受付後は下段も再同期し、対象の資料フォルダの状況を表示する。
    reloadAll(world_id);
  } catch (e) {
    $('listmsg').innerHTML = `<span class="danger">今すぐ更新できません: ${esc(e.message)}</span>`;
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
      out.innerHTML = `<div class="diffsum">一覧に載せていない新しいファイルが ${esc(d.skipped_new_total)} 件あります。「今すぐ更新」で取り込みます</div>`;
      return;
    }
    out.insertAdjacentHTML('beforeend', '<div class="muted" style="margin-top:6px">一覧に反映しました。意味での検索と影響の分析に使うには「今すぐ更新」を押してください。'
      + (d.changed_total ? '内容が変わったファイルは一覧の行には出していません。' : '') + `${d.note ? esc(d.note) : ''}</div>`);
    if (d.added_total || d.removed_total) load();
  } catch (e) {
    out.innerHTML = `<span class="danger">ファイルの状態を更新できません: ${esc(e.message)}</span>`;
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
$('list').addEventListener('click', (e) => {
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
$('ovl').addEventListener('click', (e) => { if (e.target === $('ovl')) closePicker(); });
