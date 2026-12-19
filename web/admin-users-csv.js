'use strict';

function bindUserCsv({ getVisibleUsers, loadUsers, roleLabel, statusLabel, toastDone, setButtonLoading }) {
  const { $, esc } = Sherpa;
  // ===== ユーザー CSV =====
  const csvFields = ['uid', 'display_name', 'email', 'role'];
  let csvRevision = '';
  let pastedCsv = null;

  function downloadUsers(template) {
    const cell = (value) => {
      let s = value || '';
      if (/^\s*[=+@＝＋＠－-]|^[\t\r\n]/.test(s)) s = "'" + s;
      return '"' + s.replaceAll('"', '""') + '"';
    };
    const lines = template ? [csvFields.concat('password').join(',')] :
      [csvFields.join(','), ...getVisibleUsers().map((u) => csvFields.map((key) => cell(u[key])).join(','))];
    Sherpa.downloadBlob(new Blob(['\uFEFF', lines.join('\r\n'), '\r\n'], {type:'text/csv;charset=utf-8'}),
                        template ? 'slouch-users-template.csv' : 'slouch-users.csv');
  }

  function resetPreview() {
    csvRevision = '';
    $('csv-preview').replaceChildren();
    $('csv-apply').hidden = true;
    $('csv-err').textContent = '';
  }

  function syncSelection() {
    const n = $('csv-preview').querySelectorAll('input:checked').length;
    $('csv-apply').disabled = !n;
    $('csv-apply').textContent = `選択した ${n} 人に反映`;
  }

  function showPreview({ rows, revision }) {
    csvRevision = revision;
    const kinds = ['新規', '差分あり', '変更なし', 'エラー'];
    const counts = [0, 0, 0, 0];
    const invalid = rows.some((r) => r.error);
    const body = rows.map(({ line, uid, before, changes, ignored_password, error }) => {
      const kind = error ? 3 : !before ? 0 : Object.keys(changes).length ? 1 : 2;
      counts[kind]++;
      const check = kind < 2 && !invalid ? `<input type="checkbox" value="${esc(uid)}" aria-label="${esc(uid)} に反映" ${kind === 0 && changes.role === 'user' ? 'checked' : ''}>` : '—';
      const details = [];
      if (error) details.push(esc(error));
      else if (!before) details.push(roleLabel(changes.role), esc(changes.display_name || ''), esc(changes.email || ''));
      else {
        for (const [key, label] of [['display_name', '表示名'], ['email', 'メール']]) {
          if (key in changes) details.push(`${label}　${esc(before[key] || '空欄')} → ${esc(changes[key] || '空欄')}`);
        }
        if (ignored_password) details.push('パスワードは変更しません');
      }
      return `<tr><td>${check}</td><td>${line}</td><td>${esc(uid)} ${before ? statusLabel(before.status) : ''}</td><td>${kinds[kind]}</td><td>${details.join('<br>')}</td></tr>`;
    });
    $('csv-preview').innerHTML = `<p>${kinds.map((k, i) => k + ' ' + counts[i] + ' 人').join('　')}</p>
      <div style="max-height:40vh;overflow:auto"><table><thead><tr><th>反映</th><th>行</th><th>ユーザーID</th><th>判定</th><th>登録内容・現在 → CSV</th></tr></thead>
      <tbody>${body.join('')}</tbody></table></div>`;
    if (invalid) $('csv-err').textContent = 'エラーの行を修正して差分を確認し直してください。変更はありません。';
    $('csv-apply').hidden = invalid || !(counts[0] + counts[1]);
    syncSelection();
  }

  async function importUsers(mode) {
    const file = pastedCsv || $('csv-file').files[0];
    const fd = new FormData();
    fd.append('mode', mode);
    if (mode === 'apply') {
      fd.append('revision', csvRevision);
      $('csv-preview').querySelectorAll('input:checked').forEach((input) => fd.append('selected', input.value));
    }
    resetPreview();
    const errEl = $('csv-err');
    if (!file) { errEl.textContent = 'CSV ファイルを選ぶか内容を貼り付けてください'; return; }
    fd.append('file', file, 'users.csv');
    $('csv-input').disabled = true;
    $('csv-dialog').setAttribute('aria-busy', 'true');
    setButtonLoading($('csv-submit'), true, '差分を確認', mode === 'apply' ? '反映中...' : '確認中...');
    try {
      const r = await fetch('/admin/users/import', { method: 'POST', body: fd });
      const d = await r.json();
      if (!r.ok) {
        errEl.textContent = Array.isArray(d.errors)
          ? d.errors.map((e) => `${e.line} 行目　${e.reason}`).join('\n')
          : typeof d.detail === 'string' ? d.detail : `エラー (${r.status})`;
      } else if (mode === 'preview') {
        showPreview(d);
      } else {
        $('csv-dialog').close();
        toastDone(`${d.created} 人を追加、${d.updated} 人を更新しました`, d);
        $('f-status').value = 'all';
        $('f-q').value = '';
        await loadUsers();
      }
    } catch (e) {
      errEl.textContent = mode === 'apply' ? '結果を確認できません。再度取り込む前に一覧を更新してください。' : '差分を確認できませんでした。';
    } finally {
      $('csv-input').disabled = false;
      $('csv-dialog').removeAttribute('aria-busy');
      setButtonLoading($('csv-submit'), false, '差分を確認', '確認中...');
    }
  }

  $('csv-open').onclick = () => $('csv-dialog').showModal();
  $('csv-close').onclick = () => $('csv-dialog').close();
  $('csv-dialog').oncancel = (e) => { if ($('csv-input').disabled) e.preventDefault(); };
  $('csv-dialog').onclose = () => {
    resetPreview();
    pastedCsv = null;
    $('csv-paste').value = '';
    $('csv-file').value = '';
  };
  $('csv-export').onclick = () => downloadUsers(false);
  $('csv-template').onclick = () => downloadUsers(true);
  $('csv-file').onchange = () => {
    resetPreview();
    pastedCsv = null;
    $('csv-paste').value = '';
  };
  $('csv-paste').addEventListener('beforeinput', (e) => e.preventDefault());
  $('csv-paste').onpaste = (e) => {
    e.preventDefault();
    resetPreview();
    $('csv-file').value = '';
    pastedCsv = new Blob([e.clipboardData.getData('text/plain')], { type: 'text/csv' });
    $('csv-paste').value = '貼り付け済み（内容は非表示）';
  };
  $('csv-preview').onchange = syncSelection;
  $('csv-submit').onclick = () => importUsers('preview');
  $('csv-apply').onclick = () => importUsers('apply');
}
