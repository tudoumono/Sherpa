// 資料画面の「取り込み状況」タブ（文書一覧・状態・フォルダツリー・全文検索・原本DL）と、画面全体の再同期・初期化（admin ガード）。
// 共通の短縮名と資料フォルダの側は ingest.js（先に読む）。
// 設計: docs/design/rag.md「更新と削除」
// 専門用語は出さず状態3つに集約。XSS: 全データ esc()・インラインハンドラ無し（委譲）。API は相対パス。
'use strict';

// =====================================================================
// 下: 取り込み状況（文書一覧・全文検索・原本DL）。「どの資料が使えるか確認・失敗をやり直す」。専門用語は出さず状態3つに集約。
// =====================================================================

const STATE = {  // state → 表示（記号・クラス）。enum のみ。
  ready: { mark: '✓ 使えます', cls: 'done' },
  processing: { mark: '⏳ 処理中…', cls: 'wait' },
  failed: { mark: '⚠ 失敗', cls: 'fail' },
  unreadable: { mark: '⚠ 読み取り不可', cls: 'fail' },   // 内容判定に必要なヘッダが読み取れない（`STATE.ready` へ倒さない）
  partial: { mark: '一部使えます', cls: 'wait' },   // 増えたファイル。名前で見つかり開ける・意味の索引には入っていない
  unknown: { mark: '❓ 状態を確認できませんでした', cls: 'fail' },  // 直近取り込みの状況が確認できない（`STATE.ready` へ倒さない）
};
const ABBR = { Module: 'Mod', Copybook: 'Cpy', DataItem: '項目', Document: '文書', Batch: 'ジョブ', Table: '表', Config: '設定', Dataset: 'データ', Executable: '実行' };

let _pv = null, _q = '', _type = '', _state = 'all', _folder = '';
const _openFolders = new Set();              // ツリーで開いているフォルダ（既定はすべて閉じる）
let _rules = new Map();   // path → {kind, outside_scope}（優先と除外の印・読み取りだけ）

function rulesMap(list) {
  return new Map((Array.isArray(list) ? list : []).map((r) => [r.path, { kind: r.kind, outside_scope: !!r.outside_scope }]));
}

// 自分に付いた設定、無ければ親（根の方）に付いた設定。親から受けるときは from に親のパスを入れる。
function ruleMark(path) {
  for (let p = path, own = true; p; p = p.includes('/') ? p.slice(0, p.lastIndexOf('/')) : '', own = false) {
    const r = _rules.get(p);
    if (r && (r.kind === 'priority' || r.kind === 'exclude')) return { ...r, from: own ? null : p };
  }
  return null;
}
function ruleBadge(path) {
  const m = ruleMark(path);
  if (!m) return '';
  const tips = [];
  if (m.from) tips.push(`親の「${m.from.split('/').pop()}」に従います`);
  if (m.kind === 'priority' && m.outside_scope) tips.push('範囲の外でも読みます');
  const tip = tips.length ? ` title="${esc(tips.join('。'))}"` : '';
  return m.kind === 'priority' ? `<span class="pill pri"${tip}>優先</span>` : `<span class="pill exc"${tip}>除外</span>`;
}
function ruleGoto(path, isDir) {
  const nm = path.split('/').pop();
  return `<button class="mini" data-rule-goto="${esc(path)}"${isDir ? ' data-rule-dir="1"' : ''} aria-label="${esc(nm)}の優先と除外を設定">設定</button>`;
}

// unreadable/unknown は「⚠ 失敗」フィルタ・理由・やり直すの対象にも含める（バッジ表示は個別）。失敗フィルタで消えたり、理由/再実行の導線を失ったりしないようにする。
function isFailureState(state) {
  return state === 'failed' || state === 'unreadable' || state === 'unknown';
}

