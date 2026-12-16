// Builds the case screens into app/static/ui. Run on the dev machine and commit the result: the GT laptop has no Node.
import { build, context } from 'esbuild';
const options = {
  entryPoints: ['src/main.jsx', 'screens.css'].map(f => ({ in: f, out: 'screens' })), outdir: '../app/static/ui', bundle: true, minify: true,
  format: 'iife', target: 'chrome110', jsx: 'automatic', charset: 'utf8', legalComments: 'none', define: { 'process.env.NODE_ENV': '"production"' },
};
if (process.argv.includes('--watch')) await (await context(options)).watch();
else await build(options);
