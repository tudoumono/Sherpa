// 出典の分類・記載位置は回答と調査記録で共用する。
'use strict';

const esc = Sherpa.esc;

export function evidenceHTML(answer, note, legacyRows) {
  const sources = new Map((Array.isArray(answer.sources) ? answer.sources : [])
    .filter((s) => s && typeof s.doc_id === 'string').map((s) => [s.doc_id, s]));
  const rows = Array.isArray(answer.source_rows) ? answer.source_rows : legacyRows();
  function row(item, hidden = false) {
    const name = item.path.split('/').pop();
    const folder = item.path.slice(0, -name.length);
    const path = '<span class="ref-path"><small>' + esc(folder) + '</small>' + esc(name) + '</span>';
    const source = sources.get(item.path);
    const url = source && source.download_url;
    const download = typeof url === 'string' && url.startsWith('/documents/download?')
      ? '<a data-dl data-name="' + esc(name) + '" href="' + esc(url) + '" aria-label="' + esc(name) + ' の原本をダウンロード">原本をダウンロード</a>'
      : '<small class="ref-discovery">この画面ではダウンロードできません</small>';
    return '<div class="ref-entry"' + (hidden ? ' hidden' : '') + '>' + path
      + (item.positions.length ? '<span class="ref-location">' + esc(item.positions.join('、')) + '</span>' : '')
      + (source ? note(source) : '') + download
      + (item.reason ? '<small class="ref-reason">' + esc(item.reason) + '</small>' : '') + '</div>';
  }
  function group(label, explanation, primary = false) {
    const items = rows.filter((r) => r.group === label);
    const heading = label + '<button type="button" class="ref-help" aria-label="' + label + 'の説明" aria-expanded="false">?</button>'
      + '<span class="ref-count">' + items.length + ' 件</span>'
      + '<span class="ref-explain" popover>' + explanation + '</span>';
    if (!items.length) return '<div class="ref-none">' + heading + '</div>';
    return '<details' + (primary ? ' open' : '') + '><summary>' + heading + '</summary>'
      + sourceRows(items, row, primary) + '</details>';
  }
  const unknown = rows.filter((r) => r.group === '記録不足');
  const omitted = answer.source_rows_incomplete || ['referenced_docs', 'found_docs', 'sources_unverified'].flatMap((key) =>
    [answer[key + '_more'], answer[key + '_hidden']]).some((n) => Number.isInteger(n) && n > 0);
  return '<section class="ref-list" aria-label="出典"><div class="ref-title">出典</div>'
    + '<div class="ref-extra">'
    + group('回答の根拠', '回答の結論や理由を裏付けるものとして示された資料です。位置は取得記録に基づきます。原本は調査後に更新・削除されることがあります。', true)
    + group('その他の参考資料', '調査中に本文や画像などを取得した資料です。回答の根拠としての指定は確認できません。')
    + group('検索で見つかっただけ', '検索で名前や本文の一部が見つかりました。別途本文を読み取った記録は確認できません。')
    + group('読み取れなかった資料', '資料を特定できなかったり、読み取りに失敗したりした記録です。分かっている理由を表示します。')
    + '</div>' + (unknown.length ? '<details class="ref-unknown"><summary>記録不足で分類できない資料<span class="ref-count">' + unknown.length + ' 件</span></summary>'
      + sourceRows(unknown, row, false) + '</details>' : '')
    + (omitted ? '<small class="muted">記録の上限などにより一部の資料が省略されています。</small>' : '') + '</section>';
}

const initialCount = 3;
const pageSize = 10;
function sourceRows(items, row, primary) {
  if (!primary && items.length <= pageSize) return items.map((r) => row(r)).join('');
  if (items.length <= initialCount) return items.map((r) => row(r)).join('');
  return '<div class="source-browser" data-current="0"><div class="source-controls">' +
    (primary ? '<button type="button" data-expand-sources aria-expanded="false">残り' + (items.length - initialCount) + '件を見る</button>' : '') +
    '<span aria-live="polite">' + (primary ? '' : '1–10 / ' + items.length + ' 件') + '</span>' +
    '<button type="button" ' + (primary ? 'hidden ' : '') + 'disabled data-page="-1">前へ</button>' +
    '<button type="button" ' + (primary ? 'hidden ' : '') + 'data-page="1">次へ</button></div>' +
    '<div class="source-results">' + items.map((item, i) => row(item, i >= (primary ? initialCount : pageSize))).join('') + '</div></div>';
}
function updateList(box, page) {
  const toggle = box.querySelector('[data-expand-sources]');
  const open = !toggle || toggle.getAttribute('aria-expanded') === 'true';
  const hits = [...box.querySelector('.source-results').children];
  box.querySelector('.source-results').scrollTop = 0;
  const first = page * pageSize;
  const last = Math.min(first + (open ? pageSize : initialCount), hits.length);
  const visible = new Set(hits.slice(first, last));
  for (const el of hits) el.hidden = !visible.has(el);
  box.dataset.current = page;
  if (toggle) toggle.textContent = open ? '折りたたむ' : '残り' + (hits.length - initialCount) + '件を見る';
  box.querySelector('[aria-live]').textContent = !open ? '' : hits.length ? (first + 1) + '–' + last + ' / ' + hits.length + ' 件' : '該当なし';
  for (const button of box.querySelectorAll('[data-page]')) {
    button.hidden = !open || hits.length <= pageSize;
    button.disabled = button.dataset.page === '-1' ? !page : last === hits.length;
  }
}
document.addEventListener('click', e => {
  const button = e.target.closest('.source-browser .source-controls button');
  if (!button) return;
  const box = button.closest('.source-browser');
  if (button.hasAttribute('data-expand-sources')) {
    button.setAttribute('aria-expanded', button.getAttribute('aria-expanded') !== 'true');
    updateList(box, 0);
  } else updateList(box, Number(box.dataset.current) + Number(button.dataset.page));
});

document.addEventListener('click', e => {
  if (e.target.closest('.ref-explain')) e.preventDefault();
  const help = e.target.closest('.ref-help');
  if (!help) return;
  e.preventDefault();
  const note = help.parentElement.querySelector('.ref-explain');
  if (note.matches(':popover-open')) return note.hidePopover();
  const rect = help.getBoundingClientRect();
  const center = rect.left + rect.width / 2;
  const left = Math.max(12, Math.min(center - 30, window.innerWidth - 332));
  const above = rect.top > 140;
  note.classList.toggle('above', above);
  note.style.setProperty('--arrow', (center - left) + 'px');
  note.style.left = left + 'px';
  note.style.top = above ? 'auto' : rect.bottom + 10 + 'px';
  note.style.bottom = above ? window.innerHeight - rect.top + 10 + 'px' : 'auto';
  note.showPopover({source: help});
});
document.addEventListener('toggle', e => {
  if (e.target.matches('.ref-explain')) {
    e.target.parentElement.querySelector('.ref-help').setAttribute('aria-expanded', String(e.newState === 'open'));
  }
}, true);
function closeSourceHelp() {
  document.querySelector('.ref-explain:popover-open')?.hidePopover();
}
document.addEventListener('scroll', closeSourceHelp, true);
window.addEventListener('resize', closeSourceHelp);
