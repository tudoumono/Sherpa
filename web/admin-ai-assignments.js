'use strict';

const createAdminAIAssignments = ({ esc, option, panel, submit }) => {
  const providerName = kind => ({openai:'OpenAI', azure:'Azure OpenAI', ollama:'Ollama'})[kind] || '接続方式を確認してください';

  function operationsStatus(a) {
    const s = a.ops_status;
    if (!s) return '<p>承認状態を確認できません。画面を再読み込みしてください。</p>';
    const target = [providerName(s.kind), s.host, s.model || a.ops_model?.[1]].filter(Boolean).join(' / ');
    const approval = !s.external ? '不要' : s.approved ? '承認済み' : '未承認';
    const stamp = s.approved && s.approved_at ? '（' + [s.approved_by, Sherpa.fmtDateTime(s.approved_at)].filter(Boolean).join(' ・ ') + '）' : '';
    return `<p>現在の送信先（${a.ops_model ? '専用' : 'システム既定'}）　${esc(target)}</p>
      <p><strong data-outcome="${s.available ? 'ok' : 'ng'}">${s.available ? '利用可能' : '利用不可'}</strong>
      外部送信の許可　${approval}${esc(stamp)}</p>
      ${s.reason ? '<p>' + esc(s.reason) + '</p>' : ''}
      ${s.external && s.approved ? '<form data-action="ops_revoke">' +
        '<button>外部送信の許可を解除</button><output></output></form>' : ''}`;
  }

  function operations(a) {
    const rows = [];
    let hasCloud = false;
    for (const [addr, conn] of Object.entries(a.connections)) {
      const cloud = addr === 'cloud';
      for (const m of conn.models) {
        if (!m.chat || !m.label || !['admin', 'all'].includes(m.audience)) continue;
        const current = a.ops_model?.[0] === addr && a.ops_model[1] === m.name;
        if (cloud) hasCloud = true;
        const where = cloud ? providerName(a.cloud_endpoint.kind) + ' ・ ' + a.cloud_endpoint.base_url : 'Ollama ・ ' + addr;
        const label = cloud ? (current ? '再承認して指定' : '外部送信を許可して専用に指定') : '専用に指定';
        rows.push(`<form class="ai-row" data-action="${cloud ? 'ops_approve' : 'ops'}" data-addr="${esc(addr)}" data-model="${esc(m.name)}">
          <strong>${esc(m.name)}</strong><span>${esc(conn.name)} ・ ${esc(where)}</span>
          ${current && a.ops_active ? '<b>専用に指定中</b>' : submit(label)}<output></output></form>`);
      }
    }
    return panel('運用アシスタント', '<p>調査に使うAIを指定します。通常チャットや外部連携の設定は変わりません。</p>' +
      operationsStatus(a) +
      (hasCloud ? '<p>クラウドを指定すると、管理者の質問や引用、調査記録をその接続先に送ることを許可します。AIの利用料金が発生する場合があります。</p>' +
        '<details class="ai-method"><summary>送信する場合がある情報</summary>' +
        '<p>直近の調査履歴、調査対象の質問と回答、検索やツールの実行記録、稼働状況、実行環境とプロセスの負荷、DBの接続・待ち件数、エラーログの分類別件数、道具の設定と動作確認の結果、取り込み・埋め込みの記録、監査記録の概要と利用量です。' +
        '質問や回答、引用に含まれる名前も送信される場合があります。</p></details>' : '') +
      (rows.join('') || '<p>モデル登録でチャット用のAIを全員または管理者に公開してください。</p>') +
      (a.ops_model ? '<form data-action="ops_reset">' + submit('専用指定を解除してシステム既定に戻す') + '<output></output></form>' : ''));
  }

  function choices(s, a) {
    const rows = [];
    for (const [addr, c] of Object.entries(a.connections)) {
      for (const m of c.models.filter(x => x.embed)) {
        const active = addr === a.embed?.[0] && m.name === a.embed?.[1];
        rows.push(`<form data-action="embed" class="ai-row" data-addr="${esc(addr)}" data-model="${esc(m.name)}">
          <strong>${esc(m.name)}</strong><span>${esc(c.name)}</span>
          ${active ? '<b>使用中</b>' + (addr !== 'cloud' && s.embed_provider.effective === 'auto' ?
            submit('この Ollama に固定') : '') : submit('このモデルを使う')}
          <button name="check">動作確認</button><output></output></form>`);
      }
    }
    return panel('調べ方とAIの割り当て', '<div data-methods></div><div data-templates></div>') + operations(a) + panel('埋め込み',
      '<p>クラウドの埋め込みは自動選択です。中央キーがないときは Ollama を使用します。キーを追加した後も同じ Ollama を使う場合は、先に固定してください。</p>' +
      (rows.join('') || '<p>モデル登録で用途を指定してください。</p>'));
  }

  function indices(a) {
    return panel('検索索引との照合', a.indices.map(i =>
      `<div class="ai-row"><strong>${esc(i.world)}</strong><span>${esc(i.model)} ${i.dim ? esc(i.dim) + '次元' : ''}</span>
      <b>${esc(i.status)}</b></div>`).join('') || '<p>登録済みの資料フォルダはありません。</p>');
  }

  function diagnosticDetails(a, addr, name) {
    const rows = a.check_diagnostics?.[addr]?.[name] || [];
    const checks = a.check_stages?.[addr]?.[name] || [];
    if (!checks.length && !rows.length) return '';
    const steps = checks.map(check => '<h4>' + esc(check.label) + '</h4>' + AdminOps.stageList(check.stages).outerHTML).join('');
    const target = addr === 'cloud' && a.cloud_endpoint.kind === 'azure' ?
      '<div>確認時の接続先　' + esc(a.cloud_endpoint.base_url) + '<br>指定したデプロイ名　<strong>' + esc(name) + '</strong></div>' : '';
    return '<details class="ai-diagnosis"><summary>' + esc(rows[0]?.title || '段階別の確認結果') +
      (rows.length > 1 ? ' ほか' : '') + ' ・ 詳細</summary>' + target + steps +
      rows.map(row => '<p><b>' + esc(row.checks) + '　' + esc(row.title) + '</b><br>' + esc(row.hint) + '</p>').join('') +
      '</details>';
  }

  function checkForm(a, x, busy = false) {
    const result = a.checks?.[x.addr]?.[x.name];
    return `<form data-action="assigned" data-addr="${esc(x.addr)}" data-model="${esc(x.name)}">
      <strong data-check-row data-outcome="${esc(result || 'skipped')}">${esc(AdminOps.background.resultLabel(result, a.check_failures?.[x.addr]?.[x.name]))}</strong>
      <button name="check" ${busy ? 'disabled' : ''}>動作確認</button><output></output>
      ${diagnosticDetails(a, x.addr, x.name)}</form>`;
  }

  function render({ root, items, assigned, selected, a, destination, old, proposal, help, dirty }) {
    const rows = items.map((m,i) => {
      const x = assigned[i];
      return `<tr class="${selected === i ? 'chosen' : ''}">
        <td><strong>${esc(m.label)}</strong><small>${esc(m.description)}</small></td>
        <td>${esc(x.name)}<small>${esc(a.connections[x.addr].name)} ・ ${esc(destination(x.addr))}</small></td>
        <td>${checkForm(a, x, root.closest('.admin-ai').hasAttribute('data-checking'))}</td>
        <td><input type="radio" value="${i}" name="default-model" aria-label="${esc(m.label)} を既定にする" ${selected === i ? 'checked' : ''}></td>
        <td><button type="button" data-published="${i}" aria-label="${esc(m.label)} を編集">編集</button>
        <button type="button" data-change="${i}" aria-label="${esc(m.label)} のAIを変更" ${items.length < 2 ? 'disabled' : ''}>AIを変更</button></td></tr>`;
    }).join('');
    root.innerHTML = `<p>全員に公開したAIを割り当てます。「編集」で表示名と説明の変更や、割り当ての解除、調べ方の削除ができます。</p>
      <p>保存済みの既定　${esc(old)}${proposal >= 0 && selected === proposal ? '（「標準」は保存後に適用）' : ''}</p>
      <div class="ai-matrix"><table><thead><tr><th>調べ方</th><th>モデル / 接続先</th><th>動作確認結果</th><th>既定</th><th></th></tr></thead>
        <tbody>${rows}</tbody></table></div>
      <form data-action="methods">
        ${items.length === 1 ? '<p>他のAIを使うには、' + help + '</p>' : ''}
        <div class="ai-bar"><button class="ai-save btn-primary mini" ${selected < 0 || !dirty() ? 'disabled' : ''}>変更を確認して保存</button>
        <button type="button" data-undo>取り消す</button>
        <a href="/ui/chat.html" target="_blank" rel="noopener">保存済みの調べ方をチャットで試す</a></div>
        <output></output></form>`;
  }

  function changeModel({ root, items, assigned, target }, i, update) {
    const dialog = document.createElement('dialog');
    dialog.className = 'ai-swap';
    dialog.innerHTML = `<h3>「${esc(items[i].label)}」に使うAIを変更</h3>
      <label>割り当てるAI<select>${assigned.map((x,j) => option(j, target(x) + ' ・ ' + items[j].label, i)).join('')}</select></label>
      <p aria-live="polite"></p><p>既定の調べ方を維持します。保存するまで反映されません。</p>
      <div class="ai-bar"><button type="button">キャンセル</button><button type="button" class="ai-save btn-primary mini" disabled>入れ替える</button></div>`;
    root.append(dialog);
    dialog.onclose = () => dialog.remove();
    const select = dialog.querySelector('select');
    const [cancel, swap] = dialog.querySelectorAll('button');
    cancel.onclick = () => dialog.close();
    select.oninput = e => e.stopPropagation();
    select.onchange = () => {
      const j = Number(select.value);
      swap.disabled = i === j;
      dialog.querySelector('p').textContent = i === j ? '' : [[i,j],[j,i]].map(([from,to]) =>
        items[from].label + '　' + target(assigned[from]) + ' → ' + target(assigned[to])).join('\n');
    };
    swap.onclick = () => {
      const j = Number(select.value);
      [assigned[i],assigned[j]] = [assigned[j],assigned[i]];
      dialog.close();
      update();
      root.querySelector('[data-change="' + i + '"]').focus();
    };
    dialog.showModal();
  }

  function confirmChanges({ items, assigned, selected, target, old, dirty }, next) {
    if (selected < 0 || !dirty()) return;
    const changes = [];
    assigned.forEach((x,i) => {
      if (items[i] === x) return;
      const m = next[x.addr].models.find(model => model.name === x.name);
      if (m.external) {
        changes.push('「' + m.label + '」の外部利用を解除します。必要ならモデル登録で再許可してください。');
        m.external = false;
      }
      m.label = items[i].label;
      m.description = items[i].description;
      changes.push(m.label + '　' + target(items[i]) + ' → ' + target(x));
    });
    const x = assigned[selected];
    changes.push('既定　' + old + ' → ' + items[selected].label + ' ・ ' + target(x));
    if (!confirm(changes.join('\n') + '\n質問と資料が変更後の送信先に送られます。変更した調べ方を選択済みの場合は再選択が必要です。' +
      '\n個人の明示指定、外部連携の既定モデル、埋め込みは変更しません。保存しますか？')) return;
    return [x.addr, x.name];
  }

  function editPublished(view, root, a, item) {
    if (view.dataset.unsaved) {
      view.firstChild.textContent = '割り当てや既定の変更を保存するか、取り消してから編集してください。';
      return;
    }
    templateDialog(root, item, { published: a });
  }

  function ordered(a, items) {
    const rank = new Map((a.method_order || []).map((label, i) => [label, i]));
    return items.sort((x, y) => (rank.get(x.label) ?? rank.size) - (rank.get(y.label) ?? rank.size));
  }

  function orderControl(view, root, a) {
    const items = Object.values(a.connections).flatMap(c => c.models.filter(m => m.audience && m.label));
    items.push(...(a.templates || []));
    if (items.length < 2) return;
    ordered(a, items);
    const edit = document.createElement('button');
    edit.type = 'button';
    edit.textContent = '調べ方の表示順を変更';
    root.before(edit);
    edit.onclick = () => {
      if (view.dataset.unsaved) {
        view.firstChild.textContent = '割り当てや既定の変更を保存するか、取り消してから並べ替えてください。';
        return;
      }
      const dialog = document.createElement('dialog');
      dialog.className = 'ai-swap';
      dialog.innerHTML = '<form data-action="order"><h3>調べ方の表示順</h3>' +
        '<p>チャットには、利用できる調べ方だけがこの順に並びます。既定の調べ方や公開範囲は変わりません。</p>' +
        '<ol></ol><div class="ai-bar"><button type="button">キャンセル</button>' +
        submit('表示順を保存') + '</div><output></output></form>';
      root.before(dialog);
      const form = dialog.querySelector('form');
      const list = form.querySelector('ol');
      const rows = [...items];
      function show() {
        list.innerHTML = rows.map((m, i) => '<li><div class="ai-row"><strong>' + esc(m.label) +
          '</strong><small>' + (m.audience === 'all' ? '全員' : m.audience ? '管理者のみ' : '未割り当て') +
          '</small>' + [-1, 1].map(step => {
            const label = step < 0 ? '上へ' : '下へ';
            return `<button type="button" data-step="${step}" aria-label="${esc(m.label)} を${label}" ${rows[i + step] ? '' : 'disabled'}>${label}</button>`;
          }).join('') + '</div></li>').join('');
        form.methodOrder = rows.map(m => m.label);
        form.querySelector('.ai-save').disabled = rows.every((m, i) => items[i] === m);
      }
      list.onclick = e => {
        const step = Number(e.target.dataset.step);
        if (!step) return;
        const i = [...list.children].indexOf(e.target.closest('li'));
        const j = i + step;
        [rows[i], rows[j]] = [rows[j], rows[i]];
        show();
        list.children[j].querySelector('button[data-step="' + (rows[j + step] ? step : -step) + '"]').focus();
      };
      show();
      form.querySelector('.ai-bar button').onclick = () => dialog.close();
      dialog.oncancel = e => { if (form.inert) e.preventDefault(); };
      dialog.onclose = () => dialog.remove();
      dialog.showModal();
    };
  }

  function templates(view, a) {
    const root = view.querySelector('[data-templates]');
    const pending = a.templates || [];
    const choices = Object.entries(a.connections).flatMap(([addr, c]) => c.models
      .filter(m => m.chat && !m.audience && !m.label && !m.description && (addr !== 'cloud' || a.cloud_endpoint?.assignable))
      .map(m => ({addr, name:m.name, target:c.name + '（' + (addr === 'cloud' ? a.cloud_endpoint.base_url : addr) + '） / ' + m.name})));
    const restricted = Object.entries(a.connections).flatMap(([addr, c]) => c.models
      .filter(m => m.chat && m.label && (m.audience === 'admin' ||
        (m.audience === 'all' && addr === 'cloud' && !a.cloud_endpoint?.assignable)))
      .map(m => ({ ...m, addr })));
    const other = ordered(a, restricted).map((m, i) => `<div class="ai-row">
      <div><strong>${esc(m.label)}</strong><br><small>${esc(m.description)}</small></div>
      <span>${esc(a.connections[m.addr].name)} ・ ${esc(m.name)}</span>
      <span>${m.audience === 'admin' ? '管理者のみ' : '接続先の設定を確認してください'}</span>
      ${m.addr !== 'cloud' || a.cloud_endpoint?.assignable ? checkForm(a, m) : '<a href="#connections">接続先登録へ</a>'}
      <button type="button" data-other="${i}" aria-label="${esc(m.label)} を編集">編集</button></div>`).join('');
    const rows = ordered(a, pending.map((m, i) => ({...m, i}))).map(({i, ...m}) => `<div class="ai-row">
      <div><strong>${esc(m.label)}</strong><br><small>${esc(m.description)}</small></div>
      <span>未割り当て</span>
      <button data-assign="${i}" aria-label="${esc(m.label)} のAIを割り当て" ${choices.length ? '' : 'disabled'}>AIを割り当て</button>
      <button data-edit="${i}" aria-label="${esc(m.label)} を編集">編集</button>
      <form data-action="template" data-remove="${i}"><button aria-label="${esc(m.label)} を削除">削除</button><output></output></form>
      </div>`).join('');
    root.innerHTML = other + (rows ? '<p>未割り当ての調べ方は利用者に表示されません。</p>' + rows : '') +
      (rows && !choices.length ? '<p><a href="#profiles">モデル登録</a>で、チャット用のAIを表示名・説明・公開範囲が未設定の状態で登録してください。</p>' : '') +
      '<button type="button" data-add>調べ方を追加</button>';
    root.onclick = e => {
      const { assign, edit, add, other } = e.target.dataset;
      if (other != null) return editPublished(view, root, a, restricted[Number(other)]);
      if (assign == null && edit == null && add == null) return;
      const i = Number(assign ?? edit ?? pending.length);
      templateDialog(root, pending[i], { i, assign: assign != null, choices, suggest: a.suggest_standard });
    };
  }

  function publishedOptions(a, m) {
    const matches = pair => pair?.[0] === m.addr && pair[1] === m.name;
    if (matches(a.chat_default)) return '<p>解除や削除の前に、チャットの既定を変更してください。</p>';
    if (matches(a.ops_model)) return '<p>解除や削除の前に、運用アシスタントの専用指定を変更してください。</p>';
    return '<div class="ai-bar"><button type="submit" name="unassign">割り当てを解除</button>' +
      '<button type="submit" name="delete" formnovalidate>調べ方を削除</button></div>';
  }

  function templateDialog(root, m, { i, assign, choices, suggest, published }) {
    const dialog = document.createElement('dialog');
    dialog.className = 'ai-swap';
    const fields = assign ?
      `<h3>「${esc(m.label)}」に使うAIを選択</h3><p>${esc(m.description)}</p>
       <label>割り当てるAI<select name="choice" required><option value="">選択してください</option>
       ${choices.map((x,j) => option(j, x.target)).join('')}</select></label>
       <label class="ai-check"><input type="checkbox" name="primary" ${suggest && m.label === '標準' ? 'checked' : ''}>既定にする</label>
       <p>割り当てると、この調べ方を全員に公開します。</p>` :
      `<h3>調べ方を${m ? '編集' : '追加'}</h3>
       <label>表示名<input name="label" required maxlength="40" value="${esc(m?.label)}"></label>
       <label>利用者向けの説明<textarea name="description" maxlength="240">${esc(m?.description)}</textarea></label>
       <p>${published ? '公開範囲と割り当て先は変わりません。' : '保存後にAIを割り当てるまで、利用者には表示されません。'}</p>`;
    const action = published ? `data-action="published" data-addr="${esc(m.addr)}" data-model="${esc(m.name)}"` :
      `data-action="template" data-index="${i}"`;
    dialog.innerHTML = `<form ${action}>${fields}
      <div class="ai-bar"><button type="button">キャンセル</button>
      ${submit(assign ? '割り当てて公開' : '保存')}</div>
      ${published ? publishedOptions(published, m) : ''}<output></output></form>`;
    root.append(dialog);
    const form = dialog.querySelector('form');
    if (assign) form.choices = choices;
    form.oninput = e => {
      e.stopPropagation();
      form.dataset.unsaved = '1';
      form.querySelector('output').textContent = '';
    };
    dialog.onclose = () => dialog.remove();
    dialog.oncancel = e => {
      if (form.inert || (form.dataset.unsaved && !confirm('入力中の内容を破棄しますか？'))) e.preventDefault();
    };
    dialog.querySelector('button').onclick = () => {
      if (!form.dataset.unsaved || confirm('入力中の内容を破棄しますか？')) dialog.close();
    };
    dialog.showModal();
  }

  function assignments(view, a) {
    templates(view, a);
    const root = view.querySelector('[data-methods]');
    orderControl(view, root, a);
    const items = Object.entries(a.connections).flatMap(([addr, c]) => c.models
      .filter(m => m.chat && m.audience === 'all' && m.label && (addr !== 'cloud' || a.cloud_endpoint?.assignable))
      .map(m => ({addr, name:m.name, label:m.label, description:m.description || ''})));
    ordered(a, items);
    const help = '<a href="#profiles">モデル登録</a>でチャットを許可し、公開範囲を「全員」にしてください。';
    if (!items.length) {
      root.innerHTML = a.templates?.length ? '' : help;
      return;
    }
    const destination = addr => addr === 'cloud' ? a.cloud_endpoint.base_url : addr;
    const target = x => a.connections[x.addr].name + '（' + destination(x.addr) + '） / ' + x.name;
    const current = a.chat_default_legacy ? -1 : items.findIndex(x => x.addr === a.chat_default?.[0] && x.name === a.chat_default?.[1]);
    const proposal = current < 0 && (a.suggest_standard ?? !a.chat_default) ? items.findIndex(x => x.label === '標準') : -1;
    const fallback = a.chat_default ? destination(a.chat_default[0]) + ' / ' + a.chat_default[1] : '未設定';
    const old = a.chat_default_legacy ? 'Ollama の旧設定 ・ ' + fallback :
      current >= 0 ? items[current].label + ' ・ ' + target(items[current]) : fallback;
    const state = {
      root, items, assigned: [...items], selected: current >= 0 ? current : proposal,
      a, destination, target, old, proposal, help,
      dirty: () => state.assigned.some((x,i) => x !== items[i]) || state.selected !== current,
    };
    render(state);
    function update() {
      render(state);
      if (state.dirty()) view.dataset.unsaved = '1';
      else delete view.dataset.unsaved;
      view.firstChild.textContent = state.dirty() ? '変更中 ・ まだ保存されていません' : '';
    }
    root.onchange = e => {
      if (e.target.name !== 'default-model') return;
      state.selected = Number(e.target.value);
      update();
      root.querySelector('input:checked').focus();
    };
    root.onclick = e => {
      if (e.target.hasAttribute('data-undo')) {
        state.selected = current;
        state.assigned.splice(0, items.length, ...items);
        update();
        return;
      }
      if (e.target.hasAttribute('data-published')) {
        editPublished(view, root, a, items[Number(e.target.dataset.published)]);
        return;
      }
      if (!e.target.hasAttribute('data-change')) return;
      changeModel(state, Number(e.target.dataset.change), update);
    };
    return { dirty: state.dirty, apply: next => confirmChanges(state, next) };
  }

  return { choices, indices, assignments, diagnosticDetails };
};
