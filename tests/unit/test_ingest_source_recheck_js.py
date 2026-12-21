"""復元した原本の再照合は最新の読み取り条件で承認し、公開先ごとに状況を追う。"""
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_source_recheck_confirm_poll_and_resume():
    node = shutil.which("node")
    if not node:
        pytest.skip("node が見つからない")
    actions = Path(__file__).resolve().parents[2] / "web" / "source-recheck.js"
    script = actions.read_text(encoding="utf-8") + """
const assert = require('node:assert/strict');
const Sherpa = {api};
const document = { createElement: () => ({
  dataset: {}, textContent: '',
  append(...items) { for (const item of items) this.textContent += item.textContent ?? item; },
}) };
const out = document.createElement('div');
const row = {querySelector: selector => selector === '.nm' ? {textContent:'資料'} : out};
const button = {isConnected:true, dataset:{sourceRecheck:'a b'}, closest:() => row};
const calls = [], timers = [], prompts = [];
const setTimeout = fn => timers.push(fn);
const ready = {status:'idle', slot:'B', rule_count:0, token:'new', root_path:'/example'};
const results = [{...ready, token:'old'}, ready, ready, {status:'queued'}, {status:'running'},
  {...ready, status:'incomplete', verified:true, files:2,
    stages:[{label:'検索', status:'ng', detail:'<img>'}]}];
function confirm(text) {
  prompts.push(text);
  return prompts.length > 1;
}
async function api(method, url, body) {
  calls.push([method, url, body]);
  return results.shift();
}
(async () => {
  await watchSourceRecheck(button);
  await watchSourceRecheck(button, true);
  const start = watchSourceRecheck(button, true);
  await watchSourceRecheck(button, true);
  await start;
  assert.equal(prompts.length, 2);
  for (const part of ['資料', '/example', 'データB', '0 件', 'ハッシュ', 'MCP', '埋め込み', '承認']) {
    assert.ok(prompts[1].includes(part));
  }
  assert.equal(button.disabled, true);
  button.isConnected = false;
  await timers.shift()();
  const next = {...button, isConnected:true};
  await watchSourceRecheck(next);
  assert.equal(next.disabled, true);
  await timers.shift()();
  assert.deepEqual(calls, ['GET','GET','GET','POST','GET','GET'].map(m =>
    [m, '/worlds/a%20b/source-recheck', m === 'POST' ? {token:'new'} : undefined]));
  assert.equal(next.disabled, false);
  assert.match(out.textContent, /原本の再照合（完了）・MCP全文検索（未確認）/);
  assert.match(out.textContent, /原本 2 件/);
  assert.match(out.textContent, /検索（失敗）<img>/);
  assert.equal(out.innerHTML, undefined);

  let resolveOld;
  results.push(new Promise(resolve => { resolveOld = resolve; }),
    {...ready, slot:null, message:'公開先なし'}, {...ready, slot:'A'});
  const previous = watchSourceRecheck(next, true);
  await watchSourceRecheck(next);
  resolveOld(ready);
  await previous;
  assert.match(out.textContent, /公開先なし/);
  assert.equal(next.dataset.retry, '1');
  await watchSourceRecheck(next);
  assert.equal(next.dataset.retry, undefined);
  assert.equal(out.hidden, true);
  assert.equal(prompts.length, 2);
  assert.equal(calls.filter(([method]) => method === 'POST').length, 1);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run([node, "-e", script], check=True, timeout=10)
