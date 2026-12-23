// チャット主入口。SSE で「思考の流れ」を右ペインに流し、答え先頭カード＋出典（原本DL）を中央に描く。
// 設計: docs/design/chat.md「1ターンの流れ」
// セキュリティ: server data は全て esc()。インライン handler にデータを載せず、委譲＋data-*（固定キー/esc済）で扱う。
'use strict';

import { S } from './chat/state.js';
import { validation, initValidation } from './chat/validation.js';
import { openShareDialog } from './chat/share-dialog.js';
import { welcome, deriveTraceStopReason } from './chat/render.js';
import {
  loadConversations, deleteConversation, togglePin, renameConversation,
  newConversation, openConversation, resumeRunningTurn, forkConversation, syncConvParam,
} from './chat/history.js';
// 副作用のみの import（#hist-search の配線・#convlist 再描画の監視は history-search.js 内で完結する）。
import './chat/history-search.js';
import { send, sendOrStop, currentTurnGen } from './chat/stream.js';
import { clearExtension, loadExtensions } from './chat/extensions.js';
import { loadScopes, resetScope } from './chat/scope.js';
import { resetInquiryForNewConversation, refreshInquirySummary } from './chat/inquiry.js';
import { applyCachedBrain, loadConfig, showExport } from './chat/menus.js';
import { DEFAULT_LENS } from './chat/kinds.js';
import { bindMessageActions } from './chat/message-actions.js';

const $ = Sherpa.$, esc = Sherpa.esc;   // 共通ユーティリティ（nav.js）

// ===== 委譲 =====
bindMessageActions(toast, fitInput);
if (!validation) loadExtensions(refreshInquirySummary, message => send(undefined, undefined, message));
// 思考ステップの detail 履歴を開閉（<button> なので Enter/Space は click に変換される）。
$('flow').addEventListener('click', (e) => {
  const h = e.target.closest('.fhist'); if (!h) return;
  const step = h.closest('.fstep'); if (!step) return;
  const open = step.classList.toggle('hist-open');
  h.setAttribute('aria-expanded', open ? 'true' : 'false');
});
$('convlist').addEventListener('click', (e) => {
  if (e.target.closest('[data-conv-menu]')) return;
  const rn = e.target.closest('[data-rename]'); if (rn) { e.stopPropagation(); return renameConversation(Number(rn.dataset.rename), rn.dataset.title || ''); }
  const del = e.target.closest('[data-del]'); if (del) { e.stopPropagation(); return deleteConversation(Number(del.dataset.del)); }
  const pin = e.target.closest('[data-pin]'); if (pin) { e.stopPropagation(); return togglePin(Number(pin.dataset.pin), pin.dataset.pinned !== '1'); }
  const sh = e.target.closest('[data-sharecid]'); if (sh) { e.stopPropagation(); return openShareDialog(Number(sh.dataset.sharecid), sh.dataset.title || ''); }
  if (e.target.closest('.cacts')) return;
  const c = e.target.closest('[data-open]');
  if (c) {
    if (c.dataset.inactive === '1') {
      // 期限切れ/取消済みは内容を開かず状態メッセージのみ表示。
      toast('この共有は期限切れまたは取消済みのため開けません');
      return;
    }
    openConversation(Number(c.dataset.open));
  }
});
// 現在の会話はヘッダのタイトルクリックでも改名できる
$('conv-title').addEventListener('click', () => { if (S.cid) renameConversation(S.cid, $('conv-title').textContent); });
$('conv-title').style.cursor = 'pointer'; $('conv-title').title = 'クリックで名前を変更';
$('newbtn').addEventListener('click', newConversation);
// 共有ボタン（ヘッダ）: 現在の会話があれば共有ダイアログを開く。個人コンテンツを含む会話はボタン disabled＋ガードで拒否。
$('sharebtn').addEventListener('click', () => {
  if (!S.cid) { toast('共有したい会話を開いてください'); return; }
  if (S.convHasPersonal) { toast('個人ファイルを参照した会話は共有できません'); return; }
  openShareDialog(S.cid, $('conv-title').textContent || '会話');
});
// 引き継いで質問: 受領共有を開いている間だけ表示される（history.js::updateForkButtonState）。
$('forkbtn').addEventListener('click', () => {
  const wid = Number($('forkbtn').dataset.wid);
  if (!wid) return;
  forkConversation(wid);
});

