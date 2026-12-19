'use strict';

function bindIngestRelations({ getPreview, saveCorrection, download }) {
  let graphHistory = [], fileEdges = [];
  async function showRelations(path) {
    const world = $('version').value;
    const dialog = $('rel-dialog');
    graphHistory = [{ path, q: '' }];
    fileEdges = [];
    $('rel-output').innerHTML = _LOADING_INLINE;
    $('rel-search').value = '';
    $('rel-search').disabled = true;
    dialog.showModal();
    const current = graphHistory;
    try {
      const g = await getJSON('/ingest/preview/graph?world=' + encodeURIComponent(world));
      if (current !== graphHistory || world !== $('version').value) return;
      if (g.graph_note) { renderRelations(g.graph_note); return; }
      const names = new Set(getPreview().documents.map((d) => d.name));
      fileEdges = g.relations.filter((r) => r.src_path !== r.dst_path && names.has(r.src_path) && names.has(r.dst_path));
      $('rel-search').disabled = false;
      renderRelations();
    } catch (e) {
      if (current === graphHistory) $('rel-output').textContent = '関係を取得できません: ' + e.message;
    }
  }

  function renderRelations(note) {
    const current = graphHistory.at(-1);
    if (!current) return;
    $('rel-search').value = current.q;
    $('rel-home').disabled = $('rel-back').disabled = graphHistory.length === 1;
    const excluded = getPreview().corrections?.edges || {};
    const removed = Object.entries(excluded).filter(([, [src, dst]]) => src === current.path || dst === current.path);
    const direction = (source, target, label) => {
      const matches = fileEdges.filter((r) => !excluded[r.edge_key] && r[source] === current.path && r[target].toLowerCase().includes(current.q.toLowerCase()));
      const start = current[source] || 0;
      const rows = matches.slice(start, start + 10).map((r) =>
        '<tr><td><button class="mini" data-follow="' + esc(r[target]) + '">' + esc(r[target]) + '</button></td><td>' + esc(r.type)
        + '（' + esc(r.src) + ' → ' + esc(r.dst) + '）</td><td><button class="mini" data-dl="' + esc(r[target]) + '">原本</button> '
        + (r.edge_key ? '<button class="mini" data-exclude="' + esc(r.edge_key) + '">関係を除外</button>' : '') + '</td></tr>');
      const page = (to, text) => '<button class="mini" data-side="' + source + '" data-start="' + to + '">' + text + '</button>';
      return '<h3>' + label + ' ' + matches.length + ' 件</h3><table class="grid"><tbody>' + rows.join('') + '</tbody></table>'
        + (start ? page(start - 10, '前へ') : '') + (start + 10 < matches.length ? page(start + 10, '次へ') : '');
    };
    $('rel-output').innerHTML = '<h3 style="overflow-wrap:anywhere">' + esc(current.path) + ' <button class="mini" data-dl="' + esc(current.path) + '">原本</button></h3>'
      + '<p>両方のファイルを特定できた関係を表示しています。</p>'
      + (getPreview().settings_pending ? '<p>保存した設定はまだ取り込みに反映されていません。</p>' : '')
      + (note ? '<p>' + esc(note) + '</p>' : direction('dst_path', 'src_path', 'このファイルを使うもの') + direction('src_path', 'dst_path', 'このファイルが使うもの'))
      + '<h3>除外指定　' + removed.length + ' 件</h3>' + removed.map(([key, [src, dst, type]]) =>
        '<p>' + esc(src + ' → ' + dst + '（' + type + '）') + ' <button class="mini" data-restore="' + esc(key) + '">復元</button></p>').join('');
  }

  $('rel-output').onclick = async (e) => {
    const d = e.target.dataset;
    if (d.exclude || d.restore) {
      if (await saveCorrection(e.target, { edge_key: d.exclude || d.restore, exclude: !!d.exclude })) {
        if ($('rel-dialog').open) renderRelations();
      }
      return;
    }
    if (d.dl) return download(d.dl);
    if (d.follow) graphHistory.push({ path: d.follow, q: '' });
    if (d.side) graphHistory.at(-1)[d.side] = Number(d.start);
    if (d.follow || d.side) renderRelations();
  };
  $('rel-search').oninput = (e) => {
    Object.assign(graphHistory.at(-1), { q: e.target.value, src_path: 0, dst_path: 0 });
    renderRelations();
  };
  $('rel-back').onclick = () => { if (graphHistory.length > 1) { graphHistory.pop(); renderRelations(); } };
  $('rel-home').onclick = () => { if (graphHistory.length > 1) { graphHistory.length = 1; renderRelations(); } };
  $('rel-close').onclick = () => $('rel-dialog').close();
  $('rel-dialog').onclose = () => { graphHistory = []; fileEdges = []; };
  return showRelations;
}
