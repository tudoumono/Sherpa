import { S } from './state.js';

export function setupExport(exportChat, exportMessages) {
  const dialog = document.createElement('dialog');
  dialog.className = 'save-chat';
  dialog.setAttribute('aria-labelledby', 'save-heading');
  dialog.innerHTML = `<form>
    <h2 id="save-heading"></h2><p></p>
    <label>ファイル形式<select>
      <option value="md">Markdown</option><option value="txt">テキスト</option>
      <option value="json">JSON</option><option value="pdf">PDF（印刷で保存）</option>
    </select></label>
    <label>ファイル名<span><input required maxlength="72" autocomplete="off"><b></b></span></label>
    <small hidden>PDFの保存先とファイル名は印刷画面で確認してください。</small>
    <footer><button type="button" class="btn-ghost">キャンセル</button><button class="btn-primary">保存</button></footer>
  </form>`;
  document.body.append(dialog);
  dialog.addEventListener('pointerdown', e => {
    if (e.button !== 0 || e.target !== dialog) return;
    const r = dialog.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX >= r.right || e.clientY < r.top || e.clientY >= r.bottom) dialog.close();
  });
  const form = dialog.querySelector('form'), input = form.querySelector('input'), format = form.querySelector('select');
  let answer, title, question, shared, cid;
  function updateFormat() {
    form.querySelector('b').textContent = '.' + format.value;
    form.querySelector('small').hidden = format.value !== 'pdf';
    form.querySelector('.btn-primary').textContent = format.value === 'pdf' ? '印刷画面へ' : '保存';
  }
  format.onchange = updateFormat;
  form.querySelector('[type=button]').onclick = () => dialog.close();
  input.oninput = () => input.setCustomValidity('');
  function showExport(msg) {
    title = document.getElementById('conv-title').textContent.trim() || 'チャット';
    cid = S.cid;
    shared = !document.getElementById('forkbtn').hidden;
    answer = msg?._answer;
    question = null;
    if (answer) {
      const pair = msg.previousElementSibling;
      const expected = answer.user_message_id;
      const row = expected != null && pair?.dataset.questionId != null
        ? [...document.querySelectorAll('#messages .msg.user')].find(el => el.dataset.questionId === String(expected)) : pair;
      question = row?.querySelector('.bubble-user')?.textContent;
    }
    const answers = [...document.querySelectorAll('#messages .msg')].filter(m => m._answer);
    const suffix = answer ? '_回答' + (answers.indexOf(msg)+1) : '';
    form.querySelector('h2').textContent = answer ? 'この回答を書き出す' : '会話全体を書き出す';
    form.querySelector('p').textContent = answer ? '選んだ質問と回答を保存します。' : 'この会話の質問と回答をすべて保存します。';
    format.value = 'md';
    format.closest('label').hidden = !!answer;
    input.value = title.replace(/[\\/:*?"<>|]/g, '_').slice(0,64) + suffix;
    input.setCustomValidity('');
    updateFormat();
    dialog.showModal();
    input.select();
  }
  form.onsubmit = e => {
    e.preventDefault();
    const raw = input.value.trim();
    const stem = raw.toLowerCase().endsWith('.' + format.value) ? raw.slice(0, -format.value.length - 1).trim() : raw;
    if (!stem || /[\x00-\x1f]/.test(stem) || /[\\/:*?"<>|]/.test(stem) || /[.]$/.test(stem)) {
      input.setCustomValidity('ファイル名を入力してください。スラッシュや疑問符などは使えません。');
      input.reportValidity();
      return;
    }
    dialog.close();
    if (cid !== S.cid) return;
    if (answer) {
      const rows = question == null ? [] : [{role:'user', content:question}];
      exportMessages(title, [...rows, {role:'assistant', answer}], 'md', shared, stem + '.md');
    }
    else exportChat(format.value, format.value === 'pdf' ? stem : stem + '.' + format.value);
  };
  document.getElementById('exportbtn').addEventListener('click', () => showExport());
  return showExport;
}
