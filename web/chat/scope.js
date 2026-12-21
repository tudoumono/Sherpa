// 範囲（未選択・全体・フォルダの部分選択）セレクタと個人ファイル参照トグルを担う。
// 設計: docs/design/scope.md「範囲（scope）＝フォルダ部分木のフィルタ」
// 範囲・参照の状態が変わるたび inquiry.js の要約を更新する（相互 import は関数宣言の hoist を前提とする）。
'use strict';

import { clearExtension } from './extensions.js';
import { S } from './state.js';
import { toast } from '../chat.js';
import { refreshInquirySummary } from './inquiry.js';
import { DEFAULT_LENS, normalizeLens } from './kinds.js';

const $ = Sherpa.$, esc = Sherpa.esc, getJSON = Sherpa.getJSON;

// ===== 範囲セレクタ =====
// 範囲は 3 つの値: 未選択（S.scopeAll=false・S.scope 空）／全体（S.scopeAll=true）／部分選択（S.scope のフォルダ）。送信時に scope_all／scope_paths として送る。
let _scopeError = false;                // 範囲の取得に失敗している（範囲指定の欄は出したまま失敗を知らせる）
// 既定はトップ階層のみ表示し、子持ち行のトグルで展開する。開閉・絞り込みはページ内メモリのみで、ツリー再取得ごとに初期化する。
let _scopeOpen = new Set();             // 手動で開いたフォルダの path 集合
let _scopeFilter = '';                  // 絞り込み入力の現在値
// 入力欄チップ（inquiry.js）も同じ要約語を使う。
export function scopeChipLabel() {
  if (S.scopeAll) return '全体';
  return S.scope.length ? S.scope.map((p) => S.scopeLabels[p] || p.split('/').pop()).join('・') : '未選択';
}
export function setScopeLabel(text) {
  $('scopelabel').textContent = text;
  if (_scopeError) {
    const row = $('scopepanel').querySelector('[data-scope-all]');
    if (row) {
      row.classList.toggle('on', S.scopeAll);
      row.setAttribute('aria-pressed', String(S.scopeAll));
      row.querySelector('.sk').textContent = S.scopeAll ? '☑' : '☐';
    }
  }
  refreshInquirySummary();
}
// 新しい会話と資料フォルダの切替時だけ、選べる資料フォルダの全体を初期値にする。
export function resetScope() {
  S.pendingConvWorld = null; S.currentScopeMeta = null;
  S.scope = []; S.scopeAll = !!$('version').value;
  if (S.scopeTree) renderScopePanel(S.scopeTree);
  setScopeLabel(scopeChipLabel());
}
export function updateScopeHeader(scope) {     // answer.scope → 実際に使った範囲を表示
  S.currentScopeMeta = scope || null;    // /scopes 応答の遅延と競合しても消えないよう保持
  if (!$('version').value || (scope?.world && scope.world !== $('version').value)) return setScopeLabel(scopeChipLabel());
  const paths = (scope && scope.scope_paths) || [];
  if (scope && scope.source === 'all') return setScopeLabel('全体');
  if (!paths.length) return setScopeLabel('未選択');
  const labels = paths.map((p) => S.scopeLabels[p] || p.split('/').pop()).join('・');
  setScopeLabel(labels);
}
// 復元する調べ方（investigate／author）を決める。how があればそれ、無い古い回答は explicit は実効レンズ・slash はブロックの継続設定（lens_block）を読み替える。
function _lensToRestore(ans, sc) {
  if (!ans || !sc) return DEFAULT_LENS;
  if (sc.lens_source === 'slash') return normalizeLens(sc.lens_block);   // スラッシュは 1 回限り＝継続設定へ戻す
  if (ans.how && ans.how.mode) return normalizeLens(ans.how.mode);
  if (sc.lens_source === 'explicit' && ans.lens) return normalizeLens(ans.lens);
  return DEFAULT_LENS;
}
// 会話を開いたとき、最後の回答の範囲・調べ方・資料中心・検索経路を復元する。
export function applyConversationScope(messages) {
  clearExtension();
  const last = [...messages].reverse().find((m) => m.role !== 'user' && m.answer);
  const ans = last ? last.answer : null;
  const rawSc = ans ? ans.scope : null;
  // 復元する調べ方を sc のコピーへ埋め込む（後追い復元も S.currentScopeMeta 経由で同じ値を使う）
  const sc = rawSc ? { ...rawSc, lens_restore: _lensToRestore(ans, rawSc) } : null;
  // セレクタを会話の資料フォルダへ合わせる（別フォルダの範囲を送らない）
  const sel = $('version');
  if (sc && sc.world && sel) {
    if ([...sel.options].some((o) => o.value === sc.world)) {
      if (sc.world !== sel.value) { sel.value = sc.world; loadScopes(); }
      S.pendingConvWorld = null;
    } else {
      S.pendingConvWorld = sc.world;   // 選択肢が未読込＝/world-options 側で後追い適用
    }
  }
  const sameDir = !sc || !sc.world || !sel || sc.world === sel.value;
  S.scopeAll = !!(sameDir && sc && sc.source === 'all');   // 範囲は source で復元する（空の scope_paths を全体と読まない）
  S.scope = (sameDir && sc && sc.source === 'explicit') ? (sc.scope_paths || []).slice() : [];   // 同じ資料フォルダの明示選択だけ復元
  S.lens = (sameDir && sc) ? sc.lens_restore : DEFAULT_LENS;
  S.webSearch = !!(sameDir && sc && sc.web_search);
  if (S.scopeTree) renderScopePanel(S.scopeTree);
  updateScopeHeader(sc);
}
// 回答待ちの質問がある会話を開いたとき、その質問で送った範囲を選択に戻す（最後の回答の範囲より優先する）。
export function applyRunningTurnScope(paths, all = false) {
  S.scopeAll = !!all;
  S.scope = all ? [] : paths.slice();
  S.currentScopeMeta = { ...(S.currentScopeMeta || {}), scope_paths: S.scope.slice(),
    source: all ? 'all' : (S.scope.length ? 'explicit' : 'none') };
  if (S.scopeTree) renderScopePanel(S.scopeTree);
  setScopeLabel(scopeChipLabel());
}
function _scopeAncestors(path) {   // "a/b/c" → ["a","a/b"]（自分自身は含まない）
  const parts = path.split('/');
  const out = [];
  for (let i = 1; i < parts.length; i++) out.push(parts.slice(0, i).join('/'));
  return out;
}
function _scopeForest(scopes) {   // 平坦リスト（path で親子が分かる）→ 木構造
  const byPath = new Map(scopes.map((s) => [s.path, { ...s, children: [] }]));
  const roots = [];
  for (const s of scopes) {
    const node = byPath.get(s.path);
    const parentPath = s.path.includes('/') ? s.path.slice(0, s.path.lastIndexOf('/')) : null;
    const parent = parentPath && byPath.get(parentPath);
    (parent || { children: roots }).children.push(node);
  }
  return roots;
}
function _scopeTreeRowsHtml(nodes, openSet) {
  let html = '';
  for (const node of nodes) {
    const on = S.scope.includes(node.path);
    const open = openSet.has(node.path);
    // トグル（開閉）と行本体（選択）は別クリック領域にする
    const toggle = node.children.length
      ? `<button type="button" class="sctoggle" data-toggle="${esc(node.path)}" aria-expanded="${open}">${open ? '▾' : '▸'}</button>`
      : `<span class="sctoggle sctoggle-leaf"></span>`;
    html += `<div class="scoperow-wrap" style="padding-left:${node.depth * 14}px">${toggle}`
      + `<button class="scoperow${on ? ' on' : ''}" data-scope="${esc(node.path)}">`
      + `<span class="sk">${on ? '☑' : '☐'}</span>${esc(node.label)}<span class="sc">${node.count}</span></button></div>`;
    if (node.children.length && open) html += _scopeTreeRowsHtml(node.children, openSet);
  }
  return html;
}
function _scopeFilterRowsHtml(scopes, needle) {   // 絞り込み中は平坦表示＋祖先パスをラベル前置きで示す
  const byPath = new Map(scopes.map((s) => [s.path, s]));
  const q = needle.toLowerCase();
  const matches = scopes.filter((s) => s.label.toLowerCase().includes(q));
  if (!matches.length) return `<div class="scopeempty">一致するフォルダがありません</div>`;
  return matches.map((s) => {
    const on = S.scope.includes(s.path);
    const trail = _scopeAncestors(s.path).map((p) => (byPath.get(p) || {}).label || p.split('/').pop());
    const prefix = trail.length ? `<span class="scopetrail">${trail.map(esc).join(' › ')} › </span>` : '';
    return `<button class="scoperow${on ? ' on' : ''}" data-scope="${esc(s.path)}">`
      + `<span class="sk">${on ? '☑' : '☐'}</span>${prefix}${esc(s.label)}<span class="sc">${s.count}</span></button>`;
  }).join('');
}
function _scopeRowsHtml() {
  const scopes = (S.scopeTree && S.scopeTree.scopes) || [];
  const q = _scopeFilter.trim();
  if (q) return _scopeFilterRowsHtml(scopes, q);
  const openSet = new Set(_scopeOpen);
  S.scope.forEach((p) => _scopeAncestors(p).forEach((a) => openSet.add(a)));   // 選択済みの祖先はつねに開く
  return _scopeTreeRowsHtml(_scopeForest(scopes), openSet);
}
export function renderScopePanel(tree) {
  S.scopeTree = tree;
  $('scopepanel').innerHTML =
    `<button class="scoperow${S.scopeAll ? ' on' : ''}" data-scope="" data-scope-all="1"><span class="sk">${S.scopeAll ? '☑' : '☐'}</span>📂 全体（この取込ディレクトリすべて）</button>`
    + `<input id="scopefilter" class="scopefilter" type="text" placeholder="フォルダ名で絞り込み" value="${esc(_scopeFilter)}">`
    + `<div id="scope-rows">${_scopeRowsHtml()}</div>`;
}
function updateScopeVisibility() {   // 範囲セレクタは常に出す（全体も明示の選択肢）
  $('scopesel').style.display = '';
  $('scope-row').hidden = false;
  refreshInquirySummary();
}
// 個人ファイル参照トグル
function setPersonal(on) {
  S.personal = on;
  $('scope-note').textContent = on ? '個人ファイルだけを使います。成果物は自分のワークスペースに保存されます。' :
    '未選択のまま送ると共有資料を調べません。';
  const b = $('personaltoggle'); if (!b) return;
  b.setAttribute('aria-pressed', on ? 'true' : 'false');
  b.classList.toggle('on', on); b.querySelector('b').textContent = on ? 'オン' : 'オフ';
}
$('personaltoggle').addEventListener('click', () => setPersonal(!S.personal));

