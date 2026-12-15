// Writes dist/manifest.json after `vite build`: every built file with its sha256 and size, plus one
// hash over the build inputs (sources, lockfile, config). tests/test_web_dist.py recomputes both, so a
// dist/ that does not belong to the sources in web/ is caught before it ships.
// `node scripts/manifest.mjs --check` only recomputes the input hash and compares it.
import { createHash } from 'node:crypto';
import { readdirSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import { dirname, join, relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const dist = join(root, '..', 'src', 'personal_agent', 'web', 'dist');

const sha = (buf) => createHash('sha256').update(buf).digest('hex');

function walk(dir, skip = () => false) {
  const out = [];
  for (const name of readdirSync(dir).sort()) {
    const path = join(dir, name);
    if (skip(path, name)) continue;
    if (statSync(path).isDirectory()) out.push(...walk(path, skip));
    else out.push(path);
  }
  return out;
}

// Keep this list in step with INPUTS in tests/test_web_dist.py.
// Editor and tool backups (*.bak*, gitignored) never belong to the sources: a clean checkout must hash the same.
const isBackup = (path, name) => name.includes('.bak');

export function inputHash() {
  const files = [
    ...walk(join(root, 'src'), isBackup),
    ...walk(join(root, 'public'), isBackup),
    ...['index.html', 'package.json', 'package-lock.json', 'vite.config.js', 'svelte.config.js'].map((f) => join(root, f)),
  ].map((p) => relative(root, p).split(sep).join('/')).sort();
  const h = createHash('sha256');
  for (const f of files) {
    h.update(f + '\0');
    h.update(sha(readFileSync(join(root, f))) + '\n');
  }
  return h.digest('hex');
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  if (process.argv.includes('--check')) {
    const manifest = JSON.parse(readFileSync(join(dist, 'manifest.json'), 'utf8'));
    const ok = manifest.input_hash === inputHash();
    console.log(ok ? 'dist matches the sources' : 'dist is stale: run npm ci && npm run build');
    process.exit(ok ? 0 : 1);
  }
  const files = {};
  for (const path of walk(dist, (p, n) => n === 'manifest.json')) {
    const rel = relative(dist, path).split(sep).join('/');
    const buf = readFileSync(path);
    files[rel] = { sha256: sha(buf), size: buf.length };
  }
  const manifest = { version: 1, entry: 'index.html', input_hash: inputHash(), files };
  writeFileSync(join(dist, 'manifest.json'), JSON.stringify(manifest, null, 2) + '\n');
  console.log(`manifest: ${Object.keys(files).length} files`);
}
