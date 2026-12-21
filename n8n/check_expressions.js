// Syntax check of generated workflows, run by deploy.py with the n8n container's own Node.js before anything is
// imported. Reads a JSON array of workflows on stdin; checks every {{ ... }} expression in node parameters and the
// code of every JavaScript Code node. Prints one line per problem and exits 1 if there is any.
//
// It catches what only shows when a path runs for the first time (an expression that does not parse fails at
// run time, in the middle of a run). It does not run anything: names like $json or $('...') need not exist.
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
let input = '';
process.stdin.on('data', (c) => { input += c; });
process.stdin.on('end', () => {
  let expressions = 0, codes = 0;
  const problems = [];
  for (const wf of JSON.parse(input)) {
    const walk = (v, node, path) => {
      if (typeof v === 'string') {
        if (!v.startsWith('=') || !v.includes('{{')) return;
        const s = v.slice(1);
        let i = 0;
        while ((i = s.indexOf('{{', i)) !== -1) {
          // n8n ends an expression at the first }} after which the code parses (}} can occur inside the code)
          let j = i + 2, ok = false, err = '';
          while ((j = s.indexOf('}}', j)) !== -1) {
            try { new Function('return (' + s.slice(i + 2, j) + '\n)'); ok = true; break; } catch (e) { err = e.message; j += 1; }
          }
          if (!ok) { problems.push(`${wf.name} | ${node} | ${path} | ${err} | ${s.slice(i, i + 120).replace(/\s+/g, ' ')}`); return; }
          expressions++;
          i = j + 2;
        }
      } else if (Array.isArray(v)) v.forEach((x, k) => walk(x, node, `${path}[${k}]`));
      else if (v && typeof v === 'object') for (const [k, x] of Object.entries(v)) walk(x, node, `${path}.${k}`);
    };
    for (const n of wf.nodes ?? []) {
      const p = n.parameters ?? {};
      if (n.type === 'n8n-nodes-base.code' && (p.language ?? 'javaScript') === 'javaScript') {
        try { new AsyncFunction(p.jsCode ?? ''); codes++; } catch (e) { problems.push(`${wf.name} | ${n.name} | code | ${e.message}`); }
      } else walk(p, n.name, 'parameters');
    }
  }
  for (const p of problems) console.log(p);
  console.log(`${expressions} expressions and ${codes} Code nodes parsed, ${problems.length} problem(s)`);
  process.exit(problems.length ? 1 : 0);
});
