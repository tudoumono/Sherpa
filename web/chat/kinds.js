// 回答の種類の一覧（web/answer-kinds.js が置く window.AnswerKinds）を、チャットの画面で使う形にして出す。
// 表を名前で引くときは Object.hasOwn か配列の includes で確かめる（'constructor' などを種類と取り違えない）。
'use strict';

const K = window.AnswerKinds;

// ボタンで選べる種類（並びはボタンの並び）と、新しい会話・読み替え先の既定（先頭のボタン）。
export const LENS_BUTTONS = K.buttons;
export const DEFAULT_LENS = K.buttons[0];
// 回答のチップ・書き出しの長い名。
export const ANSWER_LABELS = K.answerLabels;

// ボタンに無い値（保存済みの古い値・未定義を含む）は既定の種類に読み替える。
export function normalizeLens(lens) {
  return LENS_BUTTONS.includes(lens) ? lens : DEFAULT_LENS;
}

// 「資料を中心に見る」が効く種類か。
export function hasDocFocus(lens) {
  return K.docFocus.includes(lens);
}

// 短い名（ボタン・要約・調べ方の注記）。定義に無ければ空。
export function lensLabel(lens) {
  return Object.hasOwn(K.labels, lens) ? K.labels[lens] : '';
}
