'use strict';

const { esc } = Sherpa;

// ツール detail の「」内のクエリをチップに分けて描く（「」が無ければ素のテキスト）。
export function _renderDetail(elDetail, e) {
  const d = e.detail || '';
  const m = (e.kind === 'tool') ? d.match(/「([^」]*)」/) : null;
  if (m && m[1]) {
    const rest = (d.slice(0, m.index) + d.slice(m.index + m[0].length)).trim();
    elDetail.innerHTML = `<span class="fchip">${esc(m[1])}</span>`
      + (rest ? `<span class="frest">${esc(rest)}</span>` : '');
  } else {
    elDetail.textContent = d;
  }
}

// ===== trace_version=2 の階層描画 =====
// 葉ノード（.fstep）は v1 と同じ描画を再利用し、階層（担当ごとのレーン・集約）を v2 専用の関数で組む。
const AGENT_MAIN = 'main';           // agent_run_id が無い（null/undefined/空）＝メイン run
const AGG_MIN_RUN = 3;               // 同種操作をこの件数以上ぶら下げたら集約表示に畳む

function agentKeyOf(e) {
  const a = e && e.agent_run_id;
  return (a === null || a === undefined || a === '') ? AGENT_MAIN : String(a);
}
function parentAgentKeyOf(e) {
  const a = e && e.parent_agent_run_id;
  return (a === null || a === undefined || a === '') ? AGENT_MAIN : String(a);
}
// agent_run_id（sub:{profile_id}:{seq}）から profile_id を取り出す（担当表示の最終フォールバック。metrics.name があればそちらを優先する）。
function agentProfileOf(key) {
  const m = /^sub:([^:]+):\d+$/.exec(key || '');
  return m ? m[1] : key;
}
function _humanizeProfile(profile) {
  const cleaned = String(profile || '').replace(/^search-helper-/, '').replace(/[-_]+/g, ' ').trim();
  return cleaned || '下調べ';
}
const AGENT_STATUS_LABEL = { active: '実行中', done: '完了', failed: '失敗', cancelled: '取消', aborted: '中断' };
function agentStatusChipHTML(status) {
  const s = AGENT_STATUS_LABEL[status] ? status : 'active';
  return `<span class="fagent-status ${s}">${esc(AGENT_STATUS_LABEL[s])}</span>`;
}
// 担当バッジの配置ラベル。サーバの is_local（local/on_prem/cloud/cloud_compat）をそのまま表示し、フロントでは推測しない。
// 既知の値以外は「担当不明」と表示する。Object.create(null) は継承プロパティの誤参照を避けるため。
export const LOCALITY_LABEL = Object.assign(Object.create(null), {
  local: 'ローカル', on_prem: '社内サーバ', cloud: 'クラウド', cloud_compat: 'クラウド（OpenAI 互換）',
});
// バッジの配色（cloud_compat は cloud と同じ）
const _LOCALITY_BADGE_CLASS = Object.assign(Object.create(null), {
  local: 'local', on_prem: 'on_prem', cloud: 'cloud', cloud_compat: 'cloud',
});
function providerBadgeHTML(provider, model, locality) {
  if (!provider) return '';
  const who = LOCALITY_LABEL[locality];
  const cls = who ? _LOCALITY_BADGE_CLASS[locality] : 'unknown';
  const label = model ? `${who || '担当不明'}: ${model}` : (who || '担当不明');
  // 切り詰め表示でも全文が見えるよう title に入れる
  return `<span class="provider-badge ${cls}" title="${esc(label)}">${esc(label)}</span>`;
}

// ---- 集約（同種操作を件数で畳む） ----
const EVENT_TYPE_AGG_LABEL = { candidate_discovered: '候補', candidate_verified: '精読',
                               candidate_rejected: '却下', evidence_committed: '採用' };
