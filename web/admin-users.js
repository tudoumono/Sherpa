// 管理者: ユーザー管理画面。GET/POST /admin/users, POST /admin/users/import, PATCH /admin/users/{uid}。
// 設計: docs/design/users.md「役割と管理者の権限」
// セキュリティ: server data は全て esc()。data-* 委譲でインライン handler なし。
'use strict';

// システム管理のタブから iframe（?embed=1）で開かれた時は、共通トップバー/ナビを隠す（CSS は .embedded 修飾）。
if (new URLSearchParams(location.search).has('embed')) {
  document.documentElement.classList.add('embedded');
}

const $ = Sherpa.$, esc = Sherpa.esc, getJSON = Sherpa.getJSON, api = Sherpa.api, fmtDateTime = Sherpa.fmtDateTime;

function toast(msg, ms = 1800) {
  const t = $('toast'); if (!t) return;
  t.textContent = msg; t.classList.add('show');
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove('show'), ms);
}

// 操作は完了したが操作記録を保存できなかったときは、その旨を足す（記録は監査ログで確認できない）。
function toastDone(msg, res) {
  if (res && res.audit_recorded === false) toast(`${msg}。ただし操作記録を保存できませんでした。監査ログの保存状態を確認してください`, 10000);
  else toast(msg);
}

function setButtonLoading(btn, on, label, loadingLabel) {
  if (!btn) return;
  btn.disabled = on;
  btn.innerHTML = on
    ? `<span class="loading-inline"><span class="spinner spinner-sm"></span><span>${esc(loadingLabel)}</span></span>`
    : esc(label);
}

function passwordCharsetError(value) {
  return /^[\x21-\x7E]+$/.test(value)
    ? ''
    : 'パスワードは半角英数字・記号のみを使ってください（全角文字・空白は使えません）';
}

// ===== admin ガード: /auth/me でロールを確認 =====
let _adminErr = '';
// 戻り値は 'admin'／'denied'（401・403・管理者でない）／'unreachable'（判定できなかった。理由は _adminErr）。
async function checkAdmin() {
  try {
    const u = await getJSON('/auth/me');
    return u && u.role === 'admin' ? 'admin' : 'denied';
  } catch (e) {
    if (e && (e.status === 401 || e.status === 403)) return 'denied';
    _adminErr = (e && e.message) || '';
    return 'unreachable';
  }
}

function showUnreachable(denied) {
  const d = denied && denied.querySelectorAll('div');
  if (!d || d.length < 3) return;
  d[1].textContent = '権限を確認できませんでした: ' + _adminErr;
  d[2].textContent = '時間をおいて画面を開き直してください。';
}

// ===== ユーザー一覧の描画 =====
function roleLabel(r) {
  return r === 'admin'
    ? '<span class="badge-admin">管理者</span>'
    : '<span class="badge-user">ユーザー</span>';
}
function statusLabel(s) {
  // DB契約は active/disabled/pending。disabled 以外を無条件で「有効」にすると pending が誤表示されるため個別に分岐する。
  if (s === 'disabled') return '<span class="badge-disabled">無効</span>';
  if (s === 'pending') return '<span class="badge-pending">保留</span>';
  return '<span style="color:var(--ok);font-size:var(--text-small)">● 有効</span>';
}

function legacyOllama(u) {
  const plan = u.legacy_ollama;
  if (!plan) return '';
  const action = plan.confirmation
    ? `<button class="act-btn" data-release="${esc(u.uid)}">旧Ollama設定を解除</button>`
    : '<small>「AI設定 → 使用モデル設定」で全員向けのチャットの既定を確認してください。</small>';
  return `<div style="white-space:normal;overflow-wrap:anywhere">旧Ollama接続先<br>${esc(plan.previous)}<br>${action}</div>`;
}

async function releaseOllama(btn) {
  const targets = visibleUsers.filter(u => u.legacy_ollama?.confirmation &&
    (!btn.dataset.release || btn.dataset.release === u.uid));
  if (!targets.length) return;
  const plan = targets[0].legacy_ollama;
  const provider = { azure: 'Azure OpenAI', openai: 'OpenAI', ollama: 'Ollama' }[plan.provider];
  const prompt = [
    targets.length + '人の旧Ollama接続先と個人のAI接続先指定を解除しますか？',
    ...targets.map(u => u.uid + '　' + u.legacy_ollama.previous),
    '解除後の既定　' + plan.method + '（' + provider + ' / ' + plan.model + '）',
    '送信先　' + plan.destination,
    '次の質問から、選んだ調べ方の接続先に質問や資料が送られます。外部送信の制限は変わりません。',
  ].join('\n');
  if (!confirm(prompt)) return;
  btn.disabled = true;
  try {
    const confirmations = Object.fromEntries(targets.map(u => [u.uid, u.legacy_ollama.confirmation]));
    await api('POST', '/admin/users/release-ollama', { confirmations });
    toast(targets.length + '人' + ' の旧Ollama設定を解除しました。チャットを再読み込みしてください。', 6000);
  } catch (e) {
    toast(String(e), 8000);
  } finally {
    await loadUsers();
  }
}

