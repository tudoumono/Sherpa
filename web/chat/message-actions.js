'use strict';

import { S, EXAMPLES } from './state.js';
import { currentExtension } from './extensions.js';
import { send, scopeReady } from './stream.js';
import { renderScopePanel, setScopeLabel, scopeChipLabel } from './scope.js';
import { methodForSend } from './inquiry.js';

const $ = Sherpa.$;

// 影響一覧の行展開/折りたたみ（行全体が role=button・aria-expanded で開閉）。
// セレクタは .ilist 内の data-toggle に限定。
async function onMessageLink(e) {
  const tg = e.target.closest('.ilist [data-toggle]');
  if (tg) {
    const li = tg.closest('li'); if (!li) return;
    const open = li.classList.toggle('open');
    tg.setAttribute('aria-expanded', open ? 'true' : 'false'); return;
  }
  const dl = e.target.closest('[data-dl]');
  if (dl) {
    e.preventDefault();
    const r = await fetch(dl.getAttribute('href'));
    if (!r.ok) { alert((await r.json().catch(() => ({}))).detail || '原本は未取り込みです'); return; }
    const blob = await r.blob();
    // 保存名は doc_id（rel_path）末尾＝原本のファイル名（サーバの Content-Disposition basename と一致）
    const name = dl.dataset.name || dl.textContent.replace(/^📄\s*/, '').split('/').filter(Boolean).pop() || 'download';
    Sherpa.downloadBlob(blob, name);   // revoke のタイミング問題は共通ヘルパで回避
  }
  // 調査台帳の href は、クリック時に .msg._messageId と S.cid から組み立てる（answer 自体は会話id/メッセージidを持たない）。
  const idl = e.target.closest('[data-investigation-dl]');
  if (idl) {
    e.preventDefault();
    const msg = idl.closest('.msg');
    const mid = msg && msg._messageId;
    if (!mid || !S.cid) return;
    const r = await fetch(`/conversations/${S.cid}/messages/${mid}/investigation?format=md`);
    if (!r.ok) { alert('記録を取得できませんでした'); return; }
    const blob = await r.blob();
    Sherpa.downloadBlob(blob, 'investigation.md');
  }
}

// 行トグル（role=button）のキーボード操作。実クリック処理へ委譲（セレクタは .ilist 内に限定）。
function onToggleKey(e) {
  if (e.key !== 'Enter' && e.key !== ' ' && e.key !== 'Spacebar') return;
  const tg = e.target.closest('.ilist [data-toggle][role="button"]'); if (!tg) return;
  e.preventDefault(); tg.click();
}

