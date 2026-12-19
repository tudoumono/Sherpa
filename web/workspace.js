// 個人ワークスペース（マイワークスペース）画面。
// 設計: docs/design/users.md「個人の作業領域（workspace）」
// セキュリティ: サーバから受け取った全ての文字列は esc() を通す。インラインハンドラなし。
'use strict';

const $ = Sherpa.$, esc = Sherpa.esc, api = Sherpa.api, getJSON = Sherpa.getJSON, fmtDateTime = Sherpa.fmtDateTime;

function toast(msg, ms = 2000) {
  const t = $('toast'); if (!t) return;
  t.textContent = msg; t.classList.add('show');
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove('show'), ms);
}

function fmtSize(bytes) {
  if (bytes == null) return '—';
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / 1024 / 1024).toFixed(1) + ' MB';
}

function fmtDate(s) {
  if (!s) return '—';
  return fmtDateTime(s) || '—';
}

// ===== ファイル一覧 =====

async function loadFiles() {
  const el = $('file-list');
  entries = [];
  $("file-count").textContent = "";
  if (!el) return;
  el.setAttribute('aria-busy', 'true');
  el.innerHTML = '<div class="loading" role="status" style="padding:16px 20px"><span class="spinner spinner-sm"></span><span>個人ワークスペースを読み込んでいます...</span></div>';
  try {
    const data = await getJSON('/workspace/files');
    entries = (data.files || []).map(f => ({
      id: Number(f.id), name: f.rel_path, size: f.size_bytes,
      origin: f.origin === 'ai' ? 'AIが作成' : f.origin === 'upload' ? 'アップロード' : '不明',
      created: Date.parse(f.created_at), expires: f.expires_at ? Date.parse(f.expires_at) : Infinity,
      url: '/workspace/files/' + Number(f.id) + '/download',
    }));
    renderFiles();
  } catch (e) {
    el.innerHTML = `<div class="muted" style="color:var(--danger);padding:12px 20px">読み込みエラー: ${esc(e.message)}。ページを再読み込みするか、ログイン状態を確認してください。</div>`;
  } finally {
    el.setAttribute('aria-busy', 'false');
  }
}

// 委譲クリック: file-list 内の削除ボタン。
document.addEventListener('click', async (ev) => {
  const btn = ev.target.closest('[data-fileid]');
  if (!btn) return;
  const fid = btn.dataset.fileid;
  const name = btn.dataset.name || fid;
  if (!confirm(`「${name}」を削除しますか？`)) return;
  btn.disabled = true;
  try {
    const r = await api('DELETE', `/workspace/files/${fid}`);
    if (r && r.physical_deleted === false) {
      toast('一覧からは外しましたが、ファイル本体を消せませんでした。管理者に連絡してください', 10000);
    } else {
      toast('削除しました');
    }
    loadFiles();
  } catch (e) {
    btn.disabled = false;
    toast('削除に失敗しました: ' + e.message);
  }
});

// ===== アップロード =====

async function uploadFile(file) {
  const msgEl = $('upload-msg');
  const pw = $('progress-wrap');
  const pb = $('progress-bar');
  if (msgEl) {
    msgEl.setAttribute('role', 'status');
    msgEl.innerHTML = `<span class="loading-inline"><span class="spinner spinner-sm"></span><span>アップロード中: ${esc(file.name)}</span></span>`;
  }
  if (pw) pw.style.display = '';
  if (pb) pb.style.width = '30%';
  const fd = new FormData();
  fd.append('file', file, file.name);
  try {
    const r = await fetch('/workspace/files', { method: 'POST', body: fd });
    let data = null;
    try { data = await r.json(); } catch (_) {}
    if (!r.ok) throw new Error((data && (data.detail || data.message)) || `エラー (${r.status})`);
    if (pb) pb.style.width = '100%';
    const savedName = (data && data.rel_path) || file.name;
    if (msgEl) msgEl.textContent = `アップロード完了: ${savedName}`;
    return true;
  } catch (e) {
    if (msgEl) msgEl.textContent = `エラー (${file.name}): ${e.message}`;
    return false;
  } finally {
    setTimeout(() => { if (pw) pw.style.display = 'none'; if (pb) pb.style.width = '0%'; }, 1200);
  }
}