function renderUsers(users, total) {
  const tbody = $('user-tbody');
  const empty = $('table-empty');
  const count = $('user-count');
  tbody.setAttribute('aria-busy', 'false');
  if (count) {
    count.textContent = (total != null && total !== users.length)
      ? `(${users.length}/${total} 人)`
      : `(${users.length} 人)`;
  }
  if (!users.length) {
    tbody.innerHTML = '';
    if (empty) {
      empty.textContent = (total && total > 0)
        ? '条件に一致するユーザーがいません（検索語・状態フィルターを見直してください）'
        : 'ユーザーはまだいません';
      empty.style.display = '';
    }
    return;
  }
  if (empty) empty.style.display = 'none';
  tbody.innerHTML = users.map((u) => {
    const last = u.last_login_at
      ? esc(fmtDateTime(u.last_login_at))
      : '<span style="color:var(--ink-3)">未ログイン</span>';
    return `<tr>
      <td style="font-weight:600;font-family:var(--font-code,monospace)">${esc(u.uid)}</td>
      <td>${esc(u.display_name || '—')}</td>
      <td>${esc(u.email || '—')}</td>
      <td>${roleLabel(u.role)}</td>
      <td>${statusLabel(u.status)}</td>
      <td>${last}</td>
      <td style="white-space:nowrap">
        <button class="act-btn" data-edit="${esc(u.uid)}" data-role="${esc(u.role)}" data-status="${esc(u.status)}" data-name="${esc(u.display_name || '')}">編集</button>
        ${legacyOllama(u)}
      </td>
    </tr>`;
  }).join('');
}

// ===== 検索・状態フィルター（クライアント側） =====
let _allUsers = [];
let visibleUsers = [];

function applyFilters() {
  const q = ($('f-q').value || '').trim().toLowerCase();
  const statusFilter = $('f-status').value;
  let list = _allUsers;
  // 「有効のみ」は status === 'active' に厳密一致。pending は「すべて」でのみ見える。
  if (statusFilter === 'active') list = list.filter((u) => u.status === 'active');
  else if (statusFilter === 'disabled') list = list.filter((u) => u.status === 'disabled');
  if (q) {
    list = list.filter((u) =>
      (u.uid || '').toLowerCase().includes(q) ||
      (u.display_name || '').toLowerCase().includes(q) ||
      (u.email || '').toLowerCase().includes(q));
  }
  visibleUsers = list;
  const count = list.filter(u => u.legacy_ollama?.confirmation).length;
  $('release-visible').hidden = count < 2;
  $('release-visible').disabled = false;
  $('release-visible').textContent = '表示中の旧Ollama設定を一括解除（' + count + '人）';
  $('csv-export').disabled = !list.length;
  $('csv-export').textContent = `表示中の ${list.length} 人をCSV出力`;
  renderUsers(list, _allUsers.length);
}

// 読込中はフィルターを無効化し、成功時だけ再有効化する（空のまま・古い _allUsers のまま誤描画しないため）。
function setFiltersEnabled(enabled) {
  const q = $('f-q'), s = $('f-status');
  if (q) q.disabled = !enabled;
  if (s) s.disabled = !enabled;
}

function setUsersLoading(message) {
  const tbody = $('user-tbody');
  const empty = $('table-empty');
  const count = $('user-count');
  setFiltersEnabled(false);
  $('release-visible').hidden = true;
  $('csv-export').disabled = true;
  if (empty) empty.style.display = 'none';
  if (count) count.textContent = '';
  tbody.setAttribute('aria-busy', 'true');
  tbody.innerHTML = `<tr><td colspan="7" style="padding:18px">
    <span class="loading-inline" role="status">
      <span class="spinner spinner-sm"></span><span>${esc(message)}</span>
    </span>
  </td></tr>`;
}

async function loadUsers() {
  setUsersLoading('ユーザー一覧を読み込んでいます...');
  try {
    const d = await getJSON('/admin/users');
    _allUsers = d.users || [];
    applyFilters();
    setFiltersEnabled(true);
  } catch (e) {
    $('user-tbody').setAttribute('aria-busy', 'false');
    $('user-tbody').innerHTML = `<tr><td colspan="7" style="color:var(--danger);padding:16px">読み込みに失敗しました: ${esc(String(e))}</td></tr>`;
    // フィルターは無効のまま（setUsersLoading で無効化済み）＝失敗表示中の操作で誤描画させない。
  }
}

// ===== 新規ユーザー作成 =====
$('nu-submit').addEventListener('click', async () => {
  const uid = ($('nu-uid').value || '').trim();
  const display_name = ($('nu-name').value || '').trim();
  const role = $('nu-role').value;
  const password = $('nu-pw').value;
  const errEl = $('nu-err');
  errEl.textContent = '';

  if (!uid) { errEl.textContent = 'ユーザー名は必須です'; return; }
  if (!password) { errEl.textContent = '初期パスワードは必須です'; return; }
  const charsetError = passwordCharsetError(password);
  if (charsetError) { errEl.textContent = charsetError; return; }
  setButtonLoading($('nu-submit'), true, '追加', '追加中...');
  try {
    const created = await api('POST', '/admin/users', { uid, display_name: display_name || undefined, role, password });
    // フォームをクリア
    $('nu-uid').value = ''; $('nu-name').value = ''; $('nu-pw').value = '';
    $('nu-role').value = 'user';
    toastDone('ユーザーを追加しました', created);
    await loadUsers();
  } catch (e) {
    errEl.textContent = String(e);
  } finally {
    setButtonLoading($('nu-submit'), false, '追加', '追加中...');
  }
});

