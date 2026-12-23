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
  const waits = [state.chat, state.external, state.maintenance, state.ingest];
  if (!state.waiting || !['restart', 'stop'].includes(state.action) ||
      ![...waits, state.resuming, state.queued, state.elapsed].every(n => Number.isSafeInteger(n) && n >= 0)) {
    banner.hidden = true;
    return;
  }
  banner.hidden = false;
  const action = state.action === 'stop' ? '停止' : '再起動';
  const remaining = waits.reduce((sum, n) => sum + n, 0);
  const manual = state.auto_resume ? 0 : state.resuming;
  const deferred = state.resuming + state.queued - manual;
  banner.querySelector('strong').textContent = remaining ? '更新待機中　残り ' + remaining + ' 件' : action + 'の準備中';
  banner.querySelector('p').textContent = '新しい依頼の受付を停止しています。' +
    (remaining ? '次の処理が終わると自動で' + action + 'します。' : '取り込みを区切りのよい所で止めてから' + action + 'します。') +
    (deferred ? '取り込み ' + deferred + ' 件（順番待ち ' + state.queued + ' 件を含む）は、次の起動後に続けます。' : '') +
    (manual ? '中断する取り込み ' + manual + ' 件は自動では再開しません。起動後に「登録フォルダ」の「資料を取り込む」を押してください。' : '');
  const counts = banner.querySelectorAll('b');
  waits.forEach((n, i) => { counts[i].textContent = n + ' 件'; });
  counts[4].textContent = Math.floor(state.elapsed / 60) + ' 分 ' + state.elapsed % 60 + ' 秒';
  banner.querySelector('small').textContent = '5 秒ごとに更新　·　待機の解除は' + action + 'を実行した端末で行います。';
};
