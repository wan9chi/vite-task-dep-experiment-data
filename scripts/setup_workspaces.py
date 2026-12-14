import json, os, pathlib

BASE = pathlib.Path(__file__).resolve().parent / "generated_workspaces"

def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, dict):
        path.write_text(json.dumps(content, indent=2) + "\n")
    else:
        path.write_text(content)

def make_repo(name, pm, extra_files=None):
    root = BASE / name
    ws_dep = "workspace:*" if pm in ("pnpm", "bun") else "*"

    root_pkg = {
        "name": f"{name}-root",
        "private": True,
        "devDependencies": {
            "esbuild": "0.25.0",
            "picocolors": "1.1.1",
        },
    }
    if pm == "pnpm":
        root_pkg["packageManager"] = "pnpm@11.24.0"
        write(root / "pnpm-workspace.yaml", "packages:\n  - 'packages/*'\n")
    elif pm in ("npm", "bun"):
        root_pkg["workspaces"] = ["packages/*"]
        if pm == "bun":
            write(root / "mise.local.toml", '[tools]\nbun = "1.4.3"\n')
    write(root / "package.json", root_pkg)

    write(root / "packages/lib/package.json", {
        "name": "@exp/lib",
        "version": "1.0.0",
        "type": "module",
        "main": "./index.mjs",
        "dependencies": {
            "debug": "4.3.7",
            "is-odd": "3.0.1",
            "picocolors": "1.1.1",
        },
    })
    write(root / "packages/lib/index.mjs", """
import createDebug from 'debug';
import isOdd from 'is-odd';
export function compute(n) {
  const dbg = createDebug('exp:lib');
  dbg('checking', n);
  return isOdd(n);
}
""")

    write(root / "packages/app/package.json", {
        "name": "@exp/app",
        "version": "1.0.0",
        "type": "module",
        "dependencies": {
            "@exp/lib": ws_dep,
            "my-ms": "npm:ms@2.0.0",
            "postcss": "8.4.49",
            "postcss-nested": "7.0.2",
            "left-pad": "1.3.0",
        },
    })
    write(root / "packages/app/run.mjs", """
import { compute } from '@exp/lib';
import ms from 'my-ms';
import postcss from 'postcss';
import nested from 'postcss-nested';
const css = postcss([nested()]).process('.a { .b { color: red; } }', { from: undefined }).css;
console.log(JSON.stringify({ odd: compute(3), ms: ms('1s'), css }));
""")
    write(root / "packages/app/run_esbuild.mjs", """
import * as esbuild from 'esbuild';
const res = esbuild.transformSync('const x: number = 1;', { loader: 'ts' });
console.log(res.code.trim());
""")

    write(root / "packages/other/package.json", {
        "name": "@exp/other",
        "version": "1.0.0",
        "type": "module",
        "dependencies": {
            "postcss": "8.5.1",
            "postcss-nested": "7.0.2",
            "picocolors": "1.0.0",
        },
    })
    write(root / "packages/other/run.mjs", """
import postcss from 'postcss';
import nested from 'postcss-nested';
import pc from 'picocolors';
console.log(pc.green(postcss([nested()]).process('.x { .y {} }', { from: undefined }).css));
""")

    if extra_files:
        for rel, content in extra_files.items():
            write(root / rel, content)

make_repo("pnpm-isolated", "pnpm", {
    ".npmrc": "enable-global-virtual-store=false\nnode-linker=isolated\n"
})
make_repo("pnpm-gvs", "pnpm", {
    ".npmrc": "enable-global-virtual-store=true\n"
})
make_repo("pnpm-hoisted", "pnpm", {
    ".npmrc": "node-linker=hoisted\n"
})
make_repo("npm-ws", "npm")
make_repo("bun-isolated", "bun", {
    "bunfig.toml": '[install]\nlinker = "isolated"\n'
})
make_repo("bun-hoisted", "bun", {
    "bunfig.toml": '[install]\nlinker = "hoisted"\n'
})
print("Created all 6 experiment workspaces!")
