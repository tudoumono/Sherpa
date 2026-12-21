'use strict';

const logSettings = (() => {
  const fields = [
    ['log_retention_days', '通常ログ', '日'],
    ['log_error_retention_days', 'エラーログ', '日'],
    ['log_usage_retention_days', 'AI 利用量ログ', '日'],
    ['log_max_mb', '1 ファイルの分割サイズ', 'MB'],
    ['log_total_mb', 'ログ全体の容量上限', 'MB'],
  ];
  let baseline = null;
  let generation = 0;
  const input = (key) => $(key.replaceAll('_', '-'));
  const asMB = (bytes) => {
    if (bytes > 0 && bytes < 10486) return '0.01 MB 未満';
    return (bytes / 1048576).toLocaleString('ja-JP', { maximumFractionDigits: 2 }) + ' MB';
  };
  const date = (value) => value ? new Date(value).toLocaleString('ja-JP') : '—';

  function displayStatus(status) {
    const warnings = [];
    if (status.over_limit) warnings.push('合計が容量上限を超えています。');
    if (status.early_deletion_at) {
      warnings.push(date(status.early_deletion_at) + ' に容量上限のため保存期間内のログを削除しました。');
    }
    if (status.last_error) warnings.push('直近のエラー（' + date(status.last_error_at) + '）' + status.last_error);
    $('logs-warnings').textContent = warnings.join(' ');
    $('logs-total').textContent = '使用量 ' + asMB(status.total_bytes)
      + (baseline ? ' ／ 上限 ' + baseline.log_total_mb.effective.toLocaleString('ja-JP') + ' MB' : '');
    const table = $('logs-rows');
    table.replaceChildren();
    for (const item of status.files) {
      const row = table.insertRow();
      for (const value of [item.name, asMB(item.bytes), date(item.oldest), date(item.last_rotation)]) {
        row.insertCell().textContent = value;
      }
    }
  }

  async function refresh() {
    const current = ++generation;
    $('logs-refresh').disabled = true;
    $('logs-total').textContent = '使用量を確認しています…';
    try {
      const status = await api('GET', '/admin/log-status', undefined, { timeoutMs: 10000 });
      if (current === generation) displayStatus(status);
    } catch {
      if (current !== generation) return;
      $('logs-total').textContent = '使用量を取得できませんでした。時間をおいて更新してください。';
      $('logs-warnings').textContent = '';
      $('logs-rows').replaceChildren();
    } finally {
      if (current === generation) $('logs-refresh').disabled = false;
    }
  }

  function render(view) {
    baseline = view.logs || null;
    if (!baseline) {
      $('logs-fields').textContent = 'ログ設定を取得できません。サーバーの更新後に再読み込みしてください。';
      return;
    }
    const container = $('logs-fields');
    container.replaceChildren();
    for (const [key, title, unit] of fields) {
      const info = baseline[key];
      const label = document.createElement('label');
      label.className = 'log-field';
      const el = document.createElement('input');
      Object.assign(el, { type: 'number', id: key.replaceAll('_', '-'), step: 1, min: info.min,
        max: info.max, value: info.configured ?? '', placeholder: String(info.default) });
      el.classList.toggle('cfg-changed', info.effective !== info.default);
      const hint = document.createElement('span');
      hint.className = 'hint';
      hint.textContent = '既定 ' + info.default + unit + '（' + info.min + '〜' + info.max + '）';
      label.append(title + '（' + unit + '）', el, hint);
      container.append(label);
    }
    if (!$('tabpanel-logs').hidden) refresh();
  }

  function reset() {
    if (!baseline) return;
    fields.forEach(([key]) => { input(key).value = ''; });
    _markResetDone('tab-reset-res-logs');
  }

  function patch() {
    const changes = {};
    if (!baseline) return changes;
    for (const [key] of fields) {
      const el = input(key);
      if (el.value !== String(baseline[key].configured ?? '') || el.validity.badInput) {
        changes[key] = el.value === '' ? null : Number(el.value);
      }
    }
    return changes;
  }

  function errors() {
    if (!baseline) return [];
    const messages = [];
    for (const [key, label] of fields) {
      const el = input(key);
      if (!el.checkValidity()) messages.push(label + 'は' + el.min + '〜' + el.max + 'の整数で指定してください。');
    }
    const actual = (key) => Number(input(key).value || baseline[key].default);
    if (actual('log_max_mb') > actual('log_total_mb')) {
      messages.push('ログの分割サイズは合計の容量上限以下にしてください。');
    }
    return messages;
  }

  function before(body) {
    if (!fields.some(([key]) => Object.hasOwn(body, key))) return undefined;
    return Object.fromEntries(fields.map(([key]) => [key, baseline[key].configured]));
  }

  function confirmReduction(body) {
    const reductions = [];
    for (const [key, label, unit] of fields) {
      if (!Object.hasOwn(body, key)) continue;
      const prior = baseline[key].effective;
      const next = body[key] ?? baseline[key].default;
      if (next < prior) reductions.push(label + '　' + prior + unit + ' → ' + next + unit);
    }
    return !reductions.length || confirm(reductions.join('\n') +
      '\n\n保存期間や合計の上限を下げると、保管しているログが古いものから削除され、元に戻せません。保存しますか？');
  }

  $('logs-refresh').addEventListener('click', refresh);
  return { render, reset, patch, errors, before, confirmReduction, refresh };
})();
