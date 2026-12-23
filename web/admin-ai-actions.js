'use strict';

const createAdminAIActions = ({ api }) => {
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
        ' からモデル一覧を取得して接続を確認します。実行しますか？')) return;
      output.innerHTML = Sherpa.progressHTML({ label: '接続を確認中' });
      const result = await api('/admin/settings/openai-endpoint-test', { ...patch, provider: 'connection',
        openai_base_url: patch.openai_base_url || '', openai_api_version: patch.openai_api_version || '' });
      output.dataset.outcome = 'ok';
      output.textContent = 'モデル一覧を取得できました。設定は保存していません。保存後に「モデル登録」でモデルの動作を確認してください。';
      if (result.stages) output.append(AdminOps.diagnostic({status:'ok', stages:result.stages}));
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
    output.innerHTML = Sherpa.progressHTML({ label: '接続を確認中' });
    const result = await api('/admin/settings/ollama-test', { ollama_url: url });
    output.dataset.outcome = 'ok';
    output.textContent = '接続できました。モデル ' + result.models.length + '件。設定は保存していません。';
    if (result.stages) output.append(AdminOps.diagnostic({status:'ok', stages:result.stages}));
  }

  async function fetchModels({ conn, addr, a, output, revision, button, data, f, updateCandidates }) {
    if (button === 'probe' && (data.secret || data.clear)) {
      throw new Error('接続確認には保存済みのキーを使います。先に変更を保存してください。');
    }
    if (button === 'probe' && !confirm(conn.name + '（' + (addr === 'cloud' ? a.cloud_endpoint.base_url : addr) + '）に接続して認証・応答を確認します。実行しますか？')) return;
    output.innerHTML = Sherpa.progressHTML({ label: button === 'probe' ? '接続を確認中' : 'モデル一覧を取得中' });
    const result = await api('/admin/ai/models', { revision, connection: addr, approved: true });
    if (button === 'probe') {
      output.dataset.outcome = 'ok';
      output.textContent = conn.name + ' に接続できました。';
      if (result.stages) output.append(AdminOps.diagnostic({status:'ok', stages:result.stages}));
      return;
    }
    updateCandidates(f, result.models);
    output.textContent = '';
  }

  async function saveOperations({ action, a, addr, model, revision }) {
    if (action === 'ops_revoke' || action === 'ops_reset') {
      const inherited = a.ops_inherited;
      const message = action === 'ops_revoke' ?
        '運用アシスタントの外部送信の許可を解除します。専用指定は残ります。再承認するまで調査はできません。' :
        '専用指定とその送信許可を解除し、システム既定に戻します。\n' +
          (inherited ? inherited.host + ' / ' + inherited.model : '既定のAIは現在利用できません。');
      if (!confirm(message + '\n続けますか？')) return;
    }
    await api('/admin/ai/use', { revision, connection: addr || '', model: model || '', purpose: action, approved: true });
    return true;
  }

  const PURPOSES = { embed: '次回の検索データ作成', rerank: '再ランキング' };
  const EFFECTS = {
    embed: '新規フォルダの初回登録か、次に検索データを構築するときに、資料の本文をこの接続先に送ります。',
    rerank: '比較や任意の実行のときだけ、質問と検索候補の本文をこの接続先に送ります。通常の検索の順位は変わりません。',
  };
  const discard = view => view.dataset.unsaved ? '\nこの画面の未保存の変更は破棄されます。' : '';

  async function useModel({ button, action, view, addr, a, conn, item, model, output, revision }) {
    const check = button === 'check';
    const target = addr === 'cloud' ? a.cloud_endpoint.base_url : addr;
    const tests = check && [item.chat && 'Codex の応答と確認用の道具', item.image && 'テスト画像',
      item.embed && '埋め込み用の短文', item.rerank && '再ランキング用の架空の質問と候補'].filter(Boolean).join('、');
    if (check && !tests) throw new Error('確認する用途を選択してください。');
    const message = check ? ' で「' + tests + '」を試します。料金が発生する場合があります。実行しますか？' :
      conn.kind === 'infinity' ? ' を' + PURPOSES[action] + '用に指定します。保存だけでは、現在の取り込みと検索は変わりません。' +
        EFFECTS[action] + '料金は接続先の契約によります。' + discard(view) + '\n保存しますか？' :
        ' を使用します。以降の処理でこの接続先に資料が送信される場合があります。' +
        '検索索引の再作成が必要になる場合があります。' + discard(view);
    if (!confirm(conn.name + '（' + target + '） / ' + (item?.name || model) + message)) return;
    output.textContent = check ? '動作確認中…' : '保存中…';
    // 保存済みと同じ Infinity のモデルは、下書きではなく登録済みとして確認する。
    const registered = conn.kind === 'infinity' && item && conn.models.some(m =>
      m.name === item.name && ['embed', 'rerank'].every(use => !!m[use] === !!item[use]));
    const body = { revision, connection: addr, model: item?.name || model,
      draft: action === 'assigned' || registered ? undefined : item, approved: true,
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

  async function resetAssignment({ action, a, view, revision }) {
    const purpose = action.replace('_reset', '');
    const [addr, name] = a.assignments[purpose];
    if (!confirm(PURPOSES[purpose] + '用の指定（' + a.connections[addr].name + ' / ' + name + '）を解除します。' +
      '現在の取り込みと検索は変わりません。' + discard(view) + '\n解除しますか？')) return;
    await api('/admin/ai/use', { revision, connection: '', model: '', purpose: action, approved: true });
    return true;
  }

  function keyChange(url, data) {
    const key = data.secret?.trim();
    if (key && data.clear) throw new Error('キーの登録と削除は同時に行えません。');
    if (key && !url.startsWith('https://')) {
      throw new Error('API キーは https:// の接続先だけに登録できます。');
    }
    return key || data.clear ? { infinity_keys: { [url]: key || '' } } : {};
  }

  async function saveConnection({ action, data, next, button, conn, addr, revision, a, view }) {
    let keys = {};
    if (action === 'add') {
      const url = data.url.trim().replace(/\/+$/, '');
      if (Object.hasOwn(next, url)) throw new Error('登録済みの接続先です。');
      next[url] = { name: data.name.trim(), models: [] };
      if (data.kind === 'infinity') {
        next[url].kind = 'infinity';
        keys = keyChange(url, data);
      }
    } else if (action === 'edit') {
      if (button === 'remove') {
        const plan = a.removals?.[addr];
        if (!plan?.revision) throw new Error(plan?.reason || '再読み込みしてください。');
        const url = addr === 'cloud' ? a.cloud_endpoint.base_url : addr;
        const unsaved = view.dataset.unsaved ? '\nこの画面の未保存の変更は破棄されます。' : '';
        if (!confirm(conn.name + '（' + url + '）を削除しますか？\n' + plan.message + unsaved)) return;
        await api('/admin/ai/connections/remove', { connection: addr, revision: plan.revision, approved: true });
        return true;
      }
      conn.name = data.name.trim();
      if (conn.kind === 'infinity') keys = keyChange(addr, data);
      if (data.clear && !confirm(conn.name + ' に保存したキーを削除します。認証が必要な接続先には接続できなくなります。削除しますか？')) return;
    }
    await api('/admin/ai', { revision, connections: next, ...keys }, 'PUT');
    return true;
  }

  function releaseMethod(change, a, item, keep) {
    if (keep) change.templates = [...(a.templates || []), { label: item.label, description: item.description }];
    Object.assign(item, { audience: '', label: '', description: '', external: false });
  }

  function assignTemplate(change, a, item, index) {
    const template = a.templates[index];
    Object.assign(item, { label: template.label, description: template.description, external: false });
    change.templates = a.templates.filter((_, i) => i !== index);
  }

  async function saveModel({ button, item, addr, a, conn, model, revision, next, data }) {
    const i = conn.models.findIndex(m => m.name === model);
    const prior = conn.models[i];
    const change = { revision, connections: next, approved: true };
    if (prior && !item.chat && !item.embed && !item.rerank && button !== 'remove') {
      throw new Error('用途をすべて外す場合は「登録解除」を押してください。');
    }
    if (button === 'remove') {
      const keep = prior.audience ? '「' + prior.label + '」は未割り当てに戻り、利用者の選択肢から外れます。' : '';
      if (!confirm(conn.name + ' の ' + model + ' の登録を解除しますか？ ' + keep + 'モデル本体と履歴は残ります。')) return;
      if (prior.audience) releaseMethod(change, a, prior, true);
      conn.models.splice(i, 1);
    } else if (item.audience) {
      if (!item.chat || !item.label) throw new Error('チャットを選択して調べ方の表示名を入力してください。');
      const pending = a.templates?.findIndex(t => t.label === item.label) ?? -1;
      if (pending >= 0) {
        if (prior?.audience || data.template !== String(pending)) {
          throw new Error('同名の未割り当ての調べ方があります。未割り当ての一覧から選ぶか、表示名を変更してください。');
        }
        assignTemplate(change, a, item, pending);
        item.external = !!data.external;
      }
      if (!confirm((pending >= 0 ? '未割り当ての調べ方をこのモデルに割り当てます。' : '') +
        item.label + ' を' + (item.audience === 'all' ? '全員' : '管理者のみ') +
        'に公開します。質問と資料の送信先は ' + (addr === 'cloud' ? a.cloud_endpoint.base_url : addr) +
        ' / ' + item.name + ' です。' +
        (item.external ? '外部アプリからこの調べ方を選べます。' : '外部アプリからこの調べ方は選べません。') + '保存しますか？')) return;
    } else if (data.template && item.chat) {
      throw new Error('この調べ方を割り当てるには公開範囲を選択してください。');
    } else if (prior?.audience || item.label || item.description) {
      if (!item.chat) Object.assign(item, { label: prior.label, description: prior.description });
      if (!item.label) throw new Error('未割り当てに戻す調べ方の表示名を入力してください。');
      if (!confirm('「' + item.label + '」を未割り当てとして「調べ方の設定」に残します。利用者や外部アプリからは選べません。保存しますか？')) return;
      releaseMethod(change, a, item, true);
    }
    if (button !== 'remove') conn.models[i < 0 ? conn.models.length : i] = item;
    await api('/admin/ai', change, 'PUT');
    return true;
  }

  async function savePublished({ a, f, button, data, next, conn, model, revision }) {
    const item = conn.models.find(m => m.name === model);
    const label = data.label.trim();
    const description = data.description.trim();
    const deleting = button === 'delete';
    if (!deleting && !label) throw new Error('表示名を入力してください。');
    const change = { revision, connections: next, approved: true };
    if (button === 'unassign' || deleting) {
      const external = item.external ? '外部アプリからの利用も解除します。' : '';
      const warning = deleting ? 'を削除します。' + (f.dataset.unsaved ? '入力中の変更も破棄します。' : '') :
        'の割り当てを解除し、入力した表示名と説明を未割り当てとして保存します。';
      if (!confirm('「' + item.label + '」' + warning + '利用者の選択肢から外れます。モデルの登録は残ります。' +
          external + (deleting ? '削除しますか？' : '解除しますか？'))) return;
      Object.assign(item, { label, description });
      releaseMethod(change, a, item, !deleting);
    } else {
      if (item.external && label !== item.label) {
        if (!confirm('表示名の変更により外部利用を解除します。必要ならモデル登録で再許可してください。保存しますか？')) return;
        item.external = false;
      }
      Object.assign(item, { label, description });
    }
    await api('/admin/ai', change, 'PUT');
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
      assignTemplate(change, a, model, i);
      model.audience = 'all';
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

  function readModel(f, data) {
    const checked = name => !!f.elements[name]?.checked;
    const text = name => (data[name] || '').trim();
    const item = { name: text('model'), chat: checked('chat'), embed: checked('embed'), image: checked('image'),
      external: checked('external'), audience: text('audience'), label: text('label'), description: text('description') };
    if (f.elements.rerank) item.rerank = checked('rerank');
    if (!item.chat) Object.assign(item, { audience: '', label: '', description: '', external: false, image: false });
    return item;
  }

  function submitForm(context, f, button, output) {
    const { a } = context;
    const data = Object.fromEntries(new FormData(f));
    const { action, addr, model } = f.dataset;
    const revision = a?.revision;
    const next = structuredClone(a?.connections);
    const conn = next?.[addr];
    const item = action === 'model' ? readModel(f, data) :
      action === 'assigned' ? conn.models.find(m => m.name === model) : null;
    if (item && button !== 'fetch' && button !== 'remove' && item.name !== model &&
      conn.models.some(m => m.name === item.name)) throw new Error('この接続先に登録済みのモデルです。');
    const request = { ...context, f, button, output, data, action, addr, model, revision, next, conn, item };
    if (action === 'order') {
      return api('/admin/ai', { revision, connections: {}, method_order: f.methodOrder, approved: true }, 'PUT');
    }
    if (['ops', 'ops_approve', 'ops_revoke', 'ops_reset'].includes(action)) return saveOperations(request);
    if (action === 'published') return savePublished(request);
    if (action === 'template') return saveTemplate(request);
    if (action === 'methods') return saveMethods(request);
    if (action === 'tuning') return saveTuning(request);
    if (action === 'cloud') return cloud(request);
    if (action === 'add' && button === 'preview') return previewOllama(request);
    if (button === 'fetch' || button === 'probe') return fetchModels(request);
    if (action === 'embed_reset' || action === 'rerank_reset') return resetAssignment(request);
    if (button === 'check' || action === 'embed' || action === 'rerank') return useModel(request);
    if (action === 'add' || action === 'edit') return saveConnection(request);
    return saveModel(request);
  }

  return submitForm;
};