// 内部コード（`reason`）を平文に写像する（専門用語ゼロ）。未知の値は raw のまま表示する（黙って消さない）。
const REASON_JA = {
  read_failed: 'ファイルを読み取れませんでした',
  unreadable_code_file: 'コードを読み取れなかったため取り込みを止めました',
  encoding_undetermined: '文字コードを判別できないため読み取れません（UTF-8/CP932どちらも文字化けします）',
  plugin_failed: 'ソース資料の読み取りに失敗した部分があります（資料どうしの関係が一部欠けています）',
};
// Office 読み取り失敗の内側の理由（`office_md_blocked:{doc}\t{innerReason}` の innerReason 部）→ 平文。例外クラス名（`:` 以降）はそのまま出さない。
const OFFICE_INNER_REASON_JA = { manifest_write_failed: '記録の書き込みに失敗しました' };
function officeBlockedReasonText(reason) {
  const rest = reason.slice('office_md_blocked:'.length);
  const tab = rest.indexOf('\t');
  const inner = tab >= 0 ? rest.slice(tab + 1) : '';
  if (inner.startsWith('unhandled_os_error:') || inner.startsWith('unhandled_exception:')) {
    return 'Office 文書を読み取れませんでした（想定外のエラー）';
  }
  const innerJa = OFFICE_INNER_REASON_JA[inner];
  return innerJa ? `Office 文書を読み取れませんでした（${innerJa}）` : 'Office 文書を読み取れませんでした';
}
function reasonText(reason) {
  if (typeof reason === 'string' && reason.startsWith('office_md_blocked:')) return officeBlockedReasonText(reason);
  return REASON_JA[reason] || reason;
}

// 取り込みで黙って落とした・粗くしたものの平文（`ingest_notices[].code` → 件数を受ける文）。
const INGEST_NOTICE_JA = {
  walk_symlink: (n) => `${n} 件のシンボリックリンクは辿らず、取り込んでいません`,
  walk_unreadable_dir: (n) => `${n} 件のフォルダを開けず、中のファイルを取り込めていません（権限などを確認してください）`,
  walk_unreadable_file: (n) => `${n} 件のファイルは情報を取得できず、取り込めていません`,
  walk_outside_root: (n) => `${n} 件は登録したフォルダの外を指しているため、取り込んでいません`,
  graph_source_unparsed: (n) => `${n} 件のソース資料は読み切れず、資料どうしの関係が一部欠けています（関連が無いとは言えません）`,
  graph_source_oversize: (n) => `${n} 件のソース資料は大きすぎるため、資料どうしの関係に含めていません（検索はできます）`,
  graph_mention_doc_unreadable: (n) => `${n} 件の文書は読めず、文書からコードへの言及を拾えていません`,
  es_rag_degraded: (n) => `${n} 件の資料は細かく分けられず、粗い区切りで本文検索に登録しています`,
  es_empty_text: (n) => `${n} 件の資料は本文が空のため、本文検索に入っていません`,
  md_docs_failed_many: (n) => `${n} 件の資料を読み取れませんでした（本文検索と意味で探すための登録は続けています。失敗の一覧で原因を確認してください）`,
  es_text_read_failed: (n) => `${n} 件の資料は本文を読めず、本文検索に入っていません`,
  es_embed_failed_bm25_only: () => '意味で探すための登録に失敗したため、キーワードだけで検索します',
  es_vectors_missing: (n) => `${n} 件の資料は意味で探すための登録が済んでいません（キーワードでは見つかります。次の「今すぐ更新」で続けます）`,
};

// 「どう読み取ったか」の平文バッジ。データ源は取り込み時の来歴（provenance）で、表示のみ。method 1個＋（該当時のみ）旧形式変換／照合差分の最大2〜3個に抑える。
const PROV_METHOD = {                       // 主たる読み取り方法 → 平文
  ooxml: 'Office から直接読み取り',
  pdf_text: 'PDF の文字を抽出',
  pdf_scan_ocr: '画像の文字を読み取って検索（OCR）',
  markitdown: '文書を広く読み取り（MarkitDown）',
  markitdown_ocr: 'AI が画像を見て読み取り（数値は要確認）',   // 視覚読み取り（VLM）
  // 後方互換のみ: 既存の派生 meta.json に method="ocr" の来歴が残っている間は表示だけ維持する。
  ocr: '画像から文字を読み取り（旧方式）',
};
const PROV_LEGACY = {                       // 旧形式（.doc/.xls/.ppt）の前段変換バックエンド → 平文
  libreoffice: '旧形式を変換してから読み取り（LibreOffice）',
  office_com: '旧形式を変換してから読み取り（Office 連携）',
};
const CONFLICT_TIP = '別の方法で読むと追加の内容が見つかりました。原本を確認してください';

