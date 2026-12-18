// 資料フォルダごとの状態の欄の「画像の文字の読み取り（OCR）」の段（表示のみ）。済み・残り・読めなかった件数と状態はサーバーの `ocr_remaining`、文言はここで組む。
const OCR_ORDER_NOTE = 'ほかの資料フォルダの分と順番に読みます。スキャンのページから先に読みます。';

function ocrEtaText(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  if (s < 60) return '1 分未満';
  if (s < 3600) return `${Math.floor(s / 60)} 分`;
  return `${Math.floor(s / 3600)} 時間 ${Math.floor(s % 3600 / 60)} 分`;
}

function ocrCount(n) {
  return (Number(n) || 0).toLocaleString('ja-JP');
}

// 済みの件数と全体（済み＋残り＋読めなかった）に占める割合。全体が 0 件なら出さない。
function ocrDoneText(r, left) {
  const done = Number(r.done) || 0;
  const total = done + left + (Number(r.failed) || 0);
  if (total === 0) return '';
  return `済み ${ocrCount(done)} 件（全体の ${Math.floor(done * 100 / total)}%）・`;
}

function ocrRemainingHtml(r) {
  if (!r) return '';
  const head = '<b>画像の文字の読み取り（OCR）</b>';
  if (!r.counted) return `<div class="status-section">${head}<span>残りの件数を数えられませんでした。</span></div>`;
  if (!r.shown) return '';
  const left = (Number(r.scan_pages) || 0) + (Number(r.embedded_images) || 0);
  const done = ocrDoneText(r, left);
  const failed = Number(r.failed) > 0 ? `・読めなかった ${ocrCount(r.failed)} 件` : '';
  if (left === 0 && !r.counting) return `<div class="status-section">${head}<span>${done}残りはありません${failed}</span></div>`;
  const counts = `${done}残り スキャンのページ ${ocrCount(r.scan_pages)} 件・貼られた画像 ${ocrCount(r.embedded_images)} 件`
    + (r.counting ? '（まだ数えている途中）' : '') + failed;
  let notes;
  if (!r.enabled) {
    notes = '<div class="muted">OCR は止めています。入れると読み始めます。</div>';
  } else if (!r.workers) {
    notes = '<div>OCR のワーカーが動いていないため、かかる時間は出せません。</div>';
  } else {
    const time = left === 0 ? 'かかる時間は、数え終わった後に出します。'
      : r.eta_seconds != null && r.seconds_per_item != null
        ? `あと約 ${ocrEtaText(r.eta_seconds)}（1 枚 ${Number(r.seconds_per_item).toFixed(1)} 秒・ワーカー ${ocrCount(r.workers)} 本で計算）`
        : 'かかる時間は、この機械で何枚か読んだ後に出します。';
    notes = `<div>${time}</div><div class="muted">${OCR_ORDER_NOTE}</div>`;
  }
  return `<div class="status-section">${head}<span>${counts}</span>${notes}</div>`;
}
