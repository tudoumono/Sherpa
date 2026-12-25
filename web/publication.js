(() => {
  'use strict';

  const { $, api, esc, fmtDateTime } = Sherpa;
  const settings = $('publication-mode');
  const panel = settings || $('tab-publication');
  const modes = {auto:'自動公開', important:'重要な変更のみ確認', manual:'手動公開'};
  const actions = {build:'別の検索データを構築', update:'公開中の資料を差分更新',
    refresh:'待機中の差分を再取り込み', switch:'こちらに切り替える', delete:'削除'};
  const summary = document.createElement('div');
  summary.className = 'publication';
  let folder, checking, current, request = 0, timer, saving = false;
  const url = world => '/admin/publication/' + encodeURIComponent(world);
  const text = v => esc(String(v ?? '—'));
  const count = v => v == null ? '—' : text(Number(v).toLocaleString('ja-JP'));
  const label = item => item ? [item.provider, item.model, item.dimensions && item.dimensions + ' 次元'].filter(Boolean).join(' / ') || '埋め込みなし' : '—';
  const date = v => v ? text(fmtDateTime(v)) : '—';
  const link = (id, title) => `<a target="_top" href="admin.html#${id}">${title}</a>`;
  const note = msg => `<p class="pub-warning" role="alert">${text(msg)}</p>`;
  const btn = (action, disabled, style='btn-ghost') =>
    `<button type="button" class="${style} mini" data-pub="${action}" ${disabled?'disabled':''}>${actions[action]}</button>`;

  function size(n) {
    if (!Number.isFinite(n)) return '—';
    const i = Math.min(4, Math.floor(Math.log(Math.max(n, 1)) / Math.log(1024)));
    return (n / 1024 ** i).toLocaleString('ja-JP', {maximumFractionDigits:2}) + ' ' + ['B','KB','MB','GB','TB'][i];
  }

  function delta(s) {
    const keys = {added:'追加', modified:'変更', deleted:'削除'};
    return Object.entries(keys).map(([key, name]) => {
      const list = s.changes?.[key] || [];
      return {name, list, length:s.changes?.counts?.[key] ?? (Array.isArray(list) ? list.length : Number(list))};
    });
  }

  const deltaText = s => delta(s).map(d => d.name + ' ' + d.length + ' 件').join('、');

  function compare(s) {
    const cells = ['A','B'].map(slot => [s.live,s.standby].find(row => row?.slot === slot));
    const row = (title, render) => '<tr><th scope="row">' + title + '</th>' +
      cells.map(item => '<td>' + (item ? render(item) : '—') + '</td>').join('') + '</tr>';
    const diff = delta(s).some(d => d.length);
    const reason = s.blocked?.length ? '切り替え不可' : diff ? '差分の再取り込みが必要' : '切り替え可能';
    return '<div class="pub-scroll"><table><thead><tr><th>項目</th><th>データA</th><th>データB</th></tr></thead><tbody>' +
      row('状態', x => x === s.live ? '<span class="pub-live">公開中</span>' :
        (x.status === 'failed' ? '要再構築' : s.busy ? '処理中' : x.published_at ? '待機中' : '公開待ち')) +
      row('接続先', x => text(x.provider)) + row('モデル', x => text(x.model || '埋め込みなし')) +
      row('次元数', x => count(x.dimensions)) +
      row('切り替え', x => x === s.live ? '利用者が参照中' : s.busy ? '処理中' : reason) +
      row('最終更新', x => date(x.updated_at)) + row('最終公開', x => date(x.published_at)) +
      row('資料数', x => count(x.documents)) + row('読み取り失敗', x => count(x.errors)) +
      row('ベクトル未作成', x => count(x.missing)) + row('検索データ容量', x => size(x.bytes)) +
      row('埋め込みキャッシュ', x => size(x.cache_bytes)) +
      row('操作', x => x === s.live ? '—' : btn('switch', s.busy || diff || s.blocked?.length, 'btn-primary') +
        ' ' + btn('delete', s.busy, 'btn-ghost danger')) + '</tbody></table></div>';
  }

  function details(s) {
    const files = delta(s).filter(d => Array.isArray(d.list) && d.length).map(d =>
      `<h3>${d.name}${d.list.length < d.length ? "（先頭 " + d.list.length + " 件）" : ""}</h3><pre>${text(d.list.join('\n'))}</pre>`).join('');
    const info = [s.live,s.standby].filter(Boolean).map(x => {
      const lines = typeof x.details === 'object' && x.details ? Object.entries(x.details).map(([k,v]) =>
        k + '　' + (typeof v === 'object' ? JSON.stringify(v, null, 2) : v)).join('\n') : x.details;
      return `<h3>データ${text(x.slot)}</h3><p>埋め込みの再利用 ${count(x.reused)} 件　新規 ${count(x.embedded)} 件</p>
        ${lines ? '<pre>'+text(lines)+'</pre>' : ''}`;
    }).join('');
    return `<details><summary>差分と処理の詳細　${text(deltaText(s))}</summary>${files}${info}</details>`;
  }

  function trial(s) {
    if (!s.standby || s.busy || s.blocked?.length || s.standby.status === 'failed') return '';
    const params = new URLSearchParams({candidate:s.standby.id, world:s.world});
    return `<section><h3>公開前の検証</h3>
      <form class="pub-row"><input type="search" required maxlength="1000" aria-label="検索語" placeholder="検索語">
      <button class="btn-ghost">検索を試す</button>
      <button class="btn-ghost" value="both">公開中と比較</button></form>
      <div class="pub-comparison" role="status"></div>
      <p>検証チャットは管理者専用です。AI 利用料金が発生する場合があります。</p>
      ${s.blocked?.length ? '' : '<a target="_top" href="chat.html?' + text(params.toString()) + '">チャットで試す</a>'}
      </section>`;
  }

  async function search(event) {
    event.preventDefault();
    const form = event.target, s = current;
    const query = form.querySelector('input').value.trim();
    if (!query || !s || saving) return;
    const results = form.nextElementSibling;
    results.replaceChildren();
    const targets = event.submitter?.value === 'both' ? [s.live, s.standby] : [s.standby];
    form.inert = true;
    for (const item of targets) {
      const box = document.createElement('article');
      box.innerHTML = Sherpa.progressHTML({label:'データ' + item.slot + ' を検索中…'});
      results.append(box);
      try {
        const res = await api('POST',url(s.world),{action:'search', slot:item.slot, query, token:s.token});
        const hits = res.results || [];
        box.innerHTML = `<h3>データ${text(item.slot)}　${count(res.elapsed_ms)} ms</h3>` +
          (hits.map(r => `<div class="pub-hit"><strong>${text(r.path)}</strong><br>${text(r.text)}</div>`).join('') || '該当なし');
      } catch (e) {
        box.innerHTML = note('データ' + item.slot + '　' + e.message);
      }
    }
    form.inert = false;
  }

  function embedCost(live) {
    const provider = live?.provider?.toLowerCase();
    const local = provider === 'ollama';
    const off = live && !provider && !live.model;
    const name = {openai:'OpenAI', azure:'Azure OpenAI', infinity:'Infinity', custom:'外部接続先'}[provider];
    const message = local ? 'Ollama で埋め込みを作成します。外部 API の利用料はかかりません。' : off ? '埋め込みの設定なし'
      : name ? name + ' で埋め込みを作ると料金がかかる場合があります'
      : '埋め込みの接続先を確認できません。料金がかかる場合があります';
    return {caution: !local && !off, message};
  }

  function showEmbedCost(world, live) {
    const button = $('list')?.querySelector('[data-refresh]');
    if (!button || button.dataset.refresh !== world) return;
    const section = button.closest('.folder-update');
    section.querySelector('[data-embed-target]').textContent = embeddingDestination(live);
    const cost = embedCost(live);
    button.classList.toggle('cost-caution', cost.caution);
    section.querySelector('#embed-cost').textContent = cost.message;
  }

  function render(s, message='') {
    current = s;
    if (settings) {
      panel.innerHTML = '<h2>検索データの公開方法</h2><div class="pub-row"><select aria-label="公開方法">' +
        Object.entries(modes).map(([id,title]) => `<option value="${id}" ${id===s.mode?'selected':''}>${title}</option>`).join('') +
        '</select><button type="button" data-pub="mode" class="btn-ghost">公開方法を保存</button></div>' +
        '<p>自動公開では正常終了後に公開します。重要な変更のみ確認では通常の差分を自動反映し、手動公開では毎回確認します。重大な障害がある場合は公開できません。</p>' +
        '<div role="status">' + text(message) + '</div>';
      return;
    }
    showEmbedCost(s.world, s.live);
    showRecovery(s.world, s.live, s.busy);
    const buildCost = embedCost(s.next);
    const short = s.free_bytes != null && s.required_bytes > s.free_bytes;
    publicationLine(s);
    panel.innerHTML = `<div class="pub-row"><h2>検索データの公開</h2>${text(modes[s.mode])}
      <button type="button" data-pub="reload" class="btn-ghost mini">再読み込み</button></div>
      <p>資料の一覧・グラフ・全文検索はまとめて切り替わります。原本のフォルダは共通です。</p>
      <div role="status">${text(message)} ${s.busy?Sherpa.progressHTML({label:'公開処理中です。',announce:false}):''} ${link('jobs','処理状況の詳細確認')}</div>
      ${s.failure?note(s.failure):''}
      ${compare(s)}${(s.blocked || []).map(note).join('')}
      <p>共有キャッシュ ${size(s.shared_bytes)}　空き ${size(s.free_bytes)}</p>
      ${details(s)}
      ${s.standby?`<div class="pub-row">${btn('refresh',s.busy || short)} ${text(embedCost(s.standby).message)}</div>`:''}
      ${trial(s)}
      <section><h2>公開中の資料を更新</h2>
      <div class="pub-row">${btn('update',s.busy || short)} 待機中のデータは変わりません。</div>
      <p>${text(embedCost(s.live).message)}</p></section>
      <section><h2>別の検索データを準備</h2>
      <p>次回の構築　${text(label(s.next))}　必要な空き容量の見込み ${size(s.required_bytes)}</p>
      <p>${text(buildCost.message)}</p>
      ${short?note('構築に必要な空き容量が足りません。'):''}
      <div class="pub-row">${btn('build',s.busy || short,buildCost.caution?'btn-primary cost-caution':'btn-primary')}
      ${link('vector-settings','検索設定')}
      ${link('ingest-settings','公開方法を変更')}</div></section>`;
    clearTimeout(timer);
    if (s.busy) timer = setTimeout(() => load(s.world), 5000);
  }

  function explain(action, s) {
    const x = s.standby;
    const old = '現在の公開先　データ' + s.live.slot + '　' + label(s.live);
    const target = x && 'データ' + x.slot + '　' + label(x);
    if (action === 'mode') return '公開方法を「' + modes[panel.querySelector('select').value] + '」に変更しますか？';
    if (action === 'delete') return [target+' を削除しますか？', old,
      '検索データ '+size(x.bytes)+' と専用キャッシュを削除します。共有分 '+size(s.shared_bytes)+' と原本は残ります。',
      '解放見込み '+size(x.bytes + Math.max(0,x.cache_bytes - s.shared_bytes)),
      'すぐには切り戻せなくなります。再構築には計算や料金が発生する場合があります。'].join('\n');
    if (action === 'switch') return [old,'埋め込み接続の確認で料金が発生する場合があります。','切り替え先　'+target, deltaText(s),
      '読み取り失敗 '+count(x.errors)+' 件、ベクトル未作成 '+count(x.missing)+' 件',
      '切り替え後の検索は新しいデータを使います。現在の公開先は待機中として残ります。切り替えますか？'].join('\n');
    if (action === 'refresh') return [target,deltaText(s),embedCost(x).message,'待機中の設定を維持して再取り込みします。公開先は変わりません。続けますか？'].join('\n');
    if (action === 'update') return [old,deltaText({changes:s.live_changes ?? s.changes}),embedCost(s.live).message,'公開中だけを差分更新します。待機中は変更しません。続けますか？'].join('\n');
    return [old,'次回の設定　'+label(s.next),'公開方法　'+modes[s.mode],
      x ? target+' を上書きし、今の待機データには戻せなくなります。' : '',
      embedCost(s.next).message,'構築しますか？'].filter(Boolean).join('\n');
  }

  async function save(action) {
    const s = current;
    if (!s || s.summary || saving || !confirm(explain(action,s))) return;
    clearTimeout(timer);
    saving = true;
    panel.querySelectorAll('button, select').forEach(el => { el.disabled = true; });
    panel.querySelector('[role="status"]').innerHTML = '処理中です。' + link('jobs','処理状況の詳細確認');
    const data = {action, token:s.token};
    if (action === 'mode') data.mode = panel.querySelector('select').value;
    if (action === 'build' && s.standby) data.overwrite = true;
    if (action === 'update') data.approved = true;
    const id = ++request;
    try {
      const result = await api('POST',url(s.world),data);
      if (id === request) render(result,action === 'mode'?'公開方法を保存しました。':'操作を受け付けました。');
    } catch (e) {
      if (id === request) await load(s.world,e.message + ' 最新の状態を確認してください。');
    } finally {
      saving = false;
    }
  }

  function overview(s) {
    current = {...s, summary:true};
    showEmbedCost(s.world, s.live || s.embedding);
    showRecovery(s.world, s.live, s.busy);
    publicationLine(s);
  }

  function publicationLine(s) {
    const live = s.live;
    const detail = live ? '公開中　データ' + text(live.slot) : '公開記録なし';
    summary.innerHTML = `<div><b>${detail}</b><span>${text(modes[s.mode])}</span></div>
      <nav>${link('checks','動作確認')}<button type="button" class="btn-ghost mini">検索データの公開</button></nav>`;
    if (live?.graph_format_mismatch === null) summary.append('グラフの保存形式は未確認です。');
    summary.querySelector('button').onclick = () => $('tabbtn-publication').click();
  }

  async function fullStatus(world, id) {
    const check = crypto.getRandomValues(new Uint32Array(3)).join('-');
    const endpoint = url(world) + '?check=' + check;
    const line = document.createElement('div');
    line.setAttribute('role','status');
    line.innerHTML = Sherpa.progressHTML({label:'公開状態の確認を依頼中…'});
    panel.replaceChildren(line);
    const active = () => id === request && line.isConnected;
    async function poll() {
      if (!active()) return;
      try {
        const result = await api('GET',endpoint+'&view=progress',undefined,{timeoutMs:6000});
        line.innerHTML = Sherpa.progressHTML({label:result.message || '確認結果を待っています。実行状況は未確認です。'});
      } catch {
        line.textContent = '進捗を取得できません。通信状態を確認してください。再接続中…';
      }
      if (active()) setTimeout(poll, 2500);
    }
    checking = world;
    setTimeout(poll, 800);
    try {
      return await api('GET',endpoint);
    } finally {
      if (id === request) checking = null;
    }
  }

  async function load(world, message='', quick=false) {
    const id = ++request;
    clearTimeout(timer);
    try {
      if (settings) world = (await api('GET','/worlds')).worlds[0]?.world_id;
      if (!world) {
        if (id === request) panel.textContent = '登録フォルダを設定すると公開方法を選択できます。';
        return;
      }
      if (quick) {
        const data = await api('GET',url(world)+'?view=summary',undefined,{timeoutMs:12000});
        if (id === request) overview(data);
        return;
      }
      const data = await fullStatus(world, id);
      if (id === request) render(data,message);
    } catch (e) {
      if (id !== request) return;
      current = null;
      if (!settings) {
        showEmbedCost(world, null);
        showRecovery(world, null);
      }
      summary.textContent = quick ? '公開記録を取得できません。「検索データの公開」で確認してください。' : '';
      panel.innerHTML = note(message + ' 公開状態を確認できません。' + e.message) +
        '<button class="btn-ghost" type="button" data-pub="reload">再読み込み</button>';
    }
  }

  panel.addEventListener('click', event => {
    const action = event.target.closest('[data-pub]')?.dataset.pub;
    if (action === 'reload') load(current?.world || $('version')?.value);
    else if (action) save(action);
  });
  if (settings) {
    const tab = $('tabpanel-ingest');
    new MutationObserver(() => { if (!tab.hidden) load(); }).observe(tab,{attributes:true,attributeFilter:['hidden']});
    return;
  }
  panel.addEventListener('submit', search);
  $('currentcard').append(summary);
  document.addEventListener('publication-folder', event => {
    folder = event.detail;
    if (folder && checking === folder) return;
    checking = null;
    if (!event.detail) {
      request++;
      current = null;
      panel.textContent = summary.textContent = '';
      clearTimeout(timer);
      return;
    }
    if (current?.world !== event.detail) {
      current = null;
      panel.textContent = summary.textContent = '公開状態を確認中…';
    }
    if (location.hash === '#publication') window.IngestTabs.select('publication');
    load(folder, '', panel.hidden);
  });
  $('tabbtn-publication').addEventListener('click', () => { if (!saving && folder && !checking) load(folder); });
  $('list').addEventListener('click', event => {
    const button = event.target.closest('[data-refresh]');
    if (!button || button.dataset.refresh !== current?.world) return;
    if (checking) {
      event.stopImmediatePropagation();
      window.IngestTabs.select('publication');
      return;
    }
    if (current.summary && ['manual', 'important'].includes(current.mode)) {
      event.stopImmediatePropagation();
      window.IngestTabs.select('publication');
      load(folder).then(() => {
        if (current?.world !== button.dataset.refresh || current.summary || current.busy || !button.isConnected) return;
        if (current.mode === 'manual' || (current.mode === 'important' && current.live_changes?.major)) {
          save('update');
        } else {
          window.IngestTabs.select('overview');
          refresh(current.world);
        }
      });
      return;
    }
    if (current.mode !== 'manual' && !(current.mode === 'important' && current.live_changes?.major)) return;
    event.stopImmediatePropagation();
    window.IngestTabs.select('publication');
    if (!current.busy) save('update');
  },true);
})();
