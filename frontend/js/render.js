/**
 * Markdown + KaTeX rendering pipeline.
 * Sets window.ICS.render global.
 *
 * Depends on CDN globals: marked, DOMPurify, renderMathInElement
 *
 * Pipeline: stash formulas → marked → restore formulas → DOMPurify → KaTeX
 * We stash formula delimiters before marked.parse() because characters like
 * * and _ inside $...$ LaTeX (e.g. D^*, P_n, \sum_{i=1}) would otherwise
 * be treated as markdown emphasis and break the formula structure.
 */

window.ICS = window.ICS || {};

var _FORMULA_PLACEHOLDER_PREFIX = "";
var _FORMULA_PLACEHOLDER_SUFFIX = "";

/** Replace $...$ and $$...$$ with placeholders so marked won't touch them. */
function _stashFormulas(mdText) {
  var formulas = [];
  // Normalize malformed LaTeX delimiters (e.g. "\(a\[...\]") first, so raw
  // TeX punctuation never leaks through to KaTeX / the rendered page.
  if (window.ICS.mathfix && window.ICS.mathfix.normalize) {
    try { mdText = window.ICS.mathfix.normalize(mdText); } catch (e) { /* keep original */ }
  }
  function stash(replacement) {
    var key = _FORMULA_PLACEHOLDER_PREFIX + formulas.length + _FORMULA_PLACEHOLDER_SUFFIX;
    formulas.push(replacement);
    return key;
  }

  var text = mdText;

  // 1. Stash existing \(...\) and \[...\] (already-LaTeX, protect from double-processing)
  text = text.replace(/(\\\([\s\S]*?\\\))|(\\\[[\s\S]*?\\\])/g, function (m) {
    return stash(m);
  });

  // 2. Stash $$...$$ (must run before $ → to avoid consuming individual $ chars of $$)
  text = text.replace(/\$\$([\s\S]*?)\$\$/g, function (_, f) {
    return stash("\\[" + f + "\\]");
  });

  // 3. Stash $...$ (inline math — non-greedy to pair nearest closing $)
  text = text.replace(/\$([\s\S]+?)\$/g, function (_, f) {
    return stash("\\(" + f + "\\)");
  });

  return { text: text, formulas: formulas };
}