// chat_router._SLASH_LENS の逆写像（実効レンズ→スラッシュ語）。確認カードが lens_source==="slash" のとき、
// 再送本文の先頭へ元の接頭辞を復元して既存のスラッシュ解決経路（サーバ側 _resolve_lens）に乗せるために使う。
const _SLASH_WORD_FOR_LENS = { investigate: '内容', impact: '影響', troubleshoot: '原因', qa: '内容', author: '作成' };
// AI/tool からの確認カード: 選択内容を同じ会話の次メッセージとして送る
function onQuestionSubmit(e, toast) {
  const btn = e.target.closest('[data-ask-submit]'); if (!btn) return;
  const msg = btn.closest('.msg'), q = msg && msg._question;
  if (!q || S.sending || S.es || !methodForSend()) return;
  const isConfirmFirst = typeof q.interaction_id === 'string' && q.interaction_id.startsWith('confirm-');
  const all = q.scope_all === true || (!('scope_all' in q) && Array.isArray(q.scope_paths) && !q.scope_paths.length);
  if (!scopeReady(isConfirmFirst ? all || q.scope_paths?.length : S.scopeAll || S.scope.length)) return;
  if (isConfirmFirst && (all || q.scope_paths?.length) && q.sourceWorld !== $('version').value) {
    toast('確認時の資料フォルダが選ばれていません。調べる範囲を選び、質問欄から依頼し直してください。');
    return;
  }
  const picked = [...msg.querySelectorAll('[data-qopt]:checked')].map((x) => x.dataset.label || x.value);
  const freeEl = msg.querySelector('[data-qfree]');
  const free = freeEl ? freeEl.value.trim() : '';
  if (!picked.length && !free) { toast('選択してください'); return; }
  const lines = [`確認事項: ${q.prompt || ''}`];
  if (q.interaction_id) lines.push(`確認ID: ${q.interaction_id}`);   // router clarify(ask-*) の識別（再質問ループ防止・generic ask_user と区別）
  if (picked.length) lines.push(`選択: ${picked.join('、')}`);
  if (free) lines.push(`補足: ${free}`);
  if (q.original_message) lines.push(`元の依頼: ${q.original_message}`);
  msg.querySelectorAll('input,textarea,button').forEach((x) => { x.disabled = true; });
  // 「確認してから進めて」の確認カード（interaction_id が confirm-*）は、確認が出た時点で解決済みだった調べ方・範囲・検索経路トグルを payload に持つ（chat_router.confirm_first_question）。
  // 回答の再送は1回だけそれへ戻す（ブロックの継続設定 S.lens/S.scope は変えない）。
  // lens_source==="slash" は、既存のスラッシュ接頭辞（/影響 等）を再送本文の先頭へ復元し、送信 override の lens にはブロックの継続設定（q.lens_block）を渡す（lens を直接送ると「1回限り」契約が崩れる）。
  // lens 選択の確認カード（interaction_id が ask-*）は本文の「選択:」から chat_router 側で解決するため対象外。
  let resendText = lines.join('\n');
  let overrideLens = q.lens;
  if (isConfirmFirst && q.lens_source === 'slash' && _SLASH_WORD_FOR_LENS[q.lens]) {
    resendText = `/${_SLASH_WORD_FOR_LENS[q.lens]} ${resendText}`;
    overrideLens = q.lens_block;
  }
  send(isConfirmFirst ? { lens: overrideLens, scope_paths: q.scope_paths, scope_all: all, tools: q.tools, doc_focus: q.doc_focus === true } : undefined, resendText);
}

// 質問例クリック → 入力欄に流し込む（自動送信せず、編集してから送れる）
function onExample(e, fitInput) {
  const ex = e.target.closest('[data-ex]'); if (!ex) return;
  $('input').value = EXAMPLES[Number(ex.dataset.ex)] || '';
  fitInput();
  $('input').focus();
  $('input').setSelectionRange(0, $('input').value.length);   // 置き換え対象を選択状態に
}

// 引用（該当箇所）カードの折りたたみ。
function onCites(e) {
  const h = e.target.closest('[data-cites]'); if (!h) return;
  const body = h.parentNode.querySelector('.cites-body');
  const open = !body.hidden;
  body.hidden = open; h.querySelector('.caret').textContent = open ? '▾' : '▴';
  h.setAttribute('aria-expanded', open ? 'false' : 'true');
}

// 回答フィードバック（👍/👎＋定型タグ/一言）。👍は即送信・👎はタグ/一言のポップを開閉する。
// 送信は所有会話のみ許可（サーバ側 403）＝共有された会話を開いている場合はエラー toast にする。
async function _sendFeedback(btn, rating, tags, comment, toast) {
  const wrap = btn.closest('.msg-feedback');
  const msg = btn.closest('.msg');
  const mid = msg && msg._messageId;
  if (!mid || !S.cid || !wrap) return;
  try {
    const fb = await Sherpa.api('POST', `/chat/${S.cid}/messages/${mid}/feedback`, { rating, tags, comment });
    wrap.querySelectorAll('.fbbtn').forEach((b) => b.classList.toggle('on', b.dataset.fb === fb.rating));
    wrap.querySelector('.fbpanel').hidden = true;
    wrap.querySelector('.fbthanks').hidden = false;
  } catch (err) {
    toast(err.message || 'フィードバックを送信できませんでした');
  }
}
function onFeedback(e, toast) {
  const fb = e.target.closest('[data-fb]');
  if (fb) {
    if (fb.dataset.fb === 'down') {
      const panel = fb.closest('.msg-feedback').querySelector('.fbpanel');
      panel.hidden = !panel.hidden;
      return;
    }
    _sendFeedback(fb, 'up', [], '', toast);
    return;
  }
  const send = e.target.closest('[data-fb-send]'); if (!send) return;
  const wrap = send.closest('.msg-feedback');
  const tags = [...wrap.querySelectorAll('.fbtags input:checked')].map((x) => x.value);
  const comment = wrap.querySelector('.fbcomment').value.trim().slice(0, 500);
  _sendFeedback(wrap.querySelector('[data-fb="down"]'), 'down', tags, comment, toast);
}

