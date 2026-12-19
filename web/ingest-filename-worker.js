'use strict';

function findNames(names, query, regex) {
  const pattern = regex ? query : query.split('*').map((s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('.*');
  const re = new RegExp(pattern, 'iu');
  const found = [];
  names.forEach((path, i) => {
    if (re.test(path.slice(path.lastIndexOf('/') + 1))) found.push(i);
  });
  return found;
}

self.onmessage = ({ data }) => {
  try {
    self.postMessage({ found: findNames(data.names, data.query, data.regex) });
  } catch (_) {
    self.postMessage({ error: '正規表現を確認してください。' });
  }
};
