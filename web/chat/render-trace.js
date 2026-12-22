// チャットの描画のうち右ペインの思考の流れ（trace・ターンの積み上げ・終了理由）。
// 設計: docs/design/chat.md「1ターンの流れ」
'use strict';

import { S } from './state.js';
import { setRt } from './stream.js';
import { TraceTreeV2, _renderDetail, LOCALITY_LABEL, _normalizeLocality } from './trace-tree.js';

export { TraceTreeV2, _renderDetail };

const $ = Sherpa.$, esc = Sherpa.esc, fmtDateTime = Sherpa.fmtDateTime;

// 確定済み trace のステップ群を container に静的に描く（v1）。
function _renderTraceSteps(container, trace) {
  (trace || []).forEach((e) => {
    const el = document.createElement('div');
    el.className = 'fstep done' + (e.kind === 'tool' ? ' tool' : '');
    el.innerHTML = '<div class="fnode">✓</div><div class="fbody">'
      + '<div class="fhead"><div class="flabel"></div></div><div class="fdetail"></div></div>';
    el.querySelector('.flabel').textContent = e.label || '';
    _renderDetail(el.querySelector('.fdetail'), e);
    container.appendChild(el);
  });
}

// 検証バッジ: Evidence Packet の verification_method → 表示ラベル（Object.create(null) は継承プロパティの誤参照を避けるため）。
const VERIFICATION_BADGE_LABEL = Object.assign(Object.create(null), {
  span_verified: '機械検証済み（該当箇所一致）',
  exists_no_span: '機械検証済み（実在確認）',
  list_docs_verified: '機械検証済み（一覧確認）',
  graph_verified: '機械検証済み（グラフ）',
  graph_node_verified: '機械検証済み（グラフ）',
  span_unmatched: '要確認（該当箇所不一致）',
});
export function verificationBadgeHTML(method) {
  if (!method) return '';
  const label = VERIFICATION_BADGE_LABEL[method];
  // 未知の verification_method は「検証済み」と断定せず「検証方法不明」を出す
  if (!label) return ` <span class="verif-badge unknown">${esc('検証方法不明')}</span>`;
  const cls = method === 'span_unmatched' ? 'warn' : 'ok';
  return ` <span class="verif-badge ${cls}">${esc(label)}</span>`;
}
// doc ごとの verification_method を集める。source_path に加え、集計 Evidence の matched_doc_ids も見る。
export function _verificationMethodByDoc(evidencePacket) {
  const map = new Map();
  const list = (evidencePacket && Array.isArray(evidencePacket.evidence)) ? evidencePacket.evidence : [];
  for (const ev of list) {
    if (!ev) continue;
    const method = ev.verification_method || null;
    const used = !!ev.used;
    const setDoc = (doc) => {
      if (!doc || typeof doc !== 'string') return;
      if (!map.has(doc) || used) map.set(doc, method);   // used 側を優先
    };
    setDoc(ev.source_path);
    if (Array.isArray(ev.matched_doc_ids)) ev.matched_doc_ids.forEach(setDoc);
  }
  return map;
}

// 保存された回答の完了状態と終了理由を、思考の流れの表示に使う。
const STOP_REASON_UNKNOWN_TEXT = '終了理由を確認できませんでした';
// SSE 終端イベント種別（stream.js が判定・常に中断扱い）
const SSE_STOP_REASON_LABEL = { stopped: '停止操作', timeout: '期限', error: 'エラー' };
export function stopReasonInfo(category) {
  return { text: SSE_STOP_REASON_LABEL[category] || STOP_REASON_UNKNOWN_TEXT, interrupted: true };
}
// エラー文言（サーバ発行の「タイムアウト」文言）から終了種別を判定する。
export function stopReasonCategoryFromError(message) {
  return /タイムアウト/.test(message || '') ? 'timeout' : 'error';
}
// stop_reason の語彙 → 表示文言。表に無い値は「終了理由を確認できませんでした」（Object.create(null) は継承プロパティの誤参照を避けるため）。
const STOP_REASON_TOKEN_LABEL = Object.assign(Object.create(null), {
  no_tool_calls: '自然終了', evaluation_sufficient: '自然終了',
  // unknown は表に無い値と同じ文言を直書きする（語彙一致テストがキーをリテラルとして読むため）
  unknown: '終了理由を確認できませんでした',
  turns_exhausted: '調査の上限に到達', budget_exceeded: '調査の上限に到達',
  tools_per_turn_exceeded: '調べる操作の回数の上限に到達',
  evaluation_blocked: '根拠不足で中断', evidence_verification_failed: '根拠不足で中断',
  refusal: 'AI が回答を控えた',
  truncated: '出力上限で途中終了', content_filtered: '内容の制限で終了',
});
function _stopReasonText(raw) {
  if (!raw || typeof raw !== 'string') return STOP_REASON_UNKNOWN_TEXT;
  return STOP_REASON_TOKEN_LABEL[raw] || STOP_REASON_UNKNOWN_TEXT;
}
// 調査予算（ターン数・呼び出し予算・1応答あたりの操作回数）の到達で打ち切られた stop_reason。本文とは別に「途中までの結果」注記を出す対象。
export const BUDGET_EXHAUSTED_STOP_REASONS = new Set(['turns_exhausted', 'budget_exceeded', 'tools_per_turn_exceeded']);
export const BUDGET_NOTE_TEXT = '調査の上限に達したため、途中までの結果で答えています。'
  + '範囲（フォルダ）を絞るか、もう一度「続きを調べて」と送ると続きから調べられます。';
