'use strict';

const topbarStatus = (() => {
  // バックエンド健全性の状態ドット用ポーリング間隔（ms）。非表示タブは Sherpa.visibilityInterval が自動で止めるため、ここは長めでよい。
  const HEALTH_POLL_MS = 45000;
  // 背景実行チャットターンの「実行中」表示のポーリング間隔（ms）。非表示タブは止まるため 45〜60秒でも十分。
  const TURNS_POLL_MS = 45000;
  // connectedCallback が複数回走っても visibilityInterval（内部の setInterval・
  // visibilitychange リスナー）が重複しないよう、モジュールスコープで保持。
  let _healthTimer = null;
  let _turnsTimer = null;

  function watchHealth(isAdmin) {
    // バックエンド健全性の状態ドット（即時＋定期ポーリング）。/auth/me の成否とは独立に開始する（Postgres 停止時は /auth/me 自体が失敗しうるため）。
    // 401（未ログイン）だけ無視する（ドットは hidden のまま）。それ以外の非 2xx・fetch 失敗は down として表示する。
    const dot = document.getElementById('healthdot');
    let pollHealth = null;
    if (dot) {
      const applyHealth = (h) => {
        if (!h || !h.status) return;
        dot.hidden = false;
        dot.classList.remove('ok', 'degraded', 'down');
        dot.classList.add(h.status);
        let title = h.status === 'ok'
          ? 'サービスは正常に動作しています'
          : h.status === 'degraded'
            ? '一部の機能が制限されています（検索・影響分析など）'
            : 'サービスに問題が発生しています。管理者にご連絡ください';
        if (isAdmin()) {
          dot.href = 'status.html';
          title += '（クリックで詳細）';
        } else {
          dot.removeAttribute('href');
        }
        dot.title = title;
      };
      pollHealth = () => {
        fetch('/health/summary')
          .then((r) => {
            if (r.status === 401) return null;   // 未ログインは無視
            if (r.ok) return r.json();
            return { status: 'down' };            // 非 2xx（認証DB到達不可等）
          })
          .then(applyHealth)
          .catch(() => applyHealth({ status: 'down' }));   // fetch 失敗（バックエンド到達不可）
      };
      pollHealth();
      if (_healthTimer) _healthTimer.stop();
      _healthTimer = Sherpa.visibilityInterval(pollHealth, HEALTH_POLL_MS);
    }
    return pollHealth;
  }

  function watchTurns() {
    // 背景実行チャットターンの「実行中」表示（即時＋定期ポーリング・全ページ共通）。GET /chat/turns/running はログイン必須のため、未ログイン（401）・fetch 失敗はどちらも「実行中なし」として無視する。
    // クリックで該当会話（先頭のターン）を開く。
    const notice = document.getElementById('turnnotice');
    if (notice) {
      const applyTurns = (d) => {
        const turns = (d && d.turns) || [];
        if (!turns.length) { notice.hidden = true; return; }
        notice.hidden = false;
        notice.textContent = turns.length > 1 ? `⏳ 回答作成中（${turns.length}件）` : '⏳ 回答作成中';
        notice.href = `chat.html?conv=${encodeURIComponent(turns[0].conversation_id)}`;
        notice.title = 'クリックで該当の会話を開く';
      };
      const pollTurns = () => {
        fetch('/chat/turns/running')
          .then((r) => (r.ok ? r.json() : null))
          .then(applyTurns)
          .catch(() => applyTurns(null));
      };
      pollTurns();
      if (_turnsTimer) _turnsTimer.stop();
      _turnsTimer = Sherpa.visibilityInterval(pollTurns, TURNS_POLL_MS);
    }
  }

  return { watchHealth, watchTurns };
})();