// 画像で読んだ PDF のうち読めていないページがあるときだけ出す注意（全部読めていれば出さない）。
function pdfPagesBadge(pp) {
  if (!pp || !(pp.over_limit || pp.budget_cut || pp.unread)) return '';
  const parts = [];
  if (pp.over_limit) parts.push(`上限のため ${pp.over_limit} ページは読んでいません`);
  if (pp.budget_cut) parts.push(`時間切れで ${pp.budget_cut} ページは読んでいません`);
  if (pp.unread) parts.push(`${pp.unread} ページは読み取れませんでした`);
  return `<span class="provbadge warn" title="${esc(parts.join('。'))}">全 ${esc(pp.total)} ページのうち一部は未読</span>`;
}

function provBadges(p) {                     // 文書一覧の来歴バッジ（無ければ空文字＝後方互換）
  if (!p) return '';
  const out = [];
  const m = PROV_METHOD[p.method];
  if (m) out.push(`<span class="provbadge">${esc(m)}</span>`);
  const lb = PROV_LEGACY[p.legacy_backend];
  if (lb) out.push(`<span class="provbadge">${esc(lb)}</span>`);
  if (p.has_conflicts) out.push(`<span class="provbadge warn" title="${esc(CONFLICT_TIP)}">照合で差分あり</span>`);
  const pg = pdfPagesBadge(p.pdf_pages);
  if (pg) out.push(pg);  out.push(...provGapBadges(p));
  if (p.metafile_truncated && Object.keys(p.metafile_truncated).length) {
    out.push('<span class="provbadge warn" title="図の中の文字や画像のうち、上限を超えた分は検索の対象に入れていません">図の中の文字・画像を一部省略</span>');
  }
  return out.length ? `<div class="provrow">${out.join('')}</div>` : '';
}

// 文書一覧: 担当アナライザの来歴（コード文書のみ）。`d.analyzer`（`Analyzer.name`）を表示ラベルへ写像する（`d.doctype` は種別表示用の別項目で、取り違えない）。
function analyzerBadgeRow(d) {
  if (d.branch !== 'source' || !d.analyzer) return '';
  return `<div class="provrow"><span class="provbadge">解析: ${esc(analyzerLabel(d.analyzer))}</span></div>`;
}

// 対象外にしないが符号化の読み取りが不確実な資料への注意バッジ（`state` は変えない＝検索/精読は可能・要確認のみ）。
const ENCODING_PARTIAL_TIP = '文字コードの判別が不確実で、一部の文字が正しく読み取れていない可能性があります（要確認）';
function encodingPartialBadge(d) {
  if (!d.encoding_partial) return '';
  return `<div class="provrow"><span class="provbadge warn" title="${esc(ENCODING_PARTIAL_TIP)}">一部が化けている（要確認）</span></div>`;
}

// `/ingest/preview` は world 未指定/空文字を 422 で拒否するため、worlds 0件（未登録）のときは fetch 自体を行わず平文の空状態へ倒す。
// それ以外の失敗（503・ネットワーク断等）も try/catch で拾って平文のエラー表示に倒す（スピナー放置を無くす）。
const _NO_WORLD_MSG = 'まだ資料フォルダが登録されていません。「資料フォルダを登録」から追加してください。';

async function load() {
  const world = $('version').value;
  if (!world) {
    _pv = null;
    $('type').innerHTML = '<option value="">すべて</option>';
    $('tree').innerHTML = `<div class="empty">${esc(_NO_WORLD_MSG)}</div>`;
    $('rows').innerHTML = `<tr><td colspan="5"><div class="empty">${esc(_NO_WORLD_MSG)}</div></td></tr>`;
    $('count').textContent = '';
    return;
  }
  $('tree').innerHTML = _LOADING_INLINE;
  $('rows').innerHTML = `<tr><td colspan="5">${_LOADING_INLINE}</td></tr>`;
  try {
    _pv = await getJSON(`/ingest/preview?world=${encodeURIComponent(world)}`);
    _rules = rulesMap(_pv.path_rules);
    const types = [...new Set(_pv.documents.map((d) => d.doctype))].sort();
    $('type').innerHTML = '<option value="">すべて</option>' + types.map((t) => `<option>${esc(t)}</option>`).join('');
    renderTree();
    render();
  } catch (e) {
    _pv = null;
    $('tree').innerHTML = `<div class="danger">取り込み状況を取得できません: ${esc(e.message)}</div>`;
    $('rows').innerHTML = `<tr><td colspan="5"><div class="danger">取り込み状況を取得できません: ${esc(e.message)}</div></td></tr>`;
    $('count').textContent = '';
  }
}

