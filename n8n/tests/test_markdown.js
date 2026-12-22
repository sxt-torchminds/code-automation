// Tests of the Markdown renderer (n8n/markdown.js): the same code the workflows run, without n8n.
//
//     node n8n/tests/test_markdown.js [file.md ...]     (files: also render these, and report anything left as raw text)
const fs = require('fs'), path = require('path');
const { test } = require('node:test');
const assert = require('node:assert');

const source = fs.readFileSync(path.join(__dirname, '..', 'markdown.js'), 'utf8');
const lib = new Function(`
  const C = { ink: '#111827', muted: '#6b7280', line: '#e5e7eb', bg: '#f3f4f6', accent: '#1d4ed8' };
  const esc = (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  ${source}
  return { md, docMd, mdParse, mdLines };`)();
const bare = (html) => html.replace(/<(\/?[a-z0-9]+)(?: (start="\d+"|href="[^"]*"))?[^>]*>/g, (all, tag, attr) => `<${tag}${attr ? ' ' + attr : ''}>`);
const page = (text) => bare(lib.md(text));
const doc = (text) => bare(lib.docMd(text));

test('tables: header, cells, alignment, inline styles in cells', () => {
  const html = lib.md('New fields:\n| Field | Type |\n|:---|---:|\n| `x_code` | **Char** |\n| b | |');
  assert.match(html, /<th scope="col" style="text-align:left[^>]*>Field<\/th><th scope="col" style="text-align:right/);
  assert.equal(page('| a | b |\n|---|---|\n| 1 | 2 |'),
    '<div><table><thead><tr><th><a></th><th>b</th></tr></thead><tbody><tr><td>1</td><td>2</td></tr></tbody></table></div>'.replace('<a>', 'a'));
  assert.match(bare(html), /<p>New fields:<\/p>.*<td><code>x_code<\/code><\/td><td><strong>Char<\/strong><\/td>.*<td>b<\/td><td><\/td>/);
});
test('tables: a pipe in code or escaped does not split a cell; short and long rows fit the header', () => {
  assert.match(page('| a | b |\n|---|---|\n| `x|y` | p \\| q |'), /<td><code>x\|y<\/code><\/td><td>p \| q<\/td>/);
  assert.match(page('| a | b |\n|---|---|\n| one |\n| 1 | 2 | 3 |'), /<td>one<\/td><td><\/td><\/tr><tr><td>1<\/td><td>2<\/td><\/tr>/);
  assert.match(page('| a | b |\n|---|---|\n| 5` | 6` |'), /<td>5`<\/td><td>6`<\/td>/);
  assert.match(page('| a |\n|---|\n| one<br>two |'), /one<br>two/);
});
test('a line with a pipe that is no table stays text', () => {
  assert.equal(page('a | b\nand more'), '<p>a | b and more</p>');
  assert.equal(page('| a | b |\n|---|\n'), '<p>| a | b | |---|</p>');
});
test('code blocks keep every space, line end and Markdown sign', () => {
  const html = lib.md('Files:\n```python\ndef f(a):\n    return a * 2  # **no**\n\n| x |\n```\nAfter');
  assert.match(html, /<pre[^>]*>def f\(a\):\n    return a \* 2  # \*\*no\*\*\n\n\| x \|<\/pre><p/);
  assert.match(lib.docMd('```\nx\n    y\n```'), /x<br>&nbsp;&nbsp;&nbsp;&nbsp;y/);
  assert.match(page('~~~\n```\n~~~'), /<pre>```<\/pre>/);
  assert.match(page('```\nnever closed\n# x'), /<pre>never closed\n# x<\/pre>/);
});
test('lists: nested, numbered from a start, continued lines, code inside an item', () => {
  assert.equal(page('- a\n  - b\n  - c\n- d'), '<ul><li>a<div><ul><li>b</li><li>c</li></ul></div></li><li>d</li></ul>');
  assert.equal(page('1. a\n  - b\n2. c'), '<ol><li>a<div><ul><li>b</li></ul></div></li><li>c</li></ol>');
  assert.equal(page('3. a\n\n4. b'), '<ol start="3"><li>a</li><li>b</li></ol>');
  assert.equal(page('- a\n  goes on\n- b'), '<ul><li>a goes on</li><li>b</li></ul>');
  assert.equal(page('1. run\n   ```\n   x\n     y\n   ```\n2. next'), '<ol><li>run<div><pre>x\n  y</pre></div></li><li>next</li></ol>');
  assert.equal(page('- a\n\nText'), '<ul><li>a</li></ul><p>Text</p>');
  assert.equal(page('- [ ] open\n- [x] done'), '<ul><li>☐ open</li><li>☑ done</li></ul>');
  assert.equal(page('In version\n20. it changed'), '<p>In version 20. it changed</p>');
});
test('headings, rules, quotes; documents move headings down', () => {
  assert.match(page('# T #\ntext'), /<div>T<\/div><p>text<\/p>/);
  assert.equal(doc('# T\n###### six'), '<h2>T</h2><h6>six</h6>');
  assert.equal(doc('a\n\n---\n> q\n> r'), '<p>a</p><hr><blockquote><p>q r</p></blockquote>');
});
test('inline: code wins over bold, names with underscores and stars are left alone', () => {
  assert.equal(page('**a `**b**` c** and *so*'), '<p><strong>a <code>**b**</code> c</strong> and <em>so</em></p>');
  assert.equal(page('__init__.py, _compute_x, 2 * 3 * 4, *.py and *.xml'), '<p>__init__.py, _compute_x, 2 * 3 * 4, *.py and *.xml</p>');
  assert.equal(page('``a`b`` and \\*no\\* and a lone ` tick'), '<p><code>a`b</code> and *no* and a lone ` tick</p>');
  assert.equal(page('one  \ntwo'), '<p>one<br>two</p>');
});
test('security: HTML is text, only http(s) and mailto become links, the address is always visible', () => {
  for (const f of [lib.md, lib.docMd]) {
    for (const bad of ['<script>alert(1)</script>', '| <img src=x onerror=alert(1)> |\n|---|\n| <b onclick=x>y</b> |',
      '```\n</pre><script>x</script>\n```', '`<svg onload=x>`', '[x](javascript:alert(1))', '[x](https://a.b/"onmouseover="x)',
      '[x](data:text/html,<script>)', '\u00000\u0000 `a`']) {
      const html = f(bad);
      assert.doesNotMatch(html, /<(script|img|svg|b )|href="(?!https?:|mailto:)|<[^>]*\son[a-z]+=/i, `${bad} -> ${html}`);
    }
  }
  assert.equal(page('[Docs](https://a.b/c?d=1&e=2)'), '<p>Docs (<a href="https://a.b/c?d=1&amp;e=2">https://a.b/c?d=1&amp;e=2</a>)</p>');
});
test('empty and odd input; long and hostile texts stay fast', () => {
  for (const v of ['', null, undefined, '\r\n\r\n', '   ']) assert.equal(lib.md(v), '');
  assert.equal(page('a\r\nb'), '<p>a b</p>');
  const t = Date.now();
  for (const s of ['- a\n'.repeat(20000), '| a | b |\n|---|---|\n' + '| 1 | 2 |\n'.repeat(20000), '>'.repeat(5000), '*'.repeat(20000),
    '`'.repeat(20000), '**a '.repeat(3000), '[a]('.repeat(5000), '#' + ' '.repeat(5000) + 'x', '  - a\n'.repeat(5000), '- '.repeat(5000) + 'x']) lib.md(s);
  assert.ok(Date.now() - t < 5000, `took ${Date.now() - t} ms`);
});
for (const file of process.argv.slice(2)) {
  test(`real text: ${path.basename(file)}`, () => {
    const text = fs.readFileSync(file, 'utf8').replace(/\r\n/g, '\n');
    for (const f of [lib.md, lib.docMd]) {
      const html = f(text), shown = html.replace(/<(pre|code)[^>]*>[\s\S]*?<\/\1>/g, ' ').replace(/<[^>]+>/g, '\n');
      assert.equal((html.match(/<table/g) ?? []).length - (f === lib.docMd ? (text.match(/^ *```\w*\n/gm) ?? []).length / 2 : 0),
        (text.match(/^ *\|? *:?-{3,}:? *\|.*$/gm) ?? []).length, 'every table is a table');
      assert.doesNotMatch(shown, /\|---|```|\*\*|^#{1,6} /m, 'raw Markdown is left');
    }
  });
}
