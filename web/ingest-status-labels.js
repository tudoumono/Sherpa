'use strict';

const STATE = {  // state → 表示（記号・クラス）。enum のみ。
  ready: { mark: '✓ 使えます', cls: 'done' },
  processing: { mark: '⏳ 処理中…', cls: 'wait' },
  failed: { mark: '⚠ 失敗', cls: 'fail' },
  unreadable: { mark: '⚠ 読み取り不可', cls: 'fail' },   // 内容判定に必要なヘッダが読み取れない（`STATE.ready` へ倒さない）
  partial: { mark: '一部使えます', cls: 'wait' },   // 増えたファイル。名前で見つかり開ける・意味の索引には入っていない
  unknown: { mark: '❓ 状態を確認できませんでした', cls: 'fail' },  // 直近取り込みの状況が確認できない（`STATE.ready` へ倒さない）
};

// unreadable/unknown は「⚠ 失敗」フィルタ・理由・やり直すの対象にも含める（バッジ表示は個別）。失敗フィルタで消えたり、理由/再実行の導線を失ったりしないようにする。
function isFailureState(state) {
  return state === 'failed' || state === 'unreadable' || state === 'unknown';
}

// 内部コード（`reason`）を平文に写像する（専門用語ゼロ）。未知の値は raw のまま表示する（黙って消さない）。
const REASON_JA = {
  read_failed: 'ファイルを読み取れませんでした',
  unreadable_code_file: 'コードを読み取れなかったため取り込みを止めました',
  encoding_undetermined: '文字コードを判別できないため読み取れません（UTF-8/CP932どちらも文字化けします）',
  plugin_failed: 'ソース資料の読み取りに失敗した部分があります（資料どうしの関係が一部欠けています）',
};
// Office 読み取り失敗の内側の理由（`office_md_blocked:{doc}\t{innerReason}` の innerReason 部）→ 平文。例外クラス名（`:` 以降）はそのまま出さない。
const OFFICE_INNER_REASON_JA = { manifest_write_failed: '記録の書き込みに失敗しました' };
function officeBlockedReasonText(reason) {
  const rest = reason.slice('office_md_blocked:'.length);
  const tab = rest.indexOf('\t');
  const inner = tab >= 0 ? rest.slice(tab + 1) : '';
  if (inner.startsWith('unhandled_os_error:') || inner.startsWith('unhandled_exception:')) {
    return 'Office 文書を読み取れませんでした（想定外のエラー）';
  }
  const innerJa = OFFICE_INNER_REASON_JA[inner];
  return innerJa ? `Office 文書を読み取れませんでした（${innerJa}）` : 'Office 文書を読み取れませんでした';
}
function reasonText(reason) {
  if (typeof reason === 'string' && reason.startsWith('office_md_blocked:')) return officeBlockedReasonText(reason);
  return REASON_JA[reason] || reason;
}

// 取り込みで黙って落とした・粗くしたものの平文（`ingest_notices[].code` → 件数を受ける文）。
const INGEST_NOTICE_JA = {
  walk_symlink: (n) => `${n} 件のシンボリックリンクは辿らず、取り込んでいません`,
  walk_unreadable_dir: (n) => `${n} 件のフォルダを開けず、中のファイルを取り込めていません（権限などを確認してください）`,
  walk_unreadable_file: (n) => `${n} 件のファイルは情報を取得できず、取り込めていません`,
  walk_outside_root: (n) => `${n} 件は登録したフォルダの外を指しているため、取り込んでいません`,
  graph_source_unparsed: (n) => `${n} 件のソース資料は読み切れず、資料どうしの関係が一部欠けています（関連が無いとは言えません）`,
  graph_source_oversize: (n) => `${n} 件のソース資料は大きすぎるため、資料どうしの関係に含めていません（検索はできます）`,
  graph_mention_doc_unreadable: (n) => `${n} 件の文書は読めず、文書からコードへの言及を拾えていません`,
  es_rag_degraded: (n) => `${n} 件の資料は細かく分けられず、粗い区切りで本文検索に登録しています`,
  es_empty_text: (n) => `${n} 件の資料は本文が空のため、本文検索に入っていません`,
  md_docs_failed_many: (n) => `${n} 件の資料を読み取れませんでした（本文検索と意味で探すための登録は続けています。失敗の一覧で原因を確認してください）`,
  es_text_read_failed: (n) => `${n} 件の資料は本文を読めず、本文検索に入っていません`,
  es_embed_failed_bm25_only: () => '意味で探すための登録に失敗したため、キーワードだけで検索します',
  es_vectors_missing: (n) => `${n} 件の資料は意味で探すための登録が済んでいません（キーワードでは見つかります。次の「今すぐ更新」で続けます）`,
};