export function deriveTraceStopReason(answer) {
  // clarify（確認カード）は終了理由の対象外
  if (!answer || answer.lens === 'clarify') return null;
  const { completion, stop_kind: kind, agentic_failure: failure } = answer;
  const raw = answer.data?.evidence_packet?.stop_reason;
  if (completion === 'stopped' || kind === 'stopped_by_user') return stopReasonInfo('stopped');
  if (kind === 'timeout' || failure === 'timeout') return stopReasonInfo('timeout');
  if (kind === 'transport_error' || failure === 'transport_error') return { text: '通信エラー', interrupted: true };
  if (kind === 'codex_silent') return { text: 'AI から回答がありませんでした', interrupted: true };
  if (kind === 'budget') return { text: _stopReasonText(BUDGET_EXHAUSTED_STOP_REASONS.has(raw) ? raw : 'budget_exceeded'), interrupted: true };
  if (completion === 'failed' || failure === 'error') return stopReasonInfo('error');
  if (kind === 'no_evidence' || failure === 'insufficient') return { text: '根拠不足で中断', interrupted: true };
  if (completion === 'partial' || kind === 'codex_partial') return { text: '途中までの回答', interrupted: true };
  if (!raw && !failure && !answer.busy && (kind === 'completed' || (!kind && completion === 'complete'))) {
    return { text: '回答を完了しました', interrupted: false };
  }
  return { text: _stopReasonText(raw), interrupted: false };
}
// 履歴復元（静的）。ライブと同じ addOrUpdate で流し込み、終了理由も併記する。
function _renderTraceStepsV2(container, trace, answer) {
  const tree = new TraceTreeV2(container, { live: false });
  (trace || []).forEach((e) => tree.addOrUpdate(e));
  tree.finalize(deriveTraceStopReason(answer));
}

// 「実行の分担」サマリ。ローカル/社内サーバ/クラウド AI のどれが何回担当したかを trace（v2）と answer.usage から集計する。
// 配置はサーバの is_local をそのまま使う。answer.usage が無いときは「回答の合成」を「担当不明」として数える。
export function _computeProviderSummary(trace, answer) {
  const buckets = new Map();
  const bump = (provider, model, locality, opLabel) => {
    const key = (provider || '?') + '|' + (model || '') + '|' + String(locality);
    let b = buckets.get(key);
    if (!b) { b = { provider, model, locality: _normalizeLocality(locality), counts: new Map() }; buckets.set(key, b); }
    b.counts.set(opLabel, (b.counts.get(opLabel) || 0) + 1);
  };
  (Array.isArray(trace) ? trace : []).forEach((e) => {
    if (!e || e.type !== 'node') return;
    // agent_completed は完了通知であり新しい作業ではないので数えない
    if (e.event_type === 'agent_completed') return;
    const m = e.metrics;
    if (!m || !m.provider) return;
    let label = 'その他の処理';
    if (e.kind === 'tool') label = '資料の読み込み';
    else if (e.event_type === 'evaluation_completed') label = '調査状況の評価';
    else if (e.event_type === 'evidence_committed') label = '根拠の確定';
    bump(m.provider, m.model, m.is_local, label);
  });
  if (answer) {
    if (answer.usage && answer.usage.provider) bump(answer.usage.provider, answer.usage.model, answer.usage.is_local, '回答の合成');
    else bump(null, null, null, '回答の合成');   // usage 欠落＝担当不明
  }
  if (!buckets.size) return null;
  return [...buckets.values()];
}
function _summaryWhoLabel(b) {
  const who = LOCALITY_LABEL[b.locality];
  return who ? `${who} AI${b.model ? `（${esc(b.model)}）` : ''}` : '担当不明';
}
export function _providerSummaryHTML(summary) {
  if (!summary) return '';
  // 「すべて…」にまとめるのは、担当が確定した単一バケットのときだけ
  if (summary.length === 1 && LOCALITY_LABEL[summary[0].locality]) {
    return `<div class="provider-summary muted">🧭 すべて${LOCALITY_LABEL[summary[0].locality]} AI が担当しました</div>`;
  }
  const parts = summary.map((b) => {
    const ops = [...b.counts.entries()].map(([k, n]) => `${esc(k)} ${n} 回`).join('・');
    return `${_summaryWhoLabel(b)}が${ops}を担当`;
  });
  return `<div class="provider-summary muted">🧭 ${parts.join('／')}</div>`;
}