const normalPlaceholder = $('input').placeholder;
export function setUpdateWaiting(waiting, scheduledTime) {
  const notice = $('update-notice');
  const upcoming = !waiting && !!scheduledTime;
  $('update-wait').hidden = !waiting && !upcoming;
  $('update-paused').hidden = !waiting;
  notice.hidden = !upcoming;
  if (upcoming) {
    const title = `${scheduledTime}（サーバー時刻）に更新のため再起動を予定しています`;
    const strong = notice.querySelector('strong');
    if (strong.textContent !== title) strong.textContent = title;
  }
  if (S.updateWaiting === waiting) return;
  S.updateWaiting = waiting;
  $('input').readOnly = waiting;
  $('input').placeholder = waiting ? '受付再開までお待ちください' : normalPlaceholder;
  if (!$('send').classList.contains('stopping')) $('send').disabled = waiting;
}
Sherpa.watchUpdateWait(({ waiting, scheduled_time }) => setUpdateWaiting(waiting, scheduled_time));
$('send').addEventListener('click', sendOrStop);
// IME の変換確定の Enter では送信しない（isComposing が無い組み合わせに備えて keyCode 229 も見る・usage.js と同じ）。
// 入力欄を書いた分だけ広げる（上限は CSS の max-height・超えたら欄の中でスクロール）
function fitInput() {
  const t = $('input');
  t.style.height = 'auto';
  t.style.height = `${t.scrollHeight}px`;
}
$('input').addEventListener('input', fitInput);
$('input').addEventListener('keydown', (e) => { if (e.isComposing || e.keyCode === 229) return; if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } });

// コピー（メッセージ全体）。secure context 外では textarea フォールバック。
// export: share-dialog.js の共有URLコピーボタンから参照される（toast() 依存があるため chat.js に置く。関数宣言＝hoisted のため相互 import でも安全）。
export async function copyText(text) {
  try { await navigator.clipboard.writeText(text); }
  catch { const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select(); try { document.execCommand('copy'); } catch (e) { } ta.remove(); }
  toast('コピーしました');
}
export function toast(msg) {
  const t = $('toast'); t.textContent = msg; t.classList.add('show');
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove('show'), 1500);
}
$('messages').addEventListener('click', (e) => {
  const cp = e.target.closest('[data-copy]');
  if (!cp) return;
  const msg = cp.closest('.msg');
  if (msg.classList.contains('user')) { copyText(msg.querySelector('.bubble-user').textContent); return; }
  const clone = cp.closest('.a-body').cloneNode(true);
  clone.querySelectorAll('.copybtn,.chips').forEach((el) => el.remove());
  // .headline は mdLite() で HTML 整形して描画しているため、コピーは生テキストのまま（変換しない）にする: 本文部分だけ元データ（_answer.body・旧形式は headline）に差し替えてから抽出する。注記の帯（.answer-notices）はそのまま本文の前に残る。
  if (msg._answer && typeof (msg._answer.body ?? msg._answer.headline) === 'string') {
    const h = clone.querySelector('.headline');
    if (h) h.textContent = typeof msg._answer.body === 'string' ? msg._answer.body : msg._answer.headline;
  }
  // 完了状態（途中・停止・失敗）は画面の終了表示と同じ文言で先頭に付ける。
  const a = msg._answer;
  const state = a && ['partial', 'stopped', 'failed'].includes(a.completion) ? deriveTraceStopReason(a) : null;
  copyText((state ? `${state.text}\n` : '') + clone.textContent.trim());
});

// 個人ファイルのアップロード（送信欄の一部）。参照トグルの setPersonal は web/chat/scope.js の担当。
async function uploadPersonalFilesFromChat(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;
  const btn = $('chat-upload-btn');
  const status = $('chat-upload-status');
  if (btn) btn.disabled = true;
  if (status) {
    status.setAttribute('aria-busy', 'true');
    status.innerHTML = Sherpa.progressHTML({label:'個人ワークスペースへ保存しています...'});
  }
  const ok = [], ng = [];
  for (const file of files) {
    const fd = new FormData();
    fd.append('file', file, file.name);
    try {
      const r = await fetch('/workspace/files', { method: 'POST', body: fd });
      let data = null;
      try { data = await r.json(); } catch (_) { data = null; }
      if (!r.ok) throw new Error((data && (data.detail || data.message)) || `エラー (${r.status})`);
      ok.push((data && data.rel_path) || file.name);
    } catch (e) {
      ng.push(`${file.name}: ${e.message}`);
    }
  }
  if (status) {
    status.setAttribute('aria-busy', 'false');
    if (ok.length) {
      status.textContent = `${ok.join(', ')} を個人ワークスペースへ保存しました。参照するには「個人ファイル参照」をオンにしてください。参照した会話は共有できません。`;
    } else {
      status.textContent = `アップロードできませんでした。${ng.join(' / ') || 'ファイル形式やサイズを確認してください。'}`;
    }
    if (ok.length && ng.length) status.textContent += ` 保存できなかったファイル: ${ng.join(' / ')}`;
  }
  if (ok.length) toast(`${ok.length} 件を個人ファイルへ保存しました`);
  if (ng.length) toast(`${ng.length} 件のアップロードに失敗しました`);
  if (btn) btn.disabled = false;
}

