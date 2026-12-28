/**
 * Deterministic LaTeX delimiter normalization (frontend mirror of
 * src/ai/content_fix.py::normalize_math_delimiters).
 *
 * Runs before formula stashing in render.js so generated or already-stored
 * notes never show raw "\(a\[..." punctuation:
 *   \(...\) -> $...$ ; \[...\] -> $$...$$
 * plus repair of dangling/unmatched delimiters.  Code fences and inline code
 * are left untouched, and the function is idempotent.
 *
 * Sets window.ICS.mathfix.normalize.
 */
(function () {
  "use strict";

  window.ICS = window.ICS || {};

  var FENCE_RE = /^[ \t]*(`{3,}|~{3,})/;
  var CJK_RE = /[\u3400-\u9fff\uf900-\ufaff]/;
  var MATH_HINT_RE = /[A-Za-z\\^_=+\-*/<>{}|~]/;

  function looksLikeInlineMath(raw) {
    if (!raw.trim()) return false;
    if (CJK_RE.test(raw) && !MATH_HINT_RE.test(raw)) return false;
    return true;
  }

  function normalizeRegion(s) {
    var out = [];
    var afterDisplay = false;
    var n = s.length;
    var i = 0;

    function last() { return out.length ? out[out.length - 1] : ""; }
    function emitText(piece) {
      if (!piece) return;
      if (afterDisplay && piece.charAt(0) !== "\n") out.push("\n\n");
      afterDisplay = false;
      out.push(piece);
    }
    function emitInline(body) {
      if (afterDisplay) { out.push("\n\n"); afterDisplay = false; }
      if (out.length && /\$$/.test(last())) out.push(" ");
      out.push("$" + body + "$");
    }
    function emitDisplay(body) {
      if (out.length && !/\n$/.test(last())) out.push("\n\n");
      out.push("$$" + body + "$$");
      afterDisplay = true;
    }

    while (i < n) {
      var c = s.charAt(i);

      if (c === "\\" && i + 1 < n) {
        var nxt = s.charAt(i + 1);
        var prevSlash = i > 0 && s.charAt(i - 1) === "\\";
        if (!prevSlash && (nxt === "(" || nxt === "[")) {
          var isDisplay = nxt === "[";
          var closing = isDisplay ? "\\]" : "\\)";
          var j = i + 2;
          var found = -1;
          var conflict = -1;
          while (j < n - 1) {
            if (s.charAt(j) === "\\" && (j === 0 || s.charAt(j - 1) !== "\\")) {
              var pair = s.substr(j, 2);
              if (pair === closing) { found = j; break; }
              if (pair === "\\(" || pair === "\\[") { conflict = j; break; }
            }
            if (!isDisplay && s.charAt(j) === "\n") { conflict = j; break; }
            j++;
          }
          if (found !== -1) {
            var body = s.slice(i + 2, found).trim();
            if (body) {
              if (isDisplay) emitDisplay(body); else emitInline(body);
            }
            i = found + 2;
            continue;
          }
          if (conflict !== -1) {
            emitText(s.slice(i + 2, conflict));
            i = conflict;
            continue;
          }
          emitText(s.slice(i + 2));
          i = n;
          continue;
        }
        if (!prevSlash && (nxt === ")" || nxt === "]")) { i += 2; continue; }
        emitText(s.substr(i, 2));
        i += 2;
        continue;
      }

      if (c === "$") {
        var prevSlash2 = i > 0 && s.charAt(i - 1) === "\\";
        if (prevSlash2) { emitText(c); i++; continue; }
        if (s.substr(i, 2) === "$$") {
          var j2 = s.indexOf("$$", i + 2);
          while (j2 !== -1 && j2 > 0 && s.charAt(j2 - 1) === "\\") {
            j2 = s.indexOf("$$", j2 + 1);
          }
          if (j2 === -1) { i += 2; continue; }
          var body2 = s.slice(i + 2, j2).trim();
          if (body2) emitDisplay(body2);
          i = j2 + 2;
          continue;
        }
        var k = i + 1;
        var close = -1;
        while (k < n) {
          var ck = s.charAt(k);
          if (ck === "\n") break;
          if (ck === "$" && s.charAt(k - 1) !== "\\") {
            if (s.substr(k, 2) === "$$") break;
            close = k;
            break;
          }
          if (ck === "\\" && k + 1 < n
              && (s.charAt(k + 1) === "(" || s.charAt(k + 1) === "[")
              && s.charAt(k - 1) !== "\\") break;
          k++;
        }
        if (close !== -1) {
          var rawBody = s.slice(i + 1, close);
          var body3 = rawBody.trim();
          if (body3 && looksLikeInlineMath(rawBody)) {
            emitInline(body3);
            i = close + 1;
            continue;
          }
          if (!body3) { i = close + 1; continue; }
          emitText("\\$");
          i += 1;
          continue;
        }
        emitText("\\$");
        i += 1;
        continue;
      }

      emitText(c);
      i++;
    }
    return out.join("");
  }

  function splitInlineCode(text) {
    var parts = [];
    var pos = 0;
    var i = 0;
    var n = text.length;
    while (i < n) {
      if (text.charAt(i) === "`") {
        var run = 1;
        while (i + run < n && text.charAt(i + run) === "`") run++;
        var ticks = text.substr(i, run);
        var close = text.indexOf(ticks, i + run);
        while (close !== -1) {
          var before = close > 0 ? text.charAt(close - 1) : "";
          var after = close + run < n ? text.charAt(close + run) : "";
          if (before !== "`" && after !== "`") break;
          close = text.indexOf(ticks, close + 1);
        }
        if (close !== -1 && text.slice(i + run, close).indexOf("\n") === -1) {
          if (i > pos) parts.push({ code: false, text: text.slice(pos, i) });
          parts.push({ code: true, text: text.slice(i, close + run) });
          pos = close + run;
          i = pos;
          continue;
        }
        i += run;
        continue;
      }
      i++;
    }
    if (pos < n) parts.push({ code: false, text: text.slice(pos) });
    return parts;
  }

  function normalize(text) {
    if (!text) return text;
    var lines = String(text).match(/[^\n]*\n|[^\n]+$/g) || [];
    var out = [];
    var buf = "";
    var i = 0;
    function flushBuf() {
      if (!buf) return;
      var parts = splitInlineCode(buf);
      for (var p = 0; p < parts.length; p++) {
        out.push(parts[p].code ? parts[p].text : normalizeRegion(parts[p].text));
      }
      buf = "";
    }
    while (i < lines.length) {
      var line = lines[i];
      var m = FENCE_RE.exec(line);
      if (m) {
        flushBuf();
        var marker = m[1];
        out.push(line);
        i++;
        while (i < lines.length) {
          out.push(lines[i]);
          if (lines[i].replace(/^[ \t]+/, "").indexOf(marker) === 0) {
            i++;
            break;
          }
          i++;
        }
      } else {
        buf += line;
        i++;
      }
    }
    flushBuf();
    return out.join("");
  }

  window.ICS.mathfix = { normalize: normalize };
})();
