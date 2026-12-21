'use strict';

// ---- 取り込み状況の要約 ----
function summaryText(s, brief = false) {
  if (!s) return '';
  const p = [`検索できる資料 ${esc(s.indexed)} 件`];
  if (s.office_md) p.push(`うち Office ${esc(s.office_md)} 件を読み取り済み`);
  if (s.skipped_office) p.push(`未対応 ${esc(s.skipped_office)} 件（PDF/旧形式）`);
  if (s.office_failed) p.push(`読み取り失敗 ${esc(s.office_failed)} 件`);
  // accepts() 全滅（担当アナライザは居たが内容判定で不採用）の内訳: 既存の資料種別に該当すれば「資料扱い」（indexed に含まれる）、該当しなければ「未対応」（skipped_other に含まれる）。
  if (s.analyzer_declined_as_document || s.analyzer_declined) {
    const declined = [];
    if (s.analyzer_declined_as_document) declined.push(`担当なし（資料扱い）${esc(s.analyzer_declined_as_document)} 件`);
    if (s.analyzer_declined) declined.push(`未対応 ${esc(s.analyzer_declined)} 件`);
    p.push(declined.join('／'));
  }
  if (s.skipped_other) p.push(`除外 ${esc(s.skipped_other)} 件`);
  // 本文が読めない（バイナリ・読み取り失敗・秘匿）ため grep/全文検索/精読のどれからも対象外にしたファイル数。
  // `scanned`/`skipped_other` と同じ資料フォルダ単位のキャッシュ値を使う（run 由来の値だと無変更の再同期後に表示が消える）。
  // `counts_as_of` が無い（件数未確認）ときは件数を出さない（実測でない 0 を「対象外 0 件」と誤解させない）。
  // 理由が判明している分（文字コード判別不能／バイナリ）だけ内訳をカッコ書きで添える（残りは秘匿/その他の未対応で、理由を出さない）。
  if (s.counts_as_of && s.unreachable_as_text) {
    const byReason = s.unreachable_by_reason || {};
    const parts = [];
    if (byReason.encoding_undetermined) parts.push(`文字コード判別不能 ${esc(byReason.encoding_undetermined)}`);
    if (byReason.binary) parts.push(`バイナリ ${esc(byReason.binary)}`);
    const detail = parts.length ? `（${parts.join('・')}）` : '';
    p.push(`本文が読めず対象外 ${esc(s.unreachable_as_text)} 件${detail}`);
  }
  // 「一部が化けている（要確認）」は対象外にしない別枠（`partial_extraction_suspected` と同型）。
  if (s.counts_as_of && s.encoding_partial_count) p.push(`一部が化けている（要確認） ${esc(s.encoding_partial_count)} 件`);
  const summary = brief ? (s.counts_as_of ? [p[0]] : []) : p;
  if (!brief && s.graph_edges != null) summary.push(`資料どうしの関係 ${esc(s.graph_edges)} 件`);
  else if (!brief && s.graph_nodes != null) summary.push(`グラフの項目 ${esc(s.graph_nodes)} 件`);
  if (s.es_state === 'reflecting') summary.push('本文検索へ反映中');
  else if (s.es_state === 'failed') {
    summary.push(`本文検索への前回の反映に失敗${s.es_index_kept ? '・現在の検索結果は使えます' : ''}`);
  } else if (s.es_state === 'unavailable') { if (s.indexed > 0) summary.push('本文検索を利用できません'); }
  else if (s.es_state === 'unknown') { if (s.indexed > 0) summary.push('本文検索の状態を確認中'); }
  else if (!brief && s.es_chunks != null) summary.push(`本文検索の断片 ${esc(s.es_chunks)} 件`);
  return summary.join(' ／ ');
}

function countsAsOfNote(wid) {
  return ` <button class="mini" data-recount="${esc(wid)}">件数を数え直す</button>`;
}

// 理由コード → 平文（`failure_reason_catalog` はサーバ側の単一の真実源）。未知コードは raw のまま出す。
function reasonInfo(catalog, code) {
  return (catalog && catalog[code]) || { label: code, advice: '' };
}

