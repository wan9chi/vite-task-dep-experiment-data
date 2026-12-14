
import * as esbuild from 'esbuild';
const res = esbuild.transformSync('const x: number = 1;', { loader: 'ts' });
console.log(res.code.trim());
