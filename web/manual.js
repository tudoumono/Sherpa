'use strict';

// マニュアル画面: 正本は docs/manual/*.md。この画面は「MD レンダラ」に徹し、本文を持たない。
// 流れ: manifest.json（章の目次）を取得 → 章を選ぶと該当 .md を取得 → marked でレンダ → 許可リスト方式でサニタイズ・再構築（DOMParser の不活性ドキュメント上で厳格に絞る）→ 表示。
// manifest の id は他画面の help-link（manual.html#settings 等）のアンカーと対応させてある。

const esc = Sherpa.esc;

const MANIFEST_URL = 'manual-src/manifest.json';
const SRC_BASE = 'manual-src/';
const IMAGES_BASE = 'manual-images/';

let CHAPTERS = [];
let GROUPS = [];
let byId = {};
let fileToId = {};   // MD ファイル名 → 章 id（章間の相対リンクを #id へ書き換えるための対応表）
const mdCache = new Map();   // file名 → 取得済み Markdown 本文

function textOf(ch) {
  return [ch.title, ch.summary, ch.group, ...(ch.tags || [])].join(' ').toLowerCase();
}

function currentId() {
  const id = location.hash.slice(1);
  const chapter = id.split('--')[0];
  return Object.hasOwn(byId, chapter) ? chapter : 'start';
}

// ===== サニタイズ =====
// 許可リスト方式: DOMParser の不活性ドキュメント（onload/onerror 等は発火しない）で一度パースし、許可タグ・許可属性だけを新規 DOM として組み立て直す（元ノードの属性を素通しせず、検査した値だけをコピーする）。
// ライブ DOM への挿入は呼び出し側が最後に一度だけ行う。

// 内容ごと除去するタグ（script 実行・外部読み込み・フォーム送信・スタイル注入・メタリフレッシュ等、
// 中身を見せる意味がなく危険な経路になり得るもの）。
const _DROP_SUBTREE_TAGS = new Set([
  'SCRIPT', 'STYLE', 'IFRAME', 'OBJECT', 'EMBED', 'FORM', 'INPUT', 'BUTTON', 'TEXTAREA',
  'SELECT', 'OPTION', 'LINK', 'META', 'BASE', 'SVG', 'MATH', 'VIDEO', 'AUDIO', 'SOURCE',
  'TRACK', 'CANVAS', 'NOSCRIPT', 'TEMPLATE', 'APPLET', 'FRAME', 'FRAMESET', 'MARQUEE', 'XMP',
]);
// タグ自体だけ外し、子（テキスト・許可された子孫）は残す（unwrap）。想定外の不明タグ・
// del/sup/sub 等の未対応インライン装飾がここに落ちる＝見た目が少し変わるだけの安全側フォールバック。
const _ALLOWED_TAGS = new Set([
  'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'P', 'UL', 'OL', 'LI', 'TABLE', 'THEAD', 'TBODY', 'TR',
  'TH', 'TD', 'BLOCKQUOTE', 'PRE', 'CODE', 'STRONG', 'EM', 'B', 'I', 'A', 'IMG', 'HR', 'BR',
  'FIGURE', 'FIGCAPTION', 'SPAN', 'DIV',
]);

// MD 内の相対画像参照（`images/xxx.png` 等・クエリ付きも可）を、api.py の既存配信（/ui/manual-images/）へ書き換える。
// 対象外（外部 URL・data: 等）は null を返し、呼び出し側が img 自体を落とす（外部の自動読み込みはオフライン契約・情報漏えい経路のため許可しない）。
function _resolveImgSrc(raw) {
  let src = String(raw || '').trim();
  if (src.startsWith('./')) src = src.slice(2);
  if (src.toLowerCase().startsWith('images/')) return IMAGES_BASE + src.slice('images/'.length);
  return null;
}