function stageSummaryHtml(stage) {
  if (!stage) return '';
  const lines = [];
  if (stage.office_md) {
    lines.push(`資料の読み取り: 完了 ${esc(stage.office_md.converted)} 件・失敗 ${esc(stage.office_md.failed)} 件・`
      + `未対応 ${esc(stage.office_md.unsupported)} 件`);
  }
  if (stage.es) {
    // 1 ファイルの読み取り直しでは、その資料の件数と検索全体の件数を分けて持つ。
    const esCount = stage.es.index_chunks != null
      ? `${esc(stage.es.index_chunks)} 件（読み取り直した資料 ${esc(stage.es.chunks)} 件）`
      : (stage.es.chunks != null ? esc(stage.es.chunks) + ' 件' : '-');
    lines.push(`本文検索への登録: ${esCount}`
      + (stage.es.error ? '（登録できませんでした）' : ''));
    // 資料が不変の更新はキャッシュ再利用のみで新規0件になる（費用が掛からないことの可視化）。
    // reused を記録していない古い取り込み結果は「取れない値」であって0件ではないため、0で埋めない。
    if (stage.es.embedded != null) {
      lines.push(stage.es.reused != null
        ? `意味で探すための情報: 再利用 ${esc(stage.es.reused)} 件・新規 ${esc(stage.es.embedded)} 件`
        : `意味で探すための情報: 新規 ${esc(stage.es.embedded)} 件`);
    }
  }
  if (stage.neo4j) {
    lines.push(`資料どうしの関係: 資料 ${esc(stage.neo4j.nodes)} 件・関係 ${esc(stage.neo4j.edges)} 件`
      + (stage.neo4j.duration_sec != null ? `（${esc(stage.neo4j.duration_sec)} 秒）` : ''));
  }
  return lines.length ? `<div class="ingest-stage"><b>各段の要約</b><ul>${lines.map((l) => `<li>${l}</li>`).join('')}</ul></div>` : '';
}

function failedFilesHtml(wid, ff, catalog, running) {
  if (!ff || !ff.items || !ff.items.length) return '';
  const rows = ff.items.map((it) => {
    // 実行中の読み取り直しの対象は「やり直し中…」、ほかの処理の実行中はボタンを押せなくする（終わると一覧を読み直す）。
    // 画像の読み取りの理由はこの操作では直らないため、ボタンを出さない。
    const action = running && running.rel === it.doc
      ? '<span class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>やり直し中…</span></span>'
      : (it.reason === 'ocr_unavailable' || it.reason === 'ocr_failed') ? ''
      : `<button class="mini" data-reconvert-wid="${esc(wid)}" data-rel="${esc(it.doc)}">やり直す</button>`;
    const info = reasonInfo(catalog, it.reason);
    const ext = it.doc.split('/').pop().match(/[.][^.]+$/)?.[0] || '拡張子なし';
    const size = Number.isFinite(it.size_bytes) ? it.size_bytes.toLocaleString() + ' バイト' : 'サイズ記録なし';
    const stage = { legacy_conversion: '旧形式の変換', conversion: '文書の変換', document_ir: '文書構造の解析',
      evidence_ir: '根拠の抽出', rag: '検索用データの作成', unhandled: '文書の読み取り' }[it.stage] || '段階の記録なし';
    const pp = it.pdf_pages;
    const pages = pp ? `<div class="muted" style="font-size:var(--text-caption)">画像で読んだ PDF（全 ${esc(pp.total)} ページ）: `
      + [pp.over_limit ? `上限のため ${esc(pp.over_limit)} ページは読まず` : '',
        pp.budget_cut ? `時間切れで ${esc(pp.budget_cut)} ページは読まず` : '',
        pp.unread ? `${esc(pp.unread)} ページは読み取れませんでした` : ''].filter(Boolean).join('・') + '</div>' : '';
    return `<li><span class="fname">${esc(it.doc)}</span> — ${esc(info.label)}${pages}`
      + '<div class="muted">' + esc([ext, size, stage].join(' ・ ')) + '</div>'
      + (info.advice ? `<div class="muted" style="font-size:var(--text-caption)">${esc(info.advice)}</div>` : '')
      + `${action}</li>`;
  }).join('');
  const more = ff.truncated ? `<div class="muted">…他 ${esc(ff.total - ff.items.length)} 件</div>` : '';
  return `<div class="ingest-failed"><b>読み取り失敗 ${esc(ff.total)} 件</b><ul>${rows}</ul>${more}</div>`;
}