$('chat-upload-btn').addEventListener('click', () => $('chat-file-input').click());
$('chat-file-input').addEventListener('change', (e) => {
  uploadPersonalFilesFromChat(e.target.files);
  e.target.value = '';
});

// 共有ボタンの enabled/disabled 状態を更新する（個人コンテンツ含む会話は共有不可）。history.js・stream.js から呼ばれるため export。
export function updateShareButtonState() {
  const btn = $('sharebtn');
  const note = $('personal-blocked-note');
  if (!btn) return;
  if (S.convHasPersonal) {
    btn.disabled = true;
    btn.title = '個人ファイルを参照した会話は共有できません';
    if (note) note.style.display = '';
  } else {
    btn.disabled = false;
    btn.title = 'この会話を共有';
    if (note) note.style.display = 'none';
  }
}

// ===== 3カラムのレイアウト（CSS Grid・全画面/リサイズ対応・ユーザ幅保持・左右折りたたみ）=====
const _cols = { L: 264, R: 360 };                                 // ユーザ設定の左右幅（px・保持）
let _sideOpen = localStorage.getItem('sherpa-sidebar') !== '0';   // 左サイドバー（既定 開）
let _rightOpen = localStorage.getItem('sherpa-right') !== '0';    // 右カラム（既定 開）
const _clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
const _app = document.querySelector('.app');
const _setvar = (k, v) => document.documentElement.style.setProperty(k, v);
function _limits() {                                              // 最小=固定／最大=画面比（max≥min 保証）／中央の最小
  const W = innerWidth;
  return { Lmin: 200, Lmax: Math.max(200, Math.min(460, Math.round(W * 0.34))),
    Rmin: 280, Rmax: Math.max(280, Math.min(480, Math.round(W * 0.34))), CMIN: 460 };
}
// preferRight（チップから明示的に右ペインを開いた操作専用）は、狭幅で中央最小幅（CMIN）を確保できない場合に、縮小順を「左を畳む→中央最小幅を残幅へクランプ」に変える。通常の開閉・ドラッグは変えない。
function updateLayout(opts) {              // 画面幅に合わせて3トラックを再計算（横スクロールを出さない）
  const preferRight = !!(opts && opts.preferRight);
  const W = innerWidth, lm = _limits();
  let L = _sideOpen ? _clamp(_cols.L, lm.Lmin, lm.Lmax) : 0;
  let R = _rightOpen ? _clamp(_cols.R, lm.Rmin, lm.Rmax) : 0;
  let cmin = lm.CMIN;
  const need = () => L + (L > 0 ? 5 : 0) + R + (R > 0 ? 5 : 0) + cmin - W;   // 中央最小を確保した超過量
  if (preferRight && R > 0) {
    if (need() > 0 && L > 0) L = Math.max(0, L - need());         // 右を優先し、まず左を畳む
    if (need() > 0) cmin = Math.max(240, cmin - need());          // 中央は入力が読める最小幅（240px）を死守する
    if (need() > 0) R = Math.max(lm.Rmin, R - need());            // 次に右を最小幅まで縮める
    if (need() > 0) { R = 0; cmin = lm.CMIN; }   // 極端な狭さでは右を諦める（中央が潰れて入力の吹き出しが縦書き状に崩れるため）
  } else {
    if (need() > 0 && R > 0) R = Math.max(lm.Rmin, R - need());   // まず右を最小まで縮める
    if (need() > 0 && L > 0) L = Math.max(lm.Lmin, L - need());   // 次に左を最小まで（中央優先）
    if (need() > 0 && R > 0) R = 0;                               // それでも無理なら右を折りたたむ
    if (need() > 0 && L > 0) L = 0;                               // 極端に狭ければ左も
  }
  _setvar('--tL', L + 'px'); _setvar('--tSL', (L > 0 ? 5 : 0) + 'px');
  _setvar('--tR', R + 'px'); _setvar('--tSR', (R > 0 ? 5 : 0) + 'px');
  const drawer = preferRight && _rightOpen && R === 0;
  _app.classList.toggle('drawer', drawer);
  _app.classList.toggle('lzero', L === 0);
  _app.classList.toggle('rzero', R === 0 && !drawer);
  _app.querySelector('.right').inert = R === 0 && !drawer;
  _app.querySelector('.left').inert = L === 0;
}
let _layoutRAF = 0;
function scheduleLayout() { if (_layoutRAF) return; _layoutRAF = requestAnimationFrame(() => { _layoutRAF = 0; updateLayout(); }); }
function setupSplitter(el, side) {
  if (!el || (side !== 'L' && side !== 'R')) return;
  el.addEventListener('pointerdown', (e) => {
    e.preventDefault(); el.setPointerCapture(e.pointerId); el.classList.add('drag');
    const lm = _limits(), startX = e.clientX, startW = _cols[side];
    const [min, max] = side === 'L' ? [lm.Lmin, lm.Lmax] : [lm.Rmin, lm.Rmax];
    const move = (ev) => { _cols[side] = _clamp(startW + (side === 'L' ? ev.clientX - startX : startX - ev.clientX), min, max); updateLayout(); };
    const up = () => { el.classList.remove('drag'); document.removeEventListener('pointermove', move); document.removeEventListener('pointerup', up);
      try { localStorage.setItem('sherpa-cols', JSON.stringify(_cols)); } catch (e) { } };
    document.addEventListener('pointermove', move); document.addEventListener('pointerup', up);
  });
}
function setSidebar(open) { _sideOpen = open; try { localStorage.setItem('sherpa-sidebar', open ? '1' : '0'); } catch (e) { } updateLayout(); }
// 調べ方ブロックの入力欄チップ（web/chat/inquiry.js）が、右ペインが閉じている/狭幅でも必ずブロックへ到達できるよう export する。
// opts は updateLayout() へそのまま渡す（{preferRight:true} はチップ専用）。
export function setRight(open, opts) { _rightOpen = open; try { localStorage.setItem('sherpa-right', open ? '1' : '0'); } catch (e) { } updateLayout(opts); }
(function initLayout() {
  try { const c = JSON.parse(localStorage.getItem('sherpa-cols') || 'null'); if (c) { _cols.L = c.L || _cols.L; _cols.R = c.R || _cols.R; } } catch (e) { }
  setupSplitter($('splitL'), 'L'); setupSplitter($('splitR'), 'R');
  $('sideclose').addEventListener('click', () => setSidebar(false));
  $('sideopen').addEventListener('click', () => setSidebar(true));
  const rc = $('rightclose'), ro = $('rightopen');
  if (rc) rc.addEventListener('click', () => setRight(false));
  if (ro) ro.addEventListener('click', () => setRight(true, { preferRight: true }));
  addEventListener('resize', scheduleLayout);                     // 通常リサイズ
  document.addEventListener('fullscreenchange', scheduleLayout);  // 全画面切替
  updateLayout();
})();

