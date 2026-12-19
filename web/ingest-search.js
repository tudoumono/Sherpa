'use strict';

function bindIngestSearch(getFolder) {
  // ===== 全文検索（共有KB・read-only） =====
  function updateEsScope() {
    const folder = getFolder();
    const world = $('version').selectedOptions[0] ? $('version').selectedOptions[0].textContent : $('version').value;
    $('es-scope').textContent = (folder ? `範囲: ${folder}` : `${world || '資料フォルダ'} 全体`);
  }

  // ヒットの由来（小さく・専門用語ゼロ）。ヒットカードはスペースが狭いため一覧側（PROV_METHOD）より短い平文にする。ocr は後方互換のみ。
  const ES_METHOD = { ooxml: 'Office から抽出', pdf_text: 'PDF から抽出',
                      markitdown: '広く読み取り', markitdown_ocr: 'AI が画像から読み取り',
                      ocr: '画像から読み取り（旧）' };
  function esProvBadges(h) {                   // ヒットカードの由来バッジ（無ければ空文字）
    const out = [];
    const m = ES_METHOD[h.extraction_method];
    if (m) out.push(`<span class="provbadge">${esc(m)}</span>`);
    if (h.has_conflicts) out.push(`<span class="provbadge warn" title="${esc(CONFLICT_TIP)}">照合で差分あり</span>`);
    return out.join('');
  }

  function renderEsHits(hits) {
    if (!hits.length) {
      $('eshits').innerHTML = '<div class="empty">該当するヒットはありません</div>';
      return;
    }
    $('eshits').innerHTML = hits.map((h) => {
      const nscore = Number(h.score);
      const score = Number.isFinite(nscore) ? `score ${nscore.toFixed(2)}` : '';
      const line = h.line == null ? '' : `行 ${esc(h.line)}`;
      const ext = h.ext ? esc(h.ext) : '';
      return `<div class="eshit"><div class="meta"><span class="doc">${esc(h.doc_id)}</span>`
        + [line, score, ext].filter(Boolean).map((x) => `<span>${x}</span>`).join('')
        + esProvBadges(h)
        + `</div><pre>${esc(h.snippet || '')}</pre></div>`;
    }).join('');
  }

  async function searchEs() {
    const q = $('esq').value.trim();
    if (!q) { $('eshits').innerHTML = '<div class="muted">検索語を入力してください</div>'; return; }
    const ps = new URLSearchParams({ world: $('version').value, query: q });
    const folder = getFolder();
    if (folder) ps.append('scope_paths', folder);
    $('eshits').setAttribute('aria-busy', 'true');
    $('eshits').innerHTML = '<div class="loading-inline" role="status"><span class="spinner spinner-sm"></span><span>社内資料を検索しています...</span></div>';
    try {
      const d = await api('GET', `/admin/es/search?${ps.toString()}`);
      renderEsHits(d.hits || []);
    } catch (e) {
      $('eshits').innerHTML = `<div class="danger">検索できません: ${esc(e.message)}</div>`;
    } finally {
      $('eshits').setAttribute('aria-busy', 'false');
    }
  }

  $('esbtn').addEventListener('click', searchEs);
  $('esq').addEventListener('keydown', (e) => { if (e.isComposing || e.keyCode === 229) return; if (e.key === 'Enter') searchEs(); });
  return { searchEs, updateEsScope };
}