function partialSuspectedHtml(ps, advice) {
  if (!ps || !ps.items || !ps.items.length) return '';
  const rows = ps.items.map((it) => `<li>${esc(it.doc)}</li>`).join('');
  const more = ps.truncated ? `<div class="muted">…他 ${esc(ps.total - ps.items.length)} 件</div>` : '';
  return `<div class="ingest-partial"><b>抽出不完全の疑い（要確認） ${esc(ps.total)} 件</b>`
    + (advice ? `<div class="muted" style="font-size:var(--text-caption)">${esc(advice)}</div>` : '')
    + `<ul>${rows}</ul>${more}</div>`;
}

// 失敗一覧／各段の要約／抽出不完全の疑いを1つの折りたたみにまとめ、資料画面の各行の下に出す。
function ingestDetailHtml(wid, s, note) {
  const c = s.last_completed_counts;
  const previous = c && c.as_of !== s.counts_as_of
    ? `<p>前回成功時の集計（${esc(Sherpa.fmtDateTime(c.as_of))} 時点）　検索できる資料 ${esc(c.indexed)} 件・読み取り失敗 ${esc(c.office_failed)} 件</p>` : '';
  const counts = s.counts_as_of
    ? `${esc(Sherpa.fmtDateTime(s.counts_as_of))} 時点の集計　確認 ${esc(s.scanned)} 件`
    : '件数はまだ数えていません';
  const body = counts + countsAsOfNote(wid) + `<p>${summaryText(s)}</p>${previous}${note}` + stageSummaryHtml(s.stage_summary)
    + failedFilesHtml(wid, s.failed_files, s.failure_reason_catalog, s.running_progress)
    + partialSuspectedHtml(s.partial_extraction_suspected, s.partial_extraction_advice);
  return `<details class="adv"><summary>詳細を表示</summary>${body}</details>`;
}
// 実行中 run の逐次進捗（`running_progress`）。段の平文はサーバ側で確定済み（`stage_label`）。
// ステッパー表示: 済んだ段✓・いまの段▶（件数付き）・残りの段を1行に並べる。
// 段の並びはサーバの `runs.stage_progress.STAGE_LABELS` の取り込み系5段のミラー（未知の段は1行表示へフォールバック）。ラベルはステッパー用の短縮形（正式な平文は stage_label）。
const INGEST_STAGE_STEPS = [
  ['scanning', 'フォルダ確認'],
  ['office_md', '資料を読み取り中'],
  ['graph_build', '資料どうしの関係を確認中'],
  ['es_index', '検索できるように登録中'],
  ['finalize', '仕上げ'],
];
// 段の中の小さな段（`step_*`）の表示: 名前・件数・経過・最後に進んだ時刻。最後に進んでから INGEST_STEP_SLOW_MS 以上たったら、止まったと決めつけずに注意を出す。
const INGEST_STEP_SLOW_MS = 10 * 60 * 1000;
function spanText(ms) {
  const sec = Math.max(0, Math.floor(ms / 1000));
  if (sec < 60) return `${sec}秒`;
  if (sec < 3600) return `${Math.floor(sec / 60)}分`;
  return `${Math.floor(sec / 3600)}時間${Math.floor(sec % 3600 / 60)}分`;
}
function stepNote(p) {
  if (!p || !p.step_label) return '';
  const now = Date.now();
  const counts = p.step_total != null ? `${p.step_done != null ? p.step_done : 0}/${p.step_total}件`
    : (p.step_done ? `${p.step_done}件` : '');
  const started = Date.parse(p.step_started_at || '');
  const updated = Date.parse(p.updated_at || '');
  const parts = [`いまの作業: ${esc(p.step_label)}`];
  if (counts) parts.push(esc(counts));
  if (!isNaN(started)) parts.push(`経過 ${spanText(now - started)}`);
  if (!isNaN(updated)) parts.push(`最終更新 ${spanText(now - updated)}前`);
  const slow = !isNaN(updated) && now - updated >= INGEST_STEP_SLOW_MS
    ? '<div class="muted">この段は時間がかかることがあります（ログ: make l）</div>' : '';
  return `<div class="muted" style="margin-top:3px">${parts.join('・')}</div>${slow}`;
}
function stageMeter(p) {
  const sub = p.step_label && p.step_total > 0 && p.step_done != null;
  const [done, total] = sub ? [p.step_done, p.step_total] : [p.done, p.total];
  const age = Date.now() - Date.parse(p.updated_at);
  const updated = !p.step_label && Number.isFinite(age) ? '最終更新 ' + spanText(age) + '前' : '';
  const percent = total > 0 && done != null && done >= 0 && done <= total
    ? Math.floor(done * 100 / total) : null;
  if (percent == null) return updated ? '<small>' + updated + '</small>' : '';
  const label = sub ? '今の作業' : 'この工程';
  return `<div class="stage-meter"><progress aria-label="${label}" max="${total}" value="${done}"></progress>
    <small>${label} ${percent}%・残り ${(total - done).toLocaleString()} 件　${updated}</small></div>`;
}
function progressNote(s) {
  const p = s && s.running_progress;
  if (!p) return '<span role="status">受付済み・最初の進捗を待っています。</span>';
  // total 不明の段（走査中）は件数のみ「N件確認済み」表示。
  const counts = (p.done != null && p.total != null) ? `（${esc(p.done)}/${esc(p.total)}）`
    : (p.done != null ? `（${esc(p.done)}件確認済み）` : '');
  const idx = INGEST_STAGE_STEPS.findIndex(([k]) => k === p.stage);
  if (idx < 0) {                                   // 未知の段（accepted/deleting 等）＝1行表示
    return `<div class="muted" style="margin-top:3px"><span class="loading-inline" role="status">`
      + `<span class="spinner spinner-sm"></span><span>${esc(p.stage_label)}${counts}</span></span></div>`
      + stepNote(p) + stageMeter(p);
  }
  const steps = INGEST_STAGE_STEPS.map(([k, label], i) => {
    if (i < idx) return `<span class="step done">✓ ${esc(label)}</span>`;
    if (i === idx) return `<span class="step now" role="status"><span class="spinner spinner-sm"></span>${esc(label)}${counts}</span>`;
    return `<span class="step todo">${esc(label)}</span>`;
  }).join('<span class="step-arrow">→</span>');
  return `<div class="muted ingest-steps" style="margin-top:3px">${steps}</div>${stepNote(p)}${stageMeter(p)}`;
}