// 質問と回答を一組で書き出す。
$('messages').addEventListener('click', (e) => {
  const ex = e.target.closest('[data-export]'); if (!ex) return;
  const msg = ex.closest('.msg');
  if (msg?._answer) showExport(msg);
  else toast('この回答は書き出せません');
});

// ユーザー表示・ログアウトは全ページ共通の上部ナビ（nav.js の #topbar-user）にある。

applyCachedBrain();   // 前回のモデル/プロバイダを即反映（その後 loadConfig がサーバ値で確定）
// トップバーの「⏳ 回答作成中」インジケータ（nav.js）から chat.html?conv=<id> で遷移してきた場合、その会話を自動で開く（実行中ターンがあれば resumeRunningTurn が自動再購読する）。
{
  const _convRaw = new URLSearchParams(location.search).get('conv');
  const _convParam = Number(_convRaw);
  const _wantShare = new URLSearchParams(location.search).get('share') === '1';
  const _startNew = () => { welcome(); resetScope(); resetInquiryForNewConversation(); loadConversations(); };
  if (validation) {
    initValidation();
  } else if (_convParam) {
    // 開けない番号（削除済み・他人の会話）はアドレス欄から外し、新しいチャットの画面にする。
    // 待つ間に送信・新しいチャット・別の会話を開いた（世代が進んだ）なら、画面はもう触らない。
    const _gen = currentTurnGen();
    openConversation(_convParam).then((opened) => {
      if (!opened) return;
      // 通知（共有の期限が近い）からの遷移: 共有ダイアログ（一覧＋延長）を開く。
      if (_wantShare) $('sharebtn').click();
    }).catch(() => {
      if (currentTurnGen() !== _gen) return;
      syncConvParam(null); toast('会話を開けませんでした'); _startNew();
    });
  } else {
    if (_convRaw !== null) syncConvParam(null);
    _startNew();
  }
}
loadConfig();

