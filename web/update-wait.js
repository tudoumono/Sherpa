'use strict';

Sherpa.watchUpdateWait = function (onChange) {
  let active = true, busy = false, controller;
  async function refresh() {
    if (busy) return;
    busy = true;
    controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 4500);
    try {
      const response = await fetch('/update-wait', { cache: 'no-store', signal: controller.signal });
      if (!response.ok) return;
      const state = await response.json();
      if (active && typeof state?.waiting === 'boolean') onChange(state);
    } catch {
      // 再起動中の通信断で受付再開と判定しない。
    } finally {
      clearTimeout(timeout);
      busy = false;
    }
  }
  const timer = setInterval(refresh, 5000);
  refresh();
  return () => {
    active = false;
    clearInterval(timer);
    controller.abort();
  };
};

Sherpa.showUpdateWait = function (state) {
  const banner = document.getElementById('update-wait');
  if (!state.waiting || !['restart', 'stop'].includes(state.action) ||
      ![state.chat, state.external, state.ingest, state.elapsed].every(n => Number.isSafeInteger(n) && n >= 0)) {
    banner.hidden = true;
    return;
  }
  banner.hidden = false;
  const action = state.action === 'stop' ? '停止' : '再起動';
  banner.querySelector('strong').textContent = '更新待機中　残り ' + (state.chat + state.external + state.ingest) + ' 件';
  banner.querySelector('p').textContent = '新しい依頼の受付を停止しています。すべての処理が終わると自動で' + action + 'します。';
  const counts = banner.querySelectorAll('b');
  [state.chat, state.external, state.ingest].forEach((n, i) => { counts[i].textContent = n + ' 件'; });
  counts[3].textContent = Math.floor(state.elapsed / 60) + ' 分 ' + state.elapsed % 60 + ' 秒';
  banner.querySelector('small').textContent = '5 秒ごとに更新　·　待機の解除は' + action + 'を実行した端末で行います。';
};
