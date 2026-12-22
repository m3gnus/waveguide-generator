/**
 * Loads jsdom for the tests from one precompiled file.
 *
 * Every test file gets a new process, and jsdom is several hundred modules:
 * finding, reading and compiling them costs more than running most files. So a
 * test run first bundles the installed jsdom into `node_modules/.cache`, once,
 * and keeps V8's compiled code beside it. Without a bundle jsdom loads the
 * ordinary way, only slower.
 */
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { createRequire, Module } from 'node:module';
import { dirname, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { Script } from 'node:vm';

const root = import.meta.dirname;
const require = createRequire(resolve(root, 'package.json'));
const entry = require.resolve('jsdom');
/** npm's record of what is installed; package-lock.json is ahead of it until the next install. */
const installed = resolve(root, 'node_modules/.package-lock.json');
// Another installed package, another Node or a change here makes a new bundle.
const key = [process.version, process.arch, entry, ...[installed, resolve(dirname(entry), '../package.json'), resolve(root, 'vitest.jsdom.ts')]
  .map(path => existsSync(path) ? readFileSync(path) : '')]
  .reduce((hash, part) => hash.update(part), createHash('sha256')).digest('hex').slice(0, 16);
const bundled = resolve(root, `node_modules/.cache/wg-jsdom/${key}.cjs`);
const compiled = `${bundled}.v8`;
/** Without npm's record a bundle could be out of date, so then none is used. */
const ready = () => existsSync(installed) && existsSync(bundled) && existsSync(compiled);

/** Written beside its place and moved there whole: test runs may overlap. */
function save(path: string, data: string | Buffer): void {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(`${path}.${process.pid}`, data);
  renameSync(`${path}.${process.pid}`, path);
}

function run(cachedData?: Buffer) {
  const script = new Script(Module.wrap(readFileSync(bundled, 'utf8')), { filename: bundled, cachedData });
  const loaded = new Module(entry);
  script.runInThisContext()(loaded.exports, require, loaded, entry, dirname(entry));
  loaded.loaded = true;
  return { script, loaded };
}

/** Make the bundle when there is none. Vitest calls this once, before any test. */
export default async function setup(): Promise<void> {
  if (ready()) return;
  try {
    if (!existsSync(installed)) throw new Error('node_modules/.package-lock.json is missing. Run npm install.');
    const { build } = await import('vite');
    const result = await build({
      root, configFile: false, envDir: false, publicDir: false, logLevel: 'silent',
      ssr: { noExternal: true },
      build: { ssr: entry, write: false, minify: false, target: 'node20', rollupOptions: { output: { format: 'cjs', keepNames: true, codeSplitting: false } } },
      plugins: [{
        // jsdom reads files of its own by their place, which bundling would move.
        name: 'keep-module-places',
        transform: (code, id) => code
          .replace(/\b__dirname\b/g, () => JSON.stringify(dirname(id)))
          .replace(/\brequire\.resolve\((["'])(\.[^"']+)\1\)/g, (_, _quote, path: string) => JSON.stringify(resolve(dirname(id), path)))
          .replace(/\bimport\.meta\.url\b/g, () => JSON.stringify(pathToFileURL(id).href)),
      }],
    });
    save(bundled, (result as unknown as { output: Array<{ code: string }> }).output[0].code);
    const { script, loaded } = run();
    new loaded.exports.JSDOM('').window.close(); // Compiles what a window needs too.
    save(compiled, script.createCachedData());
  } catch (error) {
    console.warn('Could not bundle jsdom, so the tests load it file by file, which is slower.', error);
  }
}

/** Have the next `import('jsdom')` of this process find the bundled package. */
export function preloadJsdom(): void {
  if (ready()) require.cache[entry] = run(readFileSync(compiled)).loaded;
}
