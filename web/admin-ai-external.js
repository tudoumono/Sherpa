'use strict';

const bindAdminExternalReview = ({ view, api, esc, targets }) => {
  const root = view.querySelector('[data-external-review]');
  const path = '/admin/ai/external-review';
  const routes = {
    simple: '旧版で簡易回答を選んでいた利用者の質問',
    unselected: 'AIを選んでいない利用者の質問',
    personal_only: '個人ファイルだけを使う質問',
    jobs: '外部連携からの調査依頼',
  };
  const states = { pending: '承認待ち', local: '社内AIで継続', approved: '外部送信承認済み' };
  const actions = {
    approve: '外部送信を承認', keep_local: '社内AIで継続', revoke: '承認を撤回', convert_simple: '簡易回答を自動に移行',
  };
  const purpose = '更新で送信先や送る内容が変わる可能性のある処理だけを確認します。' +
    'OpenAI や Azure OpenAI に質問や資料の内容を送ることも外部送信です。';
  const scope = '接続確認、モデルの動作確認、埋め込み、画像認識は対象外です。' +
    '運用アシスタントの送信許可、外部連携APIで選べる調べ方は別に設定します。' +
    'システム全体の通信禁止や接続先の制限は変わりません。';
  const targetList = review => review.routes.map(key => routes[key]).join('、');

  function impact(review, state) {
    if (!review.routes.length) return '移行時に確認が必要な処理はありません。';
    if (state === 'approved') return '対象の処理で外部AIを使うと、質問や資料が送られ、利用料金が発生する場合があります。';
    if (state === 'local') return '外部AIに送る処理には社内のOllamaを使います。Ollamaが使えなければ処理は止まります。' +
      '既定を含め、外部AIの調べ方が選ばれている場合は送信を止めます。社内AIの調べ方を選び直してください。';
    return '対象の処理は、承認が済むまで外部AIに送れません。' +
      (review.routes.includes('simple') && review.simple_count ? '旧版の簡易回答を選択中の利用者は質問できません。' : '') +
      (review.routes.includes('jobs') ? '外部AIを使う調査依頼は受け付けず、実行前の依頼も停止します。' : '');
  }

  function migration(review, action) {
    if (!review.simple_count || action === 'revoke' ||
        (action !== 'convert_simple' && !review.routes.includes('simple'))) return '利用者のモデル設定は変更しません。';
    const target = action === 'keep_local' ? '自動（Ollama）' : '自動';
    return '今回の移行で、旧版の簡易回答を選んでいる' + review.simple_count + '人の設定を「' + target + '」に変更します。';
  }

  function confirmation(review, action) {
    const next = { approve: 'approved', keep_local: 'local', revoke: 'pending' }[action];
    const lines = [actions[action]];
    if (next) {
      lines.push(states[review.state] + ' → ' + states[next], '対象　' + targetList(review), impact(review, next));
    } else {
      lines.push('外部送信の承認状態は変更しません。自動選択で外部AIを使う場合があります。');
    }
    lines.push(migration(review, action), scope);
    if (view.dataset.unsaved) lines.push('調べ方の未保存の変更は、入力中のまま残ります。');
    return confirm(lines.join('\n\n') + '\n\n変更しますか？');
  }

  // 対応が必要な状態を、閉じた詳細の中に隠さない。
  function reveal() {
    const details = root.closest('details');
    if (details) details.open = true;
  }

  function render(review) {
    if (review.state === 'not_required') {
      return '<strong>移行時の確認は不要です。</strong>この設定による送信の制限はありません。<p>クラウドへの送信は各機能の設定とシステム全体の通信制限に従います。</p>';
    }
    const stamp = [Sherpa.fmtDateTime(review.decided_at, { seconds: true }), review.decided_by].filter(Boolean).join(' ・ ');
    const badge = review.broken ? 'ng' : review.state === 'pending' && review.routes.length ? 'incomplete' : 'skipped';
    const controls = Object.entries(actions).filter(([key]) => !review.broken && review.actions.includes(key) &&
        !(key === 'approve' && review.state === 'approved') && !(key === 'keep_local' && review.state === 'local'))
      .map(([key, label]) => `<button type="button" data-review-action="${key}">${label}</button>`).join('');
    return `<strong data-outcome="${badge}">${esc(review.routes.length ? states[review.state] : '確認対象なし')}</strong>
      <small>最終変更　${esc(stamp || '記録なし')}</small>
      <p>${purpose}</p>
      ${review.broken ? '<p>保存した設定を読み取れないため、すべての対象を承認待ちとしています。設定の復旧が必要です。</p>' : ''}
      ${review.routes.length ? '<p>対象　' + esc(targetList(review)) + '</p>' : ''}
      <p>${impact(review, review.state)}</p>
      ${review.simple_count ? '<p>旧版の簡易回答を選択中の利用者　' + esc(review.simple_count) + '人。移行時に一度だけ設定を変えます。</p>' : ''}
      <small>${scope}</small>
      ${controls ? '<div class="ai-bar">' + controls + '</div>' : ''}`;
  }

  async function update(change) {
    root.textContent = change ? '保存中…' : '外部送信の状態を確認しています…';
    root.onclick = null;
    try {
      const review = await api(path, change, 'PUT');
      if (review.actions.length && (!targets || targets !== review.target_revision)) {
        reveal();
        root.textContent = '画面のAI設定と送信先が一致しません。ページを再読み込みして、送信先を確認してください。';
        return;
      }
      if (review.broken || (review.state === 'pending' && review.actions.length)) reveal();
      root.innerHTML = render(review);
      root.onclick = async event => {
        const action = event.target.dataset.reviewAction;
        if (!action || view.hasAttribute('aria-busy') || !confirmation(review, action)) return;
        view.inert = true;
        view.setAttribute('aria-busy', 'true');
        try {
          await update({ action, revision: review.revision, confirmed: true });
        } finally {
          view.inert = false;
          view.removeAttribute('aria-busy');
        }
      };
    } catch (error) {
      reveal();
      root.innerHTML = '<p role="alert">外部送信の状態を確認できません。' + esc(error.message) + '</p>' +
        '<button type="button">状態を再取得</button>';
      root.querySelector('button').onclick = () => update();
    }
  }

  update();
};