function setState(btn) {
  btn.parentNode.querySelectorAll('.filterchip').forEach((c) => c.classList.remove('on'));
  btn.classList.add('on'); _state = btn.dataset.state; render();
}

function inFolder(d) {                       // 範囲（フォルダ）絞り込み: 選択フォルダ配下か
  return !_folder || d.folder === _folder || (d.folder || '').startsWith(_folder + '/');
}

// フォルダごとの資料の件数（配下すべて）。資料の無いフォルダ（`_pv.folders`）も 0 件で入れる。
function folderCounts() {
  const docs = _pv ? _pv.documents : [];
  const counts = {};
  for (const f of (_pv && Array.isArray(_pv.folders) ? _pv.folders : [])) {
    let path = '';
    for (const p of f.split('/').filter(Boolean)) { path = path ? path + '/' + p : p; if (!(path in counts)) counts[path] = 0; }
  }
  for (const d of docs) {
    let path = '';
    for (const p of (d.folder || '').split('/').filter(Boolean)) { path = path ? path + '/' + p : p; counts[path] = (counts[path] || 0) + 1; }
  }
  return counts;
}

// `path` までの親フォルダと `path` 自身をツリーで開く。
function openFolderPath(path) {
  let cur = '';
  for (const p of path.split('/').filter(Boolean)) { cur = cur ? cur + '/' + p : p; _openFolders.add(cur); }
}

function toggleFolder(path) { if (!_openFolders.delete(path)) _openFolders.add(path); }

function parentFolder(path) { return path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : ''; }

function folderVisible(path) {                // 親フォルダがすべて開いているか
  for (let p = parentFolder(path); p; p = parentFolder(p)) if (!_openFolders.has(p)) return false;
  return true;
}

function renderTree() {                       // フォルダツリー（範囲）を作る。資料の無いフォルダも出す
  const docs = _pv ? _pv.documents : [];
  const counts = folderCounts();
  let html = `<div class="tnode ${_folder === '' ? 'on' : ''}" data-folder="">📂 すべて<span class="tc">${docs.length}</span></div>`;
  const paths = Object.keys(counts).sort((a, b) => Sherpa.comparePath({ path: a, dir: true }, { path: b, dir: true }));
  const parents = new Set(paths.map(parentFolder));
  for (const path of paths) {
    if (!folderVisible(path)) continue;
    const depth = path.split('/').length - 1, name = path.split('/').pop();
    const toggle = parents.has(path)
      ? `<span class="tw" data-tree-toggle="${esc(path)}" title="開く・閉じる">${_openFolders.has(path) ? '▾' : '▸'}</span>`
      : '<span class="tw"></span>';
    // フォルダは全て同列（common layer 概念は無い）。
    html += `<div class="tnode ${_folder === path ? 'on' : ''}" data-folder="${esc(path)}" style="padding-left:${8 + depth * 15}px">${toggle}📁 ${esc(name)}<span class="tc">${counts[path]}</span></div>`;
  }
  if (_pv && _pv.folders_truncated) html += '<div class="muted" style="font-size:var(--text-caption);padding:6px 8px">フォルダが多いため、資料の無いフォルダは一部だけ出しています</div>';
  if (_pv && _pv.folders_partial) html += '<div class="muted" style="font-size:var(--text-caption);padding:6px 8px">フォルダが多いため、資料の無いフォルダは一部だけ確認しています</div>';
  $('tree').innerHTML = html;
}