// 「どう読み取ったか」の平文バッジ。データ源は取り込み時の来歴（provenance）で、表示のみ。method 1個＋（該当時のみ）旧形式変換／照合差分の最大2〜3個に抑える。
const PROV_METHOD = {                       // 主たる読み取り方法 → 平文
  ooxml: 'Office から直接読み取り',
  pdf_text: 'PDF の文字を抽出',
  pdf_scan_ocr: '画像の文字を読み取って検索（OCR）',
  markitdown: '文書を広く読み取り（MarkitDown）',
  markitdown_ocr: 'AI が画像を見て読み取り（数値は要確認）',   // 視覚読み取り（VLM）
  // 後方互換のみ: 既存の派生 meta.json に method="ocr" の来歴が残っている間は表示だけ維持する。
  ocr: '画像から文字を読み取り（旧方式）',
};
const PROV_LEGACY = {                       // 旧形式（.doc/.xls/.ppt）の前段変換バックエンド → 平文
  libreoffice: '旧形式を変換してから読み取り（LibreOffice）',
  office_com: '旧形式を変換してから読み取り（Office 連携）',
};
const CONFLICT_TIP = '別の方法で読むと追加の内容が見つかりました。原本を確認してください';

// 画像で読んだ PDF のうち読めていないページがあるときだけ出す注意（全部読めていれば出さない）。
function pdfPagesBadge(pp) {
  if (!pp || !(pp.over_limit || pp.budget_cut || pp.unread)) return '';
  const parts = [];
  if (pp.over_limit) parts.push(`上限のため ${pp.over_limit} ページは読んでいません`);
  if (pp.budget_cut) parts.push(`時間切れで ${pp.budget_cut} ページは読んでいません`);
  if (pp.unread) parts.push(`${pp.unread} ページは読み取れませんでした`);
  return `<span class="provbadge warn" title="${esc(parts.join('。'))}">全 ${esc(pp.total)} ページのうち一部は未読</span>`;
}

function provBadges(p) {                     // 文書一覧の来歴バッジ（無ければ空文字＝後方互換）
  if (!p) return '';
  const out = [];
  const m = PROV_METHOD[p.method];
  if (m) out.push(`<span class="provbadge">${esc(m)}</span>`);
  const lb = PROV_LEGACY[p.legacy_backend];
  if (lb) out.push(`<span class="provbadge">${esc(lb)}</span>`);
  if (p.has_conflicts) out.push(`<span class="provbadge warn" title="${esc(CONFLICT_TIP)}">照合で差分あり</span>`);
  const pg = pdfPagesBadge(p.pdf_pages);
  if (pg) out.push(pg);  out.push(...provGapBadges(p));
  if (p.metafile_truncated && Object.keys(p.metafile_truncated).length) {
    out.push('<span class="provbadge warn" title="図の中の文字や画像のうち、上限を超えた分は検索の対象に入れていません">図の中の文字・画像を一部省略</span>');
  }
  return out.length ? `<div class="provrow">${out.join('')}</div>` : '';
}

// 文書一覧: 担当アナライザの来歴（コード文書のみ）。`d.analyzer`（`Analyzer.name`）を表示ラベルへ写像する（`d.doctype` は種別表示用の別項目で、取り違えない）。
function analyzerBadgeRow(d) {
  if (d.branch !== 'source' || !d.analyzer) return '';
  return `<div class="provrow"><span class="provbadge">解析: ${esc(analyzerLabel(d.analyzer))}</span></div>`;
}

// 対象外にしないが符号化の読み取りが不確実な資料への注意バッジ（`state` は変えない＝検索/精読は可能・要確認のみ）。
const ENCODING_PARTIAL_TIP = '文字コードの判別が不確実で、一部の文字が正しく読み取れていない可能性があります（要確認）';
function encodingPartialBadge(d) {
  if (!d.encoding_partial) return '';
  return `<div class="provrow"><span class="provbadge warn" title="${esc(ENCODING_PARTIAL_TIP)}">一部が化けている（要確認）</span></div>`;
}