function lastCompletedHtml(s) {
  if (!s.last_completed_at) {
    return '<div class="status-section"><b>最後に成功した取り込み</b><span>まだありません</span></div>';
  }
  return `<div class="status-section"><b>最後に成功した取り込み</b><span>${esc(Sherpa.fmtDateTime(s.last_completed_at))}</span></div>`;
}

function availableStateNote(s) {
  if (!s.counts_as_of) return '件数は未確認です。「詳細を表示」から数え直せます。';
  if (s.scanned === 0) return '使える資料はまだありません。本文検索と資料どうしの関係の確認はできません。資料を置いて「資料を取り込む」を押してください。';
  if (s.indexed === 0) return '本文検索への登録はまだ終わっていません。文字として読める資料の本文を直接探すことはできます。';
  if (s.es_chunks === 0 || s.es_chunks == null) return '資料の本文を直接探すことはできます。本文検索の結果一覧はまだ準備中です。';
  return '';
}

function statusAlertMessages(s) {
  const out = [];
  if (s.last_failure_message) out.push(s.last_failure_retrying ? `${s.last_failure_message}。今の取り込みで作り直しています` : s.last_failure_message);
  const warns = s.last_run_warnings || [];
  if (s.last_run_status === 'failed' && !s.last_failure_message) {
    out.push('前回の取り込みは失敗しました。処理状況で原因を確認してください。');
  }
  if (warns.includes('rebind_rollback_failed')) out.push('変更前の状態に戻せませんでした。「今すぐ更新」で作り直してください');
  else if (warns.includes('rebind_failed_rolled_back')) out.push('変更前の状態を保持しています');
  if (warns.includes('es_unreachable')) out.push('本文検索につながらなかったため、いまは本文検索を使えません（資料の本文を直接探すことはできます）。資料の取り込みは済んでいます。本文検索が使えるようになれば、次の更新で元に戻ります');
  if (warns.includes('plugin_failed')) out.push('ソース資料の読み取りに失敗した部分があり、資料どうしの関係が一部欠けています。関係が見つからなくても、関係が無いとは言えません（取り込み直すまでこの状態が続きます）');
  if (warns.some(w => typeof w === 'string' && w.startsWith('office_md:'))) {
    out.push('前回の取り込みで Office 資料を読み取れませんでした。次の取り込みで再び試します');
  }
  const officeDocs = warns
    .filter(w => typeof w === 'string' && w.startsWith('office_md_blocked:'))
    .map((w) => w.slice('office_md_blocked:'.length).split('\t')[0]).filter(Boolean);
  if (officeDocs.length) out.push(`${officeDocs.join('・')} を読み取れませんでした`);
  const blockedDocs = (s.last_run_blocked || [])
    .filter((b) => b && b.reason === 'unreadable_code_file' && b.doc)
    .map((b) => b.doc);
  if (blockedDocs.length) out.push(`${blockedDocs.join('・')} を読み取れなかったため、取り込みを停止しました`);
  const failed = s.failed_files && Number.isInteger(s.failed_files.total)
    ? s.failed_files.total : (s.office_failed || 0);
  if (failed > 0) out.push(`読み取れなかった資料が ${failed} 件あります。「詳細を表示」で理由を確認してください`);
  if (s.resolve_settings_pending) out.push('フォルダや関係の設定がまだ反映されていません。「資料を取り込む」で反映してください');
  return out;
}

