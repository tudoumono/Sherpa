'use strict';

// 動作確認の項目と登録モデルを同じ形にそろえ、分類・前回の結果・並び順を決める。画面の部品は扱わない。
const OpsCheckItems = (() => {
  const MODEL = 'モデル別';
  const USES = {embed:'埋め込み', rerank:'再ランキング'};
  const RESULTS = ['ng', 'incomplete', 'stale', 'skipped', 'ok'];
  const SINGLE = {'総合':'本番の MCP 窓口', '縮退':'障害時の回答'};
  const GROUPS = [
    ['Elasticsearch ・ 全文検索', ['api.elasticsearch','ingest.elasticsearch','ingest.store_roundtrip_es','mcp.tools_es']],
    ['Neo4j ・ つながりの検索', ['api.neo4j','ingest.neo4j','ingest.store_roundtrip_graph','mcp.sample_graph','mcp.tools_graph']],
    ['PostgreSQL ・ 会話とユーザーの保存', ['api.postgres','ingest.postgres','api.store_roundtrip_postgres','ingest.store_roundtrip_postgres']],
    ['意味検索と埋め込み', ['api.embed','ingest.embed','ingest.store_roundtrip_vector','mcp.tools_embed']],
    ['MCP ・ 資料の一覧と読み取り', ['mcp.tools_list','mcp.sample_read','mcp.tools_docs','mcp.tools_read','mcp.tools_office']],
    ['回答モデルと画像入力', ['codex','worker.answer','worker.answer_loop']],
    ['取り込み・ファイル変換・文字認識', ['ingest.convert','worker.ingest','worker.ocr','ocr.image','ocr.pdf']],
    ['Codex の作業環境', ['api.sandbox']],
    ['図とグラフの作成', ['tools.dot','tools.mmdc','tools.matplotlib']],
    ['データ処理とコード検索', ['tools']],
  ];

  // 登録モデルの確認 ID は用途ごとに同じなので、接続先とモデルも合わせて見分ける。
  const rowKey = row => row.target ? JSON.stringify([row.id, row.target.connection, row.target.model]) : row.id;

  function record(history, key) {
    // 個別確認は、登録モデルの相手が記録された行だけを使う。下書きやほかのモデルの結果は混ぜない。
    const usable = (run, row) => run.conditions.source === 'system' || (run.conditions.source === 'model' && row.target);
    const found = history.flatMap(run => run.results
      .filter(row => usable(run, row) && rowKey(row) === key).map(row => ({run, row})));
    // 送信しなかった回の記録で、その前の成否を隠さない。
    const shown = found.find(x => x.row.status !== 'skipped') || found[0];
    return shown && {...shown, skippedAt: found[0] === shown ? null : found[0].run.started_at};
  }

  function outcome(last) {
    if (!last) return 'skipped';
    if (last.run.settings_changed === true || last.run.settings_changed === null) return 'stale';
    return RESULTS.includes(last.row.status) ? last.row.status : 'incomplete';
  }

  function place(check) {
    if (check.group !== '機能別') return [0, 0, SINGLE[check.group] || check.group];
    const at = GROUPS.findIndex(([, keys]) => keys.includes(check.id) || keys.includes(check.path));
    return at < 0 ? [GROUPS.length, 0, 'その他'] : [at, GROUPS[at][1].indexOf(check.id), GROUPS[at][0]];
  }

  function systemItems(checks) {
    return checks.map(check => ({check, at: place(check)}))
      .sort((a, b) => a.at[0] - b.at[0] || a.at[1] - b.at[1])
      .map(({check, at}) => ({...check, key: check.id, domId: 'check-' + check.id, tab: check.group,
        title: check.label, category: at[2], categoryName: at[2]}));
  }

  function modelItems(targets) {
    return targets.map((target, index) => {
      const end = target.label.lastIndexOf(' / ' + target.model + ' / ');
      return {...target, key: rowKey({id: target.id, target}), domId: 'check-model-' + index, tab: MODEL,
        title: USES[target.use] + ' ・ ' + target.model, category: target.connection,
        categoryName: end > 0 ? target.label.slice(0, end) : target.connection};
    });
  }

  function list(data) {
    return [...systemItems(data.checks), ...modelItems(data.models?.targets || [])].map(item => {
      const last = record(data.history, item.key);
      return {...item, last, outcome: outcome(last)};
    });
  }

  const matches = (item, category, result) =>
    (!category || item.category === category || 'purpose:' + item.use === category) && (!result || item.outcome === result);
  const problem = item => item.enabled !== false && ['ng', 'incomplete'].includes(item.outcome);

  function grouped(items, order) {
    const groups = new Map();
    for (const item of items) groups.set(item.category, [...(groups.get(item.category) || []), item]);
    const sorted = [...groups.values()];
    const byName = (a, b) => a.localeCompare(b, 'ja', {numeric:true});
    const rank = item => item.enabled === false ? RESULTS.length : RESULTS.indexOf(item.outcome);
    if (order === 'name') {
      for (const rows of sorted) rows.sort((a, b) => byName(a.title, b.title));
      sorted.sort((a, b) => byName(a[0].categoryName, b[0].categoryName));
    } else if (order === 'failure') {
      for (const rows of sorted) rows.sort((a, b) => rank(a) - rank(b));
      sorted.sort((a, b) => rank(a[0]) - rank(b[0]));
    }
    return sorted;
  }

  return {MODEL, USES, RESULTS, rowKey, list, matches, problem, grouped};
})();
