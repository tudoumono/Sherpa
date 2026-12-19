// 資料の画面の「フォルダの置き方を点検」。押すと GET /worlds/{wid}/folder-check を呼び、3 段の件数と項目の表を出す。
// 設計: docs/design/scope.md「資料フォルダの登録・解決・付け替え（registry）」
(() => {
  const $ = Sherpa.$, esc = Sherpa.esc, getJSON = Sherpa.getJSON;
  const ORDER = ['合わない', '注意', '合う'];
  const TAG = { '合う': 'b-static', '注意': 'b-llm', '合わない': 'statustag deprecated' };

  function counts(items) {
    const n = { '合う': 0, '注意': 0, '合わない': 0 };
    items.forEach((it) => { n[it.result] += 1; });
    return n;
  }

  function row(it) {
    const ex = (it.examples || []).length
      ? `<div class="muted" style="font-size:var(--text-small);margin-top:4px">${it.examples.map(esc).join('<br>')}</div>` : '';
    return `<tr><td><span class="badge ${TAG[it.result]}">${esc(it.result)}</span></td>`
      + `<td>${esc(it.path || '（全体）')}</td>`
      + `<td>${esc(it.what)}${ex}</td><td>${esc(it.treatment)}</td><td>${esc(it.fix || '')}</td></tr>`;
  }

  function table(items) {
    return `<table class="grid"><thead><tr><th style="width:80px">結果</th><th style="width:160px">場所</th>`
      + `<th>何が</th><th>Slouch の扱い</th><th>直し方</th></tr></thead><tbody>${items.map(row).join('')}</tbody></table>`;
  }

  let revision;
  function recognition(data) {
    revision = data.correction_revision;
    if (!_pv || revision !== _pv.correction_revision) return '<p>設定が変わりました。画面を更新してください。</p>';
    const { parents = {}, sources = {}, skip = [], boundaries = [] } = _pv.corrections || {};
    const kinds = { list: '変更一覧', order: '番号順から推定', oldest: '先頭', none: '未特定', conflict: '変更一覧が不一致' };
    const lines = ['<p>登録フォルダ直下の区切りは固定です。サブフォルダを分けると、最も近い区切りの中だけで関係を調べます。</p>'];
    if (_pv.settings_pending) lines.push('<p>保存した設定はまだ取り込みに反映されていません。</p>');
    lines.push('<label>別のプロジェクトにするフォルダ <input list="project-dirs" id="project-dir"></label>'
      + '<datalist id="project-dirs">' + data.directories.map((d) => '<option value="' + esc(d) + '"></option>').join('')
      + '</datalist> <button class="mini" data-add>区切りを保存</button>');
    for (const path of boundaries) lines.push('<p>' + esc(path) + ' <button class="mini" data-boundary="' + esc(path) + '">区切りを自動に戻す</button></p>');
    lines.push('<p>最後の台帳と現在の変更一覧から判定しています。指定は次の取り込みで反映します。</p>');
    const shown = new Set();
    for (const { project } of data.projects) {
      const rows = data.period_folders.filter((r) => r.project === project).map(({ path, candidates, parents: auto }) => {
        shown.add(path);
        const saved = Object.hasOwn(sources, path) ? sources[path] : undefined;
        const basis = auto.map((r) => (r.scope ? esc(r.scope) + '　' : '') + esc(r.parent || '—')
          + '（' + esc(kinds[r.kind] || '未特定') + '）').join('<br>');
        if (saved && !candidates.includes(saved)) candidates.push(saved);
        return '<tr><td>' + esc(path) + '</td><td>' + basis + '</td><td><select aria-label="' + esc(path) + 'の引き継ぎ元">'
          + '<option value="auto">自動判定</option><option value="none"' + (saved === null ? ' selected' : '') + '>引き継ぎなし</option>'
          + candidates.map((p) => '<option value="p:' + esc(p) + '"' + (p === saved ? ' selected' : '') + '>' + esc(p) + '</option>').join('')
          + '<option value="skip">期として扱わない</option></select> <button class="mini" data-path-period="' + esc(path) + '">保存</button></td></tr>';
      });
      lines.push('<h3>' + esc(project) + '</h3>' + (rows.length
        ? '<table class="grid"><thead><tr><th>期のフォルダ</th><th>自動判定の引き継ぎ元</th><th>引き継ぎ元の指定</th></tr></thead><tbody>' + rows.join('') + '</tbody></table>'
        : '<p>期の区切りは認識していません。</p>'));
    }
    for (const path of [...skip, ...Object.keys(sources)]) {
      if (!shown.has(path)) lines.push('<p>' + esc(path) + (skip.includes(path) ? '（期として扱わない）' : '（未検出）')
        + ' <button class="mini" data-path-period="' + esc(path) + '">自動に戻す</button></p>');
    }
    for (const [project, entries] of Object.entries(parents)) {
      for (const [name, parent] of Object.entries(entries)) lines.push('<p>' + esc(project + ' / ' + name)
        + ' の一括指定（個別指定を優先） ' + esc(parent || '引き継ぎなし')
        + ' <button class="mini" data-project="' + esc(project) + '" data-period="' + esc(name) + '">自動に戻す</button></p>');
    }
    return lines.join('');
  }

  $('chk-out').addEventListener('click', async (e) => {
    const btn = e.target.closest('button');
    if (!btn || !embeddedFolders) return;
    if (_pv?.world !== $('version').value || _pv.correction_revision !== revision) return run();
    const d = btn.dataset;
    const value = btn.parentElement.querySelector('select')?.value || 'auto';
    let change;
    if (d.add !== undefined) change = { boundary: $('project-dir').value };
    else if (d.boundary) change = { boundary: d.boundary, auto: true };
    else if (d.period) change = { project: d.project, period: d.period, auto: true };
    else change = { period_path: d.pathPeriod, auto: value === 'auto', skip: value === 'skip',
      parent: value.startsWith('p:') ? value.slice(2) : null };
    if (await saveCorrection(btn, change)) await run();
  });

  function render(world, data) {
    if (embeddedFolders) {
      $('chk-out').innerHTML = (data.ledger_at ? '<p>台帳更新　' + esc(Sherpa.fmtDateTime(data.ledger_at)) + '</p>' : '')
        + recognition(data);
      return;
    }
    const items = [...data.items].sort((a, b) => ORDER.indexOf(a.result) - ORDER.indexOf(b.result));
    const n = counts(items);
    const first = items.filter((it) => it.result !== '合う'), good = items.filter((it) => it.result === '合う');
    const at = data.ledger_at ? `最後の取り込み（${esc(Sherpa.fmtDateTime(data.ledger_at))}）の時点の名前で点検しました。` : '';
    $('chk-out').innerHTML =
      `<div style="margin-bottom:8px"><span class="badge b-static">合う ${n['合う']} 件</span> `
      + `<span class="badge b-llm">注意 ${n['注意']} 件</span> `
      + `<span class="badge statustag deprecated">合わない ${n['合わない']} 件</span></div>`
      + (at ? `<div class="muted" style="font-size:var(--text-small);margin-bottom:8px">${at}</div>` : '')
      + (first.length ? table(first) : '<div class="empty">注意・合わないものはありません</div>')
      + (good.length ? `<details style="margin-top:8px"><summary>合うもの（${good.length} 件）</summary>${table(good)}</details>` : '')
      + ((data.not_counted || []).length ? `<details style="margin-top:8px"><summary>数えていないもの（${data.not_counted.length} 件）</summary>${data.not_counted.map((t) => `<div class="muted" style="font-size:var(--text-small)">${esc(t)}</div>`).join('')}</details>` : '')
      + `<div style="margin-top:8px"><a id="chk-md" href="/worlds/${encodeURIComponent(world)}/folder-check?format=md" download>点検の結果をダウンロード（Markdown）</a></div>`;
  }

  async function run() {
    const world = $('version').value, btn = $('chk-btn');
    btn.disabled = true;
    $('chk-out').innerHTML = '<div class="loading"><span class="spinner spinner-sm"></span>点検中…</div>';
    try {
      const data = await getJSON(`/worlds/${encodeURIComponent(world)}/folder-check`);
      if (world === $('version').value) render(world, data);
    } catch (e) {
      $('chk-out').innerHTML = `<div class="danger">${esc(e.message)}</div>`;
    } finally {
      btn.disabled = false;
    }
  }
  if (embeddedFolders) {
    $('checkcard').querySelector('.card-head').textContent = 'フォルダの認識結果';
    $('checkcard').querySelector('.muted').textContent = 'プロジェクトごとの期と引き継ぎ元を確認できます。';
    $('chk-btn').textContent = '認識結果を更新';
    $('tabbtn-setup').addEventListener('click', run);
  }
  $('chk-btn').addEventListener('click', run);
})();