function summaryNote(s, wid) {
  if (!s) return '';
  const hints = [];
  if (s.skipped_office) {
    const exts = Object.entries(s.skipped_ext || {})
      .filter(([k]) => /^\.(pdf|doc|xls|ppt)$/i.test(k))
      .map(([k, v]) => `${esc(k)} ${esc(v)}`).join('・');
    hints.push(`PDF・旧形式（${exts}）はまだ未対応です（今後対応）`);
  }
  // 黙って落とした・粗くしたもの。件数だけで名前は出さない。
  for (const n of (s.ingest_notices || [])) {
    const t = INGEST_NOTICE_JA[n.code];
    if (t) hints.push(t(esc(n.count)));
  }
  if (s.graph_nodes === 0 && s.indexed > 0) {
    hints.push('資料どうしの関係はソース資料から確認します。文書だけのフォルダでは 0 件でも、文書は検索できます');
  }
  const note = hints.length ? `<div class="muted" style="margin-top:3px">※ ${hints.join('。')}</div>` : '';
  const detail = wid ? ingestDetailHtml(wid, s, note) : '';
  const availableNote = availableStateNote(s);
  const running = s.ingest_active
    ? `${progressNote(s)}<div class="muted">仕上げが終わるまで、上の完了時点の件数には反映されません。</div>`
    : '';
  return `<div class="status-sections"><div class="status-section"><b>現在使える状態</b><span>${summaryText(s, true)}</span>`
    + `${availableNote ? `<div class="muted">${availableNote}</div>` : ''}</div>`
    + lastCompletedHtml(s)
    + (s.ingest_active ? `<div class="status-section active-run"><b>進行中の取り込み</b>${running}</div>` : '')
    + `${ocrRemainingHtml(s.ocr_remaining)}</div>${detail}`;
}
