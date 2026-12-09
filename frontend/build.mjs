import { copyFileSync, mkdirSync, readFileSync, renameSync, rmSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const source = new URL('./src/', import.meta.url);
const destination = new URL('./dist/', import.meta.url);
for (const script of ['app.js', 'comparison.js']) {
  const check = spawnSync(process.execPath, ['--check', fileURLToPath(new URL(script, source))], { stdio: 'inherit' });
  if (check.status !== 0) process.exit(check.status ?? 1);
}

const index = readFileSync(new URL('index.html', source), 'utf8');
for (const asset of ['app.js', 'styles.css']) {
  if (!index.includes(`"/${asset}"`)) throw new Error(`index.html does not load ${asset}`);
}
mkdirSync(destination, { recursive: true });
for (const asset of ['index.html', 'app.js', 'comparison.js', 'styles.css']) {
  const staged = new URL(`.${asset}.${process.pid}.tmp`, destination);
  try {
    copyFileSync(new URL(asset, source), staged);
    renameSync(staged, new URL(asset, destination));
  } finally {
    rmSync(staged, { force: true });
  }
}
console.log('Production frontend built: frontend/dist/ (HTML, JavaScript and CSS)');
