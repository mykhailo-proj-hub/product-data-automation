import { cpSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFileSync } from 'node:child_process';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const compiled = resolve(root, '.build');
const output = resolve(root, 'dist');

// These fixed generated directories are always inside the frontend workspace.
rmSync(compiled, { recursive: true, force: true });
execFileSync(process.execPath, [resolve(root, 'node_modules/typescript/bin/tsc'),
  '--project', resolve(root, 'tsconfig.json')], { cwd: root, stdio: 'inherit' });
const script = resolve(compiled, 'cabinet.js');
if (!existsSync(script) || !readFileSync(script, 'utf8').trim()) {
  throw new Error('TypeScript did not emit the cabinet script');
}

// Publish only after a successful type check; never copy compiler inputs/tools.
rmSync(output, { recursive: true, force: true });
mkdirSync(resolve(output, 'assets'), { recursive: true });
cpSync(resolve(root, 'public'), output, { recursive: true });
const helpers = ['cabinet-navigation.js', 'cabinet-drafts.js', 'cabinet-measurements.js', 'cabinet-specifications.js', 'cabinet-corrections.js', 'cabinet-workflow.js', 'cabinet-collection.js', 'cabinet-intake-marks.js', 'cabinet-intake-workflow.js', 'cabinet-intake.js'].map(name => readFileSync(resolve(compiled, name), 'utf8'));
writeFileSync(resolve(output, 'assets/cabinet.js'), [...helpers, readFileSync(script, 'utf8')].join('\n'));
console.log('Built legacy dist/legacy.html and dist/assets/{styles.css,cabinet.js}');

// New cabinet (feature 002): Vite adds dist/index.html and dist/assets/app/* without emptying dist/.
execFileSync(process.execPath, [resolve(root, 'node_modules/vite/bin/vite.js'), 'build',
  '--config', resolve(root, 'app/vite.config.mjs')], { cwd: root, stdio: 'inherit' });
