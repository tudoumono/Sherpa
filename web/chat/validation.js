'use strict';

const params = new URLSearchParams(location.search);
export const validation = params.has('candidate')
  ? { id: params.get('candidate'), world: params.get('world'), ready: false }
  : null;

export async function initValidation() {
  const { id, world } = validation;
  const title = document.getElementById('validation-title');
  document.body.classList.add('validating');
  document.getElementById('validation-notice').hidden = false;
  const input = document.getElementById('input');
  input.disabled = true;
  try {
    if (!id || !world) throw new Error();
    const info = await Sherpa.getJSON('/admin/publication/' + encodeURIComponent(world));
    if (info.busy || info.standby?.id !== id) throw new Error();
    title.textContent = '検証中 ｜ データ' + info.standby.slot + ' ｜ ' + info.standby.model;
    validation.ready = true;
    input.disabled = false;
    input.focus();
  } catch {
    title.textContent = '検証対象を利用できません。管理者権限と構築状態を確認してください。';
  }
}
