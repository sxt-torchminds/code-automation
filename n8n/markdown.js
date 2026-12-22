// ---- Markdown to HTML (source: n8n/markdown.js, tests: n8n/tests/test_markdown.js)
// The agent writes GitHub-style Markdown. One parser reads it; two styles render it: MD_PAGE for decision pages and
// emails (inline styles, as mail clients need), MD_DOC for documents (Google Docs and Word keep its tables and fonts).
// Supported: headings, paragraphs, nested lists, task lists, tables, fenced and indented code, quotes, rules, `code`,
// **bold**, *italic*, ~~struck~~ and links. Raw HTML is shown as text, never run; only http(s) and mailto become links.
// _underscore_ emphasis is left as it is, because names such as __init__.py and _compute_x are common in these texts.
const MD_FENCE = /^( {0,3})(`{3,}|~{3,})\s*([^`]*)$/;
const MD_HEADING = /^ {0,3}(#{1,6})(?:\s+(.*?))?(?:\s+#+)?\s*$/;
const MD_RULE = /^ {0,3}([-*_])(?:\s*\1){2,}\s*$/;
const MD_QUOTE = /^ {0,3}> ?/;
const MD_ITEM = /^( *)([-*+]|\d{1,9}[.)])( +)(\S.*)$/;
const MD_DELIMITER = /^ {0,3}\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;
const mdIndent = (line) => line.length - line.trimStart().length;
const mdNext = (lines, i) => { while (i < lines.length && !lines[i].trim()) i++; return i; };      // next line with text
const mdDedent = (line, n) => line.slice(Math.min(n, mdIndent(line)));

