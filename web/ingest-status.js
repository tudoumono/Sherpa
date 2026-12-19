// 資料画面の「取り込み状況」タブ（文書一覧・状態・フォルダツリー・全文検索・原本DL）。
// 共通の短縮名と資料フォルダの側は ingest.js（先に読む）。
// 設計: docs/design/rag.md「更新と削除」
// 専門用語は出さず状態3つに集約。XSS: 全データ esc()・インラインハンドラ無し（委譲）。API は相対パス。
'use strict';

// =====================================================================
// 下: 取り込み状況（文書一覧・全文検索・原本DL）。「どの資料が使えるか確認・失敗をやり直す」。専門用語は出さず状態3つに集約。
// =====================================================================

const ABBR = { Module: 'Mod', Copybook: 'Cpy', DataItem: '項目', Document: '文書', Batch: 'ジョブ', Table: '表', Config: '設定', Dataset: 'データ', Executable: '実行' };

const embeddedFolders = document.documentElement.classList.contains('embedded');
let _page = 0, _matches = null, _worker = null, _deadline = null;
const _pageSize = 20;

function searchNames() {
  if (_worker) _worker.terminate();
  _worker = null;
  clearTimeout(_deadline);
  _page = 0;
  _matches = null;
  $('name-error').textContent = '';
  if (!_q || !_pv) { render(); return; }
  _matches = new Set();
  let worker;
  try {
    worker = new Worker('ingest-filename-worker.js');
  } catch (_) {
    $('name-error').textContent = 'ファイル名検索を起動できませんでした。';
    render();
    return;
  }
  _worker = worker;
  const finish = ({ found, error }) => {
    if (worker !== _worker) return;
    clearTimeout(_deadline);
    worker.terminate();
    _worker = null;
    $('name-error').textContent = error || '';
    _matches = new Set(found || []);
    render();
  };
  worker.onmessage = (e) => finish(e.data);
  worker.onerror = () => finish({ error: 'ファイル名検索を実行できませんでした。' });
  worker.postMessage({ names: _pv.documents.map((d) => d.name), query: _q, regex: $('name-regex').checked });
  _deadline = setTimeout(() => finish({ error: '検索を中断しました。条件を絞ってください。' }), 2000);
}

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
  if (embeddedFolders) return '';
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
    searchNames();
    renderBuilds();
  } catch (e) {
    _pv = null;
    $('tree').innerHTML = `<div class="danger">取り込み状況を取得できません: ${esc(e.message)}</div>`;
    $('rows').innerHTML = `<tr><td colspan="5"><div class="danger">取り込み状況を取得できません: ${esc(e.message)}</div></td></tr>`;
    $('count').textContent = '';
  }
}

function setState(btn) {
  btn.parentNode.querySelectorAll('.filterchip').forEach((c) => c.classList.remove('on'));
  _page = 0; btn.classList.add('on'); _state = btn.dataset.state; render();
}

function inFolder(d) {                       // 範囲（フォルダ）絞り込み: 選択フォルダ配下か
  return !_folder || d.folder === _folder || (d.folder || '').startsWith(_folder + '/');
}