function render() {
  const docs = (_pv ? _pv.documents : []).filter((d) =>
    inFolder(d)
    && (!_q || d.name.toLowerCase().includes(_q.toLowerCase()))
    && (!_type || d.doctype === _type)
    && (_state === 'all' || (_state === 'failed' ? isFailureState(d.state) : d.state === _state)));
  const scoped = (_pv ? _pv.documents : []).filter(inFolder);
  const n = { ready: 0, partial: 0, processing: 0, failed: 0 };
  // 集計は3状態に寄せる: unreadable/unknown は行の表示は個別（`STATE.unreadable`/`STATE.unknown`）だが、集計上は failed の一種として数える。
  scoped.forEach((d) => { const b = isFailureState(d.state) ? 'failed' : d.state; n[b] = (n[b] || 0) + 1; });
  $('count').textContent = (_folder ? `範囲: ${_folder} ・ ` : '') + `使えます ${n.ready | 0} ・ 一部使えます ${n.partial | 0} ・ 処理中 ${n.processing | 0} ・ 失敗 ${n.failed | 0}`;
  // 絞り込み（名前・種類・状態）が無いときは、エクスプローラーと同じく選んだフォルダの直下（フォルダ→資料）だけを出す。
  // 絞り込みがあるときは、選んだフォルダより下の全部から探す。
  const browsing = !_q && !_type && _state === 'all';
  const shown = (browsing ? docs.filter((d) => (d.folder || '') === _folder) : docs)
    .sort((a, b) => Sherpa.comparePath({ path: a.name, dir: false }, { path: b.name, dir: false }));
  const subRows = browsing ? childFolders().map(folderRow).join('') : '';
  $('rows').innerHTML = (subRows + shown.map(row).join(''))
    || `<tr><td colspan="5"><div class="empty">${esc((_pv && _pv.documents_note) || (browsing ? 'このフォルダは空です' : '該当する資料がありません'))}</div></td></tr>`;
  updateEsScope();
}

// 選んだフォルダの直下のフォルダ（`[パス, 配下の資料の件数]`・名前の順）。
function childFolders() {
  const counts = folderCounts();
  const depth = _folder ? _folder.split('/').length : 0;
  return Object.keys(counts).sort((a, b) => Sherpa.comparePath({ path: a, dir: true }, { path: b, dir: true }))
    .filter((p) => p.split('/').length === depth + 1 && (!_folder || p.startsWith(_folder + '/')))
    .map((p) => [p, counts[p]]);
}
function folderRow([path, n]) {
  return `<tr class="folderrow" data-open-folder="${esc(path)}" style="cursor:pointer">
    <td><span class="fname" title="${esc(path)}">📁 ${esc(shownName(path))}${ruleBadge(path)}</span></td>
    <td><span class="dtype">フォルダ</span></td>
    <td class="muted">資料 ${n} 件</td>
    <td class="muted">${esc(_folder)}</td>
    <td><div class="rowact"><button class="mini" data-open-folder="${esc(path)}">開く</button>${n > 0 ? ruleGoto(path, true) : ''}</div></td>
  </tr>`;
}
// 一覧の名前は、ツリーで選んだフォルダより下の部分だけを出す（全体のパスは title に残す）。
function shownName(name) {
  return _folder && name.startsWith(_folder + '/') ? name.slice(_folder.length + 1) : name;
}
const _LEGACY_OFFICE_EXT = ['.doc', '.xls', '.ppt'];   // sherpa/ingest/office_md.py の LEGACY_OFFICE_EXT と同じ
function isLegacyOffice(name) {
  const m = /\.[^./]+$/.exec(String(name || '').toLowerCase());
  return !!m && _LEGACY_OFFICE_EXT.includes(m[0]);
}
function row(d) {
  const st = STATE[d.state] || STATE.ready;
  const icon = d.branch === 'source' ? '📜' : '📄';
  const place = d.folder || (d.branch === 'source' ? 'プログラム' : '設計書・仕様書');
  const reason = isFailureState(d.state) && d.reason
    ? `<div class="muted" style="font-size:var(--text-caption);margin-top:3px">理由: ${esc(reasonText(d.reason))}</div>` : '';
  // 1 件だけでは直せない読み取り不可の資料は、元のファイルを直してからの「更新」を案内する。
  const fixHint = d.state === 'unreadable'
    ? '<div class="muted" style="font-size:var(--text-caption);margin-top:3px">元のファイルを直してから「今すぐ更新」を押してください</div>' : '';
  const partialHint = d.state !== 'partial' ? ''
    : isLegacyOffice(d.name)
      ? '<div class="muted" style="font-size:var(--text-caption);margin-top:3px">AI は名前で見つけられますが、旧形式の Office は変換されるまで開けません</div>'
      : '<div class="muted" style="font-size:var(--text-caption);margin-top:3px">AI は名前で見つけて開けます。意味での検索と影響の分析は「今すぐ更新」の後です</div>';
  return `<tr>
    <td><span class="fname" title="${esc(d.name)}">${icon} ${esc(shownName(d.name))}${ruleBadge(d.name)}</span>${reason}${fixHint}${partialHint}${provBadges(d.provenance)}${analyzerBadgeRow(d)}${encodingPartialBadge(d)}</td>
    <td><span class="dtype">${esc(d.doctype)}</span></td>
    <td><span class="status ${st.cls}"><span class="d"></span>${esc(st.mark)}</span></td>
    <td class="muted">${esc(place)}</td>
    <td><div class="rowact"><button class="mini" data-dl="${esc(d.name)}">原本をひらく</button>${ruleGoto(d.name, false)}</div></td>
  </tr>`;
}

