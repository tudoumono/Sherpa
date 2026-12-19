'use strict';

import { S } from './state.js';
import { TraceTreeV2, _renderDetail } from './trace-tree.js';

const $ = Sherpa.$, fmtDateTime = Sherpa.fmtDateTime;

// ===== 思考の流れ（右ペイン） =====
// 右ペイン見出しの状態表示を更新する（render.js からも呼ぶ）。
export function setRt(text, live) {
  const rt = $('rt'); rt.classList.toggle('live', !!live);
  rt.lastChild.textContent = text;
}
// 右ペインを初期状態に戻す（会話切替でも呼ぶ。終了理由は出さずティックだけ止める）。
export function resetFlow() {
  _stopThinkingTicker();
  if (S.liveTraceTree) { S.liveTraceTree.destroy(); S.liveTraceTree = null; }
  $('flow').innerHTML = '<div class="hint">質問すると、考えた流れがここに流れます。</div>';
  S.nodes = {}; S.liveTurnId = null; S.turnSeq = 0;
  setRt('待機中', false);
}
// exceptEl 以外の過去ターンを全て閉じる（単一展開）。chat.js の data-showtrace ハンドラからも呼ぶ。
export function _closeOtherTurns(exceptEl) {
  $('flow').querySelectorAll('details.fturn[open]').forEach((d) => { if (d !== exceptEl) d.open = false; });
}
// 新ターン（ライブ）を右ペインの末尾に積む。開いている過去ターンは畳み、プレースホルダがあれば消す。
export function startFlow(question) {
  const flow = $('flow');
  _closeOtherTurns(null);
  const hint = flow.querySelector(':scope > .hint'); if (hint) hint.remove();
  const id = `fturn-${S.turnSeq++}`;
  const det = document.createElement('details');
  det.className = 'fturn'; det.id = id; det.open = true;
  det.innerHTML = '<summary class="fturn-head"><span class="fturn-q"></span><span class="fturn-time"></span></summary>'
    + '<div class="fturn-body"></div>';
  det.querySelector('.fturn-q').textContent = (question || '').slice(0, 40);
  det.querySelector('.fturn-time').textContent = fmtDateTime(new Date().toISOString());
  flow.appendChild(det);
  S.nodes = {}; S.liveTurnId = id;
  setRt('リアルタイム', true);
}
// 経過時間の表示形式（1.2s）
function _fmtElapsed(ms) { return (ms / 1000).toFixed(1) + 's'; }
// 思考/ツールのノードを id で追加・更新する（v1 の描画）。
export function onNode(e) {
  let el = S.nodes[e.id];
  if (!el) {
    el = document.createElement('div');
    el.className = 'fstep' + (e.kind === 'tool' ? ' tool' : '');
    el.innerHTML = '<div class="fnode"></div><div class="fbody">'
      + '<div class="fhead"><div class="flabel"></div><span class="ftime" hidden></span></div>'
      + '<div class="fdetail"></div></div>';
    el._details = [];                      // detail 履歴（変化時のみ蓄積）
    el._t0 = performance.now();            // 初回受信時刻
    // ライブ中のターン要素（.fturn-body）に追記する（無ければ #flow 直下）
    const liveBody = S.liveTurnId && document.getElementById(S.liveTurnId)
      ? document.getElementById(S.liveTurnId).querySelector('.fturn-body') : null;
    (liveBody || $('flow')).appendChild(el); S.nodes[e.id] = el;
  }
  el.classList.remove('active', 'done'); el.classList.add(e.status);
  el.querySelector('.flabel').textContent = e.label;
  _renderDetail(el.querySelector('.fdetail'), e);
  el.querySelector('.fnode').textContent = e.status === 'done' ? '✓' : '';
  // detail が変わったら履歴として蓄積する（直近は .fdetail・過去分は隠し領域）
  const d = e.detail || '';
  if (d && d !== el._details[el._details.length - 1]) el._details.push(d);
  if (el._details.length >= 2) {                        // 2件以上で履歴ボタンを出す
    let hb = el.querySelector('.fhist');
    let list = el.querySelector('.fhist-list');
    if (!hb) {
      hb = document.createElement('button');
      hb.className = 'fhist'; hb.type = 'button'; hb.setAttribute('aria-expanded', 'false');
      hb.innerHTML = '<span class="fhtxt"></span> <span class="caret" aria-hidden="true">▾</span>';
      list = document.createElement('div'); list.className = 'fhist-list';
      const body = el.querySelector('.fbody'); body.appendChild(hb); body.appendChild(list);
    }
    hb.querySelector('.fhtxt').textContent = `履歴 ${el._details.length}`;
    list.textContent = '';
    el._details.slice(0, -1).forEach((t) => {
      const it = document.createElement('div'); it.className = 'fhist-item'; it.textContent = t;
      list.appendChild(it);
    });
  }
  // done になった初回だけ経過時間（300ms 以上）を右肩に出す
  if (e.status === 'done' && !el._timed) {
    el._timed = true;
    const ms = performance.now() - el._t0;
    if (ms >= 300) {
      const t = el.querySelector('.ftime'); t.textContent = _fmtElapsed(ms); t.hidden = false;
    }
  }
  $('flow').scrollTop = $('flow').scrollHeight;
}
// ===== trace_version=2 のライブ階層描画 =====
// ストリーム先頭の trace_meta で v2 と分かったときだけ S.liveTraceTree を張る（v1 のターンでは生成しない）。
function _liveBodyEl() {
  const liveBody = S.liveTurnId && document.getElementById(S.liveTurnId)
    ? document.getElementById(S.liveTurnId).querySelector('.fturn-body') : null;
  return liveBody || $('flow');
}
export function onTraceMeta(e) {
  if (S.liveTraceTree) { S.liveTraceTree.destroy(); S.liveTraceTree = null; }
  // タブが非表示のときは live:false で生成する（ティックだけ止め、ノードは描画する）
  if (e.trace_version === 2) {
    const hidden = typeof document !== 'undefined' && document.hidden;
    S.liveTraceTree = new TraceTreeV2(_liveBodyEl(), { live: !hidden, startedAtMs: S.turnStartedAtMs });
  }
}
// ターン終端（answer/stopped/error/question）で必ず呼ぶ（呼ばないとティックの setInterval が残る）。
// stopInfo は render.js の deriveTraceStopReason/stopReasonInfo が組む {text, interrupted}（null＝終了理由を出さず畳むだけ）。
// 戻り値は finalize したツリー（張られていなければ null）。停止 POST 結果待ちの onerror が後で終了理由を訂正するのに使う。
export function _finalizeLiveTraceTree(stopInfo) {
  if (!S.liveTraceTree) return null;
  const tree = S.liveTraceTree;
  tree.finalize(stopInfo || null);
  S.liveTraceTree = null;
  return tree;
}
// 待ち時間の「AI が考えています（N秒）」表示を1秒ごとに更新する（v1/v2 共通）。
// thinking 要素が DOM から外れたら自己停止し、ターン終端の各経路でも明示的に止める（同時に動くのは1本）。
// history.js の resumeRunningTurn（再購読）からも使う。
let _thinkingTickerStop = null;
export function startThinkingTicker(thinkingEl) {
  if (_thinkingTickerStop) _thinkingTickerStop();
  const startedAt = S.turnStartedAtMs || Date.now();
  const timer = setInterval(() => {
    if (!thinkingEl.isConnected) { stop(); return; }
    const span = thinkingEl.querySelector('.thinking span:last-child');
    if (!span) { stop(); return; }
    const secs = Math.round((Date.now() - startedAt) / 1000);
    span.textContent = secs >= 2 ? `AI が考えています（${secs}秒）` : '回答を準備しています...';
  }, 1000);
  function stop() { clearInterval(timer); if (_thinkingTickerStop === stop) _thinkingTickerStop = null; }
  _thinkingTickerStop = stop;
}
export function _stopThinkingTicker() { if (_thinkingTickerStop) _thinkingTickerStop(); }
// タブが非表示になったらティックを止める（再表示時の自動再開はしない）。
if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) return;
    _stopThinkingTicker();
    if (S.liveTraceTree) S.liveTraceTree.destroy();
  });
}