// 1ターン分の見出し（質問文40字＋時刻）と、trace があれば折りたたみ本体を作る。trace が無いターンは「（記録なし）」の見出しだけにする。
function _buildTurnEl(turn, id, isLatest) {
  const qtext = (turn.question || '').slice(0, 40);
  const time = fmtDateTime(turn.time || '');
  if (!turn.trace) {
    const div = document.createElement('div');
    div.className = 'fturn fturn-empty'; div.id = id;
    div.innerHTML = '<div class="fturn-head"><span class="fturn-q"></span><span class="fturn-time"></span>'
      + '<span class="fturn-note">（記録なし）</span></div>';
    div.querySelector('.fturn-q').textContent = qtext;
    div.querySelector('.fturn-time').textContent = time;
    return div;
  }
  const det = document.createElement('details');
  det.className = 'fturn'; det.id = id;
  if (isLatest) det.open = true;
  det.innerHTML = '<summary class="fturn-head"><span class="fturn-q"></span><span class="fturn-time"></span></summary>'
    + '<div class="fturn-body"></div>';
  det.querySelector('.fturn-q').textContent = qtext;
  det.querySelector('.fturn-time').textContent = time;
  if (turn.traceVersion === 2) _renderTraceStepsV2(det.querySelector('.fturn-body'), turn.trace, turn.answer);
  else _renderTraceSteps(det.querySelector('.fturn-body'), turn.trace);
  return det;
}
// 会話ロード時、右ペインへ全ターンを時系列で積み上げる（最新だけ展開）。
export function renderTurnStack(turns) {
  const flow = $('flow'); flow.innerHTML = ''; S.nodes = {};
  turns.forEach((t, i) => flow.appendChild(_buildTurnEl(t, `fturn-${i}`, i === turns.length - 1)));
  S.turnSeq = turns.length; S.liveTurnId = null;
  setRt('過去の記録', false);
}
// 確認カード（ask_user の質問）の HTML。
export function questionHTML(q) {
  const mode = q.mode === 'multiple' ? 'checkbox' : 'radio';
  const name = 'ask-' + String(q.interaction_id || Date.now()).replace(/[^A-Za-z0-9_-]/g, '');
  const opts = (q.options || []).map((o, i) => {
    const id = `${name}-${i}`;
    return `<label class="askopt" for="${esc(id)}">`
      + `<input id="${esc(id)}" type="${mode}" name="${name}" value="${esc(o.id || o.label || i)}" data-qopt data-label="${esc(o.label || '')}">`
      + `<span><b>${esc(o.label || '')}</b>${o.description ? `<small>${esc(o.description)}</small>` : ''}</span></label>`;
  }).join('');
  const discarded = Number.isInteger(q.discarded_files) && q.discarded_files > 0
    ? `<div class="muted" style="font-size:var(--text-small)">確認の前に AI が作ったファイル ${q.discarded_files} 件は、資料の作成の依頼ではないため保存していません。</div>` : '';
  return `<div class="askcard"><div class="askeyebrow">確認が必要です</div><div class="askprompt">${esc(q.prompt || '確認したいことがあります。')}</div>${discarded}`
    + `<div class="askopts">${opts}</div>`
    + (q.allow_free_text ? '<textarea class="askfree" data-qfree rows="2" placeholder="補足があれば入力"></textarea>' : '')
    + '<div class="askactions"><button class="btn-primary asksend" data-ask-submit>この内容で続ける</button></div></div>';
}
