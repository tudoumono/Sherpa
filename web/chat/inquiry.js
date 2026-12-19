// 次の質問の設定。範囲・個人ファイル参照は scope.js が扱う。
'use strict';

import { currentExtension, clearExtension } from './extensions.js';
import { S } from './state.js';
import { scopeChipLabel } from './scope.js';
import { setRight } from '../chat.js';
import { DEFAULT_LENS, normalizeLens, lensLabel } from './kinds.js';

const $ = Sherpa.$;
let methods = [];
let selected = null;
let defaultWebSearch = null;
let loaded = false;
let reselect = false;

export function setWebSearchEligible(on) {
  defaultWebSearch = !!on;
  refreshInquirySummary();
}

export function refreshInquirySummary() {
  const extra = currentExtension();
  $('lens-seg').querySelectorAll('[data-lens], [data-extension]').forEach((button) => {
    const active = extra ? button.dataset.extension === extra.id : button.dataset.lens === S.lens;
    button.classList.toggle('on', active);
    button.setAttribute('aria-pressed', String(active));
  });
  const shared = S.scopeAll || S.scope.length > 0;
  $('scope-note').hidden = shared;
  const web = selected?.id ? selected.web_search === true : defaultWebSearch;
  if (!shared || (loaded && web === false)) S.webSearch = false;
  const ws = $('websearchtoggle');
  ws.hidden = !shared || !selected || !web;
  ws.setAttribute('aria-pressed', String(S.webSearch));
  ws.classList.toggle('on', S.webSearch);
  ws.querySelector('b').textContent = S.webSearch ? 'オン' : 'オフ';
  $('inquiry-sum').textContent = [extra?.name || lensLabel(S.lens), scopeChipLabel(), selected?.label,
    !ws.hidden && S.webSearch && 'Web検索'].filter(Boolean).join(' · ');
}

function selectMethod(method) {
  selected = method;
  for (const input of $('turn-method').querySelectorAll('input')) input.checked = input.value === method?.id;
  $('method-details').hidden = !method?.id;
  $('method-row').querySelector('.brainwrap').hidden = method?.id !== '';
  const provider = { openai: 'OpenAI', azure: 'Azure OpenAI', ollama: 'Ollama' };
  $('method-model').textContent = method?.id
    ? (provider[method.provider] || method.provider) + ' / ' + method.model + '。別の調べ方での会話は引き継ぎません。' : '';
  refreshInquirySummary();
}

function selectDefault() {
  selectMethod(methods.find((m) => m.default));
}

async function loadMethods() {
  const previous = selected;
  loaded = false;
  $('method-reload').disabled = true;
  $('method-description').textContent = '取得中…';
  methods = [];
  $('turn-method').replaceChildren();
  selectMethod(null);
  try {
    const rows = await Sherpa.api('GET', '/chat/methods', undefined, { timeoutMs: 15000 });
    if (!Array.isArray(rows) || rows.some((m) => !m.id || !m.label || !m.model)) throw new Error();
    methods = rows;
    if (!methods.some((m) => m.default)) methods.unshift({ id: '', label: '既定の設定', default: true });
    for (const m of methods) {
      const label = document.createElement('label');
      label.innerHTML = '<input type="radio" name="method"><b></b><span></span>';
      const input = label.querySelector('input');
      input.value = m.id;
      label.querySelector('b').textContent = m.label;
      label.querySelector('span').textContent = m.description || '';
      input.addEventListener('change', () => {
        reselect = false;
        $('method-description').textContent = '';
        selectMethod(m);
      });
      $('turn-method').append(label);
    }
    loaded = true;
    if (previous) selectMethod(methods.find((m) => m.id === previous.id && m.label === previous.label));
    else if (!reselect) selectDefault();
    reselect = !selected;
    $('method-description').textContent = selected ? '' : '調べ方が変わりました。選び直してください。';
  } catch {
    if (previous) reselect = true;
    $('method-description').textContent = '調べ方を取得できません。再取得してください。';
  } finally {
    $('method-reload').disabled = false;
  }
}

export function methodForSend() {
  if (!selected) {
    setRight(true, { preferRight: true });
    setInquiryOpen(true);
    $('method-row').scrollIntoView({ block: 'nearest' });
  }
  return selected;
}

export function rejectMethod() {
  reselect = true;
  methods = [];
  $('turn-method').replaceChildren();
  selectMethod(null);
  $('method-description').textContent = '調べ方を再取得し、設定を確認してください。';
  methodForSend();
}

$('method-reload').addEventListener('click', loadMethods);
$('lens-seg').addEventListener('click', (e) => {
  const b = e.target.closest('[data-lens]'); if (!b) return;
  clearExtension();
  S.lens = normalizeLens(b.dataset.lens);
  refreshInquirySummary();
});
$('websearchtoggle').addEventListener('click', () => {
  if ($('websearchtoggle').hidden) return;
  S.webSearch = !S.webSearch;
  refreshInquirySummary();
});

export function setInquiryOpen(open) {
  $('inquiry-body').hidden = !open;
  $('inquiry-head').setAttribute('aria-expanded', open ? 'true' : 'false');
}
export function applyInquiryOpenDefault(messagesEmpty) {
  if (messagesEmpty) setRight(true);
  setInquiryOpen(true);
}
$('inquiry-head').addEventListener('click', () => {
  setInquiryOpen($('inquiry-body').hidden);
});

export function resetInquiryForNewConversation() {
  clearExtension();
  S.lens = DEFAULT_LENS;
  refreshInquirySummary();
  S.webSearch = false;
  if (!reselect) selectDefault();
  applyInquiryOpenDefault(true);
}

loadMethods();
