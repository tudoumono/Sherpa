'use strict';

// Infinity の指定は、新規フォルダの初回登録と次に作る検索データ用。既定のモデル（a.embed）と、検索データごとのモデル（a.uses）と区別して表示する。
const createAdminAISearch = ({ esc, panel, submit, fold, checkForm, protocol, target, isInfinity }) => {
  const same = (x, y) => !!x && !!y && x[0] === y[0] && x[1] === y[1];
  const connectionName = (a, addr) => a.connections[addr]?.name || addr;
  const cost = addr => addr === 'cloud' ? '従量課金の場合あり' : '料金は接続先の契約によります';
  const IMPACTS = {
    current: ['現在の取り込みと検索に使用中', ''],
    switch: ['保存すると、以降の取り込みと検索に使います', 'モデルが異なる検索索引は再取り込みが必要です。完了までキーワード検索になります。'],
    embed: ['新規フォルダの初回登録と、次に作る検索データから使います', '登録済みのフォルダは保存だけでは切り替わりません。構築して公開するまで、公開中の検索データを使います。'],
    rerank: ['通常の検索結果の並び順は変わりません', '比較と任意の実行に使う指定だけを保存します。再埋め込みは不要です。'],
  };
  const PUBLISHED = /^(公開中|待機中|構築中)の検索データ/;
  const published = a => (a.uses || []).filter(([, , use, label]) => use === 'embed' && PUBLISHED.test(label));

  function publishedRows(a) {
    const rows = new Map(published(a).map(row => [JSON.stringify(row), row]));
    if (!rows.size) return '';
    return '<p>次の検索データは、作成時のモデルで資料の更新と質問を処理します。</p>' + [...rows.values()].map(([addr, name, , label]) => `<div class="ai-row" data-published-use>
      <div><small>${esc(label)}</small><br><strong>${esc(name)}</strong></div>
      <span>${esc(connectionName(a, addr))} ・ ${esc(target(a, addr))}</span></div>`).join('');
  }

  function action(s, a, purpose, pair, active) {
    const [addr, name] = pair;
    const form = label => `<form data-action="${purpose}" data-addr="${esc(addr)}" data-model="${esc(name)}">${submit(label)}<output></output></form>`;
    if (isInfinity(a, addr)) return same(a.assignments?.[purpose], pair) ? '<b>指定を保存済み</b>' : form('指定を保存');
    if (!active) return form('このモデルを使う');
    return '<b>使用中</b>' + (addr !== 'cloud' && s.embed_provider.effective === 'auto' ? form('この Ollama に固定') : '');
  }

  function candidate(s, a, purpose, pair) {
    const [addr, name] = pair;
    const active = purpose === 'embed' && same(a.embed, pair);
    const [head, detail] = IMPACTS[isInfinity(a, addr) ? purpose : active ? 'current' : 'switch'];
    return `<tr class="${active ? 'chosen' : ''}">
      <td><strong>${esc(name)}</strong><small>${esc(connectionName(a, addr))} ・ ${esc(protocol(a, addr))}</small></td>
      <td>${esc(target(a, addr))}<small>${cost(addr)}</small></td>
      <td class="ai-impact">${head}<small>${detail}</small></td>
      <td>${checkForm(a, { addr, name })}</td>
      <td>${action(s, a, purpose, pair, active)}</td></tr>`;
  }

  function candidates(s, a, purpose) {
    const rows = Object.entries(a.connections).flatMap(([addr, c]) =>
      c.models.filter(m => m[purpose]).map(m => candidate(s, a, purpose, [addr, m.name])));
    if (!rows.length) return '<p>候補がありません。<a href="#profiles">モデル登録</a>で用途を指定してください。</p>';
    return '<div class="ai-matrix"><table><thead><tr><th>モデル / 接続先</th><th>送信先 / 費用</th><th>選んだときの影響</th>' +
      '<th>動作確認結果</th><th></th></tr></thead><tbody>' + rows.join('') + '</tbody></table></div>';
  }

  function savedRow(a, purpose, label, note) {
    const pair = a.assignments?.[purpose];
    if (!pair) return '';
    return `<div class="ai-row" data-saved-use="${purpose}"><div><small>${label}</small><br><strong>${esc(pair[1])}</strong></div>
      <span>${esc(connectionName(a, pair[0]))} ・ ${esc(target(a, pair[0]))}<br>${note}</span>
      <form data-action="${purpose}_reset"><button>指定を解除</button><output></output></form></div>`;
  }

  function searchModels(s, a) {
    const embed = a.embed;
    const current = embed ? [connectionName(a, embed[0]), protocol(a, embed[0]), target(a, embed[0]), cost(embed[0])].join(' ・ ') :
      '利用できる埋め込みモデルがありません。キーワード検索を使います。';
    return panel('埋め込み', `<p>資料の取り込みと、質問による検索に使います。</p>
      <div class="ai-row"><div><small>現在のモデル</small><br><strong>${esc(embed ? embed[1] : '未設定')}</strong></div><span>${esc(current)}</span></div>
      ${publishedRows(a)}
      ${savedRow(a, 'embed', '次回の検索データ作成用に保存したモデル', published(a).some(row => same(row, a.assignments?.embed)) ?
        '検索データで使用中です。次に作る検索データにも使います。' : '新規フォルダの初回登録か、次に検索データを構築するときに使います。登録済みのフォルダでは、公開するまで現在の検索には使いません。')}
      <p data-index-warning>${indexWarning(a)}</p>
      <p>変更の影響　OpenAI・Azure OpenAI・Ollama のモデルは、保存後の取り込みと検索に使います。Infinity のモデルは、新規フォルダの初回登録と、次に「検索データの公開」で別の検索データを構築するときに使います。どちらも資料の本文を指定した接続先に送ります。初回登録では、接続を確認できなければほかの接続先を使わずに中止します。公開すると質問も同じモデルで処理し、切り戻すと元の検索データのモデルに戻ります。</p>` +
      fold('変更', '<p>クラウドの埋め込みは自動選択です。中央キーがないときは Ollama を使用します。キーを追加した後も同じ Ollama を使う場合は、先に固定してください。</p>' +
        candidates(s, a, 'embed'), '埋め込みのモデルを変更')) +
      panel('再ランキング', `<p>検索で見つかった候補を、質問に近い順に並べ替えるためのモデルです。</p>
      ${savedRow(a, 'rerank', '現在のモデル', '比較と任意の実行だけに使います。通常の検索結果の並び順は変わりません。') ||
        '<div class="ai-row"><div><small>現在のモデル</small><br><strong>使わない</strong></div><span>通常の検索は従来の順位のまま使います。</span></div>'}
      <p>変更の影響　保存したモデルは、比較と任意の実行だけに使います。実行時は質問と検索候補の本文を指定した接続先に送り、料金は接続先の契約によります。通常の検索の順位は変わりません。再埋め込みは不要です。</p>` +
      fold('変更', candidates(s, a, 'rerank'), '再ランキングのモデルを変更'));
  }

  function indices(a) {
    return panel('検索索引との照合', a.indices.map(i =>
      `<div class="ai-row"><strong>${esc(i.world)}</strong><span>${esc(i.model)} ${i.dim ? esc(i.dim) + '次元' : ''}${i.url ? ' ・ ' + esc(connectionName(a, i.url)) : ''}</span>
      <b>${esc(i.status)}</b></div>`).join('') || '<p>登録済みの資料フォルダはありません。</p>');
  }

  function indexWarning(a) {
    const rows = a.indices || [];
    const mismatch = rows.filter(i => i.model && i.status !== '一致').length;
    const unknown = rows.filter(i => i.unavailable).length;
    return [mismatch && '現在のモデルと一致しない検索索引が' + mismatch + '件あります。',
      unknown && '確認できない検索索引が' + unknown + '件あります。',
      (mismatch || unknown) && '「検索の詳細設定」で対象を確認してください。'].filter(Boolean).join('');
  }

  return { searchModels, indices, indexWarning };
};