// 出典0件時の再検索案内: 案内ボタンを押すと該当設定を広げ、直前の質問（この回答の1つ手前の user 発言）をそのまま再送する（言葉から推定せず、利用者が選んで1回クリックで再検索）。
function onRetry(e) {
  const btn = e.target.closest('.retry-hint-btn');
  if (!btn || S.es || S.sending || !methodForSend()) return;
  const msg = btn.closest('.msg'); if (!msg) return;
  // 壊れた data-retry-action を `{}` へ黙って縮退させず、解析失敗はここで例外にして止める。
  const action = JSON.parse(btn.dataset.retryAction);
  // Codex タイムアウト継続（続きを調べる注記のボタン）: scope 等は変えず固定文言をそのまま送るだけ（resume はサーバ側の codex_session_id 継続に委ねる）。
  if (btn.dataset.retryKind === 'resume') {
    // action.message が無い/非文字列の壊れた data-retry-action を汎用（scope 拡大）経路へフォールスルーさせない（誤って「範囲を全体に広げて再送」と解釈されるため）。
    if (typeof action.message !== 'string') {
      throw new Error(`resume retry hint の action.message が文字列ではありません: ${JSON.stringify(action)}`);
    }
    send(undefined, action.message);
    return;
  }
  let prev = msg.previousElementSibling;
  while (prev && !prev.classList.contains('user')) prev = prev.previousElementSibling;
  const bubble = prev && prev.querySelector('.bubble-user');
  if (!bubble) return;
  // まず元回答（msg._answer.scope）の設定を基準にし、選択された1軸だけを広げて送信する。
  const origScope = (msg._answer && msg._answer.scope) || {};
  // 3 値にする前に保存されたボタンは `{"scope_paths": []}`（空＝全体）だった＝kind が scope で空の配列なら全体へ広げる。
  const widen = action.scope_all === true
    || (btn.dataset.retryKind === 'scope' && Array.isArray(action.scope_paths) && action.scope_paths.length === 0);   // 「範囲を全体に広げる」
  const scopeAll = widen || (!Object.prototype.hasOwnProperty.call(action, 'scope_paths') && origScope.source === 'all');
  const scopePaths = widen ? [] : (Object.prototype.hasOwnProperty.call(action, 'scope_paths')
    ? (action.scope_paths || []) : (origScope.scope_paths || []));
  const depthProfile = origScope.depth_profile || 'standard';
  // 検索経路トグルの軸（action.tools）も同型で反映する（欠落=元回答の値・無ければ全ON）。
  const tools = Object.prototype.hasOwnProperty.call(action, 'tools')
    ? action.tools : (origScope.tools || { grep: true, fulltext: true, graph: true });
  if (!scopeReady(scopeAll || scopePaths.length)) return;
  S.scopeAll = scopeAll;
  S.scope = scopePaths.slice();
  if (S.scopeTree) renderScopePanel(S.scopeTree);
  setScopeLabel(scopeChipLabel());   // 既存 setter（scope.js）を再利用
  send({ depth_profile: depthProfile, tools }, bubble.textContent);
}

export function bindMessageActions(toast, fitInput) {
  const messages = $('messages');
  messages.addEventListener('click', onMessageLink);
  messages.addEventListener('keydown', onToggleKey);
  messages.addEventListener('click', (e) => {
    if (currentExtension() && e.target.closest('[data-ask-submit], .retry-hint-btn')) {
      toast('追加機能を選択中です。質問欄から送信してください。');
      return;
    }
    onQuestionSubmit(e, toast);
    onRetry(e);
  });
  messages.addEventListener('click', (e) => onExample(e, fitInput));
  messages.addEventListener('click', onCites);
  messages.addEventListener('click', (e) => onFeedback(e, toast));
}