// 「優先と除外」タブが設定を読み込んだ・保存したときに呼ばれ、表の印を差し替える。
window.RulesTab.onRules((rules) => { _rules = rulesMap(rules); if (_pv) render(); });

// ===== 全文検索（共有KB・read-only） =====
function updateEsScope() {
  const world = $('version').selectedOptions[0] ? $('version').selectedOptions[0].textContent : $('version').value;
  $('es-scope').textContent = (_folder ? `範囲: ${_folder}` : `${world || '資料フォルダ'} 全体`);
}

// ヒットの由来（小さく・専門用語ゼロ）。ヒットカードはスペースが狭いため一覧側（PROV_METHOD）より短い平文にする。ocr は後方互換のみ。
const ES_METHOD = { ooxml: 'Office から抽出', pdf_text: 'PDF から抽出',
                    markitdown: '広く読み取り', markitdown_ocr: 'AI が画像から読み取り',
                    ocr: '画像から読み取り（旧）' };
function esProvBadges(h) {                   // ヒットカードの由来バッジ（無ければ空文字）
  const out = [];
  const m = ES_METHOD[h.extraction_method];
  if (m) out.push(`<span class="provbadge">${esc(m)}</span>`);
  if (h.has_conflicts) out.push(`<span class="provbadge warn" title="${esc(CONFLICT_TIP)}">照合で差分あり</span>`);
  return out.join('');
}

function renderEsHits(hits) {
  if (!hits.length) {
    $('eshits').innerHTML = '<div class="empty">該当するヒットはありません</div>';
    return;
  }
  $('eshits').innerHTML = hits.map((h) => {
    const nscore = Number(h.score);
    const score = Number.isFinite(nscore) ? `score ${nscore.toFixed(2)}` : '';
    const line = h.line == null ? '' : `行 ${esc(h.line)}`;
    const ext = h.ext ? esc(h.ext) : '';
    return `<div class="eshit"><div class="meta"><span class="doc">${esc(h.doc_id)}</span>`
      + [line, score, ext].filter(Boolean).map((x) => `<span>${x}</span>`).join('')
      + esProvBadges(h)
      + `</div><pre>${esc(h.snippet || '')}</pre></div>`;
  }).join('');
}

async function searchEs() {
  const q = $('esq').value.trim();
  if (!q) { $('eshits').innerHTML = '<div class="muted">検索語を入力してください</div>'; return; }
  const ps = new URLSearchParams({ world: $('version').value, query: q });
  if (_folder) ps.append('scope_paths', _folder);
  $('eshits').setAttribute('aria-busy', 'true');
  $('eshits').innerHTML = '<div class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>社内資料を検索しています...</span></div>';
  try {
    const d = await api('GET', `/admin/es/search?${ps.toString()}`);
    renderEsHits(d.hits || []);
  } catch (e) {
    $('eshits').innerHTML = `<div class="danger">検索できません: ${esc(e.message)}</div>`;
  } finally {
    $('eshits').setAttribute('aria-busy', 'false');
  }
}

// ===== admin ガード =====
// 資料フォルダ登録/更新/削除・取り込み状況（/ingest/preview）・全文検索（/admin/es/search）は全て admin 限定 API。
// この画面は丸ごと admin 専用＝admin-settings.js / audit.js と同じ自前 checkAdmin() パターン。判定失敗時は非表示のまま。
let _adminErr = '';
// 戻り値は 'admin'／'denied'（401・403・管理者でない）／'unreachable'（判定できなかった。理由は _adminErr）。
async function checkAdmin() {
  try {
    const u = await getJSON('/auth/me');
    return u && u.role === 'admin' ? 'admin' : 'denied';
  } catch (e) {
    if (e && (e.status === 401 || e.status === 403)) return 'denied';
    _adminErr = (e && e.message) || '';
    return 'unreachable';
  }
}