async function handleFiles(fileList) {
  let ok = 0, ng = 0;
  for (const f of Array.from(fileList)) {
    const r = await uploadFile(f);
    if (r) ok++; else ng++;
  }
  if (ok) $('filter').value = '';
  toast(`${ok} 件アップロード${ng ? ` / ${ng} 件エラー` : ''}`);
  loadFiles();
}

function initUpload() {
  const zone = $('dropzone');
  const inp = $('file-input');
  if (!zone || !inp) return;

  zone.addEventListener('click', () => inp.click());
  inp.addEventListener('change', () => { if (inp.files && inp.files.length) handleFiles(inp.files); inp.value = ''; });

  zone.addEventListener('dragover', (e) => { e.preventDefault(); zone.classList.add('drag'); });
  zone.addEventListener('dragleave', () => zone.classList.remove('drag'));
  zone.addEventListener('drop', (e) => {
    e.preventDefault(); zone.classList.remove('drag');
    if (e.dataTransfer && e.dataTransfer.files.length) handleFiles(e.dataTransfer.files);
  });
}

let entries = [];
const columns = {name:'ファイル名', origin:'作成元', size:'サイズ', created:'登録日時', expires:'有効期限'};
const collator = new Intl.Collator('ja', {numeric:true, sensitivity:'accent'});
const normalize = value => value.normalize('NFKC').toLowerCase();
let order = 'created', direction = -1;
function renderFiles() {
  const query = normalize($('filter').value.trim());
  const rows = entries.filter(f => normalize(f.name).includes(query));
  rows.sort((a,b) => {
    const cmp = typeof a[order] === 'number' ? a[order]-b[order] : collator.compare(a[order],b[order]);
    return direction*cmp || b.created-a.created || b.id-a.id;
  });
  $('file-count').textContent = query ? rows.length + ' / ' + entries.length + ' 件' : entries.length + ' 件';
  const headers = Object.entries(columns).map(([key,label]) => {
    const active = order === key;
    const attr = active ? ' aria-sort="' + (direction===1?'ascending':'descending') + '"' : '';
    const icon = active ? (direction===1?'↑':'↓') : '↕';
    return '<th scope="col"'+attr+'><button data-sort="'+key+'">'+label+' <span aria-hidden="true">'+icon+'</span></button></th>';
  }).join('');
  const cells = rows.map(f => {
    const name = esc(f.name);
    return '<tr><td>'+name+'</td><td><span class="origin'+(f.origin==='AIが作成'?' ai':'')+'">'+f.origin+'</span></td>'+
      '<td>'+fmtSize(f.size)+'</td><td>'+fmtDate(new Date(f.created).toISOString())+'</td><td>'+(f.expires === Infinity ? '—' : fmtDate(new Date(f.expires).toISOString()))+'</td>'+
      '<td><a href="'+f.url+'" download="'+name+'" aria-label="'+name+' をダウンロード">ダウンロード</a>'+
      '<button class="del-btn" data-fileid="'+f.id+'" data-name="'+name+'" aria-label="'+name+' を削除">削除</button></td></tr>';
  }).join('');
  $('file-list').innerHTML = '<table class="file-table"><thead><tr>'+headers+'<th scope="col">操作</th></tr></thead><tbody>'+cells+'</tbody></table>'+
    (rows.length ? '' : '<div class="empty-files">'+(query?'一致するファイルがありません。':'ファイルがありません。')+'</div>');
}
$('filter').addEventListener('input',renderFiles);
$('file-list').addEventListener('click', event => {
  const button = event.target.closest('[data-sort]');
  if (!button) return;
  const key = button.dataset.sort;
  direction = key===order ? -direction : 1;
  order = key;
  renderFiles();
  $('file-list').querySelector('[aria-sort] button').focus({preventScroll:true});
});

$('refresh-files').addEventListener('click', loadFiles);
initUpload();
loadFiles();
