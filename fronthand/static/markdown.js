/* ==========================================================================
   Minimal, dependency-free, XSS-safe Markdown renderer.
   Exposes window.renderMarkdown(src) -> HTML string.
   Supports: headings, paragraphs, bold/italic/del, inline code, fenced code,
   links (http/https/mailto only), blockquotes, hr, tables, nested lists,
   task list checkboxes (- [ ] / - [x]).
   ========================================================================== */
(function (global) {
  'use strict';

  function escapeHtml(value) {
    return String(value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function renderInline(text) {
    const codes = [];
    let s = escapeHtml(text);
    // Inline code first so markdown inside it is left untouched.
    s = s.replace(/`([^`\n]+)`/g, function (_m, code) {
      codes.push(code);
      return '\u0000C' + (codes.length - 1) + '\u0000';
    });
    // Links: only http(s) and mailto are allowed.
    s = s.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, function (m, label, url) {
      const decoded = url.replace(/&amp;/g, '&');
      if (!/^(https?:\/\/|mailto:)/i.test(decoded)) {
        return label;
      }
      return '<a href="' + url + '" target="_blank" rel="noopener noreferrer">' + label + '</a>';
    });
    s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/__([^_\n]+)__/g, '<strong>$1</strong>');
    s = s.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
    s = s.replace(/(^|[^*])\*([^*\s][^*\n]*?)\*(?!\*)/g, '$1<em>$2</em>');
    s = s.replace(/(^|[^\w])_([^_\s][^_\n]*?)_(?!\w)/g, '$1<em>$2</em>');
    s = s.replace(/\u0000C(\d+)\u0000/g, function (_m, idx) {
      return '<code>' + codes[Number(idx)] + '</code>';
    });
    return s;
  }

  const RE_FENCE = /^\s*```([^\s`]*)\s*$/;
  const RE_HEADING = /^\s*(#{1,6})\s+(.*?)\s*#*\s*$/;
  const RE_HR = /^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/;
  const RE_TABLE_SEP = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/;
  const RE_UL = /^(\s*)[-*+•]\s+(.*)$/;
  const RE_OL = /^(\s*)(\d+)[.)、]\s+(.*)$/;

  function splitTableRow(line) {
    let s = line.trim();
    if (s.charAt(0) === '|') s = s.slice(1);
    if (s.charAt(s.length - 1) === '|') s = s.slice(0, -1);
    return s.split('|').map(function (c) { return c.trim(); });
  }

  function parseAlignments(sepLine) {
    return splitTableRow(sepLine).map(function (cell) {
      const left = cell.charAt(0) === ':';
      const right = cell.charAt(cell.length - 1) === ':';
      if (left && right) return 'center';
      if (right) return 'right';
      return 'left';
    });
  }

  function renderTable(headerLine, sepLine, rowLines) {
    const headers = splitTableRow(headerLine);
    const aligns = parseAlignments(sepLine);
    let html = '<div class="table-wrap"><table><thead><tr>';
    headers.forEach(function (cell, idx) {
      const align = aligns[idx] || 'left';
      html += '<th style="text-align:' + align + '">' + renderInline(cell) + '</th>';
    });
    html += '</tr></thead><tbody>';
    rowLines.forEach(function (row) {
      const cells = splitTableRow(row);
      html += '<tr>';
      for (let i = 0; i < headers.length; i += 1) {
        const align = aligns[i] || 'left';
        html += '<td style="text-align:' + align + '">' + renderInline(cells[i] || '') + '</td>';
      }
      html += '</tr>';
    });
    html += '</tbody></table></div>';
    return html;
  }

  function renderListNodes(nodes) {
    let html = '';
    let i = 0;
    while (i < nodes.length) {
      const ordered = nodes[i].ordered;
      const start = ordered ? nodes[i].start : 1;
      let j = i;
      while (j < nodes.length && nodes[j].ordered === ordered) j += 1;
      const tag = ordered ? 'ol' : 'ul';
      const startAttr = ordered && start !== 1 ? ' start="' + start + '"' : '';
      html += '<' + tag + startAttr + '>';
      for (let k = i; k < j; k += 1) {
        const item = nodes[k];
        const inner = renderInline(item.text);
        if (item.task) {
          const box = item.checked ? '☑' : '☐';
          html += '<li class="task-item"><span class="task-box">' + box + '</span>' + inner;
        } else {
          html += '<li>' + inner;
        }
        if (item.children.length) {
          html += renderListNodes(item.children);
        }
        html += '</li>';
      }
      html += '</' + tag + '>';
      i = j;
    }
    return html;
  }

  function buildListTree(items) {
    const root = { indent: -1, children: [] };
    const stack = [root];
    for (let idx = 0; idx < items.length; idx += 1) {
      const it = items[idx];
      while (stack.length > 1 && it.indent <= stack[stack.length - 1].indent) {
        stack.pop();
      }
      const node = {
        indent: it.indent,
        ordered: it.ordered,
        start: it.start,
        text: it.text,
        task: it.task,
        checked: it.checked,
        children: [],
      };
      stack[stack.length - 1].children.push(node);
      stack.push(node);
    }
    return root.children;
  }

  function parseListLine(line) {
    let m = RE_UL.exec(line);
    if (m) {
      let text = m[2];
      let task = false;
      let checked = false;
      const tm = /^\[([ xX])\]\s+(.*)$/.exec(text);
      if (tm) {
        task = true;
        checked = tm[1].toLowerCase() === 'x';
        text = tm[2];
      }
      return { indent: m[1].replace(/\t/g, '    ').length, ordered: false, start: 1, text: text, task: task, checked: checked };
    }
    m = RE_OL.exec(line);
    if (m) {
      return { indent: m[1].replace(/\t/g, '    ').length, ordered: true, start: parseInt(m[2], 10) || 1, text: m[3], task: false, checked: false };
    }
    return null;
  }

  function renderMarkdown(src) {
    if (src === null || src === undefined) return '';
    const text = String(src).replace(/\r\n?/g, '\n');

    // 1) Extract fenced code blocks (unclosed fence extends to EOF, which
    //    keeps partial streaming output readable).
    const lines = text.split('\n');
    const blocks = [];
    const work = [];
    let inFence = false;
    let fenceLang = '';
    let fenceLines = [];
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];
      const fm = RE_FENCE.exec(line);
      if (!inFence) {
        if (fm) {
          inFence = true;
          fenceLang = fm[1] || '';
          fenceLines = [];
        } else {
          work.push(line);
        }
      } else if (fm) {
        const langHtml = fenceLang ? '<span class="code-lang">' + escapeHtml(fenceLang) + '</span>' : '';
        blocks.push('<pre>' + langHtml + '<code>' + escapeHtml(fenceLines.join('\n')) + '</code></pre>');
        work.push('\u0000B' + (blocks.length - 1) + '\u0000');
        inFence = false;
      } else {
        fenceLines.push(line);
      }
    }
    if (inFence) {
      const langHtml = fenceLang ? '<span class="code-lang">' + escapeHtml(fenceLang) + '</span>' : '';
      blocks.push('<pre>' + langHtml + '<code>' + escapeHtml(fenceLines.join('\n')) + '</code></pre>');
      work.push('\u0000B' + (blocks.length - 1) + '\u0000');
    }

    // 2) Block-level parsing.
    const out = [];
    let para = [];
    let listItems = [];

    function flushPara() {
      if (para.length) {
        out.push('<p>' + para.map(renderInline).join('<br>') + '</p>');
        para = [];
      }
    }
    function flushList() {
      if (listItems.length) {
        out.push(renderListNodes(buildListTree(listItems)));
        listItems = [];
      }
    }
    function flushAll() {
      flushPara();
      flushList();
    }

    let i = 0;
    while (i < work.length) {
      const line = work[i];
      const trimmed = line.trim();

      if (!trimmed) {
        flushAll();
        i += 1;
        continue;
      }

      const placeholder = /^\u0000B(\d+)\u0000$/.exec(trimmed);
      if (placeholder) {
        flushAll();
        out.push(blocks[Number(placeholder[1])]);
        i += 1;
        continue;
      }

      const hm = RE_HEADING.exec(line);
      if (hm) {
        flushAll();
        const level = hm[1].length;
        out.push('<h' + level + '>' + renderInline(hm[2]) + '</h' + level + '>');
        i += 1;
        continue;
      }

      if (RE_HR.test(line)) {
        flushAll();
        out.push('<hr>');
        i += 1;
        continue;
      }

      if (/^\s*>/.test(line)) {
        flushAll();
        const quoteLines = [];
        while (i < work.length && /^\s*>/.test(work[i])) {
          quoteLines.push(work[i].replace(/^\s*>\s?/, ''));
          i += 1;
        }
        out.push('<blockquote>' + renderMarkdown(quoteLines.join('\n')) + '</blockquote>');
        continue;
      }

      if (trimmed.charAt(0) === '|' && i + 1 < work.length && RE_TABLE_SEP.test(work[i + 1])) {
        flushAll();
        const headerLine = work[i];
        const sepLine = work[i + 1];
        const rows = [];
        i += 2;
        while (i < work.length && work[i].trim().charAt(0) === '|') {
          rows.push(work[i]);
          i += 1;
        }
        out.push(renderTable(headerLine, sepLine, rows));
        continue;
      }

      const listItem = parseListLine(line);
      if (listItem) {
        flushPara();
        listItems.push(listItem);
        i += 1;
        continue;
      }

      // Continuation line inside a list item (indented, e.g. wrapped text).
      if (listItems.length && /^\s{2,}\S/.test(line) && !parseListLine(line)) {
        listItems[listItems.length - 1].text += ' ' + trimmed;
        i += 1;
        continue;
      }

      flushList();
      para.push(trimmed);
      i += 1;
    }
    flushAll();
    return out.join('\n');
  }

  global.renderMarkdown = renderMarkdown;
  global.escapeHtml = escapeHtml;
})(window);