function showUnreachable(denied) {
  const d = denied && denied.querySelectorAll('div');
  if (!d || d.length < 3) return;
  d[1].textContent = '権限を確認できませんでした: ' + _adminErr;
  d[2].textContent = '時間をおいて画面を開き直してください。';
}

const statusTag = (s) => (s && s !== 'active')
  ? `<span class="statustag ${s === 'deprecated' ? 'deprecated' : 'hidden_candidate'}">${s === 'deprecated' ? '廃止' : '未使用の疑い'}</span>` : '';

let _prevSeq = 0;                              // 「関係を確認」の応答が古くなったか（資料フォルダの切り替え・閉じた後）を見分ける
async function openPrev() {
  if (!_pv) return;
  const world = $('version').value, seq = ++_prevSeq;
  const stale = () => seq !== _prevSeq || world !== $('version').value;
  $('pv-bar').innerHTML = _LOADING_INLINE;
  $('pv-ents').innerHTML = '';
  $('pv-rels').innerHTML = '';
  $('overlay').classList.add('open');
  try {
    const g = await getJSON(`/ingest/preview/graph?world=${encodeURIComponent(world)}`);
    if (stale()) return;
    renderPrev(g);
  } catch (e) {
    if (stale()) return;
    $('pv-bar').innerHTML = `<div class="danger">関係を取得できません: ${esc(e.message)}</div>`;
  }
}
function renderPrev(g) {
  const c = g.counts, note = g.graph_note;
  const num = (v) => (v == null ? '不明' : v);   // 取り込みの記録が無い件数は「不明」と出す
  $('pv-bar').innerHTML = `抽出された要素 <b>${num(c.entities)}</b> ・ 関係 <b>${num(c.relations)}</b>`
    + (c.deprecated == null || c.hidden == null ? '' : ` ・ 廃止/隠し <b>${c.deprecated + c.hidden}</b>`)
    + (note ? `<div class="muted" style="margin-top:6px">${esc(note)}</div>` : '');
  // 担当アナライザの来歴（コード以外は analyzer=null＝出さない）。
  $('pv-ents').innerHTML = g.entities.map((e) => `<div class="ent"><span class="ico">${esc(ABBR[e.label] || e.label)}</span>`
    + `<span class="nm">${esc(e.name)}${statusTag(e.status)}<small>${esc(e.label)}${e.parent ? ' ・ ' + esc(e.parent) : ''}${e.value != null ? ' ・ 値 ' + esc(e.value) : ''}${e.analyzer ? ' ・ 解析: ' + esc(analyzerLabel(e.analyzer)) : ''}</small></span></div>`).join('');
  $('pv-rels').innerHTML = g.relations.map((r) => `<div class="rel"><div class="chain">${esc(r.src)} ─${esc(r.type)}→ ${esc(r.dst)}</div>`
    + `<div class="meta">${statusTag(r.status)}${r.doc ? '<span>' + esc(r.doc) + '</span>' : ''}</div></div>`).join('');
}
function closePrev() { _prevSeq++; $('overlay').classList.remove('open'); }

async function download(name) {
  // doc_id＝rel_path（slash を含む）＝パス基準DL（world＋rel を query で渡す・鏡モデル）
  const world = $('version').value;
  const r = await fetch(`/documents/download?world=${encodeURIComponent(world)}&rel=${encodeURIComponent(name)}`);
  if (!r.ok) { alert((await r.json().catch(() => ({}))).detail || '原本が見つかりません'); return; }
  const blob = await r.blob();
  Sherpa.downloadBlob(blob, name.split('/').pop());   // revoke のタイミング問題は共通ヘルパで回避
}

