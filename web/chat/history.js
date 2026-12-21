// 会話履歴の一覧組み立て、会話の開く・新規・名前変更・ピン止め・削除、実行中ターンの再購読を担う。
// 設計: docs/design/chat.md「会話の保存と継続」
// stream.js・scope.js・render.js・chat.js とは関数宣言の hoist を前提に相互 import する（実行時に呼ぶ限り安全）。
'use strict';

import { S } from './state.js';
import {
  welcome, appendUser, appendAssistantRaw, appendAnswer, renderTurnStack,
} from './render.js';
import {
  setSendButtonStopping, startFlow, subscribeTurn, resetFlow, _questionAnswerState, appendRestoredQuestion,
  invalidateStopContext, startThinkingTicker,
} from './stream.js';
import { resetScope, applyConversationScope, applyRunningTurnScope } from './scope.js';
import { resetInquiryForNewConversation, applyInquiryOpenDefault } from './inquiry.js';
import { toast, updateShareButtonState } from '../chat.js';

const $ = Sherpa.$, esc = Sherpa.esc, fmtDateTime = Sherpa.fmtDateTime, getJSON = Sherpa.getJSON;

// ===== 会話履歴 =====

// 受領共有行の HTML（読み取り専用・pin/削除のみ・状態ラベル付き）
function _receivedConvHTML(c) {
  // id は data-* に入れるため整数に正規化する。
  const id = Number(c.id);
  const date = esc(fmtDateTime(c.received_at || c.updated_at));
  const status = c.share_status;              // active / expired / revoked / unavailable
  const inactive = status && status !== 'active';
  const statusLabel = status === 'expired' ? '期限切れ' : status === 'revoked' ? '共有取消' : inactive ? '利用不可' : '';
  const by = esc(c.shared_by_name || c.shared_by_user_id || '');
  const byText = by ? `${by}さんから` : '';
  // 期限まで 7 日以内の有効な共有だけ、いつまで読めるかを添える。
  const expMs = c.share_expires_at ? new Date(c.share_expires_at).getTime() : NaN;
  const expText = (status === 'active' && expMs - Date.now() <= 7 * 86400 * 1000)
    ? `この共有は ${esc(new Date(expMs).toLocaleDateString('sv-SE'))} まで閲覧できます` : '';
  return `<div class="conv${c.pinned ? ' pinned' : ''}${inactive ? ' conv-inactive' : ''}${id === S.cid ? ' on' : ''}" data-open="${id}" data-inactive="${inactive ? '1' : ''}">
     <button class="cmain" type="button" title="${esc(c.title || '会話')}" aria-label="${esc(c.title || '会話')}を開く">
       <span class="t">
         ${c.pinned ? '<span class="pin">📌</span>' : ''}
         <span class="badge-shared">共有</span><span class="badge-ro">🔒</span>${esc(c.title || '会話')}
         ${statusLabel ? `<span class="badge-status">${esc(statusLabel)}</span>` : ''}
       </span>
       <span class="d">${byText ? `<span class="shared-by">${byText}</span>・` : ''}${date}${expText ? `・${expText}` : ''}</span>
     </button>
     <button class="conv-more" type="button" data-conv-menu="${id}" aria-expanded="false"
       aria-controls="conv-actions-${id}" aria-label="${esc(c.title || '会話')}のその他の操作" title="その他の操作">
       <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden="true"><circle cx="5" cy="12" r="2" fill="currentColor"/><circle cx="12" cy="12" r="2" fill="currentColor"/><circle cx="19" cy="12" r="2" fill="currentColor"/></svg>
     </button>
     <div class="cacts" id="conv-actions-${id}" hidden role="group" aria-label="${esc(c.title || '会話')}の操作">
       <button class="cact" data-pin="${id}" data-pinned="${c.pinned ? '1' : '0'}" title="${c.pinned ? 'ピンを外す' : 'ピン止め'}">${c.pinned ? 'ピンを外す' : 'ピン止め'}</button>
       <button class="cact del" data-del="${id}" title="履歴から削除">履歴から削除</button>
     </div>
   </div>`;
}