// フォルダごとの資料の件数（配下すべて）。資料の無いフォルダ（`_pv.folders`）も 0 件で入れる。
function folderCounts() {
  const docs = _pv ? _pv.documents : [];
  const counts = Object.create(null);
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
  const kind = $('rule-filter').value;
  const matchesKind = (path) => !kind || (embeddedFolders ? window.RulesTab.kind(path) : ruleMark(path)?.kind || 'none') === kind;
  const docs = (_pv ? _pv.documents : []).filter((d, i) =>
    inFolder(d)
    && (!_matches || _matches.has(i)) && matchesKind(d.name)
    && (!_type || d.doctype === _type)
    && (_state === 'all' || (_state === 'failed' ? isFailureState(d.state) : d.state === _state)));
  const scoped = (_pv ? _pv.documents : []).filter(inFolder);
  const n = { ready: 0, partial: 0, processing: 0, failed: 0 };
  // 集計は3状態に寄せる: unreadable/unknown は行の表示は個別（`STATE.unreadable`/`STATE.unknown`）だが、集計上は failed の一種として数える。
  scoped.forEach((d) => { const b = isFailureState(d.state) ? 'failed' : d.state; n[b] = (n[b] || 0) + 1; });
  $('count').textContent = (_folder ? `範囲: ${_folder} ・ ` : '') + `使えます ${n.ready | 0} ・ 一部使えます ${n.partial | 0} ・ 処理中 ${n.processing | 0} ・ 失敗 ${n.failed | 0}`;
  // 絞り込み（名前・種類・状態）が無いときは、エクスプローラーと同じく選んだフォルダの直下（フォルダ→資料）だけを出す。
  // 絞り込みがあるときは、選んだフォルダより下の全部から探す。
  const browsing = !_q && !_type && _state === 'all' && !kind && !$('recursive').checked;
  const shown = (browsing ? docs.filter((d) => (d.folder || '') === _folder) : docs)
    .sort((a, b) => Sherpa.comparePath({ path: a.name, dir: false }, { path: b.name, dir: false }));
  const dirs = browsing ? childFolders() : [];
  const total = dirs.length + shown.length;
  const pages = Math.max(1, Math.ceil(total / _pageSize));
  _page = Math.min(_page, pages - 1);
  const start = _page * _pageSize;
  const subRows = dirs.slice(start, start + _pageSize).map(folderRow).join('');
  const first = Math.max(0, start - dirs.length);
  const last = Math.max(0, start + _pageSize - dirs.length);
  $('file-pages').innerHTML = '<button class="mini" data-page="-1" ' + (!_page ? 'disabled' : '') + '>前へ</button>'
    + (_page + 1) + ' / ' + pages + ' ページ（' + total + ' 件）<button class="mini" data-page="1" ' + (_page + 1 >= pages ? 'disabled' : '') + '>次へ</button>';
  $('rows').innerHTML = (subRows + shown.slice(first, last).map(row).join(''))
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
window.IngestTabs.affected = (paths) => {
  if (!_pv || _pv.documents_note) return null;
  const changed = new Set(paths);
  return _pv.documents.filter((doc) => {
    for (let path = doc.name; path; path = parentFolder(path)) if (changed.has(path)) return true;
    return false;
  }).length;
};

function fileRule(path) {
  return window.RulesTab.cell(path, $('version').value) || '設定を確認できません';
}

function folderRow([path, n]) {
  return `<tr class="folderrow" data-open-folder="${esc(path)}" style="cursor:pointer">
    <td><span class="fname" title="${esc(path)}">📁 ${esc(shownName(path))}${ruleBadge(path)}</span></td>
    <td><span class="dtype">フォルダ</span></td>
    <td class="muted">資料 ${n} 件</td>
    <td class="muted">${embeddedFolders && n ? fileRule(path) : esc(_folder)}</td>
    <td><div class="rowact"><button class="mini" data-open-folder="${esc(path)}">開く</button>${n > 0 && !embeddedFolders ? ruleGoto(path, true) : ''}</div></td>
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
  const st = STATE[d.state] || STATE.unknown;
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
    <td class="muted">${embeddedFolders ? fileRule(d.name) : esc(place)}</td>
    <td><div class="rowact"><button class="mini" data-dl="${esc(d.name)}">原本をひらく</button><button class="mini" data-relation="${esc(d.name)}">関係を確認</button>${embeddedFolders ? '' : ruleGoto(d.name, false)}</div></td>
  </tr>`;
}

// 「優先と除外」タブが設定を読み込んだ・保存したときに呼ばれ、表の印を差し替える。
window.RulesTab.onRules((rules) => { _rules = rulesMap(rules); if (_pv) render(); });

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

function renderBuilds() {
  if (!embeddedFolders) return;
  const auto = new Set(_pv?.auto_builds || []);
  const names = [...new Set([...auto, ...window.RulesTab.marked()])];
  $('build-list').innerHTML = '<h3>自動検出と指定済みの場所</h3><p>指定は保存後、次の「資料を取り込む」で反映します。追加する場所は下の一覧から選んでください。</p>'
    + (names.length ? names.map((p) => '<div style="display:flex;gap:10px;overflow-wrap:anywhere;margin:6px 0"><span style="flex:1">' + esc(p) + '（' + (auto.has(p) ? '自動検出' : '個別指定') + '）</span>' + window.RulesTab.build(p) + '</div>').join('') : '<p>検出・指定された場所はありません。</p>');
}

document.addEventListener('ingest-rules-render', () => { if (_pv) { render(); renderBuilds(); } });
$('name-regex').onchange = searchNames;
$('recursive').onchange = $('rule-filter').onchange = () => { _page = 0; render(); };
$('file-pages').onclick = (e) => {
  if (e.target.dataset.page) { _page += Number(e.target.dataset.page); render(); }
};

async function saveCorrection(btn, change) {
  if (!_pv || !confirm('指定を保存しますか？ 次の「資料を取り込む」で反映されます。')) return false;
  const world = $('version').value;
  btn.disabled = true;
  try {
    await api('PUT', '/worlds/' + encodeURIComponent(world) + '/resolve-settings',
      { correction: { ...change, revision: _pv.correction_revision } });
    await load();
    loadStat(world);
    if (!_pv) { alert('保存しました。一覧を更新し直してください。'); return false; }
    return true;
  } catch (e) {
    alert('保存できませんでした: ' + e.message);
    return false;
  } finally {
    btn.disabled = false;
  }
}

const showRelations = bindIngestRelations({ getPreview: () => _pv, saveCorrection, download });
const { searchEs, updateEsScope } = bindIngestSearch(() => _folder);

// 委譲（検索・フィルタ・行操作）
$('q').addEventListener('input', (e) => { _q = e.target.value; searchNames(); });
$('type').addEventListener('change', (e) => { _page = 0; _type = e.target.value; render(); });
$('tree').addEventListener('click', (e) => {                 // 行: 範囲で絞って開く（選択中の行はもう一度で閉じる）。▸: 開閉だけ
  const tog = e.target.closest('[data-tree-toggle]');
  if (tog) { toggleFolder(tog.dataset.treeToggle); renderTree(); return; }
  const t = e.target.closest('[data-folder]'); if (!t) return;
  if (t.dataset.folder === _folder) { if (_folder) toggleFolder(_folder); renderTree(); return; }
  _page = 0; _folder = t.dataset.folder; openFolderPath(_folder); renderTree(); render();
  // 全文検索結果は範囲依存＝範囲変更で古い結果を残さない（検索語があれば新範囲で再検索）。
  if ($('esq').value.trim()) searchEs();
  else $('eshits').innerHTML = '<div class="muted">検索語を入力してください</div>';
});
$('detailbtn').addEventListener('click', openPrev);
$('rows').addEventListener('click', (e) => {
  const parent = e.target.closest('[data-rule-parent]');
  if (parent) {
    const path = parent.dataset.ruleParent;
    _folder = parentFolder(path);
    _q = _type = $('q').value = $('type').value = $('rule-filter').value = '';
    _state = 'all';
    $('recursive').checked = false;
    document.querySelectorAll('[data-state]').forEach((btn) => btn.classList.toggle('on', btn.dataset.state === 'all'));
    openFolderPath(_folder);
    renderTree();
    searchNames();
    _page = Math.max(0, Math.floor(childFolders().findIndex(([p]) => p === path) / _pageSize));
    render();
    [...$('rows').querySelectorAll('[data-set]')].find((el) => el.dataset.set === path)?.focus();
    $('eshits').replaceChildren();
    return;
  }
  if (e.target.closest('.tset')) return;
  const rel = e.target.closest('[data-relation]');
  if (rel) { showRelations(rel.dataset.relation); return; }
  const rg = e.target.closest('[data-rule-goto]');
  if (rg) { window.RulesTab.reveal(rg.dataset.ruleGoto, !!rg.dataset.ruleDir); return; }   // tr 全体が data-open-folder のため先に見る
  const of = e.target.closest('[data-open-folder]');
  if (of) {                                                  // フォルダの行: そのフォルダを開く（ツリーで選ぶのと同じ）
    _page = 0; _folder = of.dataset.openFolder; openFolderPath(_folder); renderTree(); render();
    if ($('esq').value.trim()) searchEs();
    else $('eshits').innerHTML = '<div class="muted">検索語を入力してください</div>';
    return;
  }
  const dl = e.target.closest('[data-dl]'); if (dl) return download(dl.dataset.dl);
});
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closePrev(); });