function _bucketKeyFor(e) {
  if (e.kind === 'tool') return 'tool:' + (e.label || '');
  if (e.event_type && EVENT_TYPE_AGG_LABEL[e.event_type]) return 'ev:' + e.event_type;
  return null;   // think/agent/evaluation/hook 等は常に個別表示（milestone を隠さない）
}
function _bucketLabelFor(e, key) {
  return key.startsWith('tool:') ? (e.label || '調べる操作の回数') : (EVENT_TYPE_AGG_LABEL[e.event_type] || e.event_type);
}

// ---- 葉ノード（.fstep）: v1 の見た目に kind/status の拡張・担当バッジを加えたもの ----
function _fstepClassV2(e) {
  const status = AGENT_STATUS_LABEL[e.status] ? e.status : (e.status === 'active' ? 'active' : 'done');
  const kind = e.kind || 'think';
  return 'fstep ' + status + (kind !== 'think' ? ' ' + kind : '');
}
function _currentOpText(e) {   // 「AI が考えています」の代わりに出す「今なにをしているか」の短文
  if (!e) return '';
  const d = e.detail || '';
  const m = d.match(/「([^」]*)」/);
  return (e.label || '') + (m && m[1] ? `: ${m[1]}` : '');
}
function _buildLeafElV2(e) {
  const el = document.createElement('div');
  el.className = _fstepClassV2(e);
  // .fchildren は parent_id で子に指定されたノードの入れ子先
  el.innerHTML = '<div class="fnode"></div><div class="fbody"><div class="fhead"><div class="flabel"></div></div>'
    + '<div class="fdetail"></div><div class="fchildren"></div></div>';
  _updateLeafElV2(el, e);
  return el;
}
function _updateLeafElV2(el, e) {
  el.className = _fstepClassV2(e);
  el.querySelector('.flabel').textContent = e.label || '';
  const head = el.querySelector('.fhead');
  const badge = head.querySelector('.provider-badge');
  const m = e.metrics;
  const badgeHTML = (m && m.provider) ? providerBadgeHTML(m.provider, m.model, _normalizeLocality(m.is_local)) : '';
  if (badgeHTML) { if (badge) badge.outerHTML = badgeHTML; else head.insertAdjacentHTML('beforeend', badgeHTML); }
  else if (badge) { badge.remove(); }
  _renderDetail(el.querySelector('.fdetail'), e);
  el.querySelector('.fnode').textContent =
    e.status === 'done' ? '✓' : e.status === 'failed' ? '✕' : e.status === 'cancelled' ? '–' : '';
}
// is_local は4値＋null。それ以外は「担当不明」（null）に寄せる。
export function _normalizeLocality(v) { return LOCALITY_LABEL[v] ? v : null; }

