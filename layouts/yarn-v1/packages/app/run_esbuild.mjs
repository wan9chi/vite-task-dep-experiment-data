import * as esbuild from 'esbuild'; console.log(esbuild.transformSync('const x: number = 1;', { loader: 'ts' }).code.trim());
