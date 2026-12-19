'use strict';

import { S } from './state.js';
import { DEFAULT_LENS } from './kinds.js';

const $ = Sherpa.$;
let selected = null;

export function currentExtension() {
  return selected;
}

export function clearExtension() {
  if (!selected) return;
  selected = null;
  S.lens = DEFAULT_LENS;
  $('extension-panel').replaceChildren();
  $('extension-panel').hidden = true;
}

export function extensionValues() {
  const controls = $('extension-panel').querySelectorAll('[data-field]');
  const output = $('extension-panel').querySelector('[data-output]');
  return { id: selected.id, revision: selected.revision, ...(output ? { output: output.value } : {}),
    values: Object.fromEntries(Array.from(controls, c => [c.dataset.field, c.value])) };
}

function fieldControl(field) {
  const label = document.createElement('label');
  label.textContent = field.label;
  const control = document.createElement(field.options.length ? 'select' : 'input');
  control.dataset.field = field.id;
  if (field.options.length) {
    for (const option of field.options) control.add(new Option(option, option));
  } else {
    control.maxLength = 256;
    control.placeholder = '任意';
  }
  label.append(control);
  return label;
}

function outputControl(outputs) {
  const label = document.createElement('label');
  label.textContent = '出力形式';
  const select = document.createElement('select');
  select.dataset.output = '';
  for (const format of outputs) {
    select.add(new Option(format === 'md' ? 'Markdown' : format.toUpperCase(), format));
  }
  label.append(select);
  return label;
}

function showExtension(item, run) {
  if (selected === item) return;
  selected = item;
  S.lens = item.base;
  const panel = $('extension-panel');
  const note = document.createElement('small');
  note.textContent = '入力した値は質問に記録されます。質問欄が空の場合は「' + item.message + '」を送ります。';
  const action = document.createElement('button');
  action.className = 'btn-primary';
  action.type = 'button';
  action.textContent = item.action;
  action.addEventListener('click', () => {
    if (selected === item && action.isConnected) run(item.message);
  });
  const fields = item.fields.map(fieldControl);
  if (item.outputs?.length) fields.push(outputControl(item.outputs));
  panel.replaceChildren(...fields, note, action);
  panel.hidden = false;
}

export async function loadExtensions(refresh, run) {
  try {
    const items = await Sherpa.api('GET', '/chat/extensions', undefined, { timeoutMs: 15000 });
    if (!Array.isArray(items)) throw new Error();
    for (const item of items) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'segbtn';
      button.dataset.extension = item.id;
      button.textContent = item.name;
      button.setAttribute('aria-pressed', 'false');
      button.addEventListener('click', () => {
        showExtension(item, run);
        refresh();
      });
      $('lens-seg').append(button);
    }
  } catch {
    $('extension-panel').textContent = '追加機能を取得できません。画面を再読み込みしてください。';
    $('extension-panel').hidden = false;
  }
}