// 所有会話行の HTML（全操作可・共有ボタン付き）
function _ownConvHTML(c) {
  // id は data-* に入れるため整数に正規化する。
  const id = Number(c.id);
  const date = esc(fmtDateTime(c.updated_at));
  // 引き継いだ会話は出所（共有元の名前・日時）を表示する。
  const f = c.forked_from;
  const forkedFromLine = f
    ? `<span class="d forked-from">出所: ${esc(f.name || f.user_id)}さんの共有（${esc(fmtDateTime(f.at))}）</span>` : '';
  return `<div class="conv${c.pinned ? ' pinned' : ''}${id === S.cid ? ' on' : ''}" data-open="${id}">
     <button class="cmain" type="button" title="${esc(c.title || '会話')}" aria-label="${esc(c.title || '会話')}を開く"><span class="t">${c.pinned ? '<span class="pin">📌</span>' : ''}${esc(c.title || '会話')}</span>
       <span class="d">${date}</span>${forkedFromLine}</button>
     <button class="conv-more" type="button" data-conv-menu="${id}" aria-expanded="false"
       aria-controls="conv-actions-${id}" aria-label="${esc(c.title || '会話')}のその他の操作" title="その他の操作">
       <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden="true"><circle cx="5" cy="12" r="2" fill="currentColor"/><circle cx="12" cy="12" r="2" fill="currentColor"/><circle cx="19" cy="12" r="2" fill="currentColor"/></svg>
     </button>
     <div class="cacts" id="conv-actions-${id}" hidden role="group" aria-label="${esc(c.title || '会話')}の操作">
       <button class="cact" data-rename="${id}" data-title="${esc(c.title || '')}" title="名前を変更">名前を変更</button>
       <button class="cact" data-pin="${id}" data-pinned="${c.pinned ? '1' : '0'}" title="${c.pinned ? 'ピンを外す' : 'ピン止め'}">${c.pinned ? 'ピンを外す' : 'ピン止め'}</button>
       <button class="cact" data-sharecid="${id}" data-title="${esc(c.title || '会話')}" title="この会話を共有">この会話を共有</button>
       <button class="cact del" data-del="${id}" title="この履歴を削除">履歴を削除</button>
     </div>
   </div>`;
}

// 会話一覧を取得して描く。取得が重なったときは後から始めた取得の結果だけを描く。
// 失敗時は今の一覧を残し、まだ何も描いていないときだけ読み込み失敗の案内を出す。
let _convListGen = 0, _convListShown = 0;
export async function loadConversations() {
  if (new URLSearchParams(location.search).has('candidate')) return;
  const myGen = ++_convListGen;
  let list = null;
  try { list = await getJSON('/conversations'); } catch (e) { /* 下で扱う */ }
  if (list === null) {
    if (_convListShown || $('convlist').querySelector('.conv')) return;
    $('convlist').innerHTML = '<div role="alert" style="color:var(--danger);font-size:var(--text-small);padding:6px">会話の一覧を読み込めませんでした。ページを再読み込みしてください。</div>';
    return;
  } else {
    if (myGen < _convListShown) return;
    _convListShown = myGen;
  }
  // origin で自分の会話と共有された会話に分ける
  const own = list.filter((c) => !c.origin || c.origin === 'own');
  const received = list.filter((c) => c.origin === 'received_share');

  let html = '';
  if (own.length || received.length) {
    if (own.length) {
      html += '<div class="conv-section-head">自分の会話</div>';
      html += own.map(_ownConvHTML).join('');
    }
    if (received.length) {
      html += '<div class="conv-section-head">共有された会話</div>';
      html += received.map(_receivedConvHTML).join('');
    }
  } else {
    html = '<div class="muted" style="font-size:var(--text-small);padding:6px">会話はまだありません</div>';
  }
  // 再描画後もフォーカスを同じ会話（無ければ近い行）へ戻す
  const focused = document.activeElement;
  const focusedRow = focused.closest('#convlist .conv');
  const rowIndex = focusedRow ? [...$('convlist').querySelectorAll('.conv')].indexOf(focusedRow) : -1;
  $('convlist').innerHTML = html;
  if (focusedRow) {
    const rows = [...$('convlist').querySelectorAll('.conv')];
    const row = rows.find((item) => item.dataset.open === focusedRow.dataset.open)
      || rows[Math.min(rowIndex, rows.length - 1)];
    const target = row ? row.querySelector(focused.classList.contains('cmain') ? '.cmain' : '.conv-more') : $('newbtn');
    target.focus();
  }
}