// The cells of a table row. A | inside `code` or written \| does not split; if that leaves too few cells, every
// unescaped | splits (a stray backtick must not swallow the row).
function mdCells(line, want) {
  const row = line.trim().replace(/^\|/, '').replace(/(^|[^\\])\|$/, '$1');
  const split = (keepCode) => {
    const cells = [];
    let cell = '';
    for (let i = 0; i < row.length; i++) {
      if (row[i] === '\\' && row[i + 1] === '|') { cell += '|'; i++; continue; }
      if (keepCode && row[i] === '`') {
        const ticks = /^`+/.exec(row.slice(i))[0], end = row.indexOf(ticks, i + ticks.length);
        if (end > 0) { cell += row.slice(i, end + ticks.length).replace(/\\\|/g, '|'); i = end + ticks.length - 1; continue; }
      }
      if (row[i] === '|') { cells.push(cell.trim()); cell = ''; } else cell += row[i];
    }
    return [...cells, cell.trim()];
  };
  const cells = split(true);
  return want && cells.length < want ? split(false) : cells;
}
const mdIsTable = (lines, i) => lines[i].includes('|') && i + 1 < lines.length && lines[i + 1].includes('-')
  && MD_DELIMITER.test(lines[i + 1]) && mdCells(lines[i]).length === mdCells(lines[i + 1]).length;
// Does this line start a new block, so that it ends the paragraph above it? (A numbered list only when it starts at 1.)
function mdStartsBlock(lines, i) {
  const item = MD_ITEM.exec(lines[i]);
  return MD_FENCE.test(lines[i]) || MD_HEADING.test(lines[i]) || MD_RULE.test(lines[i]) || MD_QUOTE.test(lines[i])
    || (item !== null && (!/\d/.test(item[2]) || parseInt(item[2], 10) === 1)) || mdIsTable(lines, i);
}

function mdParse(lines, depth = 0) {
  const blocks = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    let m;
    if (!line.trim()) { i++; continue; }
    if ((m = MD_FENCE.exec(line))) {
      const close = new RegExp(`^ {0,3}\\${m[2][0]}{${m[2].length},}\\s*$`), code = [];
      for (i++; i < lines.length && !close.test(lines[i]); i++) code.push(mdDedent(lines[i], m[1].length));
      i++;
      blocks.push({ type: 'code', text: code.join('\n') });
      continue;
    }
    if ((m = MD_HEADING.exec(line))) { blocks.push({ type: 'heading', level: m[1].length, text: m[2] ?? '' }); i++; continue; }
    if (MD_RULE.test(line)) { blocks.push({ type: 'rule' }); i++; continue; }
    if (mdIsTable(lines, i)) {
      const head = mdCells(line), rows = [];
      const align = mdCells(lines[i + 1]).map((c) => c.endsWith(':') ? (c.startsWith(':') ? 'center' : 'right') : 'left');
      for (i += 2; i < lines.length && lines[i].includes('|'); i++) {
        const cells = mdCells(lines[i], head.length);
        rows.push(head.map((_, k) => cells[k] ?? ''));
      }
      blocks.push({ type: 'table', head, align, rows });
      continue;
    }
    if (MD_QUOTE.test(line) && depth < 10) {
      const inner = [];
      for (; i < lines.length && MD_QUOTE.test(lines[i]); i++) inner.push(lines[i].replace(MD_QUOTE, ''));
      blocks.push({ type: 'quote', blocks: mdParse(inner, depth + 1) });
      continue;
    }
    if ((m = MD_ITEM.exec(line)) && depth < 10) {
      const base = m[1].length, ordered = /\d/.test(m[2]), kind = m[2].slice(-1);
      const list = { type: 'list', ordered, start: ordered ? parseInt(m[2], 10) : 1, items: [] };
      while (i < lines.length && (m = MD_ITEM.exec(lines[i])) && m[1].length < base + 2 && m[2].slice(-1) === kind && !MD_RULE.test(lines[i])) {
        const width = m[1].length + m[2].length + (m[3].length > 4 ? 1 : m[3].length);
        const inner = [m[4]];
        let fence = null;                                     // inside a code block, only its end counts
        for (i++; i < lines.length; i++) {
          const own = lines[i], text = mdDedent(own, width), indent = mdIndent(own);
          if (fence) { inner.push(text); if (fence.test(text)) fence = null; continue; }
          if (!own.trim()) {
            const next = mdNext(lines, i);
            if (next === lines.length || mdIndent(lines[next]) < base + 2) break;
            inner.push('');
            continue;
          }
          if (indent < base + 2 && (MD_ITEM.test(own) || !inner.at(-1).trim() || mdStartsBlock(lines, i))) break;
          const open = MD_FENCE.exec(text);
          if (open) fence = new RegExp(`^ {0,3}\\${open[2][0]}{${open[2].length},}\\s*$`);
          inner.push(text);
        }
        list.items.push(mdParse(inner, depth + 1));
        const next = mdNext(lines, i);                         // blank lines between items keep one list
        if (next < lines.length && MD_ITEM.test(lines[next])) i = next;
      }
      blocks.push(list);
      continue;
    }
    if (mdIndent(line) >= 4) {
      const code = [];
      for (; i < lines.length && (!lines[i].trim() || mdIndent(lines[i]) >= 4); i++) code.push(lines[i].slice(4));
      blocks.push({ type: 'code', text: code.join('\n').trimEnd() });
      continue;
    }
    const para = [line];
    for (i++; i < lines.length && lines[i].trim() && !mdStartsBlock(lines, i); i++) para.push(lines[i]);
    blocks.push({ type: 'para', text: para.map((l) => l.trimStart()).join('\n').trimEnd() });
  }
  return blocks;
}

// Text inside a block. Code and escaped characters are set aside first, so nothing inside them is read as Markdown.
function mdInline(text, S = MD_PAGE) {
  const kept = [], keep = (html) => `\u0000${kept.push(html) - 1}\u0000`;
  let s = String(text ?? '').replace(/\u0000/g, '')
    .replace(/\\([!-\/:-@\[-`{-~])|(?<!`)(`+)(?!`)([\s\S]*?[^`])\2(?!`)/g, (all, escaped, ticks, code) => escaped
      ? keep(esc(escaped))
      : keep(S.code(esc((/^ .*\S.* $/s.test(code) ? code.slice(1, -1) : code).replace(/\n/g, ' ')))));
  s = s.replace(/\[([^\[\]\n]+)\]\(((?:https?:\/\/|mailto:)[^\s()<>"]+)\)/g, (all, label, url) => label === url
    ? keep(S.link(esc(url), esc(url))) : `${label} (${keep(S.link(esc(url), esc(url)))})`);    // the address stays visible
  s = esc(s)
    .replace(/\*\*(?=\S)([\s\S]*?\S)\*\*/g, '<strong>$1</strong>')
    .replace(/(?<![*\w])\*(?=[^\s*])([^*]*?[^\s*])\*(?![*\w])/g, '<em>$1</em>')
    .replace(/~~(?=\S)([\s\S]*?\S)~~/g, '<s>$1</s>')
    .replace(/&lt;br ?\/?&gt;/gi, '<br>')
    .replace(/(?: {2,}|\\)\n/g, '<br>').replace(/\n/g, ' ');
  return s.replace(/\u0000(\d+)\u0000/g, (all, n) => kept[Number(n)]);
}

function mdRender(blocks, S, shift = 0) {
  return blocks.map((b, i) => {
    const last = i === blocks.length - 1;
    if (b.type === 'heading') return S.heading(Math.min(6, b.level + shift), mdInline(b.text, S), i === 0);
    if (b.type === 'para') return S.para(mdInline(b.text, S), last);
    if (b.type === 'code') return S.block(b.text, last);
    if (b.type === 'rule') return S.rule();
    if (b.type === 'quote') return S.quote(mdRender(b.blocks, S, shift), last);
    if (b.type === 'table') return S.table(b.head.map((c) => mdInline(c, S)), b.rows.map((r) => r.map((c) => mdInline(c, S))), b.align, last);
    return S.list(b.ordered, b.start, b.items.map((item) => {
      const task = item[0]?.type === 'para' && /^\[([ xX])\]\s+/.exec(item[0].text);
      const first = item[0]?.type === 'para'
        ? (task ? (task[1] === ' ' ? '☐ ' : '☑ ') : '') + mdInline(task ? item[0].text.slice(task[0].length) : item[0].text, S) : '';
      const rest = item[0]?.type === 'para' ? item.slice(1) : item;
      return first + (rest.length ? S.inside(mdRender(rest, S, shift)) : '');
    }), last);
  }).join('');
}

const mdGap = (last) => `margin:0 0 ${last ? 0 : 12}px`;
const MD_MONO = "font-family:Consolas,'Courier New',monospace";
const MD_PAGE = {
  code: (t) => `<code style="background:${C.bg};padding:1px 5px;border-radius:4px;${MD_MONO};font-size:13px;overflow-wrap:break-word">${t}</code>`,
  link: (url, label) => `<a href="${url}" rel="noopener noreferrer" style="color:${C.accent};overflow-wrap:anywhere">${label}</a>`,
  heading: (level, t, first) => `<div role="heading" aria-level="${level}" style="font-size:${[0, 18, 16, 15, 14, 14, 14][level]}px;font-weight:600;line-height:1.35;color:${C.ink};margin:${first ? 0 : 20}px 0 8px">${t}</div>`,
  para: (t, last) => `<p style="${mdGap(last)}">${t}</p>`,
  block: (t, last) => `<pre style="${mdGap(last)};padding:12px 14px;background:${C.bg};border:1px solid ${C.line};border-radius:8px;color:${C.ink};${MD_MONO};font-size:13px;line-height:1.5;white-space:pre-wrap;overflow-wrap:anywhere">${esc(t)}</pre>`,
  rule: () => `<hr style="border:0;border-top:1px solid ${C.line};margin:16px 0">`,
  quote: (t, last) => `<blockquote style="${mdGap(last)};padding:2px 0 2px 14px;border-left:3px solid ${C.line};color:${C.muted}">${t}</blockquote>`,
  list: (ordered, start, items, last) => `<${ordered ? `ol${start === 1 ? '' : ` start="${start}"`}` : 'ul'} style="${mdGap(last)};padding-left:24px">`
    + items.map((t, i) => `<li style="margin:0 0 ${i === items.length - 1 ? 0 : 6}px">${t}</li>`).join('') + `</${ordered ? 'ol' : 'ul'}>`,
  inside: (t) => `<div style="margin:6px 0 0">${t}</div>`,
  table: (head, rows, align, last) => `<div style="overflow-x:auto;${mdGap(last)}"><table cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;font-size:14px;border:1px solid ${C.line}">`
    + `<thead><tr>${head.map((t, k) => `<th scope="col" style="text-align:${align[k]};padding:8px 10px;background:${C.bg};color:#374151;font-weight:600;border:1px solid ${C.line};vertical-align:top">${t}</th>`).join('')}</tr></thead>`
    + `<tbody>${rows.map((r) => `<tr>${r.map((t, k) => `<td style="text-align:${align[k]};padding:8px 10px;border:1px solid ${C.line};vertical-align:top;color:${C.ink}">${t}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`,
};
// Google Docs and Word drop <pre> styling, so a code block is a shaded one-cell table with its spaces and line ends kept.
const MD_DOC = {
  code: (t) => `<code><span style="${MD_MONO};font-size:10pt">${t}</span></code>`,      // Google Docs reads the font from the span
  link: (url, label) => `<a href="${url}">${label}</a>`,
  heading: (level, t) => `<h${level}>${t}</h${level}>`,
  para: (t) => `<p>${t}</p>`,
  block: (t) => `<table style="border-collapse:collapse;width:100%;margin:6px 0 12px"><tr><td style="background-color:#f3f4f6;border:1px solid #e5e7eb;padding:8px 10px">`
    + `<span style="${MD_MONO};font-size:9pt">${esc(t).split('\n').map((l) => l.replace(/^ +| {2,}/g, (x) => '&nbsp;'.repeat(x.length))).join('<br>')}</span></td></tr></table>`,
  rule: () => '<hr>',
  quote: (t) => `<blockquote>${t}</blockquote>`,
  list: (ordered, start, items) => `<${ordered ? `ol${start === 1 ? '' : ` start="${start}"`}` : 'ul'}>${items.map((t) => `<li>${t}</li>`).join('')}</${ordered ? 'ol' : 'ul'}>`,
  inside: (t) => t,
  table: (head, rows, align) => `<table style="border-collapse:collapse;width:100%;font-size:10pt;margin:6px 0 12px">`
    + `<tr>${head.map((t, k) => `<th style="text-align:${align[k]};background-color:#f3f4f6;border:1px solid #d1d5db;padding:5px 8px;vertical-align:top"><b>${t}</b></th>`).join('')}</tr>`
    + rows.map((r) => `<tr>${r.map((t, k) => `<td style="text-align:${align[k]};border:1px solid #d1d5db;padding:5px 8px;vertical-align:top">${t}</td>`).join('')}</tr>`).join('') + '</table>',
};
const mdLines = (text) => String(text ?? '').replace(/\r\n?/g, '\n').replace(/\t/g, '    ').split('\n');
// For pages and emails.
const md = (text) => mdRender(mdParse(mdLines(text)), MD_PAGE);
// For documents. shift: how many levels the text's own # headings move down (the document has its own titles).
const docMd = (text, shift = 1) => mdRender(mdParse(mdLines(text)), MD_DOC, shift);