/** Escape TeX for insertion into HTML so "<" (e.g. $a<b$) is not parsed as a tag. */
function _escapeFormulaHtml(tex) {
  return String(tex)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

/** Restore stashed formulas in the HTML output after marked.parse(). */
function _restoreFormulas(html, formulas) {
  for (var i = 0; i < formulas.length; i++) {
    html = html.split(_FORMULA_PLACEHOLDER_PREFIX + i + _FORMULA_PLACEHOLDER_SUFFIX)
      .join(_escapeFormulaHtml(formulas[i]));
  }
  return html;
}

function _renderMarkdown(mdText, parser = marked) {
  if (!mdText) return "";
  var stashed = _stashFormulas(mdText);
  var rawHtml = parser.parse(stashed.text, { breaks: true });
  var restored = _restoreFormulas(rawHtml, stashed.formulas);
  return DOMPurify.sanitize(restored);
}

const _citationSyntax = {
  name: "lectureCitation",
  level: "inline",
  start(src) { return src.indexOf("[[cite:"); },
  tokenizer(src) {
    const match = /^\[\[cite:([^\s[\]]+?):(summary|transcript|ocr)\]\]/.exec(src);
    if (match) return { type: "lectureCitation", raw: match[0], id: match[1], mode: match[2] };
  },
};

let _citationReader;

function _citationNumber(numbers, key) {
  if (!numbers.has(key)) numbers.set(key, numbers.size + 1);
  return numbers.get(key);
}

function _indexCitations(text, numbers) {
  if (!text.includes("[[cite:")) return;
  _citationReader ??= new marked.Marked({ extensions: [_citationSyntax] });
  _citationReader.walkTokens(_citationReader.lexer(_stashFormulas(text).text), token => {
    if (token.type === _citationSyntax.name) _citationNumber(numbers, JSON.stringify([token.id, token.mode]));
  });
}

function _renderAnswer(text, findSource, numbers) {
  if (!text.includes("[[cite:")) return _renderMarkdown(text);
  const visibleNumbers = new Map(numbers);
  const rendered = new Map();
  const parser = new marked.Marked({ extensions: [{
    ..._citationSyntax,
    renderer({ id, mode }) {
      const key = JSON.stringify([id, mode]);
      if (rendered.has(key)) return rendered.get(key);
      const number = _citationNumber(visibleNumbers, key);
      const source = findSource(id);
      const mark = document.createElement(source ? "button" : "span");
      mark.className = "agent-citation";
      mark.textContent = number <= 20 ? String.fromCodePoint(0x245f + number) : "(" + number + ")";
      if (source) {
        mark.type = "button";
        mark.dataset.lectureId = id;
        mark.dataset.mode = mode;
        mark.title = [source.course_title, source.teacher || "教师未标注", source.lecture_title].join(" · ");
        mark.setAttribute("aria-label", "引用 " + number + "：" + mark.title);
      } else {
        mark.title = "本地资料中找不到该课次";
      }
      const html = mark.outerHTML;
      rendered.set(key, html);
      return html;
    },
  }] });
  return _renderMarkdown(text, parser);
}

function _activateKaTeX(element) {
  if (typeof renderMathInElement !== "function") return;
  renderMathInElement(element, {
    delimiters: [
      { left: "$$", right: "$$", display: true },
      { left: "\\[", right: "\\]", display: true },
      { left: "\\(", right: "\\)", display: false },
      // NOTE: $...$ intentionally omitted from KaTeX — converted to \(...\) in _stashFormulas
    ],
    throwOnError: false,
  });
}

function _plainSnippet(mdText, maxLen) {
  maxLen = maxLen || 100;
  if (!mdText) return "";
  var text = mdText
    .replace(/\$\$.+?\$\$/gs, "...")
    .replace(/\\\[.+?\\\]/gs, "...")
    .replace(/\$[^$]+?\$/g, "...")
    .replace(/\\\(.+?\\\)/g, "...")
    .replace(/#{1,6}\s+/g, "")
    .replace(/\*{1,3}(.+?)\*{1,3}/g, "$1")
    .replace(/`{1,3}[^`]*`{1,3}/g, "")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/[|:\-]+/g, " ")
    .replace(/\n+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  return text.length > maxLen ? text.slice(0, maxLen) + "..." : text;
}

/* ── Browser print / "Save as PDF" ─────────────────────────────────────
   Renders Markdown + LaTeX (via the already-loaded KaTeX in the main page)
   into standalone HTML, then prints a hidden same-origin iframe.  The
   browser's print dialog lets the user choose "Save as PDF"; document.title
   is used as the default filename. */

function _escapePrintHtml(value) {
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

var _PRINT_CSS = `
@page { size: A4; margin: 14mm 12mm; }
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; }
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei",
               "PingFang SC", "Noto Sans CJK SC", "Helvetica Neue", Arial, sans-serif;
  font-size: 11.5pt;
  line-height: 1.7;
  color: #1a1a1a;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
}
h1 { font-size: 20pt; margin: 0 0 6pt; color: #1f2937; }
h2 {
  font-size: 16pt;
  margin: 18pt 0 8pt;
  padding-bottom: 4pt;
  border-bottom: 1.5pt solid #3498db;
  color: #2c3e50;
  break-after: avoid;
}
h3 { font-size: 13.5pt; margin: 16pt 0 6pt; color: #2c3e50; break-after: avoid; }
h4 { font-size: 12pt; margin: 12pt 0 4pt; color: #34495e; break-after: avoid; }
h5, h6 { font-size: 11.5pt; margin: 10pt 0 4pt; color: #34495e; break-after: avoid; }
h2 small, h3 small { color: #7f8c8d; font-weight: normal; font-size: 0.72em; }
p { margin: 5pt 0; orphans: 2; widows: 2; }
ul, ol { padding-left: 20pt; margin: 5pt 0; }
li { margin-bottom: 2pt; }
strong { color: #b02a1f; }
a { color: #2563eb; text-decoration: none; }
table {
  border-collapse: collapse;
  width: 100%;
  margin: 8pt 0;
  font-size: 10.5pt;
}
th, td {
  border: 0.6pt solid #bbb;
  padding: 4pt 6pt;
  text-align: left;
  vertical-align: top;
}
th { background: #f3f4f6; font-weight: 600; }
tr { break-inside: avoid; page-break-inside: avoid; }
thead { display: table-header-group; }
blockquote {
  margin: 8pt 0;
  padding: 4pt 10pt;
  border-left: 3pt solid #3498db;
  background: #f8f9fa;
  color: #444;
}
pre {
  background: #f6f6f6;
  border: 0.6pt solid #ddd;
  border-radius: 3pt;
  padding: 8pt;
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 9.5pt;
}
code { font-family: Consolas, "SFMono-Regular", Menlo, monospace; font-size: 0.92em; }
p code, li code { background: #f0f0f0; padding: 1px 4px; border-radius: 2px; }
hr { border: none; border-top: 0.6pt solid #ddd; margin: 14pt 0; }
img { max-width: 100%; }
.katex-display { margin: 8pt 0; overflow: visible; break-inside: avoid; }
.katex { font-size: 1.05em; }
.meta { color: #666; font-size: 10pt; margin-bottom: 10pt; }
.section + .section { break-before: page; page-break-before: always; }
`;

var _KATEX_CSS_URL = "https://cdn.jsdelivr.net/npm/katex@0.16.21/dist/katex.min.css";

function _renderForPrint(mdText) {
  // Render Markdown → sanitized HTML, then run KaTeX on a detached/offscreen
  // container in this page so the returned fragment already contains the
  // rendered math markup (no async script loading needed in the print frame).
  var box = document.createElement("div");
  box.style.position = "fixed";
  box.style.left = "-10000px";
  box.style.top = "0";
  box.style.width = "800px";
  box.setAttribute("aria-hidden", "true");
  document.body.appendChild(box);
  try {
    box.innerHTML = _renderMarkdown(mdText || "");
    _activateKaTeX(box);
    return box.innerHTML;
  } finally {
    box.remove();
  }
}

function _printDocument(title, bodyHtml) {
  var old = document.getElementById("ics-print-frame");
  if (old) old.remove();

  var iframe = document.createElement("iframe");
  iframe.id = "ics-print-frame";
  iframe.setAttribute("aria-hidden", "true");
  iframe.tabIndex = -1;
  iframe.style.cssText =
    "position:fixed;right:0;bottom:0;width:0;height:0;border:0;";

  var doc = '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
    + '<title>' + _escapePrintHtml(title || "print") + '</title>'
    + '<link rel="stylesheet" href="' + _KATEX_CSS_URL + '">'
    + '<style>' + _PRINT_CSS + '</style>'
    + '</head><body>' + (bodyHtml || "") + '</body></html>';

  iframe.onload = function () {
    var win;
    try { win = iframe.contentWindow; } catch (e) { win = null; }
    if (!win) return;

    var printNow = function () {
      try {
        win.focus();
        win.print();
      } catch (e) { /* ignore */ }
    };
    var cleanup = function () {
      setTimeout(function () {
        if (iframe.parentNode) iframe.parentNode.removeChild(iframe);
      }, 1000);
    };
    try { win.onafterprint = cleanup; } catch (e) { /* ignore */ }

    var fontsReady = win.document && win.document.fonts && win.document.fonts.ready
      ? win.document.fonts.ready
      : Promise.resolve();
    var timeout = new Promise(function (resolve) { setTimeout(resolve, 1500); });
    Promise.race([fontsReady, timeout]).then(function () {
      setTimeout(printNow, 50);
    });
  };

  iframe.srcdoc = doc;
  document.body.appendChild(iframe);
}

window.ICS.render = {
  renderMarkdown: _renderMarkdown,
  renderAnswer: _renderAnswer,
  indexCitations: _indexCitations,
  activateKaTeX: _activateKaTeX,
  plainSnippet: _plainSnippet,
  renderForPrint: _renderForPrint,
  printDocument: _printDocument,
  escapeHtml: _escapePrintHtml,
};
