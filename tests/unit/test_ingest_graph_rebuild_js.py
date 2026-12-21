"""グラフの再構築は専用の状況取得だけで追跡し、検索の確認結果を区別する。"""
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_graph_rebuild_poll_and_resume():
    node = shutil.which("node")
    if not node:
        pytest.skip("node が見つからない")
    actions = Path(__file__).resolve().parents[2] / "web" / "ingest-recovery.js"
    shared = actions.with_name("source-recheck.js").read_text(encoding="utf-8")
    script = shared + actions.read_text(encoding="utf-8") + """
const assert = require('node:assert/strict');
const document = { createElement: () => ({
  dataset: {}, textContent: '',
  append(...items) { for (const item of items) this.textContent += item.textContent ?? item; },
}) };
const out = document.createElement('div');
const button = {isConnected: true, dataset: {graphRebuild: 'a b'},
  closest: () => ({querySelector: () => out})};
const calls = [], timers = [];
const setTimeout = fn => timers.push(fn);
const results = [
  {status:'queued'}, {status:'running'},
  {status:'incomplete', rebuilt:true, nodes:1, edges:0,
   stages:[{label:'検索', status:'ng', detail:'<img>'}]},
];
async function api(method, url) {
  calls.push([method, url]);
  return results.shift();
}
(async () => {
  await watchGraphRebuild(button, 'POST');
  assert.equal(button.disabled, true);
  button.isConnected = false;
  await timers.shift()();
  const next = {...button, isConnected: true};
  await watchGraphRebuild(next);
  assert.equal(next.disabled, true);
  await timers.shift()();
  assert.deepEqual(calls, ['POST','GET','GET'].map(m => [m, '/worlds/a%20b/graph-rebuild']));
  assert.equal(next.disabled, false);
  assert.equal(timers.length, 0);
  assert.match(out.textContent, /グラフ再構築（完了）・MCP検索（未確認）/);
  assert.match(out.textContent, /関係 0 件/);
  assert.match(out.textContent, /検索（失敗）<img>/);
  assert.equal(out.innerHTML, undefined);
  let resolveOld;
  results.push(new Promise(resolve => { resolveOld = resolve; }), {status:'idle'});
  const previous = watchGraphRebuild(next);
  await watchGraphRebuild(next);
  resolveOld({status:'completed', rebuilt:true});
  await previous;
  assert.equal(out.hidden, true);
  assert.equal(out.textContent, '');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run([node, "-e", script], check=True, timeout=10)
