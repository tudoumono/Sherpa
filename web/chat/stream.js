// チャット1ターンの実行表示。送信（開始 POST）・SSE 購読・右ペイン「思考の流れ」のライブ描画・停止・確認カードの復元を担う。
// 設計: docs/design/chat.md「1ターンの流れ」「停止と同時実行」
// history.js・render.js・chat.js とは関数宣言の hoist を前提に相互 import する（実行時に呼ぶ限り安全）。
'use strict';

import { S } from './state.js';
import {
  questionHTML, appendAssistantRaw, appendUser,
  ensureAnswerCard, finalizeAnswer, showAnswerText,
  deriveTraceStopReason, stopReasonInfo, stopReasonCategoryFromError,
} from './render.js';
import { validation } from './validation.js';
import { loadConversations, syncConvParam } from './history.js';
import { updateScopeHeader } from './scope.js';
import { setInquiryOpen, methodForSend, rejectMethod } from './inquiry.js';
import { normalizeLens, hasDocFocus } from './kinds.js';
import { currentExtension, extensionValues } from './extensions.js';
import { toast, updateShareButtonState, setUpdateWaiting } from '../chat.js';
import {
  setRt, startFlow, startThinkingTicker, onNode, onTraceMeta, _finalizeLiveTraceTree, _stopThinkingTicker,
} from './live-flow.js';

export { setRt, startFlow, startThinkingTicker, resetFlow, _closeOtherTurns } from './live-flow.js';

const $ = Sherpa.$, esc = Sherpa.esc, getJSON = Sherpa.getJSON;

function appendQuestion(q) {
  const el = appendAssistantRaw(questionHTML(q));
  if (q.extension_only) {
    el.querySelectorAll('input,textarea,button').forEach(control => { control.disabled = true; });
    const actions = el.querySelector('.askactions');
    actions.textContent = '同じ追加機能と条件を選び、質問欄から補足してください。';
    return el;
  }
  el._question = q;
  return el;
}
// 履歴に保存された確認カード（answer.question）の復元。
// 回答済み判定は「以降の user メッセージに同じ『確認ID: {interaction_id}』が含まれるか」。未回答の最後の1件だけ操作可能にする。
function _extractSelection(content) {   // 回答メッセージの整形文から選択/補足を取り出す
  const lines = String(content || '').split('\n');
  const val = (prefix) => { const l = lines.find((x) => x.startsWith(prefix)); return l ? l.slice(prefix.length) : ''; };
  const pickStr = val('選択: ');
  return { picked: pickStr ? pickStr.split('、') : [], free: val('補足: ') };
}
// 保存メッセージ列から、確認カードごとの回答済み選択と操作可能なカードの index を求める。
export function _questionAnswerState(messages) {
  const answered = {};        // msgIndex -> {picked:[], free:''}（回答済みのみ）
  const unanswered = [];      // 未回答の question メッセージ index（昇順）
  for (let i = 0; i < messages.length; i++) {
    const q = messages[i].role !== 'user' && messages[i].answer && messages[i].answer.question;
    if (!q) continue;
    let ans = null;
    if (q.interaction_id) {
      const needle = `確認ID: ${q.interaction_id}`;
      for (let j = i + 1; j < messages.length; j++) {
        if (messages[j].role === 'user' && String(messages[j].content || '').includes(needle)) {
          ans = _extractSelection(messages[j].content); break;
        }
      }
    }
    if (ans) answered[i] = ans; else unanswered.push(i);
  }
  return { answered, operableIdx: unanswered.length ? unanswered[unanswered.length - 1] : -1 };
}
// 保存済み確認カードを再構築する。operable（未回答の最新）以外は選択内容を反映して disabled にする。
export function appendRestoredQuestion(q, answeredSel, operable) {
  const el = appendQuestion(q);
  if (operable) return el;
  const card = el.querySelector('.askcard');
  if (card) card.classList.add('answered');
  if (answeredSel) {
    el.querySelectorAll('[data-qopt]').forEach((inp) => {
      if (answeredSel.picked.includes(inp.dataset.label)) inp.checked = true;
    });
    const freeEl = el.querySelector('[data-qfree]');
    if (freeEl && answeredSel.free) freeEl.value = answeredSel.free;
    if (card) {
      const sel = [answeredSel.picked.join('、'), answeredSel.free].filter(Boolean).join(' / ');
      const note = document.createElement('div');
      note.className = 'askanswered muted';
      note.textContent = sel ? `回答済み: ${sel}` : '回答済み';
      card.appendChild(note);
    }
  }
  el.querySelectorAll('input,textarea,button').forEach((x) => { x.disabled = true; });
  return el;
}
function onQuestion(thinking, q) {
  turnConcluded = true;
  _stopThinkingTicker();
  _finalizeLiveTraceTree(null);   // 確認待ちは終了理由を出さない
  if (thinking && thinking.isConnected) thinking.remove();
  S.cid = q.conversation_id || S.cid;
  appendQuestion(q);
  setRt('確認待ち', false);
  setSendButtonStopping(false);
  $('messages').setAttribute('aria-busy', 'false');
  if (S.es) { S.es.close(); S.es = null; S.turnId = null; }
  loadConversations();
}
// ターンが異常終了したときの表示
function onTurnFailed(thinking, message) {
  turnConcluded = true;
  _stopThinkingTicker();
  _finalizeLiveTraceTree(stopReasonInfo(stopReasonCategoryFromError(message)));
  if (thinking && thinking.isConnected) thinking.remove();
  appendAssistantRaw(`<div class="stopped-note muted">（${esc(message || 'エラーが発生しました')}）</div>`);
  setRt('エラー', false);
  setSendButtonStopping(false);
  $('messages').setAttribute('aria-busy', 'false');
  if (S.es) { S.es.close(); S.es = null; }
  S.turnId = null;
  loadConversations();
}