// 取込ディレクトリ選択肢を /world-options（ログイン必須・admin 不要）から読む（/worlds は admin 専用のため）。
fetch('/world-options').then((r) => r.json()).then((d) => {
  const names = d.worlds || [];
  const lbls = d.labels || {};
  S.verLabels = {}; names.forEach((n) => { S.verLabels[n] = lbls[n] || n; });
  const sel = $('version');
  if (sel) {
    sel.innerHTML = names.length
      ? names.map((n) => `<option value="${esc(n)}">${esc(lbls[n] || n)}</option>`).join('')
      : '<option value="">（資料フォルダ未登録）</option>';
    // 資料フォルダは全体で1本＝選ぶ余地が無いので選択UIは出さない。select 自体は送信 body（stream.js）と範囲ツリー（scope.js）が読む値として残す。
    const box = sel.closest('.verselect');
    if (box) box.style.display = names.length > 1 ? '' : 'none';
    try {                                                   // 復元の優先順: 会話の world（deep-link）＞ 前回の明示選択 ＞ 先頭
      const saved = localStorage.getItem('sherpa-world');
      const want = (S.pendingConvWorld && names.includes(S.pendingConvWorld)) ? S.pendingConvWorld
        : (saved && names.includes(saved)) ? saved : null;
      if (want) sel.value = want;
      if (saved && !names.includes(saved)) localStorage.removeItem('sherpa-world');   // 削除済みフォルダの残骸掃除
    } catch (_) { /* no-op */ }
    if (S.pendingConvWorld) {                                // 会話復元が先に走っていた場合の後追い（範囲・調べ方・資料中心の明示選択も復元）
      const sc = S.currentScopeMeta;
      if (sel.value === S.pendingConvWorld && sc && sc.world === S.pendingConvWorld) {
        S.scopeAll = sc.source === 'all';
        S.scope = (sc.source === 'explicit') ? (sc.scope_paths || []).slice() : [];
        // やりたいこと（lens）も同じ後追い経路で復元する（scope.js の applyConversationScope が sc.lens_restore を計算済み）。
        S.lens = sc.lens_restore || DEFAULT_LENS;
        S.webSearch = !!sc.web_search;   // 同じ後追い経路で Web 検索希望も復元する
        refreshInquirySummary();
      }
      S.pendingConvWorld = null;                             // 選択肢に無い（削除済み）場合もここで諦める
    } else if (!S.cid && !S.sending && !S.openingConversation) {
      resetScope();
    }
  }
  const v = document.querySelector('.verselect');
  if (v && names.length <= 1) v.style.display = 'none';   // 1つ（または未登録）ならセレクタは隠す
}).catch(() => { }).finally(() => loadScopes()).finally(Sherpa.beginLoading());
// 取込ディレクトリを切替えたら範囲をクリアして読み直す（別ディレクトリに古い範囲を送らない）。選択は端末ローカルに記憶する。
// 会話復元による自動切替（updateScopeHeader）は change を発火しないため、記憶されるのは利用者の明示選択だけ。
$('version').addEventListener('change', () => {
  clearExtension();
  try { localStorage.setItem('sherpa-world', $('version').value); } catch (_) { /* no-op */ }
  S.scopeTree = null; S.scopeLabels = {};
  $('scopepanel').replaceChildren();
  resetScope();
  loadScopes();
});

// ===== テスト専用 seam =====
// e2e（Playwright）が chat.js の内部変数・関数へ触れる唯一の入口。module スコープの内部は外から見えないため、window に明示公開する。
window.__sherpaChatTest = {
  openConversation,
  resumeRunningTurn,
  get cid() { return S.cid; },
  set cid(v) { S.cid = v; },
  get turnId() { return S.turnId; },
  set turnId(v) { S.turnId = v; },
  get es() { return S.es; },
  set es(v) { S.es = v; },
  get sending() { return S.sending; },
  set sending(v) { S.sending = v; },
};
