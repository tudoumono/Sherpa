(() => {
  'use strict';
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
  const option = (v, text, current) => `<option value="${esc(v)}" ${v === current ? 'selected' : ''}>${esc(text)}</option>`;
  const box = (name, label, checked, disabled = false) =>
    `<label class="ai-check"><input type="checkbox" name="${name}" ${checked ? 'checked' : ''} ${disabled ? 'disabled' : ''}>${label}</label>`;
  const panel = (title, body, help = '') => `<section><h3>${title}${help ?
    `<details><summary aria-label="説明">？</summary><p>${help}</p></details>` : ''}</h3>${body}</section>`;
  const submit = label => `<button type="submit" class="ai-save btn-primary mini">${label}</button>`;
  const input = (name, text, value, props = '') =>
    `<label>${text}<input name="${name}" value="${esc(value)}" ${props}></label>`;
  const number = (key, label, info, max) => input(key,
    `${label} <small>既定 ${esc(info.default)} ・ 現在 ${esc(info.effective)}</small>`, info.configured,
    `type="number" step="${key === 'search_embed_timeout_s' ? 'any' : 1}" min="${info.min || 1}" max="${info.max || max}" placeholder="${esc(info.default)}"`);
  const fold = (label, body, name = '') =>
    `<details class="ai-method"><summary${name ? ' aria-label="' + name + '"' : ''}>${label}</summary>${body}</details>`;
  const { methodPanel, operations, checkForm, assignments, diagnosticDetails } =
    createAdminAIAssignments({ esc, option, panel, submit });
  const { connections, bindConnections, showAddKind, refreshConnections, protocol, target, isInfinity } =
    createAdminAIConnections({ esc, option, box, panel, submit, input, fold });
  const { searchModels, indices, indexWarning } =
    createAdminAISearch({ esc, panel, submit, fold, checkForm, protocol, target, isInfinity });
  const submitForm = createAdminAIActions({ api });

  async function api(path, data, method = 'POST', minimal = false) {
    let res, body;
    try {
      const options = data ? { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }
        : { cache: 'no-store', headers: minimal ? { Prefer: 'return=minimal' } : {} };
      res = await fetch(path, { ...options, signal: AbortSignal.timeout(data ? 30000 : 15000) });
      body = await res.json();
    } catch {
      throw Object.assign(new Error('応答を確認できません。'), { ambiguous: !!data });
    }
    if (!res.ok || body.ok === false) {
      const message = typeof body.detail === 'string' ? body.detail : '設定を確認してください（' + res.status + '）';
      throw Object.assign(new Error(message), {stages:body.stages});
    }
    return body;
  }

  function tuning(s, vector) {
    const reason = s.depth_profile.codex_reasoning;
    const examples = s.chat_examples;
    const body = vector ?
      panel('ベクトルの作成', (s.embed_dim.applies ? number('embed_dim', '次元数', s.embed_dim) + '<output data-impact></output>' :
        '<p>Ollama の次元数は選択したモデルで決まります。</p>') +
        number('embed_parallel', '同時送信数', s.embed_parallel, 16) +
        number('embed_batch_size', '1回に送る件数', s.embed_batch_size),
      '次元数やモデルを変えた後は索引を照合してください。不一致の間はキーワード検索で続けます。') +
      panel('待ち時間', number('search_embed_timeout_s', '検索時の総待ち時間（秒）', s.search_embed_timeout_s) +
        number('embed_request_timeout_s', '取り込み時の1回の待ち時間（秒）', s.embed_request_timeout_s) +
        '<p>一時的な通信障害は最大5回まで再送します。条件が同じ埋め込みは再利用します。</p>',
      '検索時の既定は起動環境の設定に従います。時間を超えた場合はキーワード検索を使います。') :
      panel('回答', `<label>思考の強さ <small>現在 ${esc(reason.effective)}</small>
        <select name="depth_base_codex_reasoning">${option('', '既定（' + reason.default + '）', reason.configured)}
        ${reason.options.map(x => option(x, x, reason.configured)).join('')}</select></label>` +
        number('chat_max_turns_per_user', '1人あたりの同時実行数', s.chat_max_turns.per_user, 16) +
        number('chat_max_turns_global', '全体の同時実行数', s.chat_max_turns.global, 64),
      '全体の上限には外部連携からの回答も含みます。') +
      panel('質問例', box('enabled', 'チャットの開始時に表示', examples.configured?.enabled ?? true) +
        `<label>1行に1件（最大${examples.max_items}件、各${examples.max_item_length}文字）
        <textarea rows="6" name="items">${esc((examples.configured?.items ?? examples.default).join('\n'))}</textarea></label>`);
    return `<form data-action="tuning">${body}<div class="ai-bar">数値の空欄は既定値を使います。
      <button type="button" data-reset>この画面を既定に戻す</button>${submit('変更を保存')}</div></form>`;
  }

  function searchSettings(s, a) {
    const slot = '<div data-indices>' + (a.indices ? indices(a) : '検索索引の使用状況を確認中です。') + '</div>';
    return searchModels(s, a) + panel('検索の詳細設定',
      '<p>処理量と待ち時間の調整、検索索引との照合を行います。通常は初期値のまま使えます。</p>' +
      fold('詳細を表示', tuning(s, true) + slot, '検索の詳細設定を表示'));
  }

  function templatePicker(a, m) {
    if (m?.audience || !a.templates?.length) return '';
    return '<label>未割り当ての調べ方<select name="template">' + option('', '選択せずに入力') +
      a.templates.map((t, i) => option(i, t.label)).join('') + '</select></label>';
  }

  function infinityModels(a, addr) {
    const row = m => {
      const refs = a.uses.filter(([id, name]) => id === addr && name === m?.name);
      const locked = use => refs.some(r => r[2] === use);
      return `<form data-action="model" data-search-only class="ai-row" data-addr="${esc(addr)}" data-model="${esc(m?.name)}">
        <div>${input('model', m ? 'モデル名' : '手入力または取得した候補', m?.name,
          'required maxlength="128" ' + (refs.length ? 'readonly' : ''))}
        ${m ? '' : '<div data-candidates hidden></div>'}
        <small>${esc(refs.map(r => r[3]).join(' ・ '))}</small></div>
        ${box('embed', '埋め込み', m?.embed, locked('embed'))}
        ${box('rerank', '再ランキング', m?.rerank, locked('rerank'))}
        ${submit(m ? '保存' : '登録')}
        <button name="check">動作確認</button>
        ${m ? '<small data-saved-check></small>' : '<button name="fetch" formnovalidate>一覧を取得</button>'}
        ${m && !refs.length ? '<button name="remove" formnovalidate>登録解除</button>' : ''}
        <output></output></form>`;
    };
    return panel(esc(a.connections[addr].name), `<p>Infinity ・ ${esc(addr)}</p>
      <p>登録したモデルは「<a href="#vector-settings">検索設定</a>」で指定できます。登録や指定だけでは、公開中の検索は切り替わりません。</p>` +
      a.connections[addr].models.map(row).join('') + row(null),
      '動作確認は入力中の値を保存せずに、架空の短文を送って試します。用途は埋め込みと再ランキングだけです。');
  }

  function profiles(s, a) {
    const hint = a.chat_default_legacy ? 'Ollama の専用モデルが未設定です。「調べ方の設定」でチャットの既定を選んでください。' :
      'チャットの既定は「調べ方の設定」で変更できます。接続先の標準モデルは、調べ方を指定しない処理に使います。';
    return `<div><p>${hint}</p><a href="/ui/chat.html" target="_blank" rel="noopener">保存済みの調べ方をチャットで試す</a></div>` +
      Object.entries(a.connections).map(([addr, c]) => {
      if (isInfinity(a, addr)) return infinityModels(a, addr);
      const image = a.image[addr === 'cloud' ? 'openai' : 'ollama'];
        const azure = addr === 'cloud' && a.cloud_endpoint.kind === 'azure';
        const guide = azure ? '<p>この接続先に登録した Azure のデプロイ名を入力してください。一覧のモデル名と異なる場合は、デプロイ名を手入力します。</p>' : '';
      const row = m => {
        const refs = a.uses.filter(([id, name]) => id === addr && name === m?.name);
        const primary = m?.chat && !a.chat_default_legacy && a.chat_default?.[0] === addr && a.chat_default[1] === m.name;
        const inherited = m?.chat && a.legacy_ollama?.[0] === addr && a.legacy_ollama[1] === m.name;
        const locked = use => refs.some(r => r[2] === use) || (primary && use === 'chat');
        return `<form data-action="model" class="ai-row" data-addr="${esc(addr)}" data-model="${esc(m?.name)}">
          <div>${input('model', azure ? 'デプロイ名' : m ? 'モデル名' : '手入力または取得した候補', m?.name,
            'required maxlength="128" ' + (refs.length || primary ? 'readonly' : ''))}
          ${m ? '' : '<div data-candidates hidden></div>'}
          ${primary ? '<strong class="ai-chat-default">チャットの既定</strong>' : ''}
          ${inherited && !primary ? '<small>旧設定から引き継いだ名前です。Ollama のチャット利用を外してもクラウド側の登録は残ります。</small>' : ''}
          <small>${esc(refs.map(r => r[3]).join(' ・ '))}</small></div>
          ${box('chat', 'チャット', m?.chat, locked('chat') || (m?.image && locked('image')))}
          ${box('embed', '埋め込み', m?.embed, locked('embed'))}
          ${box('image', '画像送信', m?.chat && m.image, !image || locked('image') || !m?.chat)}
          <details class="ai-method" ${m?.chat ? '' : 'hidden'}><summary>調べ方の公開設定（${m?.audience === 'all' ? '全員' : m?.audience === 'admin' ? '管理者のみ' : '未設定'}）</summary>
            ${templatePicker(a, m)}
            <label>公開範囲<select name="audience"><option value="" ${!m?.audience ? 'selected' : ''} ${refs.some(r => r[3] === '運用アシスタント') || primary && m.audience ? 'disabled' : ''}>候補に表示しない</option>
              ${option('admin', '管理者のみ', m?.audience)}${option('all', '全員', m?.audience)}</select></label>
            ${box('external', '外部アプリからの選択を許可', m?.external, !m?.chat || m?.audience !== 'all')}
            <small>全員に公開したチャット用の調べ方だけを、調査権限のある外部APIキーで選べます。</small>
            ${input('label', '調べ方の表示名', m?.label, 'maxlength="40"')}
            <label>利用者向けの説明<textarea name="description" maxlength="240" rows="2">${esc(m?.description)}</textarea></label>
            <small>「調べ方の設定」と同じ調べ方です。公開をやめると、調べ方は未割り当てに戻ります。</small>
            <small>表示名と説明はチャットの「調べ方」に表示されます。選んだ人の質問と資料をこのモデルに送ります。詳細にモデル名を表示します。</small>
          </details>
          ${submit(m ? '保存' : '登録')}
          <button name="check">動作確認</button>
          ${m?.chat || m?.embed ? '<small data-saved-check></small>' : ''}
          ${m ? '' : '<button name="fetch" formnovalidate>一覧を取得</button>'}
          ${m && !primary && !refs.length ? '<button name="remove" formnovalidate>登録解除</button>' : ''}
          <output></output></form>`;
      };
      const target = addr === 'cloud' ? a.cloud_endpoint.kind + ' ・ ' + a.cloud_endpoint.base_url : addr;
      return panel(esc(c.name), `<p>${esc(target)}
        ${image ? '' : ' ・ この接続方式の画像送信は無効です。'}</p>${guide}${c.models.map(row).join('')}${row(null)}`,
      '動作確認は入力中の値を保存せずに試します。画像は許可を保存してから試してください。チャットは Codex、埋め込みは API を使用します。');
    }).join('');
  }

  function bindCandidates(view, a, lists) {
    const key = addr => addr === 'cloud' ? JSON.stringify([a.cloud_endpoint.kind, a.cloud_endpoint.base_url]) : addr;
    function display(form, models) {
      const registered = new Set(a.connections[form.dataset.addr].models.map(m => m.name));
      const available = models.filter(name => !registered.has(name));
      const field = form.querySelector('[data-candidates]');
      field.innerHTML = '<select aria-label="取得した候補"><option value="">候補を選択（' +
        available.length + '件）</option>' + available.map(name => option(name, name)).join('') + '</select>';
      if (form.dataset.addr === 'cloud' && a.cloud_endpoint.kind === 'azure') {
        field.insertAdjacentHTML('beforeend', '<small>候補はモデル名です。選択後に Azure のデプロイ名と照合してください。</small>');
      }
      field.hidden = false;
      field.firstChild.onchange = event => {
        form.elements.model.value = event.target.value;
        form.elements.model.dispatchEvent(new Event('input', { bubbles: true }));
      };
    }
    for (const field of view.querySelectorAll('[data-candidates]')) {
      const form = field.closest('form');
      const models = lists.get(key(form.dataset.addr));
      if (models) display(form, models);
    }
    return (form, models) => {
      lists.set(key(form.dataset.addr), models);
      display(form, models);
    };
  }

  function showChecks(view, a) {
    for (const cell of view.querySelectorAll('[data-saved-check], [data-check-row]')) {
      const form = cell.closest('form');
      const {addr, model} = form.dataset;
      form.querySelector('.ai-diagnosis')?.remove();
      if (view.dataset.page !== 'model-settings') form.insertAdjacentHTML('beforeend', diagnosticDetails(a, addr, model));
      const result = a.checks?.[addr]?.[model];
      const label = AdminOps.background.resultLabel(result, a.check_failures?.[addr]?.[model]);
      cell.textContent = cell.hasAttribute('data-check-row') ? label : result ? '保存済みの設定での確認　' + label : '';
      if (result) cell.dataset.outcome = result;
      else delete cell.dataset.outcome;
    }
  }

  function watchChecks(view, a) {
    const progress = document.createElement('div');
    view.firstChild.after(progress);
    showChecks(view, a);
    let ticket = 0;
    AdminOps.background.watch('model', progress, busy => {
      view.toggleAttribute('data-checking', busy);
      for (const check of view.querySelectorAll('button[name=check]')) check.disabled = busy;
    }, async ended => {
      if (!ended.includes('model')) return;
      const current = ++ticket;
      let data;
      try { data = await api('/admin/ai', null, 'GET', true); } catch { data = null; }
      if (current !== ticket || !view.isConnected) return;
      const checks = data?.revision === a.revision ? data?.checks : null;
      if (!checks) view.firstChild.textContent = '登録済みモデルの確認結果を更新できません。再読み込みしてください。';
      a.checks = checks;
      a.check_failures = checks ? data.check_failures : null;
      a.check_stages = checks ? data.check_stages : null;
      a.check_diagnostics = checks ? data.check_diagnostics : null;
      showChecks(view, a);
    });
  }

  function selectTemplate(row, a) {
    const fields = row.elements;
    const entry = a.templates[fields.template.value];
    fields.label.value = entry ? entry.label : fields.label.defaultValue;
    fields.description.value = entry ? entry.description : fields.description.defaultValue;
    fields.label.readOnly = fields.description.readOnly = !!entry;
    if (entry) {
      fields.chat.checked = true;
      if (!fields.audience.value) fields.audience.value = 'all';
    }
    fields.external.checked = false;
  }

  function bindInputs(view, s, a) {
    const status = view.firstChild;
    const form = view.querySelector('[data-action="tuning"]');
    const initial = form && Object.fromEntries(new FormData(form));
    const impact = () => {
      const dim = form?.elements.embed_dim;
      if (!dim || !dim.validity.valid) return '';
      const info = s.embed_dim;
      const next = Math.min(Number(dim.value) || info.default, info.model_max);
      if (next === info.effective) return '';
      if (!a.indices || a.indices.some(i => i.unavailable)) return '使用中の索引をすべて確認できません。変更すると再取り込みが必要になる場合があります。';
      const affected = a.indices.filter(i => i.dim && i.dim !== next).map(i => i.world);
      return '実効次元数 ' + info.effective + ' → ' + next + '。' +
        (affected.length ? '次元が異なる索引は再取り込みが必要です。完了までキーワード検索になります。対象 ' +
          affected.length + '件（' + affected.join('、') + '）' : '確認できた索引に次元の差はありません。');
    };
    view.oninput = event => {
      const result = event.target.form?.querySelector('output:not([data-impact])');
      if (result && !result.querySelector('select')) {
        result.textContent = '';
        delete result.dataset.outcome;
      }
      delete status.dataset.outcome;
      if (event.target.name === 'embed_dim') form.querySelector('[data-impact]').textContent = impact();
      view.dataset.unsaved='1';
      status.textContent = '変更中 ・ まだ保存されていません';
      if (['kind', 'url'].includes(event.target.name) && event.target.form?.elements.secret?.value) {
        event.target.form.elements.secret.value = '';
        status.textContent = '接続先を変更したため、入力中のキーを消去しました。新しいキーを入力してください。';
      }
      const row = event.target.form;
      if (row?.dataset.action === 'model' && event.target.name === 'chat') {
        row.querySelector('.ai-method').hidden = !event.target.checked;
        const {addr, model} = row.dataset;
        const locked = a.uses.some(([id, name, use]) => id === addr && name === model && use === 'image');
        const image = row.elements.image;
        if (!locked) {
          image.disabled = !event.target.checked || !a.image[addr === 'cloud' ? 'openai' : 'ollama'];
          if (!event.target.checked) image.checked = false;
        }
      }
      if (row?.dataset.action === 'model' && event.target.name === 'template') selectTemplate(row, a);
      if (row?.dataset.action === 'model' && row.elements.external && ['chat', 'audience', 'model', 'label', 'template'].includes(event.target.name)) {
        const external = row.elements.external;
        external.disabled = !row.elements.chat.checked || row.elements.audience.value !== 'all';
        if (external.disabled || ['model', 'label'].includes(event.target.name)) external.checked = false;
      }
      if (event.target.name === 'kind') {
        if (row.dataset.action === 'add') showAddKind(row);
        else row.querySelector('[data-azure]').hidden = event.target.value !== 'azure';
      }
    };
    view.onclick = event => {
      if (!event.target.hasAttribute('data-reset')) return;
      for (const el of form.querySelectorAll('input[type="number"],select')) el.value = '';
      if (form.elements.items) {
        form.elements.items.value = s.chat_examples.default.join('\n');
        form.elements.enabled.checked = true;
      }
      if (form.elements.embed_dim) form.querySelector('[data-impact]').textContent = impact();
      view.dataset.unsaved = '1';
      status.textContent = '既定値に変更しました。保存すると反映されます。';
    };
    return { initial, impact };
  }

  function bindSubmit(view, context, reload) {
    const status = view.firstChild;
    let busy = false;
    view.onsubmit = async event => {
      event.preventDefault();
      if (busy || view.dataset.unconfirmed || view.hasAttribute('aria-busy')) return;
      const f = event.target;
      const output = f.querySelector('output:not([data-impact])') || status;
      delete output.dataset.outcome;
      busy = true;
      view.setAttribute('aria-busy', 'true');
      const controls = f.matches('[data-action=methods], [data-action=assigned], [data-action^=ops]') ? view : f;
      controls.inert = true;
      try {
        const saved = await submitForm(context, f, event.submitter?.name, output);
        if (saved && view.isConnected) await reload();
      } catch (error) {
        const checking = ['check','preview','probe','fetch'].includes(event.submitter?.name);
        if (error.ambiguous && !['preview', 'probe', 'fetch'].includes(event.submitter?.name)) {
          view.dataset.unconfirmed = '1';
          const notice = document.createElement('div');
          notice.setAttribute('role', 'alert');
          status.after(notice);
          notice.textContent = '処理結果を確認できません。再送せず、保存された設定と動作確認の状況を確認してください。';
          const retry = document.createElement('button');
          retry.type = 'button';
          retry.textContent = '現在の設定を再取得';
          retry.onclick = () => {
            open(view.parentElement, context.page, false, undefined, context.changed);
            context.changed?.();
          };
          notice.append(retry);
          for (const form of view.querySelectorAll('form')) form.inert = true;
          return;
        }
        output.dataset.outcome = 'ng';
        output.textContent = (checking ? '確認に失敗しました。' : '') + error.message;
        if (['preview','probe'].includes(event.submitter?.name)) {
          const stages = error.stages || [{label:'確認の受付', status:'incomplete', detail:'接続確認の結果を取得できませんでした。'}];
          output.append(AdminOps.diagnostic({status:'ng', stages}));
        }
      } finally {
        controls.inert = !!view.dataset.unconfirmed && controls !== view;
        busy = false;
        view.removeAttribute('aria-busy');
      }
    };
  }

  async function loadIndices(view, a, page, impact) {
    const slot = view.querySelector('[data-indices]');
    try {
      const full = await api('/admin/ai');
      if (!view.isConnected) return;
      if (full.revision !== a.revision || !full.indices) throw Error();
      Object.assign(a, { indices: full.indices, uses: full.uses, removals: full.removals });
      refreshConnections(view, a);
      for (const form of view.querySelectorAll('form[data-action=model]:not([data-search-only])')) {
        const { addr, model } = form.dataset;
        if (!model) continue;
        const used = a.uses.some(([id, name, use]) => id === addr && name === model && use === 'embed');
        if (used || a.indices.some(i => i.unavailable)) continue;
        if (form.elements.embed.checked) form.elements.embed.disabled = false;
        if (form.querySelector('[name=remove]')) {
          form.elements.model.readOnly = false;
          form.querySelector('[name=remove]').disabled = false;
        }
      }
      const warning = view.querySelector('[data-impact]');
      if (warning) warning.textContent = impact();
      if (page === 'vector-settings') {
        slot.innerHTML = indices(a);
        view.querySelector('[data-index-warning]').textContent = indexWarning(a);
      } else slot.textContent = a.indices.some(i => i.unavailable) ? '一部の索引を確認できないため、解除を制限しています。' : '';
    } catch {
      if (!view.isConnected) return;
      const message = '検索索引の使用状況を確認できません。設定を再読み込みしてください。';
      slot.textContent = message;
      refreshConnections(view, a, true);
      const warning = view.querySelector('[data-index-warning]');
      if (warning) warning.textContent = message;
    }
  }

  const bodies = {
    connections, profiles,
    'model-settings': (s, a) => methodPanel() + panel('旧版からの移行に伴う送信先の確認',
      fold('詳細を表示', '<div data-external-review aria-live="polite"></div>', '旧版からの移行に伴う送信先の確認を表示')),
    'chat-options': s => tuning(s, false),
    'vector-settings': searchSettings,
    operations: (s, a) => operations(a),
  };

  async function open(root, page, saved = false, lists = new Map(), changed = null) {
    const view = document.createElement('div');
    view.className = 'admin-ai';
    view.dataset.page = page;
    root.replaceChildren(view);
    view.append(adminLoading('設定を読み込んでいます…'));
    try {
      const [s, a] = await Promise.all([
        ['model-settings', 'operations'].includes(page) ? null : api('/admin/settings'),
        page === 'chat-options' ? null : api('/admin/ai', null, 'GET', true)]);
      if (!view.isConnected) return;
      const pending = a?.indices === null && ['connections', 'profiles', 'vector-settings'].includes(page);
      view.innerHTML = `<div role="status">${saved ? '保存しました。' : ''}</div>${bodies[page](s, a)}`;
      if (pending) {
        if (!view.querySelector('[data-indices]')) {
          view.insertAdjacentHTML('beforeend', '<div data-indices>検索索引の使用状況を確認中です。</div>');
        }
        for (const form of view.querySelectorAll('form[data-action=model]:not([data-search-only])')) {
          if (!form.dataset.model) continue;
          if (form.elements.embed.checked) form.elements.embed.disabled = true;
          form.elements.model.readOnly = true;
          const remove = form.querySelector('[name=remove]');
          if (remove) remove.disabled = true;
        }
      }
      delete view.dataset.unsaved;
      if (page === 'model-settings') bindAdminExternalReview({ view, api, esc, targets: a.target_revision });
      const methods = page === 'model-settings' && assignments(view, a);
      const updateCandidates = page === 'profiles' && bindCandidates(view, a, lists);
      if (page === 'connections') bindConnections(view);
      if (['profiles', 'model-settings', 'vector-settings'].includes(page)) watchChecks(view, a);
      const { initial, impact } = bindInputs(view, s, a);
      if (pending) loadIndices(view, a, page, impact);
      bindSubmit(view, { view, page, a, methods, initial, impact, updateCandidates, changed }, () => {
        changed?.();
        if (root.contains(view)) return open(root, page, true, lists, changed);
      });
    } catch (error) {
      view.textContent = '設定を取得できません。' + error.message;
    }
  }
  window.AdminAI = Object.fromEntries(['connections', 'profiles', 'model-settings', 'chat-options', 'vector-settings']
    .map(page => [page, root => open(root, page)]));
  window.AdminAI.openOperations = (root, changed) => open(root, 'operations', false, undefined, changed);
})();