// 委譲（検索・フィルタ・行操作）
$('q').addEventListener('input', (e) => { _q = e.target.value; render(); });
$('type').addEventListener('change', (e) => { _type = e.target.value; render(); });
$('tree').addEventListener('click', (e) => {                 // 行: 範囲で絞って開く（選択中の行はもう一度で閉じる）。▸: 開閉だけ
  const tog = e.target.closest('[data-tree-toggle]');
  if (tog) { toggleFolder(tog.dataset.treeToggle); renderTree(); return; }
  const t = e.target.closest('[data-folder]'); if (!t) return;
  if (t.dataset.folder === _folder) { if (_folder) toggleFolder(_folder); renderTree(); return; }
  _folder = t.dataset.folder; openFolderPath(_folder); renderTree(); render();
  // 全文検索結果は範囲依存＝範囲変更で古い結果を残さない（検索語があれば新範囲で再検索）。
  if ($('esq').value.trim()) searchEs();
  else $('eshits').innerHTML = '<div class="muted">検索語を入力してください</div>';
});
$('detailbtn').addEventListener('click', openPrev);
$('esbtn').addEventListener('click', searchEs);
$('esq').addEventListener('keydown', (e) => { if (e.isComposing || e.keyCode === 229) return; if (e.key === 'Enter') searchEs(); });
$('rows').addEventListener('click', (e) => {
  const rg = e.target.closest('[data-rule-goto]');
  if (rg) { window.RulesTab.reveal(rg.dataset.ruleGoto, !!rg.dataset.ruleDir); return; }   // tr 全体が data-open-folder のため先に見る
  const of = e.target.closest('[data-open-folder]');
  if (of) {                                                  // フォルダの行: そのフォルダを開く（ツリーで選ぶのと同じ）
    _folder = of.dataset.openFolder; openFolderPath(_folder); renderTree(); render();
    if ($('esq').value.trim()) searchEs();
    else $('eshits').innerHTML = '<div class="muted">検索語を入力してください</div>';
    return;
  }
  const dl = e.target.closest('[data-dl]'); if (dl) return download(dl.dataset.dl);
});
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closePrev(); });

// 選択中フォルダの参照先パスを表示（どのフォルダを見ているか明示）。
let _roots = {};   // world_id → root_path（登録済みのみ）
function showCurPath() {
  const p = _roots[$('version').value];
  $('curpath').textContent = p ? `参照中のフォルダ: ${p}` : '';
}
$('version').addEventListener('change', () => { showCurPath(); $('eshits').innerHTML = '<div class="muted">検索語を入力してください</div>'; load(); });

// ---- 下段（取り込み状況）の再同期（登録/削除/更新後に呼び直す） ----
// 資料フォルダは全体で1本のため選択の余地が無い。`#version` は下段の各処理（load()/searchEs()/scope ツリー）が読む値として残し、UI としては常に隠す。
async function reloadStatusSection(_preferredWorldId) {
  let ws = [];
  try {
    ws = await fetchWorldsShared();
  } catch (e) {
    ws = [];
  }
  _roots = Object.fromEntries(ws.map((x) => [x.world_id, x.root_path]));
  $('version').innerHTML = ws.length
    ? ws.map((x) => `<option value="${esc(x.world_id)}">${esc(x.label || x.world_id)}</option>`).join('')
    : '<option value="">（資料フォルダ未登録）</option>';
  const f = $('version').closest('.field');
  if (f) f.style.display = 'none';
  $('version').value = ws[0] ? ws[0].world_id : '';
  showCurPath();
  await load();
}

// ---- 上段一覧＋下段セレクタの同時再同期（fetchWorldsShared() を共有＝/worlds 取得は1回） ----
// 取り込みに関する注意は、状態ごとの結果と合わせて画面上部の1か所へまとめる。
async function loadWorkerBanner() {
  try {
    const w = await api('GET', '/ingest/workers');
    _workerAlerts = [w.message, w.ocr_message].filter(Boolean);
  } catch (e) {
    _workerAlerts = [];
  }
  renderNoticeCenter();
}

function reloadAll(preferredWorldId) {
  loadWorkerBanner();
  loadList();
  reloadStatusSection(preferredWorldId);
}

// =====================================================================
// 共通: テーマ切替（単一ハンドラ・両セクション共通）
// =====================================================================

// =====================================================================
// 初期化（admin ガード）: 非 admin には access-denied だけを見せ、資料フォルダ一覧・取り込み状況・全文検索のいずれも取得しない（admin-settings.js と同じ「本体を読まずに弾く」パターン）。
// admin 判明後に上＝一覧／下＝セレクタを読む（取込ディレクトリ確定後に状況を読む。/worlds 取得は1回に共有）。
(async () => {
  const isAdmin = await checkAdmin();
  if (isAdmin !== 'admin') {
    const main = $('main-content'), denied = $('access-denied');
    if (main) main.style.display = 'none';
    if (denied) denied.style.display = 'block';
    if (isAdmin === 'unreachable') showUnreachable(denied);
    return;
  }
  $('detailbtn').hidden = false;
  reloadAll();
  if (location.hash === '#rules') window.IngestTabs.select('rules');
})();
