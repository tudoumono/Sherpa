// 資料の画面のタブ切り替え（取り込み状況／優先と除外／設定と点検）。パネルは消さず hidden で隠す。
(() => {
  const area = document.getElementById('tabarea');
  const tabs = [...area.querySelectorAll('[role="tab"]')];
  const embedded = document.documentElement.classList.contains('embedded');
  let current = 'status';
  if (embedded) {
    const $ = Sherpa.$;
    $('tabbtn-overview').hidden = false;
    $('tab-overview').append($('currentcard').parentElement);
    area.querySelector('.tabs').after($('tab-overview'));
    $('tabbtn-status').textContent = 'ファイル一覧';
    $('tabbtn-rules').firstChild.textContent = 'ビルド定義';
    $('tabbtn-setup').textContent = 'フォルダの認識結果';
    $('tab-status').querySelector('.section-title').textContent = 'ファイル一覧';
    $('tab-status').querySelector('th:nth-child(4)').textContent = '検索の扱い';
    const search = document.createElement('details');
    search.innerHTML = '<summary>検索の設定と動作確認</summary>';
    search.append(area.querySelector('.es-card'));
    area.querySelector('.ingestmain').append(search);
    area.append($('rules-ovl'));
    $('rule-actions').hidden = false;
    $('rule-actions').innerHTML = '<button class="btn-primary" id="file-save" disabled>変更を確認して保存</button><button class="btn-ghost" id="file-discard" disabled>変更を取り消す</button><span id="file-changes" role="status"></span>';
    $('file-save').onclick = () => $('savebtn').click();
    $('file-discard').onclick = () => $('discardbtn').click();
    select('overview');
  }

  function select(name) {
    if (!tabs.some((t) => t.dataset.tab === name)) return;
    const changed = name !== current;
    current = name;
    tabs.forEach((t) => {
      const on = t.dataset.tab === name;
      t.setAttribute('aria-selected', on ? 'true' : 'false');
      document.getElementById('tab-' + t.dataset.tab).hidden = !on;
    });
    if (changed && (name === 'rules' || (embedded && name === 'status'))) window.RulesTab.open();
  }

  tabs.forEach((t) => t.addEventListener('click', () => select(t.dataset.tab)));
  // 資料フォルダが無くなってタブごと隠れたら、次に出るときは既定のタブから始める。
  new MutationObserver(() => {
    if (!area.hidden) return;
    select(embedded ? 'overview' : 'status');
    if (window.RulesTab) window.RulesTab.discard();
  }).observe(area, { attributes: true, attributeFilter: ['hidden'] });

  window.IngestTabs = { select };
})();
