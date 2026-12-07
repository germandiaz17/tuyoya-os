// Helper for check_comment_only.py: compares TS/JS files with comments removed.
// Usage: node check_comment_only.mjs <typescript-module-dir> <pairs.json>
// pairs.json: [{"rel": "...", "base": "path|null", "cur": "path|null"}]
import fs from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';

const [tsDir, pairsFile] = process.argv.slice(2);
const require = createRequire(path.join(tsDir, 'noop.js'));
const ts = require(path.join(tsDir, 'typescript'));
const pairs = JSON.parse(fs.readFileSync(pairsFile, 'utf8'));
const printer = ts.createPrinter({ removeComments: true });

function kindFor(f) {
  if (f.endsWith('.tsx')) return ts.ScriptKind.TSX;
  if (f.endsWith('.ts')) return ts.ScriptKind.TS;
  return ts.ScriptKind.JS;
}
function render(f) {
  const text = fs.readFileSync(f, 'utf8');
  const sf = ts.createSourceFile(f, text, ts.ScriptTarget.Latest, true, kindFor(f));
  return printer.printFile(sf);
}
const out = [];
for (const p of pairs) {
  if (!p.base || !p.cur) { out.push({ rel: p.rel, status: 'missing' }); continue; }
  const raw = fs.readFileSync(p.base, 'utf8') === fs.readFileSync(p.cur, 'utf8');
  if (raw) { out.push({ rel: p.rel, status: 'same' }); continue; }
  const a = render(p.base).split('\n'), b = render(p.cur).split('\n');
  if (a.join('\n') === b.join('\n')) { out.push({ rel: p.rel, status: 'comments' }); continue; }
  let i = 0;
  while (i < a.length && i < b.length && a[i] === b[i]) i++;
  out.push({ rel: p.rel, status: 'diff', line: i + 1, base: a[i] ?? '<EOF>', cur: b[i] ?? '<EOF>' });
}
console.log(JSON.stringify(out));