export async function deleteConversation(id) {                 // 確認してから削除（メッセージも消える）
  if (!confirm('このチャット履歴を削除します。元に戻せません。よろしいですか？')) return;
  let body = null;
  try { body = await Sherpa.api('DELETE', '/conversations/' + id); }
  catch (e) { toast(e.message); return; }
  if (id === S.cid) newConversation(); else loadConversations();
  if (body && body.sessions_removed === false) {
    alert('履歴は削除しましたが、続きの調査に使う作業データを消せませんでした。管理者に連絡してください。');
    return;
  }
  toast('履歴を削除しました');
}
export async function togglePin(id, pinned) {                  // ピン止め/解除
  try {
    await Sherpa.api('POST', '/conversations/' + id + '/pin', { pinned });
  } catch (e) { toast(e.message); return; }
  loadConversations();
}
export async function renameConversation(id, current) {        // 履歴タイトルの変更
  const title = prompt('チャットの名前を変更', current || '');
  if (title == null) return;                            // キャンセル
  const t = title.trim(); if (!t) return;
  try {
    await Sherpa.api('PATCH', '/conversations/' + id, { title: t });
  } catch (e) { toast(e.message); return; }
  if (id === S.cid) $('conv-title').textContent = t;
  loadConversations(); toast('名前を変更しました');
}

// 会話遷移の共通経路。購読を解除する（ターン自体はサーバ側で続く・停止は「■ 停止」だけ）。
function unsubscribeTurn() {
  // ① 保留中の停止・開始の遅延結果が遷移先の画面を上書きしないよう世代を進める
  invalidateStopContext();
  // ② 開始 POST 応答待ちの二重送信ガードを解除する（旧応答は世代照合で破棄される）
  S.sending = false;
  // ③ 送信 UI は S.es の有無に関わらず既定状態へ戻す
  setSendButtonStopping(false);
  $('messages').setAttribute('aria-busy', 'false');
  if (!S.es) return;
  S.es.close(); S.es = null;
}
// 開いている会話の番号をアドレス欄（?conv=）に出す。戻る履歴は積まない（replaceState）。
export function syncConvParam(cid) {
  try {
    const url = new URL(location.href);
    if (cid) url.searchParams.set('conv', String(cid)); else url.searchParams.delete('conv');
    if (url.href !== location.href) history.replaceState(history.state, '', url);
  } catch (_) { /* アドレス欄の更新は補助 */ }
}
let openGeneration = 0;
export function newConversation() {
  openGeneration++;
  S.openingConversation = false;
  unsubscribeTurn();
  S.cid = null; $('conv-title').textContent = '新しい会話';
  syncConvParam(null);
  resetScope();
  resetInquiryForNewConversation();   // 調べ方/資料中心を調べる・オフに戻す
  S.convHasPersonal = false; updateShareButtonState();
  updateForkButtonState(null);
  welcome(); resetFlow(); loadConversations();
}

// 「引き継いで質問」ボタンを、受領共有を開いた画面でだけ出す（無効・個人ブロックの共有は除く）。
// data は GET /conversations/{cid} の応答。対象外は null。
function updateForkButtonState(data) {
  const btn = $('forkbtn');
  if (!btn) return;
  const isReceivedShare = !!(data && data.conversation && data.conversation.origin === 'received_share');
  const blocked = data && (data.share_status === 'unavailable' || data.share_status === 'personal_blocked');
  if (isReceivedShare && !blocked) {
    btn.hidden = false;
    btn.dataset.wid = String(data.conversation.id);
  } else {
    btn.hidden = true;
    delete btn.dataset.wid;
  }
}

