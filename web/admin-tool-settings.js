'use strict';

const createToolSettings = ({request, h, button, status, stamp, background, diagnostic}) => {
  return function toolSettings(view, data, refresh) {
    const list = h('div'), progress = h('div'), message = h('div');
    message.setAttribute('role', 'status');
    view.replaceChildren(h('p', '設定は全利用者の次の回答から反映されます。無効なツールは一括確認からも外れます。'),
      h('p', '動作確認には一時領域で架空のデータを使います。AIへの送信はありません。'), message, list);
    let busy = false, saving = false, currentRun;
    const notes = new Map();

    async function change(item) {
      const enabled = !item.enabled;
      const action = enabled ? '有効' : '無効';
      if (!confirm(item.label + ' を' + action + 'にしますか？\n全利用者の次の回答と動作確認に反映されます。実行中の処理は続きます。')) return;
      saving = true;
      notes.set(item.id, '保存中…');
      render();
      try {
        const result = await request('tools', {name:item.id.slice('tools.'.length), enabled});
        const saved = data.checks.find(c => c.id === item.id);
        saved.enabled = result.enabled;
        notes.set(item.id, action + 'にしました。');
        refresh();
      } catch (err) {
        notes.set(item.id, '変更できませんでした。' + err.message);
      } finally {
        saving = false;
        render();
      }
    }

    async function check(item) {
      notes.delete(item.id);
      try {
        await background.start('system', () => request('checks?background=true', {ids:[item.id], include_paid:false}));
      } catch (err) {
        notes.set(item.id, '確認できませんでした。' + err.message);
        render();
      }
    }

    function previous(item) {
      const last = data.history.find(run => run.conditions.source === 'system' && run.results.some(r => r.id === item.id));
      if (!last) return h('small', '動作確認は未実施です。');
      const row = last.results.find(r => r.id === item.id);
      const time = last.settings_changed ? '設定変更前の記録' : '前回の確認';
      return h('div', time + '　' + stamp(last.started_at) + '　', status(row), '　' + row.elapsed_ms + ' ms',
        h('div', diagnostic(row, false, false)));
    }

    function card(item) {
      const toggle = button(item.enabled ? '無効にする' : '有効にする', () => change(item));
      const test = button('動作確認', () => check(item));
      toggle.disabled = busy || saving;
      test.disabled = busy || saving || !item.enabled;
      const state = h('strong', item.enabled ? '有効' : '無効');
      if (item.enabled) state.dataset.state = 'ok';
      const heading = h('div', h('h2', item.label), state, toggle, test);
      heading.className = 'adm-row';
      const section = h('section', heading);
      section.className = 'adm-box';
      section.setAttribute('aria-label', item.label);
      const note = h('div', notes.get(item.id) || '');
      note.setAttribute('role', 'status');
      section.append(note);
      if (currentRun?.tool_id === item.id) section.append(progress);
      const shown = currentRun && !progress.hidden && currentRun.results.some(row => row.id === item.id);
      if (!item.enabled) section.append(h('small', '動作確認にはツールを有効にしてください。'));
      else if (!shown) section.append(previous(item));
      return section;
    }

    function render() {
      const items = data.checks.filter(c => c.path === 'tools' && typeof c.enabled === 'boolean');
      list.replaceChildren(...items.map(card));
      if (!items.length) list.append(h('p', '設定できる追加ツールはありません。'));
      if (!list.contains(progress)) list.prepend(progress);
      message.textContent = busy && !currentRun?.tool_id ? '動作確認中です。別の画面に移っても処理は続きます。' : '';
    }

    progress.dataset.toolSettings = 'true';
    view.append(progress);
    background.watch('system', progress, (checking, run) => {
      busy = checking;
      currentRun = run;
      render();
    }, refresh);
    return latest => { data = latest; render(); };
  };
};