// `<a href>` の解決。優先順:
// 1) `#...` の同一ページ内アンカーはそのまま許可。
// 2) 章間の相対 MD リンク（`12-....md` や `./12-....md`・`#節` 付きは章頭に落とす）は
//    manifest の id 対応表から `#<章id>` へ書き換える。manifest に無い .md 参照（例: 上位
//    ディレクトリの設計ドキュメントへのリンク）はプレーンテキスト化（リンク解除）。
// 3) `//`・`http(s)://` は外部リンクとして許可（利用者クリック起点＝オフライン契約に反しない）。
// 4) それ以外の相対パス（スキーム無し）はそのまま許可。
// 5) `javascript:`/`data:` 等の未知スキームは不許可（プレーンテキスト化）。
function _resolveAnchorHref(raw) {
  const href = String(raw || '').trim();
  if (!href) return { href: null };
  if (href.startsWith('#')) return { href };
  const hashIdx = href.indexOf('#');
  let path = hashIdx >= 0 ? href.slice(0, hashIdx) : href;
  if (path.startsWith('./')) path = path.slice(2);
  if (path.toLowerCase().endsWith('.md')) {
    // marked は href を URI エンコードして出力する（日本語ファイル名は %E4%BD%BF... のように
    // パーセントエンコードされる）。manifest の file は生の Unicode 文字列なので、比較前に復号する
    // （復号に失敗する不正なエスケープは raw のまま比較にフォールバック）。
    let decoded = path;
    try { decoded = decodeURIComponent(path); } catch (_) { /* malformed escape; keep raw */ }
    const chId = fileToId[decoded] || fileToId[path];
    return chId ? { href: `#${chId}` } : { href: null };
  }
  if (/^(https?:)?\/\//i.test(href)) return { href, external: true };
  if (!/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(href)) return { href };   // スキーム無し＝相対パスとして許可
  return { href: null };   // javascript: / data: / mailto: 等の未知スキームは不許可
}

// 許可した要素だけを新規 DOM として組み立て直す（元要素の属性は一切コピーせず、検査した値だけを
// 新要素に設定する）。戻り値は「置き換え後のノード配列」（0件＝除去・2件以上＝unwrap の子）。
function _sanitizeNode(node) {
  if (node.nodeType === Node.TEXT_NODE) return [document.createTextNode(node.nodeValue)];
  if (node.nodeType !== Node.ELEMENT_NODE) return [];   // コメント等は除去

  const tag = node.tagName;
  if (_DROP_SUBTREE_TAGS.has(tag)) return [];   // 内容ごと除去

  const children = Array.from(node.childNodes).flatMap((c) => _sanitizeNode(c));
  if (!_ALLOWED_TAGS.has(tag)) return children;   // 不明タグは unwrap（子だけ残す）

  if (tag === 'IMG') {
    const src = _resolveImgSrc(node.getAttribute('src'));
    if (!src) return [];   // manual-images/ に解決できない画像は除去（外部読み込み禁止）
    const img = document.createElement('img');
    img.setAttribute('src', src);
    const alt = node.getAttribute('alt');
    if (alt != null) img.setAttribute('alt', alt);
    const title = node.getAttribute('title');
    if (title != null) img.setAttribute('title', title);
    return [img];   // img は空要素＝子を持たない
  }

  const clean = document.createElement(tag);
  if (tag === 'A') {
    const { href, external } = _resolveAnchorHref(node.getAttribute('href'));
    if (href != null) {
      clean.setAttribute('href', href);
      if (external) {
        clean.setAttribute('target', '_blank');
        clean.setAttribute('rel', 'noopener');
      }
    }
  } else {
    const cls = node.getAttribute('class');   // code の言語クラス（language-xxx）表示用のみ許可
    if (cls) clean.setAttribute('class', cls);
  }
  children.forEach((c) => clean.appendChild(c));
  return [clean];
}

function sanitizeHtml(html) {
  const parsed = new DOMParser().parseFromString(html, 'text/html');   // 不活性ドキュメント＝非実行
  const out = document.createElement('div');
  Array.from(parsed.body.childNodes).flatMap((c) => _sanitizeNode(c)).forEach((n) => out.appendChild(n));
  return out.innerHTML;
}

function addCodeCopyButtons(root) {
  const labels = {sh:'シェル', bash:'Bash', powershell:'PowerShell', python:'Python',
    json:'JSON', ini:'設定ファイル', cron:'cron', text:'表示例'};
  root.querySelectorAll('pre > code').forEach((code) => {
    const pre = code.parentElement;
    const bar = document.createElement('div');
    bar.className = 'manual-codebar';
    const lang = code.className.replace(/^language-/, '');
    bar.textContent = Object.hasOwn(labels, lang) ? labels[lang] : '記入例';
    const btn = document.createElement('button');
    btn.className = 'manual-copy';
    btn.type = 'button';
    btn.textContent = 'コピー';
    btn.setAttribute('aria-live', 'polite');
    let timer;
    btn.addEventListener('click', async () => {
      clearTimeout(timer);
      // 末尾の改行で端末に貼り付けた瞬間に実行されないようにする。
      const value = code.textContent.replace(/[\r\n]+$/, '');
      try {
        await navigator.clipboard.writeText(value);
        btn.textContent = 'コピー済み';
      } catch {
        const selection = window.getSelection();
        const range = document.createRange();
        code.textContent = value;
        range.selectNodeContents(code);
        selection.removeAllRanges();
        selection.addRange(range);
        btn.textContent = '選択済み · Ctrl+C / ⌘C';
      }
      timer = setTimeout(() => { btn.textContent = 'コピー'; }, 2600);
    });
    bar.append(btn);
    pre.before(bar);
  });
}

function renderNav(filter = '') {
  const nav = document.getElementById('manual-nav');
  const q = filter.trim().toLowerCase();
  const matches = q ? CHAPTERS.filter((ch) => textOf(ch).includes(q)) : CHAPTERS;
  const matchIds = new Set(matches.map((ch) => ch.id));

  document.getElementById('manual-filter-result').hidden = !q;
  document.getElementById('manual-filter-result').textContent = q ? `${matches.length}件のページが一致しました` : '';

  nav.innerHTML = GROUPS.map((group) => {
    const chs = CHAPTERS.filter((ch) => ch.group === group && matchIds.has(ch.id));
    if (!chs.length) return '';
    return `<div class="manual-nav-group"><h2>${esc(group)}</h2>${chs.map((ch) => (
      `<a href="#${esc(ch.id)}" data-doc="${esc(ch.id)}">${esc(ch.title)}<small>${esc(ch.summary)}</small></a>`
    )).join('')}</div>`;
  }).join('');
  highlightNav(currentId());
  const article = document.getElementById('manual-doc');
  if (!q && article.dataset.chapter === currentId()) {
    sectionMenu(nav, article, currentId(), location.hash.slice(1));
  }
}

function highlightNav(id) {
  document.querySelectorAll('.manual-nav a').forEach((a) => {
    a.classList.toggle('on', a.dataset.doc === id);
  });
}

async function fetchMd(file) {
  if (mdCache.has(file)) return mdCache.get(file);
  const res = await fetch(SRC_BASE + encodeURIComponent(file));
  if (!res.ok) throw new Error(`このページを読み込めませんでした（${res.status}）`);
  const text = await res.text();
  mdCache.set(file, text);
  return text;
}

// 同じ操作の全体図と部分図をまとめる。単独の図と旧版の手順書はそのまま表示する。
function pairScreenshots(article) {
  for (const view of article.querySelectorAll('p > img[src$="-view.png"]')) {
    const detail = view.nextElementSibling;
    const row = view.parentElement;
    if (row.children.length !== 2 || row.textContent.trim() || detail?.tagName !== 'IMG' ||
        detail.src !== view.src.replace(/-view\.png$/, '.png')) continue;
    const pair = document.createElement('details');
    pair.className = 'manual-pair';
    const summary = document.createElement('summary');
    for (const [label, image] of [['① 画面全体', view], ['② 操作する場所', detail]]) {
      const panel = document.createElement('span');
      panel.append(label, image);
      summary.append(panel);
    }
    pair.append(summary);
    row.replaceWith(pair);
  }
}

// 開いた章の見出しを左の目次にも表示する。配布用HTMLでも同じ見出しを使う。
function sectionMenu(nav, article, chapter, selected) {
  const link = Array.from(nav.querySelectorAll('a[data-doc]')).find(a => a.dataset.doc === chapter);
  const headings = Array.from(article.querySelectorAll('h2,h3,h4'));
  const base = article.dataset.numberPrefix;
  const counters = [];
  for (const [i, h] of headings.entries()) {
    h.id = chapter + '--' + (i + 1);
    if (h.dataset.number) continue;
    const level = Number(h.tagName.slice(1)) - 2;
    counters.length = level + 1;
    const prefix = h.textContent.match(/^(\d+)\.\s+/);
    if (prefix && h.firstChild?.nodeType === Node.TEXT_NODE) {
      counters[level] = Number(prefix[1]);
      h.firstChild.textContent = h.firstChild.textContent.slice(prefix[0].length);
    } else {
      counters[level] = (counters[level] ?? (base === '42' && !i ? -1 : 0)) + 1;
    }
    h.dataset.number = [base, ...counters].join('.');
    const label = document.createElement('span');
    label.className = 'heading-text';
    label.append(...h.childNodes);
    h.append(label);
  }
  const target = headings.find(h => h.id === selected);
  const previous = nav.querySelector('.manual-sections');
  const keep = previous?.dataset.chapter === chapter && link;
  if (!keep) {
    previous?.remove();
    nav.querySelectorAll('a[data-doc][aria-expanded]').forEach(a => a.removeAttribute('aria-expanded'));
  }
  if (!link || !headings.length) return target;
  const menu = keep ? previous : document.createElement('div');
  if (!keep) {
    menu.className = 'manual-sections';
    menu.dataset.chapter = chapter;
    link.setAttribute('aria-expanded', 'true');
    for (const [i, h] of headings.entries()) {
      const sub = document.createElement('a');
      sub.href = '#' + h.id;
      sub.className = 'level-' + h.tagName.toLowerCase();
      sub.textContent = h.textContent.trim();
      sub.dataset.number = h.dataset.number;
      if (h.tagName === 'H2') {
        const next = headings[i + 1];
        if (next && next.tagName !== 'H2') sub.dataset.children = 'true';
      }
      menu.append(sub);
    }
    link.after(menu);
  }
  const group = (target || headings[0]).dataset.number.split('.').slice(0, 2).join('.');
  for (const a of menu.querySelectorAll('a')) {
    const number = a.dataset.number;
    if (a.dataset.children) a.setAttribute('aria-expanded', String(number === group));
    a.hidden = !a.classList.contains('level-h2') && !number.startsWith(group + '.');
    if (target && a.hash === '#' + target.id) {
      a.setAttribute('aria-current', 'location');

    } else a.removeAttribute('aria-current');
  }
  const active = menu.querySelector('[aria-current]') || link;
  const side = nav.closest('.manual-side') || nav;
  if (side.scrollHeight > side.clientHeight) {
    const rect = active.getBoundingClientRect(), bounds = side.getBoundingClientRect();
    if (rect.top < bounds.top || rect.bottom > bounds.bottom) side.scrollTop += rect.top - bounds.top - 60;
  }
  return target;
}

function bindChapterToggle(nav) {
  nav.addEventListener('click', event => {
    const link = event.target.closest('a[data-doc]');
    const menu = nav.querySelector('.manual-sections');
    if (!link || !menu || menu.dataset.chapter !== link.dataset.doc ||
        event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
    event.preventDefault();
    menu.hidden = !menu.hidden;
    link.setAttribute('aria-expanded', String(!menu.hidden));
  });
}

function positionChapter(ch, article) {
  const nav = document.getElementById('manual-nav');
  const target = sectionMenu(nav, article, ch.id, location.hash.slice(1));
  const anchor = target || (ch.anchor && Array.from(article.querySelectorAll('h1,h2,h3'))
    .find(h => h.textContent.trim() === ch.anchor));
  if (anchor) anchor.scrollIntoView({block: 'start'});
  else document.querySelector('.manual-main').scrollTop = 0;
}

async function positionAfterLoad(ch, article, version) {
  positionChapter(ch, article);
  if (location.hash.includes('--') || ch.anchor) {
    // 読み進めた位置を、遅れて届いた画像で巻き戻さない。
    const main = article.closest('.manual-main');
    const start = main.scrollTop, pageTop = window.scrollY;
    await Promise.allSettled(Array.from(article.querySelectorAll('img'), img => img.decode()));
    if (version === renderVersion && main.scrollTop === start && window.scrollY === pageTop) {
      positionChapter(ch, article);
    }
  }
}

let renderVersion = 0;
async function renderDoc(id) {
  const version = ++renderVersion;
  const ch = byId[id] || byId.start;
  document.getElementById('doc-title').textContent = ch.title;
  document.getElementById('doc-summary').textContent = ch.summary;
  const article = document.getElementById('manual-doc');
  if (article.dataset.chapter === ch.id) {
    return positionAfterLoad(ch, article, version);
  }
  delete article.dataset.chapter;
  document.querySelector('.manual-sections')?.remove();
  document.querySelector('.manual-nav [data-doc][aria-expanded]')?.removeAttribute('aria-expanded');
  const tagsHtml = `<div class="manual-tags">${(ch.tags || []).map((t) => `<span>${esc(t)}</span>`).join('')}</div>`;
  article.innerHTML = `${tagsHtml}${Sherpa.progressHTML({label:'マニュアルを読み込んでいます'})}`;
  highlightNav(ch.id);
  const main = document.querySelector('.manual-main');

  try {
    const raw = await fetchMd(ch.file);
    if (version !== renderVersion) return;
    const html = sanitizeHtml(window.marked.parse(raw));
    article.innerHTML = tagsHtml + html;
    pairScreenshots(article);
    addCodeCopyButtons(article);

    article.dataset.chapter = ch.id;
    article.dataset.numberPrefix = ch.file.split('-')[0];
    await positionAfterLoad(ch, article, version);
  } catch (err) {
    if (version !== renderVersion) return;
    article.innerHTML = `${tagsHtml}<p class="manual-error">このページを読み込めませんでした。時間をおいて再度お試しください。</p>`;
    if (main) main.scrollTop = 0;
  }
}

async function init() {
  const res = await fetch(MANIFEST_URL);
  if (!res.ok) throw new Error(`目次を読み込めませんでした（${res.status}）`);
  const manifest = await res.json();
  CHAPTERS = manifest.chapters || [];
  GROUPS = [...new Set(CHAPTERS.map((ch) => ch.group))];
  byId = Object.fromEntries(CHAPTERS.map((ch) => [ch.id, ch]));
  fileToId = Object.fromEntries(CHAPTERS.map((ch) => [ch.file, ch.id]));

  document.getElementById('doc-search').addEventListener('input', (e) => {
    renderNav(e.target.value);
  });
  bindChapterToggle(document.getElementById('manual-nav'));
  document.getElementById('manual-nav').addEventListener('click', (event) => {
    if (event.defaultPrevented) return;
    const link = event.target.closest('a');
    if (link && link.hash === location.hash) renderDoc(currentId());
  });
  window.addEventListener('hashchange', () => renderDoc(currentId()));

  renderNav('');
  renderDoc(currentId());
}

init().finally(Sherpa.beginLoading()).catch(() => {
  const nav = document.getElementById('manual-nav');
  if (nav) nav.innerHTML = '<p class="manual-error" style="padding:12px">目次を読み込めませんでした。</p>';
  document.getElementById('doc-title').textContent = '読み込みエラー';
  document.getElementById('manual-doc').innerHTML = '<p class="manual-error">マニュアルを読み込めませんでした。時間をおいて再度お試しください。</p>';
});