// 受領共有 wid を自分の会話として複製し、そのまま開く。
export async function forkConversation(wid) {
  let d;
  try {
    const r = await fetch(`/conversations/${wid}/fork`, { method: 'POST' });
    d = await r.json().catch(() => null);
    if (!r.ok || !d || !d.ok) { toast((d && d.detail) || '引き継ぎに失敗しました'); return; }
  } catch (e) { toast('通信エラーが発生しました'); return; }
  toast('会話を引き継ぎました');
  await openConversation(d.conversation_id);
}
export async function openConversation(cid) {
  // 取得が成功してから購読を解除する（失敗時は今の画面に留まる）
  const generation = ++openGeneration;
  S.openingConversation = true;
  let data;
  try {
    data = await getJSON(`/conversations/${cid}`);
  } catch (err) {
    if (generation !== openGeneration) return false;
    throw err;
  } finally {
    if (generation === openGeneration) S.openingConversation = false;
  }
  if (generation !== openGeneration) return false;
  unsubscribeTurn();
  S.cid = cid; $('conv-title').textContent = data.conversation.title || '会話';
  syncConvParam(cid);
  $('messages').innerHTML = '';
  // 個人コンテンツ参照済みフラグを反映
  S.convHasPersonal = !!(data.conversation && data.conversation.contains_personal_workspace);
  updateShareButtonState();
  updateForkButtonState(data);
  // 右ペインの積み上げ表示用に、user 発言ごとにターンを作り、直後の assistant 応答の trace を紐づける。
  const turns = [];   // [{question, time, trace}]（trace 無しは null＝「（記録なし）」）
  const qState = _questionAnswerState(data.messages);   // 確認カードの回答済み判定・操作可否
  data.messages.forEach((m, mi) => {
    if (m.role === 'user') {
      appendUser(m.content);
      if (m.id != null) $('messages').lastElementChild.dataset.questionId = m.id;
      turns.push({ question: m.content, time: m.created_at, trace: null });
      return;
    }
    // 保存された確認カードを再構築する（回答済みは disabled・未回答の最新だけ操作可）。question の無い clarify はプレースホルダ。
    let el;
    if (m.answer && m.answer.question) {
      const question = { ...m.answer.question, sourceWorld: m.answer.scope?.world || data.conversation.version };
      el = appendRestoredQuestion(question, qState.answered[mi], mi === qState.operableIdx);
    } else if (m.answer && m.answer.lens === 'clarify') {
      el = appendAssistantRaw('<div class="muted">（確認のやり取り）</div>');
    } else {
      el = appendAnswer(m.answer, m.id, m.trace, m.feedback);
    }
    let turn = turns[turns.length - 1];
    if (!turn) { turn = { question: null, time: null, trace: null }; turns.push(turn); }
    turn.time = m.created_at || turn.time;
    turn.trace = (m.trace && m.trace.length) ? m.trace : null;
    // trace_version は answer 側に付く（無ければ v1）
    turn.traceVersion = (m.answer && m.answer.trace_version === 2) ? 2 : 1;
    // 終了理由の導出に answer.data.evidence_packet が要るため answer も渡す
    turn.answer = m.answer;

  });
  applyConversationScope(data.messages);   // 最後の回答の範囲/調べ方/資料中心をヘッダ/選択に反映
  applyInquiryOpenDefault(data.messages.length === 0);
  $('messages').scrollTop = 0;
  resetFlow();
  // 積み上げ表示は受領共有（trace を返さない）では出さない
  const isReceivedShare = !!(data.conversation && data.conversation.origin === 'received_share');
  if (!isReceivedShare && turns.length) renderTurnStack(turns);
  loadConversations();
  if (!isReceivedShare) resumeRunningTurn(cid, turns, data.conversation.version);   // 実行中ターンがあれば再購読
  return true;
}

// 会話を開いたとき実行中ターンがあれば、末尾の質問をライブ状態にして cursor=0 から再購読する。
// 設計: docs/design/chat.md「停止と同時実行」
export async function resumeRunningTurn(cid, turns, world) {
  let running;
  try { running = await getJSON('/chat/turns/running'); } catch (e) { return; }
  // ① 応答待ちの間に別会話へ遷移していたら使わない
  if (S.cid !== cid) return;
  // ② 新しい送信の開始応答待ち中は割り込まない（再購読すると新しい送信の世代が壊れる）
  if (S.sending) return;
  const hit = (running.turns || []).find((t) => t.conversation_id === cid);
  if (!hit) return;
  // ③ 購読中の同じターンへは再開処理を重ねない（表示の二重化・ストリームの張り直しを防ぐ）
  if (S.es && S.turnId === hit.turn_id) return;
  // 別の turnId を購読済みなら上書きしない
  if (S.es && S.turnId && S.turnId !== hit.turn_id) return;
  if (Array.isArray(hit.scope_paths)) applyRunningTurnScope(hit.scope_paths, hit.scope_all === true);
  S.turnId = hit.turn_id;
  // 経過秒はサーバの started_at を起点にする
  S.turnStartedAtMs = Date.parse(hit.started_at) || Date.now();
  const lastTurn = turns[turns.length - 1];
  const question = (lastTurn && !lastTurn.trace) ? lastTurn.question : null;
  setSendButtonStopping(true);
  $('messages').setAttribute('aria-busy', 'true');
  const thinking = appendAssistantRaw('<div class="thinking loading-inline" role="status"><span class="spinner spinner-sm"></span><span>回答を作成しています...</span></div>');
  startThinkingTicker(thinking);
  startFlow(question || '');
  subscribeTurn(thinking, world);
}