let scopeGeneration = 0;
// 選択中の資料フォルダの範囲ツリーを取得してパネルを描く。
export async function loadScopes() {
  _scopeOpen.clear(); _scopeFilter = '';
  const generation = ++scopeGeneration;
  const world = $('version').value;
  $('scopebtn').disabled = !world;
  if (!world) {
    resetScope();
    if (!$('version').options.length) setScopeLabel('資料フォルダを読み込めません');
    updateScopeVisibility();
    return;
  }
  let tree;
  try { tree = await getJSON('/scopes?world=' + encodeURIComponent(world)); }
  catch { tree = null; }
  if (generation !== scopeGeneration || world !== $('version').value) return;
  _scopeError = !tree;
  if (_scopeError) {
    S.scopeTree = null;
    const kept = S.scope.length ? `前に選んだ範囲（${esc(scopeChipLabel())}）のまま調べます。` : '「全体」は選べます。';
    $('scopepanel').innerHTML = `<div style="color:var(--danger);padding:6px 8px;font-size:var(--text-small)">参照範囲を読み込めませんでした。${kept}</div>`
      + `<button class="scoperow${S.scopeAll ? ' on' : ''}" data-scope="" data-scope-all="1"><span class="sk"></span>📂 全体（この取込ディレクトリすべて）</button>`
      + '<button class="scoperow" data-scope-retry="1">もう一度読み込む</button>';
    setScopeLabel('範囲を読み込めません');
    updateScopeVisibility();
    return;
  }
  const scopes = (tree && tree.scopes) || [];
  S.scopeTree = tree; S.scopeLabels = {}; scopes.forEach((s) => { S.scopeLabels[s.path] = s.label; });
  renderScopePanel(tree);
  if (S.currentScopeMeta) updateScopeHeader(S.currentScopeMeta);
  else setScopeLabel(scopeChipLabel());
  updateScopeVisibility();
}
$('scopebtn').addEventListener('click', (e) => {
  e.stopPropagation();
  const pn = $('scopepanel'); pn.hidden = !pn.hidden;
  if (!pn.hidden && S.scopeTree) renderScopePanel(S.scopeTree);
});
$('scopepanel').addEventListener('click', (e) => {
  if (e.target.closest('[data-scope-retry]')) { e.stopPropagation(); loadScopes(); return; }
  const tg = e.target.closest('[data-toggle]');
  if (tg) {   // 開閉のみ（選択は変えない）。#scope-rows だけ再描画する
    // stopPropagation 必須（再描画で外れたノードを外側クリックと誤判定してパネルが閉じる）
    e.stopPropagation();
    const path = tg.dataset.toggle;
    if (_scopeOpen.has(path)) _scopeOpen.delete(path); else _scopeOpen.add(path);
    const rows = $('scope-rows'); if (rows) rows.innerHTML = _scopeRowsHtml();
    return;
  }
  const r = e.target.closest('[data-scope]'); if (!r) return;
  S.currentScopeMeta = null;
  const path = r.dataset.scope;
  if (r.dataset.scopeAll) { S.scopeAll = !S.scopeAll; if (S.scopeAll) S.scope = []; }   // 「全体」は明示の選択（フォルダの選択とは併用しない）
  else {
    S.scopeAll = false;
    if (S.scope.includes(path)) S.scope = S.scope.filter((p) => p !== path);
    else S.scope = S.scope.concat(path);                      // 複数選択
  }
  // 各行の選択状態だけその場で更新する（連続選択でパネルが閉じない）
  $('scopepanel').querySelectorAll('[data-scope]').forEach((row) => {
    const p = row.dataset.scope;
    const on = row.dataset.scopeAll ? S.scopeAll : S.scope.includes(p);
    row.classList.toggle('on', on);
    const sk = row.querySelector('.sk'); if (sk) sk.textContent = on ? '☑' : '☐';
  });
  setScopeLabel(scopeChipLabel());
});
$('scopepanel').addEventListener('input', (e) => {   // 絞り込み入力（入力欄は作り直さずフォーカスを保つ）
  if (e.target.id !== 'scopefilter') return;
  _scopeFilter = e.target.value;
  const rows = $('scope-rows'); if (rows) rows.innerHTML = _scopeRowsHtml();
});
document.addEventListener('click', (e) => {                 // パネル外クリックで閉じる
  if (!$('scopesel').contains(e.target)) $('scopepanel').hidden = true;
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !$('scopepanel').hidden) {
    $('scopepanel').hidden = true;
    $('scopebtn').focus();
  }
});