// ===== 送信（背景実行）=====
// 停止フロー専用の状態（このファイル内で完結）。新しいターンの購読開始時にリセットし、持ち越さない。
//   turnGen: 開始 POST の発行・会話遷移（invalidateStopContext）のたびに進む世代。非同期処理は開始時の世代を捕捉し、await 後に進んでいたら何もしない。
//   turnConcluded: そのターンが終端イベント（stopped/error/answer/question）で決着済みか。決着後の停止 POST 応答は無視する。
//   stopState: null=停止要求なし／'pending'=停止 POST の結果待ち／'ok'=停止確認済み／'failed'=停止 POST 失敗。
//   stopOnerrorFired: 'pending' の間に onerror が先着したか。
//   pendingStopThinking: その時点の思考枠。停止 POST が失敗と分かったら文言を訂正する。
let turnGen = 0;
let turnConcluded = false;
let stopState = null;
let stopOnerrorFired = false;
let pendingStopThinking = null;
// pendingStopThinking の v2 版。暫定表示した TraceTreeV2 の終了理由を、停止 POST 失敗時に「接続エラー」へ訂正する。
let pendingStopTraceTree = null;
// 送信ボタンを「■ 停止」と「↑ 送信」で切り替える。
export function setSendButtonStopping(on) {
  const btn = $('send');
  btn.classList.toggle('stopping', !!on);
  btn.textContent = on ? '■' : '↑';
  btn.title = on ? '停止' : '送信';
  btn.disabled = !on && S.updateWaiting;
}
// 実行中なら停止、そうでなければ送信する。
export function sendOrStop() {
  if (S.es) { stopStream(); return; }
  send();
}
// 会話遷移時（history.js の unsubscribeTurn）に世代を進め、保留中の停止 POST の遅延応答を無効にする。
export function invalidateStopContext() {
  turnGen++;
}
// 今の世代。遅れて届いた結果がまだ画面の持ち主かを呼び出し元が確かめるのに使う。
export function currentTurnGen() {
  return turnGen;
}
// 実行中ターンの停止要求を送り、結果に応じて表示を戻す。
async function stopStream() {
  if (!S.es) return;
  const myGen = turnGen;
  stopState = 'pending'; stopOnerrorFired = false; pendingStopThinking = null; pendingStopTraceTree = null;
  const tid = S.turnId;
  $('send').disabled = true;
  let acknowledged = false;
  if (tid) {
    try {
      const r = await fetch(`/chat/turns/${encodeURIComponent(tid)}/stop`, { method: 'POST' });
      const d = await r.json().catch(() => ({}));
      acknowledged = r.ok && d.ok === true;
    } catch (e) { /* ネットワークエラー → 下のフォールバックへ */ }
  }
  // 世代が進んだ・決着済みなら結果は無関係＝共有状態に触れず何もしない
  if (turnGen !== myGen || turnConcluded) return;
  stopState = acknowledged ? 'ok' : 'failed';
  if (!acknowledged && stopOnerrorFired) {
    // 暫定表示した「停止しました」を、本物の接続断として訂正する
    setRt('接続エラー。もう一度お試しください。', false);
    if (pendingStopThinking && pendingStopThinking.isConnected) {
      const t = pendingStopThinking.querySelector('.thinking');
      if (t) t.textContent = '接続エラー。もう一度お試しください。';
    }
    if (pendingStopTraceTree) pendingStopTraceTree.correctStopReason(stopReasonInfo('error'));
  }
  pendingStopThinking = null;
  pendingStopTraceTree = null;
  if (acknowledged) { $('send').disabled = false; return; }   // サーバの stopped イベントを待つ
  if (stopOnerrorFired) return;   // onerror が UI を戻し済み
  // 停止を確認できていない＝処理は続いている可能性がある。購読と turn ID を残し、もう一度停止できる状態に戻す。
  stopState = null;
  setRt('停止を確認できませんでした。処理は続いている可能性があります。もう一度「停止」を押してください', true);
  $('send').disabled = false;
}
function onStopped(thinking) {
  turnConcluded = true;
  _stopThinkingTicker();
  _finalizeLiveTraceTree(stopReasonInfo('stopped'));
  if (thinking && thinking.isConnected) thinking.remove();
  // 逐次表示中だった回答カードはそのまま残す（部分表示は保存されない）
  appendAssistantRaw('<div class="stopped-note muted">（停止しました）</div>');
  setRt('停止しました', false);
  setSendButtonStopping(false);
  $('messages').setAttribute('aria-busy', 'false');
  if (S.es) { S.es.close(); S.es = null; }
  S.turnId = null;
  loadConversations();
}
// ターンの SSE（GET /chat/turns/{id}/stream）を cursor=0 から購読し、イベントごとに表示を更新する。新規送信・再購読の両方から呼ぶ。
export function subscribeTurn(thinking, sourceWorld = $('version').value) {
  // 既存の購読があれば閉じてから作る
  if (S.es) { S.es.close(); S.es = null; }
  // send() を経由しない呼び出し元（resumeRunningTurn）のためにここでも世代を進める
  turnGen++;
  stopState = null; stopOnerrorFired = false; pendingStopThinking = null; pendingStopTraceTree = null; turnConcluded = false;
  S.es = new EventSource(`/chat/turns/${encodeURIComponent(S.turnId)}/stream?cursor=0`);
  S.es.onmessage = (ev) => {
    const e = JSON.parse(ev.data);
    if (e.type === 'trace_meta') { onTraceMeta(e); return; }   // 先頭の1件で v1/v2 を判定する
    if (e.type === 'node') { if (S.liveTraceTree) S.liveTraceTree.addOrUpdate(e); else onNode(e); return; }
    if (e.type === 'question') { onQuestion(thinking, { ...e, sourceWorld }); return; }
    if (e.type === 'stopped') { onStopped(thinking); return; }
    if (e.type === 'error') { onTurnFailed(thinking, e.message); return; }
    if (e.type === 'answer_delta') { ensureAnswerCard(thinking); showAnswerText(e.text); return; }
    if (e.type === 'answer') {
      turnConcluded = true;
      S.cid = e.conversation_id;
      // trace があれば、ライブ中のターン要素への再展開ボタンを回答カードに添える
      const turnId = (e.message.trace && e.message.trace.length) ? S.liveTurnId : null;
      // v2 のときだけ終了理由を明示して階層ツリーを畳む
      _stopThinkingTicker();
      _finalizeLiveTraceTree(e.message.answer.trace_version === 2
        ? deriveTraceStopReason(e.message.answer) : null);
      finalizeAnswer(thinking, e.message.answer, turnId, e.message.id, e.message.trace);
      updateScopeHeader(e.message.answer.scope);   // 実際に使われた範囲をヘッダに反映
      // 個人コンテンツを含む会話は共有不可にする
      if (e.message.answer && (e.message.answer.personal_sources || e.message.answer.codex_wrote_files)) {
        S.convHasPersonal = true; updateShareButtonState();
      }
      const completion = e.message.answer.completion;
      setRt(completion === 'stopped' ? '停止しました' : completion === 'partial' ? '途中までの回答'
        : completion === 'failed' || e.message.answer.agentic_failure === 'error' ? 'エラー' : '完了', false);
      S.es.close(); S.es = null; S.turnId = null;
      setSendButtonStopping(false); $('messages').setAttribute('aria-busy', 'false'); loadConversations();
    }
  };
  S.es.onerror = () => {
    // 停止 POST 成功済み（'ok'）なら停止、結果待ち（'pending'）なら暫定で停止表示（stopStream が必要なら訂正する）。
    // 停止要求なし／失敗済みは本物の接続断として扱う。
    const treatAsStopped = stopState === 'ok' || stopState === 'pending';
    const wasPending = stopState === 'pending';
    if (wasPending) { stopOnerrorFired = true; pendingStopThinking = thinking; } else { turnConcluded = true; }
    _stopThinkingTicker();
    const tree = _finalizeLiveTraceTree(stopReasonInfo(treatAsStopped ? 'stopped' : 'error'));
    if (wasPending) pendingStopTraceTree = tree;
    const lostTurnId = S.turnId, lostAnsEl = S.ansEl;
    setRt(treatAsStopped ? '停止しました' : '待機中', false); S.es.close(); S.es = null; S.turnId = null;
    setSendButtonStopping(false); $('messages').setAttribute('aria-busy', 'false');
    if (treatAsStopped) {
      const t = thinking.isConnected && thinking.querySelector('.thinking');
      if (t) t.textContent = '（停止しました）';
    } else {
      showDisconnectNote(thinking, lostAnsEl, lostTurnId);
    }
  };
}
// 購読が切れたとき、回答がサーバーで続いているかを 1 回だけ見て文を選ぶ。
async function showDisconnectNote(thinking, ansEl, turnId) {
  let msg = '接続エラー。もう一度お試しください。';
  try {
    const running = await getJSON('/chat/turns/running');
    if ((running.turns || []).some((t) => t.turn_id === turnId)) {
      msg = '接続が切れました。回答は続いています。会話を開き直すと続きが見られます。';
    }
  } catch (_) { /* 確認できなければ今の文のまま */ }
  const t = thinking.isConnected && thinking.querySelector('.thinking');
  if (t) { t.textContent = msg; return; }
  if (ansEl && ansEl.isConnected) {
    const note = document.createElement('div');
    note.className = 'muted';
    note.textContent = msg;
    ansEl.appendChild(note);
  }
}
export function scopeReady(shared) {
  if (S.openingConversation || (shared && !$('version').value)) {
    toast(S.openingConversation ? '会話の読み込みが終わってから送信してください。' : '共有資料の範囲を確認してから送信してください。');
    return false;
  }
  return true;
}