bindUserCsv({ getVisibleUsers: () => visibleUsers, loadUsers, roleLabel, statusLabel, toastDone, setButtonLoading });

// ===== 編集ダイアログ =====
function closeEditDialog() {
  $('edit-overlay').hidden = true;
}

// ダイアログを開いた時点の値。保存時にここと比較し、実際に変わったキーだけを PATCH へ送る。
let _editOriginal = null;

function openEditDialog(uid, role, status, displayName) {
  const normName = displayName || '';
  $('edit-uid').value = uid;
  $('edit-name').value = normName;
  $('edit-role').value = role;
  const statusSel = $('edit-status');
  // 「保留（現状のまま）」は元状態が pending のユーザーだけに表示・選択可能にする（実 API は active/disabled のみ許可）。
  let pendingOpt = statusSel.querySelector('option[value="pending"]');
  if (status === 'pending') {
    if (!pendingOpt) {
      pendingOpt = document.createElement('option');
      pendingOpt.value = 'pending';
      pendingOpt.textContent = '保留（現状のまま）';
      statusSel.appendChild(pendingOpt);
    }
  } else if (pendingOpt) {
    pendingOpt.remove();
  }
  statusSel.value = status;
  $('edit-pw').value = '';
  $('edit-err').textContent = '';
  _editOriginal = { role, status, display_name: normName };
  $('edit-modal-title').textContent = `ユーザーを編集: ${uid}`;
  $('edit-overlay').hidden = false;
}

$('edit-submit').addEventListener('click', async () => {
  const uid = $('edit-uid').value;
  const displayNameRaw = $('edit-name').value || '';
  const role = $('edit-role').value;
  const status = $('edit-status').value;
  const password = $('edit-pw').value || undefined;
  const errEl = $('edit-err');
  errEl.textContent = '';
  if (password) {
    const charsetError = passwordCharsetError(password);
    if (charsetError) { errEl.textContent = charsetError; return; }
  }
  // 実際に変わったキーだけを送る。表示名は raw（前後空白を保ったまま）で元値と比較し、変わっていた場合だけ trim して送る（空文字への変更はサーバ契約で表示名を「消す」）。
  const patch = {};
  if (_editOriginal) {
    if (displayNameRaw !== _editOriginal.display_name) patch.display_name = displayNameRaw.trim();
    if (role !== _editOriginal.role) patch.role = role;
    if (status !== _editOriginal.status) patch.status = status;
  }
  if (password) patch.password = password;
  if (!Object.keys(patch).length) {
    errEl.textContent = '変更点がありません';
    return;
  }
  const disabling = patch.status === 'disabled';
  setButtonLoading($('edit-submit'), true, '保存', '保存中...');
  try {
    const saved = await api('PATCH', `/admin/users/${encodeURIComponent(uid)}`, patch);
    closeEditDialog();
    // 無効化した行は既定フィルターで一覧から消えるため、削除と誤認されないよう明示する（フィルターは自動で切り替えない）。
    toastDone(disabling ? '無効化しました。『すべて』または『無効のみ』で確認できます' : '変更しました', saved);
    await loadUsers();
  } catch (e) {
    errEl.textContent = String(e);
  } finally {
    setButtonLoading($('edit-submit'), false, '保存', '保存中...');
  }
});

$('release-visible').addEventListener('click', e => releaseOllama(e.currentTarget));
$('user-tbody').addEventListener('click', (e) => {
  const release = e.target.closest('[data-release]');
  if (release) return releaseOllama(release);
  const btn = e.target.closest('[data-edit]');
  if (btn) openEditDialog(btn.dataset.edit, btn.dataset.role, btn.dataset.status, btn.dataset.name);
});

// 検索・状態フィルター（クライアント側フィルタ・入力のたびに即時再描画）
$('f-q').addEventListener('input', applyFilters);
$('f-status').addEventListener('change', applyFilters);

// overlay 外クリックで閉じる
$('edit-overlay').addEventListener('pointerdown', (e) => {
  if (e.button === 0 && e.target === $('edit-overlay')) closeEditDialog();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !$('edit-overlay').hidden) closeEditDialog();
});

// ===== 初期化 =====
(async () => {
  closeEditDialog();
  const isAdmin = await checkAdmin();
  if (isAdmin !== 'admin') {
    // admin でなければアクセス拒否メッセージを表示してコンテンツを隠す。
    const main = $('main-content');
    const denied = $('access-denied');
    if (main) main.style.display = 'none';
    if (denied) denied.style.display = 'block';
    if (isAdmin === 'unreachable') showUnreachable(denied);
    return;
  }
  await loadUsers();
})();
