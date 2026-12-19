'use strict';

const createAdminAIAssignments = ({ esc, option, panel, submit }) => {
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
    return panel('調べ方とAIの割り当て', '<div data-methods></div>') + panel('埋め込み',
      '<p>クラウドの埋め込みは自動選択です。中央キーがないときは Ollama を使用します。キーを追加した後も同じ Ollama を使う場合は、先に固定してください。</p>' +
      (rows.join('') || '<p>モデル登録で用途を指定してください。</p>'));
  }

  function indices(a) {
    return panel('検索索引との照合', a.indices.map(i =>
      `<div class="ai-row"><strong>${esc(i.world)}</strong><span>${esc(i.model)} ${i.dim ? esc(i.dim) + '次元' : ''}</span>
      <b>${esc(i.status)}</b></div>`).join('') || '<p>登録済みの資料フォルダはありません。</p>');
  }

  function render({ root, items, assigned, selected, a, destination, old, proposal, help, dirty }) {
    const rows = items.map((m,i) => {
      const x = assigned[i];
      const result = a.checks?.[x.addr]?.[x.name];
      const check = ({ok:'成功',ng:'失敗',skipped:'未実施',incomplete:'未完了'})[result] || '未実施';
      return `<tr class="${selected === i ? 'chosen' : ''}">
        <td><strong>${esc(m.label)}</strong><small>${esc(m.description)}</small></td>
        <td>${esc(x.name)}<small>${esc(a.connections[x.addr].name)} ・ ${esc(destination(x.addr))}</small></td>
        <td>${check}</td>
        <td><input type="radio" value="${i}" name="default-model" aria-label="${esc(m.label)} を既定にする" ${selected === i ? 'checked' : ''}></td>
        <td><button type="button" data-change="${i}" aria-label="${esc(m.label)} のAIを変更" ${items.length < 2 ? 'disabled' : ''}>AIを変更</button></td></tr>`;
    }).join('');
    root.innerHTML = `<p>全員に公開したAIを割り当てます。表示名と説明は<a href="#profiles">モデル登録</a>で変更できます。</p>
      <p>保存済みの既定　${esc(old)}${proposal >= 0 && selected === proposal ? '（「標準」は保存後に適用）' : ''}</p>
      <form data-action="methods">
        <div class="ai-matrix"><table><thead><tr><th>調べ方</th><th>モデル / 接続先</th><th>動作確認結果</th><th>既定</th><th></th></tr></thead>
        <tbody>${rows}</tbody></table></div>
        ${items.length === 1 ? '<p>他のAIを使うには、' + help + '</p>' : ''}
        <div class="ai-bar"><button class="ai-save" ${selected < 0 || !dirty() ? 'disabled' : ''}>変更を確認して保存</button>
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
      <div class="ai-bar"><button type="button">キャンセル</button><button type="button" class="ai-save" disabled>入れ替える</button></div>`;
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

  function assignments(view, a) {
    const root = view.querySelector('[data-methods]');
    const items = Object.entries(a.connections).flatMap(([addr, c]) => c.models
      .filter(m => m.chat && m.audience === 'all' && m.label && (addr !== 'cloud' || a.cloud_endpoint?.assignable))
      .map(m => ({addr, name:m.name, label:m.label, description:m.description || ''})));
    const help = '<a href="#profiles">モデル登録</a>でチャットを許可し、公開範囲を「全員」にしてください。';
    if (!items.length) {
      root.innerHTML = help;
      return;
    }
    const destination = addr => addr === 'cloud' ? a.cloud_endpoint.base_url : addr;
    const target = x => a.connections[x.addr].name + '（' + destination(x.addr) + '） / ' + x.name;
    const current = items.findIndex(x => x.addr === a.chat_default?.[0] && x.name === a.chat_default?.[1]);
    const proposal = current < 0 && (a.suggest_standard ?? !a.chat_default) ? items.findIndex(x => x.label === '標準') : -1;
    const old = current >= 0 ? items[current].label + ' ・ ' + target(items[current]) :
      a.chat_default ? destination(a.chat_default[0]) + ' / ' + a.chat_default[1] : '未設定';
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
      if (!e.target.hasAttribute('data-change')) return;
      changeModel(state, Number(e.target.dataset.change), update);
    };
    return { dirty: state.dirty, apply: next => confirmChanges(state, next) };
  }

  return { choices, indices, assignments };
};