function _freshLaneStats() {
  return { cycles: 0, toolCalls: 0, candidates: 0, evidenceIds: new Set(), evidenceCount: 0,
          hasCandidateSignal: false, hasEvidenceSignal: false,
          tokens: 0, elapsedMs: 0, status: 'active', stopReason: '', skill: null,
          startedLabel: null, firstLabel: null, serverName: null,
          provider: null, model: null, locality: null };
}
function _updateLaneStats(stats, e) {
  if (stats.firstLabel == null && e.label) stats.firstLabel = e.label;
  const et = e.event_type;
  if (et === 'agent_started') stats.startedLabel = e.label;
  if (et === 'evaluation_completed') stats.cycles++;
  if (et === 'tool_started' || (e.kind === 'tool' && !et)) stats.toolCalls++;
  // 候補/根拠のイベントを1回でも見たレーンだけ件数を出す（未計測を「0件」と見せない）
  if (et === 'candidate_discovered' || et === 'candidate_verified' || et === 'candidate_rejected') {
    stats.hasCandidateSignal = true;
    if (et === 'candidate_discovered') stats.candidates++;
  }
  if (Array.isArray(e.evidence_ids) && e.evidence_ids.length) {
    stats.hasEvidenceSignal = true;
    e.evidence_ids.forEach((id) => stats.evidenceIds.add(id));
  }
  if (et === 'evidence_committed') {
    stats.hasEvidenceSignal = true;
    if (!(e.evidence_ids && e.evidence_ids.length)) stats.evidenceCount++;
  }
  const m = e.metrics;
  if (m && typeof m === 'object') {
    if (typeof m.tokens === 'number') stats.tokens += m.tokens;
    if (typeof m.elapsed_ms === 'number') stats.elapsedMs = Math.max(stats.elapsedMs, m.elapsed_ms);
    if (typeof m.skill === 'string' && !stats.skill) stats.skill = m.skill;
    if (typeof m.stop_reason === 'string' && m.stop_reason && !stats.stopReason) stats.stopReason = m.stop_reason;
    if (m.provider && !stats.provider) {
      stats.provider = m.provider; stats.model = m.model || null; stats.locality = _normalizeLocality(m.is_local);
    }
    // サーバの表示名があれば内部 slug（profile_id）より優先する
    if (typeof m.name === 'string' && m.name && !stats.serverName) stats.serverName = m.name;
  }
  if (et === 'agent_completed') stats.status = 'done';
  else if (et === 'agent_failed') { stats.status = 'failed'; if (!stats.stopReason) stats.stopReason = e.detail || ''; }
  else if (et === 'agent_cancelled') { stats.status = 'cancelled'; if (!stats.stopReason) stats.stopReason = e.detail || ''; }
}
function _fmtElapsedV2(ms) { return (ms / 1000).toFixed(ms < 10000 ? 1 : 0) + 's'; }
// trace_version=2 の階層描画。ストリーミング（1件ずつ addOrUpdate）と履歴復元（配列を順に addOrUpdate）で共通に使う。
// id で重複を除き、agent_run_id ごとにレーン（.fagent の入れ子 details）を作り、同種操作は件数で集約する。
// live=true のときだけ「考え中」表示と経過時間のカウントアップを行う。
export class TraceTreeV2 {
  constructor(container, { live = false, startedAtMs = 0 } = {}) {
    this.container = container;
    this.live = live;
    this.lanes = new Map();
    this.nodesById = new Map();
    // 親がまだ届いていない子の待ち registry（parentId -> Set<childId>）。親が届いたら _attachPendingChildren が付け替える
    this._pendingChildren = new Map();
    // レーン直下の要素の到着順の通し番号（_insertBySeq が兄弟位置を決めるのに使う）
    this._seq = 0;
    this._destroyed = false;
    this._stopNoteEl = null;   // 終了理由の note（correctStopReason が訂正する）
    const main = { key: AGENT_MAIN, parentKey: null, headerEl: null, opEl: null, bodyEl: container,
                  buckets: new Map(), stats: _freshLaneStats(), startedAt: startedAtMs || Date.now(),
                  lastEventAt: Date.now(), activeOpText: '' };
    main.stats.status = 'active';
    this.lanes.set(AGENT_MAIN, main);
    if (live) {
      const think = document.createElement('div');
      think.className = 'fthinking muted';
      container.appendChild(think);
      main.opEl = think;
      this._tick();
      this._tickTimer = setInterval(() => this._tick(), 1000);
    }
  }
  destroy() { if (this._tickTimer) clearInterval(this._tickTimer); this._destroyed = true; }
  // ターン終端で呼ぶ。① ティックを止める ② 実行中のレーンを畳む（interrupted なら「中断」・それ以外は「完了」）
  // ③ 終了理由の note を出す。stopInfo は {text, interrupted}（省略は完了扱い・note なし）。
  finalize(stopInfo) {
    if (this._tickTimer) { clearInterval(this._tickTimer); this._tickTimer = null; }
    const interrupted = !!(stopInfo && stopInfo.interrupted);
    this.lanes.forEach((lane) => {
      if (lane.stats.status === 'active') lane.stats.status = interrupted ? 'aborted' : 'done';
      if (lane.key !== AGENT_MAIN) this._renderLaneHeader(lane);
      if (lane.opEl) { lane.opEl.remove(); lane.opEl = null; }
    });
    if (stopInfo && stopInfo.text) {
      const note = document.createElement('div');
      note.className = 'ftrace-stopreason muted';
      note.textContent = `終了理由: ${stopInfo.text}`;
      this.container.appendChild(note);
      this._stopNoteEl = note;
    }
  }
  // 暫定表示した終了理由 note の文言だけを訂正する（停止 POST が失敗と分かったとき stream.js が呼ぶ。レーン状態は変えない）。
  correctStopReason(stopInfo) {
    if (this._stopNoteEl) {
      if (stopInfo && stopInfo.text) this._stopNoteEl.textContent = `終了理由: ${stopInfo.text}`;
      else { this._stopNoteEl.remove(); this._stopNoteEl = null; }
    } else if (stopInfo && stopInfo.text) {
      const note = document.createElement('div');
      note.className = 'ftrace-stopreason muted';
      note.textContent = `終了理由: ${stopInfo.text}`;
      this.container.appendChild(note);
      this._stopNoteEl = note;
    }
  }
  _tick() {
    if (this._destroyed) return;
    const now = Date.now();
    this.lanes.forEach((lane) => {
      if (lane.stats.status !== 'active') return;
      // 再購読の replay ではイベント側 elapsed_ms が通算値を持つ＝ローカル起点との大きい方を採る
      lane.stats.elapsedMs = Math.max(lane.stats.elapsedMs, now - lane.startedAt);
      if (lane.key === AGENT_MAIN) {
        if (lane.opEl) lane.opEl.textContent = this._thinkingText(now, lane);
      } else {
        this._renderLaneHeader(lane);
      }
    });
  }
  _thinkingText(now, lane) {
    if (lane.activeOpText) return lane.activeOpText;
    const secs = Math.max(0, Math.round((now - lane.lastEventAt) / 1000));
    return `AI が考えています（${secs}秒）`;
  }
  _ensureLane(key, parentKey) {
    if (this.lanes.has(key)) return this.lanes.get(key);
    const parentLane = this.lanes.get(parentKey) || this.lanes.get(AGENT_MAIN);
    const det = document.createElement('details');
    det.className = 'fagent'; det.open = true;
    det.innerHTML = '<summary class="fagent-head"></summary><div class="fagent-body"></div>';
    det._seq = this._seq++;
    parentLane.bodyEl.appendChild(det);
    const lane = { key, parentKey: parentLane.key, rootEl: det, headerEl: det.querySelector('.fagent-head'),
                  opEl: null, bodyEl: det.querySelector('.fagent-body'), buckets: new Map(),
                  stats: _freshLaneStats(), startedAt: Date.now(), lastEventAt: Date.now(), activeOpText: '' };
    if (this.live) {
      const op = document.createElement('div'); op.className = 'fagent-op muted';
      det.insertBefore(op, det.querySelector('.fagent-body'));
      lane.opEl = op;
    }
    this.lanes.set(key, lane);
    this._renderLaneHeader(lane);
    return lane;
  }
  _renderLaneHeader(lane) {
    const s = lane.stats;
    // 担当名はサーバの表示名（metrics.name）を優先し、無ければ profile_id を平文化する
    const role = s.serverName || _humanizeProfile(agentProfileOf(lane.key));
    const name = s.startedLabel || s.firstLabel || role;
    const bits = [];
    bits.push(`<span class="fagent-name">${esc(name)}</span>`);
    bits.push(`<span class="fagent-role">${esc(role)}</span>`);
    if (s.provider) bits.push(providerBadgeHTML(s.provider, s.model, s.locality));
    bits.push(agentStatusChipHTML(s.status));
    if (s.skill) bits.push(`<span class="fagent-stat">得意分野: ${esc(s.skill)}</span>`);
    bits.push(`<span class="fagent-stat">調査の回数 ${s.cycles}</span>`);
    bits.push(`<span class="fagent-stat">調べる操作の回数 ${s.toolCalls}</span>`);
    // 候補/根拠は、イベントを1回でも見たレーンだけ出す（未計測を0件と見せない）
    if (s.hasCandidateSignal) bits.push(`<span class="fagent-stat">候補 ${s.candidates}</span>`);
    if (s.hasEvidenceSignal) {
      const evCount = s.evidenceIds.size || s.evidenceCount;
      bits.push(`<span class="fagent-stat">根拠 ${evCount}</span>`);
    }
    if (s.elapsedMs) bits.push(`<span class="fagent-stat">${_fmtElapsedV2(s.elapsedMs)}</span>`);
    if (s.tokens) bits.push(`<span class="fagent-stat">🪙 ${s.tokens.toLocaleString()}</span>`);
    if (s.stopReason) bits.push(`<span class="fagent-stopreason">${esc(s.stopReason)}</span>`);
    lane.headerEl.innerHTML = bits.join('');
    if (lane.opEl) lane.opEl.textContent = s.status === 'active' ? this._thinkingText(Date.now(), lane) : '';
  }
  // ノードの子の入れ子先（.fbody > .fchildren）
  _childrenContainerOf(entry) {
    return entry.el.querySelector(':scope > .fbody > .fchildren');
  }
  // entry を集約バケットの帳簿（count/leafEls/表示件数）から外す。要素を別の親へ移す前に必ず呼ぶ。
  // 0件になったバケットは削除し、件数が AGG_MIN_RUN 未満になったら集約枠を解体して個別表示へ戻す。
  _detachFromBucket(entry) {
    const key = entry.bucketKey;
    if (!key) return;
    entry.bucketKey = null;
    const b = entry.lane.buckets.get(key);
    if (!b) return;
    if (b.leafEls) {
      const idx = b.leafEls.indexOf(entry.el);
      if (idx !== -1) b.leafEls.splice(idx, 1);
    }
    b.count = Math.max(0, b.count - 1);
    if (b.count <= 0) {
      if (b.aggEl) b.aggEl.remove();
      entry.lane.buckets.delete(key);
      return;
    }
    if (b.aggEl && b.count < AGG_MIN_RUN) {
      // 集約枠を解体し、残りの要素を到着順の位置へ個別に戻す（detach 対象自身は除く）
      const remaining = Array.from(b.aggBody.children).filter((x) => x !== entry.el);
      b.aggEl.remove();
      remaining.forEach((x) => this._insertBySeq(entry.lane.bodyEl, x));
      b.aggEl = null;
      b.aggBody = null;
      b.leafEls = remaining;
      return;
    }
    if (b.aggEl) {
      // 枠は存続する。残存メンバーの最古の _seq へ枠の順序を更新し、正しい兄弟位置へ移し直す（全メンバーは _seq を持つ契約）
      const remainingSeqs = Array.from(b.aggBody.children)
        .filter((x) => x !== entry.el)
        .map((x) => x._seq);
      if (!remainingSeqs.length || remainingSeqs.some((s) => typeof s !== 'number')) {
        throw new Error('TraceTreeV2._detachFromBucket: 集約枠の残存メンバーに _seq が無い');
      }
      b.aggEl._seq = Math.min(...remainingSeqs);
      this._insertBySeq(entry.lane.bodyEl, b.aggEl);
      b.aggEl.querySelector('.fagg-head').textContent = `${b.label}×${b.count}`;
    }
  }
  // el._seq（到着順）に従い、bodyEl の直接の子の中の正しい位置へ挿入する（_seq を持たない子は比較から除く）。
  _insertBySeq(bodyEl, el) {
    let ref = null;
    for (const child of bodyEl.children) {
      if (child === el) continue;
      if (typeof child._seq === 'number' && child._seq > el._seq) { ref = child; break; }
    }
    if (ref) bodyEl.insertBefore(el, ref); else bodyEl.appendChild(el);
  }
  // 親が届くまでレーン直下に置いていた子を、子コンテナへ付け替える（移動前に _detachFromBucket でバケットの帳簿を清算する）。
  _attachPendingChildren(parentId) {
    const pending = this._pendingChildren.get(parentId);
    if (!pending || !pending.size) return;
    const parentEntry = this.nodesById.get(parentId);
    if (!parentEntry) return;
    const container = this._childrenContainerOf(parentEntry);
    pending.forEach((childId) => {
      const childEntry = this.nodesById.get(childId);
      if (!childEntry) return;
      this._detachFromBucket(childEntry);
      container.appendChild(childEntry.el);
    });
    this._pendingChildren.delete(parentId);
  }
  _placeLeaf(lane, e) {
    const existing = this.nodesById.get(e.id);
    if (existing) { _updateLeafElV2(existing.el, e); this._attachPendingChildren(e.id); return; }
    const parentId = e.parent_id || null;
    const parentEntry = parentId ? this.nodesById.get(parentId) : null;
    if (parentEntry) {
      // 親が既にあれば子コンテナへネストする（ネスト先は集約せず常に個別表示）
      const el = _buildLeafElV2(e);
      this._childrenContainerOf(parentEntry).appendChild(el);
      this.nodesById.set(e.id, { lane, el, bucketKey: null });
      this._attachPendingChildren(e.id);
      return;
    }
    // 親が無い・まだ届いていない場合はレーン直下へ置く（集約の対象はここだけ）。親待ちなら pending に登録する
    const bucketKey = _bucketKeyFor(e);
    if (!bucketKey) {
      const el = _buildLeafElV2(e);
      el._seq = this._seq++;
      lane.bodyEl.appendChild(el);
      this.nodesById.set(e.id, { lane, el, bucketKey: null });
      if (parentId) {
        let pending = this._pendingChildren.get(parentId);
        if (!pending) { pending = new Set(); this._pendingChildren.set(parentId, pending); }
        pending.add(e.id);
      }
      this._attachPendingChildren(e.id);
      return;
    }
    let b = lane.buckets.get(bucketKey);
    if (!b) { b = { label: _bucketLabelFor(e, bucketKey), count: 0, leafEls: [], aggEl: null, aggBody: null }; lane.buckets.set(bucketKey, b); }
    b.count++;
    const el = _buildLeafElV2(e);
    el._seq = this._seq++;
    if (b.count < AGG_MIN_RUN) {
      lane.bodyEl.appendChild(el);
      b.leafEls.push(el);
    } else if (b.count === AGG_MIN_RUN) {
      const anchor = b.leafEls[0];
      const det = document.createElement('details');
      det._seq = anchor._seq;   // 枠が代表する最古の到着順
      det.className = 'fagg';
      det.innerHTML = '<summary class="fagg-head"></summary><div class="fagg-body"></div>';
      lane.bodyEl.insertBefore(det, anchor);
      const body = det.querySelector('.fagg-body');
      b.leafEls.forEach((x) => body.appendChild(x));
      body.appendChild(el);
      b.aggEl = det; b.aggBody = body; b.leafEls = null;
      det.querySelector('.fagg-head').textContent = `${b.label}×${b.count}`;
    } else {
      b.aggBody.appendChild(el);
      b.aggEl.querySelector('.fagg-head').textContent = `${b.label}×${b.count}`;
    }
    this.nodesById.set(e.id, { lane, el, bucketKey });
    if (parentId) {
      let pending = this._pendingChildren.get(parentId);
      if (!pending) { pending = new Set(); this._pendingChildren.set(parentId, pending); }
      pending.add(e.id);
    }
    this._attachPendingChildren(e.id);
  }
  addOrUpdate(e) {
    if (!e || e.type !== 'node' || !e.id) return;
    const laneKey = agentKeyOf(e);
    const lane = laneKey === AGENT_MAIN ? this.lanes.get(AGENT_MAIN) : this._ensureLane(laneKey, parentAgentKeyOf(e));
    lane.lastEventAt = Date.now();
    lane.activeOpText = e.status === 'active' ? _currentOpText(e) : '';
    _updateLaneStats(lane.stats, e);
    if (lane.key !== AGENT_MAIN) this._renderLaneHeader(lane);
    else if (lane.opEl) lane.opEl.textContent = this._thinkingText(Date.now(), lane);
    this._placeLeaf(lane, e);
  }
}