// 入力欄の質問を送信する（POST /chat/turns → SSE 購読）。
// override（省略可）: {lens, scope_paths, depth_profile, tools, doc_focus} の指定キーだけ、この1回の送信でブロックの設定の代わりに使う（確認カードの回答再送用）。
export async function send(override, resendText, defaultMessage = '') {
  // S.es（ストリーミング中）と S.sending（開始 POST 応答待ち）の両方で二重送信を防ぐ
  if (S.updateWaiting || S.es || S.sending) return;
  const ov0 = override || {};
  const sendAll = Object.prototype.hasOwnProperty.call(ov0, 'scope_all') ? ov0.scope_all === true : S.scopeAll;
  const sendPaths = Object.prototype.hasOwnProperty.call(ov0, 'scope_paths') ? (ov0.scope_paths || []) : S.scope;
  if (!validation && !scopeReady(sendAll || sendPaths.length)) return;
  const extra = currentExtension();
  if (extra && (validation || resendText != null || override)) {
    toast('追加機能を選択中です。質問欄から送信してください。');
    return;
  }
  if (extra && (S.personal || (!S.scopeAll && !S.scope.length))) {
    toast('個人ファイルをオフにして、共有資料を選んでください。');
    return;
  }
  const draft = $('input').value;
  const message = (resendText ?? draft).trim() || (extra && defaultMessage);
  if (!message) return;
  if (validation && !validation.ready) return;
  const method = methodForSend();
  if (!method) return;
  S.sending = true;
  S.turnStartedAtMs = Date.now();
  if (resendText == null) {
    $('input').value = '';
    $('input').style.height = '';
  }
  const w = $('messages').querySelector('.welcome-msg'); if (w) w.remove();
  appendUser(message);
  S.ansEl = null; S.ansHead = null;
  setSendButtonStopping(true);
  $('send').disabled = true;
  $('messages').setAttribute('aria-busy', 'true');
  const thinking = appendAssistantRaw('<div class="thinking">' + Sherpa.progressHTML({label:'回答を準備しています...'}) + '</div>');
  startThinkingTicker(thinking);
  startFlow(message);
  const body = { message, world: $('version').value || undefined, personal: !!S.personal };
  if (S.cid) body.conversation_id = S.cid;
  // Web 検索は true のときだけ載せる
  if (S.webSearch && !$('websearchtoggle').hidden && (sendAll || sendPaths.length)) body.web_search = true;
  if (sendAll || sendPaths.length) {
    if (sendAll) body.scope_all = true; else body.scope_paths = sendPaths;
    body.lens = normalizeLens(ov0.lens ?? S.lens);
    if (hasDocFocus(body.lens) && ov0.doc_focus) body.doc_focus = true;
    if (ov0.depth_profile && ov0.depth_profile !== 'standard') body.depth_profile = ov0.depth_profile;
    // 守ること: 使わない指定だけを送る（「使う」と明示すると、落ちている検索があるときに受付で断られる）
    const off = Object.entries(ov0.tools || {}).filter(([, on]) => on === false);
    if (off.length) body.tools = Object.fromEntries(off);
  }
  if (S.personal && !sendAll && !sendPaths.length) body.lens = normalizeLens(ov0.lens ?? S.lens);
  if (validation) {
    delete body.conversation_id;
    delete body.scope_paths;
    Object.assign(body, { candidate: validation.id, world: validation.world,
      scope_all: true, personal: false, web_search: false, lens: 'investigate' });
  }
  if (extra) {
    body.lens = extra.base;
    body.extension = extensionValues();
  }
  if (method.id) body.method_id = method.id;
  // 開始 POST の前に世代を進めて捕捉する（await 後に世代が進んでいたら何もしない。ターンは続行し resumeRunningTurn が拾う）
  turnGen++;
  const myGen = turnGen;
  let started;
  try {
    // timeoutMs 必須（省略すると無期限待ちで S.sending が解除されず送信不能になる）
    started = await Sherpa.api('POST', '/chat/turns', body, { timeoutMs: 30000 });
  } catch (e) {
    // 世代照合は S.sending の解除より先に行う（世代不一致なら後続のターンの共有状態に触れない）
    if (turnGen !== myGen) return;
    S.sending = false;
    if (e?.status === 503 && e.body?.detail === '更新待機中のため、新しい依頼の受付を停止しています。') {
      setUpdateWaiting(true);
      if (resendText == null && !$('input').value) {
        $('input').value = draft;
        $('input').dispatchEvent(new Event('input'));
      }
    }
    if (extra && !$('input').value && currentExtension() === extra) $('input').value = message;
    if (!extra && method.id && [403, 409, 422].includes(e?.status)) {
      rejectMethod();
      if (resendText == null && !$('input').value) $('input').value = message;
    }
    setRt('待機中', false); setSendButtonStopping(false); $('messages').setAttribute('aria-busy', 'false');
    if (thinking.isConnected) {
      const t = thinking.querySelector('.thinking');
      if (t) t.textContent = (e && e.message) || '送信に失敗しました。もう一度お試しください。';
    }
    return;
  }
  // ここでも世代照合を先に行う
  if (turnGen !== myGen) return;
  S.sending = false;
  $('send').disabled = false;
  // 受理されたら調べ方ブロックを畳む
  setInquiryOpen(false);
  S.cid = started.conversation_id;
  if (!validation) syncConvParam(S.cid);
  S.turnId = started.turn_id;
  subscribeTurn(thinking, body.world);
  loadConversations();
}
