// 回答の種類の一覧と表示名。scripts/dev/gen_answer_kinds_web.py が書き出したもの。手で直さない（直すのは sherpa/answer_kinds.py）。
'use strict';

window.AnswerKinds = Object.freeze({
  buttons: Object.freeze(["investigate", "author"]),
  docFocus: Object.freeze(["investigate"]),
  labels: Object.freeze({ "investigate": "調べる", "impact": "影響分析", "troubleshoot": "トラブルシュート", "qa": "仕様問い合わせ", "author": "作る", "chat": "素の会話" }),
  answerLabels: Object.freeze({ "investigate": "調べる", "impact": "影響範囲分析", "troubleshoot": "トラブルシュート", "qa": "仕様問い合わせ", "author": "資料を作成", "chat": "通常チャット" }),
  statsOrder: Object.freeze(["investigate", "author", "impact", "qa", "troubleshoot", "chat"]),
  statsColors: Object.freeze({ "investigate": "var(--accent)", "author": "var(--ok)", "impact": "var(--accent)", "qa": "var(--ok)", "troubleshoot": "var(--warn)", "chat": "var(--ink-3)" }),
});
