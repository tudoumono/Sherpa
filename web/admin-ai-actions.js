'use strict';

const createAdminAIActions = ({ api, option }) => {
  const lines = value => value.split('\n').map(x => x.trim()).filter(Boolean);

  async function saveTuning({ data, initial, impact }) {
    const patch = {};
    for (const key of Object.keys(data)) {
      if (key === 'enabled' || key === 'items' || data[key] === initial[key]) continue;
      patch[key] = data[key] === '' ? null : key === 'depth_base_codex_reasoning' ? data[key] : Number(data[key]);
    }
    if (data.items !== initial.items || data.enabled !== initial.enabled) {
      patch.chat_examples = { enabled: !!data.enabled, items: lines(data.items) };
    }
    if ('embed_dim' in patch && impact() && !confirm(impact() + ' 保存しますか？')) return;
    if (Object.keys(patch).length) await api('/admin/settings', patch, 'PUT');
    return true;
  }

  async function cloud({ data, button, output }) {
    const azure = data.kind === 'azure';
    const patch = { openai_endpoint_kind: data.kind, openai_base_url: azure ? data.url.trim() : null,
      openai_auth_header: azure ? data.auth : 'bearer', openai_api_version: azure ? data.version.trim() : null };
    if (data.clear && data.secret) throw new Error('キーの登録と削除は同時に行えません。');
    if (data.clear) patch.openai_api_key = null;
    if (data.secret.trim()) patch.openai_api_key = data.secret.trim();
    if (azure && !patch.openai_base_url) throw new Error('Azure の接続先 URL を入力してください。');
    if (button === 'preview') {
      if (data.clear) throw new Error('キーの削除を解除してから確認してください。');
      if (!confirm((patch.openai_base_url || 'https://api.openai.com/v1') +
        ' に確認用の短文を送信します。料金が発生する場合があります。実行しますか？')) return;
      output.textContent = '確認中…';
      await api('/admin/settings/openai-endpoint-test', { ...patch,
        openai_base_url: patch.openai_base_url || '', openai_api_version: patch.openai_api_version || '' });
      output.dataset.outcome = 'ok';
      output.textContent = '接続できました。設定は保存していません。';
      return;
    }
    if (!confirm('中央の接続先を保存します。チャット・埋め込み・画像認識に影響します。送信先の変更後は、クラウドの調べ方の外部利用許可と運用アシスタントを再設定してください。' +
      (data.clear ? '保存したキーを削除します。' : ''))) return;
    await api('/admin/settings', patch, 'PUT');
    return true;
  }

  async function previewOllama({ data, output }) {
    const url = data.url.trim();
    if (!url) throw new Error('接続先 URL を入力してください。');
    if (!confirm(url + ' のモデル一覧を確認しますか？')) return;
    output.textContent = '確認中…';
    const result = await api('/admin/settings/ollama-test', { ollama_url: url });
    output.dataset.outcome = 'ok';
    output.textContent = '接続できました。モデル ' + result.models.length + '件。設定は保存していません。';
  }

  async function fetchModels({ conn, addr, a, output, revision, button, f }) {
    if (!confirm(conn.name + '（' + (addr === 'cloud' ? a.cloud_endpoint.base_url : addr) + '）に接続して認証・応答を確認します。実行しますか？')) return;
    output.textContent = '確認中…';
    const result = await api('/admin/ai/models', { revision, connection: addr, approved: true });
    if (button === 'probe') {
      output.dataset.outcome = 'ok';
      output.textContent = conn.name + ' に接続できました。';
      return;
    }
    const available = result.models.filter(x => !conn.models.some(m => m.name === x));
    output.innerHTML = '<select aria-label="取得した候補"><option value="">候補を選択（' +
      available.length + '件）</option>' + available.map(x => option(x, x)).join('') + '</select>';
    output.firstChild.onchange = e => { f.elements.model.value = e.target.value; f.elements.model.dispatchEvent(new Event('input', { bubbles: true })); };
  }

  async function saveOperations({ action, a, addr, model, revision, view }) {
    const describe = x => x ? x.host + ' / ' + x.model : '利用不可';
    const next = action === 'ops_reset' ? 'システム既定（' + describe(a.ops_inherited) + '）' :
      (addr === 'cloud' ? a.cloud_endpoint.base_url : addr) + ' / ' + model;
    if (!confirm('運用アシスタントの送信先を変更します。\n' + describe(a.ops_active) + ' → ' + next +
      '\n質問、調査履歴、回答を含む記録が送信され、費用が発生する場合があります。送信先が変わると調査は新規に開始します。' +
      (view.dataset.unsaved ? '\n未保存の変更は破棄されます。' : '') + '\n保存しますか？')) return;
    await api('/admin/ai/use', { revision, connection: addr || '', model: model || '', purpose: action, approved: true });
    return true;
  }

  async function useModel({ button, action, view, addr, a, conn, item, model, output, revision, methods }) {
    if (action === 'embed' && button !== 'check' && methods?.dirty() &&
        !confirm('未保存の調べ方の変更は破棄されます。埋め込みの設定に進みますか？')) return;
    const check = button === 'check';
    if (!check && action === 'embed' && view.dataset.unsaved &&
      !confirm('調べ方の未保存の変更を破棄して埋め込みを変更しますか？')) return;
    const target = addr === 'cloud' ? a.cloud_endpoint.base_url : addr;
    const tests = check && [item.chat && 'Codex の応答と確認用の道具', item.image && 'テスト画像',
      item.embed && '埋め込み用の短文'].filter(Boolean).join('、');
    if (check && !tests) throw new Error('確認する用途を選択してください。');
    if (!confirm(conn.name + '（' + target + '） / ' + (item?.name || model) + (check ?
      ' で「' + tests + '」を試します。料金が発生する場合があります。実行しますか？' :
      ' を使用します。以降の処理でこの接続先に資料が送信される場合があります。' +
      (action === 'embed' ? '索引の再作成が必要になる場合があります。' : '')))) return;
    output.textContent = check ? '動作確認中…' : '保存中…';
    const body = { revision, connection: addr, model: item?.name || model, draft: item, approved: true,
      purpose: check ? 'check' : action };
    if (check) {
      await AdminOps.background.start('model', () => api('/admin/ai/use?background=true', body));
      output.textContent = '';
      view.querySelector('.ops-progress')?.scrollIntoView({ block: 'nearest' });
      return;
    }
    await api('/admin/ai/use', body);
    return true;
  }

  async function saveConnection({ action, data, next, button, conn, addr, revision }) {
    if (action === 'add') {
      const url = data.url.trim().replace(/\/+$/, '');
      if (Object.hasOwn(next, url)) throw new Error('登録済みの接続先です。');
      next[url] = { name: data.name.trim(), models: [] };
    } else if (action === 'edit') {
      if (button === 'remove') {
        if (!confirm(conn.name + ' を削除しますか？')) return;
        delete next[addr];
      } else conn.name = data.name.trim();
    }
    await api('/admin/ai', { revision, connections: next }, 'PUT');
    return true;
  }

  async function saveModel({ button, item, addr, a, conn, model, revision, next }) {
    if (button !== 'remove' && item.audience) {
      if (!item.chat || !item.label) throw new Error('チャットを選択して調べ方の表示名を入力してください。');
      if (!confirm(item.label + ' を' + (item.audience === 'all' ? '全員' : '管理者のみ') +
        'に公開します。質問と資料の送信先は ' + (addr === 'cloud' ? a.cloud_endpoint.base_url : addr) +
        ' / ' + item.name + ' です。' +
        (item.external ? '外部アプリからこの調べ方を選べます。' : '外部アプリからこの調べ方は選べません。') + '保存しますか？')) return;
    }
    const i = conn.models.findIndex(m => m.name === model);
    if (button === 'remove') {
      if (!confirm(model + ' の登録を解除しますか？ モデル本体と履歴は残ります。')) return;
      conn.models.splice(i, 1);
    } else if (i < 0) conn.models.push(item);
    else conn.models[i] = item;
    await api('/admin/ai', { revision, connections: next }, 'PUT');
    return true;
  }

  async function saveTemplate({ a, f, data, next, revision, view }) {
    const templates = [...(a.templates || [])];
    const i = Number(f.dataset.remove ?? f.dataset.index);
    const m = templates[i];
    const change = { revision, connections:next, templates, approved:true };
    const discard = view.dataset.unsaved ? '未保存の割り当て変更は破棄されます。' : '';
    if (f.dataset.remove != null) {
      if (!confirm('未割り当ての「' + m.label + '」を削除しますか？' + discard)) return;
      templates.splice(i, 1);
    } else if (f.choices) {
      if (!data.choice) return;
      const { addr, name, target } = f.choices[Number(data.choice)];
      const model = next[addr].models.find(x => x.name === name);
      const impact = data.primary ? '既定の調べ方も変更します。' : '既定の設定は維持します。';
      if (!confirm('「' + m.label + '」を全員に公開します。質問と資料の送信先は ' + target +
          ' です。' + impact + '個人の明示指定、外部連携、運用アシスタントと埋め込みは変更しません。' +
          discard + '保存しますか？')) return;
      Object.assign(model, {label:m.label, description:m.description, audience:'all'});
      templates.splice(i, 1);
      if (data.primary) change.chat_default = [addr, name];
    } else {
      const label = data.label.trim();
      if (!label) throw new Error('表示名を入力してください。');
      if (discard && !confirm(discard + '保存しますか？')) return;
      templates[i] = { label, description:data.description.trim() };
    }
    await api('/admin/ai', change, 'PUT');
    return true;
  }

  async function saveMethods({ methods, next, revision }) {
    const chat_default = methods.apply(next);
    if (!chat_default) return;
    await api('/admin/ai', { revision, connections:next, chat_default, approved:true }, 'PUT');
    return true;
  }

  function submitForm(context, f, button, output) {
    const { a } = context;
    const data = Object.fromEntries(new FormData(f));
    const { action, addr, model } = f.dataset;
    const revision = a?.revision;
    const next = structuredClone(a?.connections);
    const conn = next?.[addr];
    const item = action === 'model' ? { name: data.model.trim(), chat: f.elements.chat.checked,
      embed: f.elements.embed.checked, image: f.elements.image.checked,
      external: f.elements.external.checked, audience: data.audience, label: data.label.trim(), description: data.description.trim() } :
      button === 'check' ? { name: model, chat: action === 'chat', embed: action === 'embed',
        image: action === 'chat' && conn.models.find(m => m.name === model).image } : null;
    if (item && button !== 'fetch' && button !== 'remove' && item.name !== model &&
      conn.models.some(m => m.name === item.name)) throw new Error('この接続先に登録済みのモデルです。');
    const request = { ...context, f, button, output, data, action, addr, model, revision, next, conn, item };
    if (action === 'ops' || action === 'ops_reset') return saveOperations(request);
    if (action === 'template') return saveTemplate(request);
    if (action === 'methods') return saveMethods(request);
    if (action === 'tuning') return saveTuning(request);
    if (action === 'cloud') return cloud(request);
    if (action === 'add' && button === 'preview') return previewOllama(request);
    if (button === 'fetch' || button === 'probe') return fetchModels(request);
    if (button === 'check' || action === 'chat' || action === 'embed') return useModel(request);
    if (action === 'add' || action === 'edit') return saveConnection(request);
    return saveModel(request);
  }

  return submitForm;
};
