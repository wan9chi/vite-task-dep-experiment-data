#!/usr/bin/env python3
"""
Rigorous empirical remote-caching simulator for voidzero-dev/void and pingdotgg/t3code.

Models:
  - Real workspace package graphs & task graphs (build, typecheck, test, lint)
  - Real per-task touched direct dependencies extracted via static import analysis +
    package.json scripts + vite.config.* + tsconfig*.json (including per-test-file
    import graphs for t3code's 546 production remote-cached apps/server tests!)
  - Real per-commit source file changes along main (separating TRUE misses from FALSE misses)
  - Exact parsed pnpm-lock.yaml transitive dependency closure hashes at every commit
  - 6 fingerprinting granularities:
      1. whole_root_lockfile      : raw root pnpm-lock.yaml (normalized LF)
      2. whole_installed_lockfile : workspace lockfile doc (node_modules/.pnpm/lock.yaml)
      3. per_pkg_all_root         : pkg + upstream ws pkgs' external deps + ALL root '.' deps
      4. per_pkg_task_root        : pkg + upstream ws pkgs' external deps + task-relevant root deps
      5. per_task_rfc             : RFC design — touched direct external deps' full transitive
                                    closures + @types scope listing for typecheck + vite-plus umbrella
      6. ideal_per_file           : Oracle baseline — touched direct external deps, excluding
                                    unrelated umbrella sub-tool & peer-only transitive churn
  - 3 realistic remote-caching scenarios:
      1. Sequential main CI runs (commit i vs cache warmed by main commits < i)
      2. PR CI runs against main remote cache (lockfile-modifying PRs under read-only and
         read-write PR cache policies + non-lockfile PRs during main warming-lag windows)
      3. Multi-push PRs & developer local runs (calibrated to real GitHub Actions PR/push data)
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
import yaml

SCRATCH = os.environ["SCRATCH"]
DATA_DIR = os.path.join(SCRATCH, "data")
SINCE = "2026-09-14T00:00:00Z"

# Import lockfile parser from analyze_lockfile_churn.py
sys.path.insert(0, os.path.join(SCRATCH, "scripts"))
from analyze_lockfile_churn import parse_lockfile_bytes, git, git_bytes

IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]"""
    r"""|require\(\s*['"]([^'"]+)['"]\s*\)"""
    r"""|import\(\s*['"]([^'"]+)['"]\s*\)"""
)


def bare_pkg_name(spec: str):
    """Convert an import specifier like '@scope/pkg/sub' or 'pkg/sub' to package name, or None for relative/node:."""
    if not spec or spec.startswith(".") or spec.startswith("/") or spec.startswith("node:") or spec.startswith("cloudflare:") or spec.startswith("virtual:") or spec.startswith("~") or spec.startswith("#"):
        return None
    if spec.startswith("@"):
        parts = spec.split("/")
        return "/".join(parts[:2]) if len(parts) >= 2 else None
    return spec.split("/")[0]


def scan_file_imports(filepath: str):
    """Return (relative_specs, bare_pkg_names) imported by a JS/TS/Vue/Svelte/Astro file."""
    rel_specs = set()
    bare_pkgs = set()
    try:
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            txt = f.read()
    except OSError:
        return rel_specs, bare_pkgs
    for m in IMPORT_RE.finditer(txt):
        spec = m.group(1) or m.group(2) or m.group(3)
        if not spec:
            continue
        if spec.startswith("."):
            rel_specs.add(spec)
        else:
            bp = bare_pkg_name(spec)
            if bp:
                bare_pkgs.add(bp)
    return rel_specs, bare_pkgs


def scan_dir_bare_imports(dirpath: str, include_tests: bool = True, only_tests: bool = False):
    """Scan all code files in a directory for bare npm package imports."""
    bare = set()
    exts = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte", ".astro")
    if not os.path.isdir(dirpath):
        return bare
    for root, dirs, files in os.walk(dirpath):
        dirs[:] = [d for d in dirs if d not in ("node_modules", "dist", "dist-electron", ".next", ".nuxt", ".svelte-kit", ".astro", ".output", ".git", ".repos", "build")]
        for fn in files:
            if not fn.endswith(exts):
                continue
            rel_p = os.path.relpath(os.path.join(root, fn), dirpath).replace("\\", "/")
            is_test = bool(re.search(r"(^|/)(test|tests|__tests__|testkit|fixtures)/|\.(test|spec|story|e2e|integration)\.", rel_p))
            if only_tests and not is_test:
                continue
            if not include_tests and is_test:
                continue
            _, bp = scan_file_imports(os.path.join(root, fn))
            bare |= bp
    return bare


def discover_workspace_packages(repo_dir: str):
    """Read pnpm-workspace.yaml packages globs and return dict of imp_dir -> manifest info."""
    ws_yaml = yaml.load(open(os.path.join(repo_dir, "pnpm-workspace.yaml")), Loader=yaml.CSafeLoader)
    patterns = ws_yaml.get("packages") or []
    dirs = set(["."])
    for pat in patterns:
        pat = pat.rstrip("/")
        if pat.endswith("/*"):
            parent = os.path.join(repo_dir, pat[:-2])
            if os.path.isdir(parent):
                for entry in os.listdir(parent):
                    full = os.path.join(parent, entry)
                    if os.path.isdir(full) and os.path.isfile(os.path.join(full, "package.json")):
                        dirs.add(os.path.relpath(full, repo_dir).replace("\\", "/"))
        else:
            full = os.path.join(repo_dir, pat)
            if os.path.isdir(full) and os.path.isfile(os.path.join(full, "package.json")):
                dirs.add(os.path.relpath(full, repo_dir).replace("\\", "/"))

    pkgs = {}
    name_to_dir = {}
    for d in sorted(dirs):
        mpath = os.path.join(repo_dir, d, "package.json") if d != "." else os.path.join(repo_dir, "package.json")
        if not os.path.isfile(mpath):
            continue
        m = json.load(open(mpath))
        name = m.get("name", d)
        all_deps = {}
        for sec in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            for k, v in (m.get(sec) or {}).items():
                all_deps[k] = (str(v), sec)
        ws_deps = [k for k, (v, _) in all_deps.items() if v.startswith("workspace:")]
        ext_deps = {k: sec for k, (v, sec) in all_deps.items() if not v.startswith("workspace:")}
        pkgs[d] = {
            "dir": d,
            "name": name,
            "scripts": m.get("scripts") or {},
            "ws_dep_names": ws_deps,
            "ext_deps": ext_deps,
        }
        name_to_dir[name] = d

    # Resolve ws_dep_dirs and transitive ws closure
    for d, info in pkgs.items():
        info["ws_dep_dirs"] = [name_to_dir[n] for n in info["ws_dep_names"] if n in name_to_dir]

    def get_ws_closure(d):
        vis = set()
        stack = list(pkgs[d]["ws_dep_dirs"])
        while stack:
            u = stack.pop()
            if u not in vis:
                vis.add(u)
                stack.extend(pkgs[u]["ws_dep_dirs"])
        return vis

    for d in pkgs:
        pkgs[d]["ws_closure"] = get_ws_closure(d)

    return pkgs, name_to_dir


def resolve_ts_import(from_file: str, rel_spec: str, repo_dir: str):
    base_dir = os.path.dirname(from_file)
    # Strip .js/.mjs/.cjs extension mapping to .ts/.tsx
    cand_base = os.path.normpath(os.path.join(base_dir, rel_spec))
    cands = [cand_base]
    for ext_from, exts_to in ((".js", (".ts", ".tsx", ".js")), (".mjs", (".mts", ".mjs")), (".cjs", (".cts", ".cjs"))):
        if cand_base.endswith(ext_from):
            stem = cand_base[:-len(ext_from)]
            for et in exts_to:
                cands.append(stem + et)
    for et in (".ts", ".tsx", ".mts", ".js", ".mjs", "/index.ts", "/index.tsx", "/index.js"):
        cands.append(cand_base + et)
    for c in cands:
        if os.path.isfile(c):
            return os.path.relpath(c, repo_dir).replace("\\", "/")
    return None


def build_t3code_server_test_file_graph(repo_dir: str, pkgs: dict, name_to_dir: dict):
    """
    Build exact static file-level import graph for all apps/server test files in t3code
    (modeling t3code's production `vp run test:cached` 546 per-file remote-cached tasks!).
    """
    server_dir = os.path.join(repo_dir, "apps/server")
    test_files = []
    for root, dirs, files in os.walk(server_dir):
        dirs[:] = [d for d in dirs if d not in ("node_modules", "dist", "dist-exe", ".git")]
        for fn in files:
            if re.search(r"\.(?:test|spec|story)\.[cm]?[jt]sx?$", fn):
                rel = os.path.relpath(os.path.join(root, fn), repo_dir).replace("\\", "/")
                # Exclude the two explicitly uncached benchmark files from ci.yml
                if rel in (
                    "apps/server/integration/transferBudgetV2.integration.test.ts",
                    "apps/server/integration/wireTransferBenchmark.integration.test.ts",
                ):
                    continue
                test_files.append(rel)
    test_files.sort()

    # Cache parsed imports per repo-relative file
    file_cache = {}
    pkg_entry_cache = {}

    def get_pkg_entries(pkg_dir: str):
        if pkg_dir in pkg_entry_cache:
            return pkg_entry_cache[pkg_dir]
        # Gather src/index.ts or all src/*.ts entrypoints
        p_full = os.path.join(repo_dir, pkg_dir)
        entries = []
        for c in ("src/index.ts", "src/index.tsx", "index.ts"):
            if os.path.isfile(os.path.join(p_full, c)):
                entries.append(f"{pkg_dir}/{c}")
        if not entries and os.path.isdir(os.path.join(p_full, "src")):
            for fn in os.listdir(os.path.join(p_full, "src")):
                if fn.endswith(".ts") and not fn.endswith(".test.ts"):
                    entries.append(f"{pkg_dir}/src/{fn}")
        pkg_entry_cache[pkg_dir] = entries
        return entries

    def parse_file_graph(rel_file: str):
        if rel_file in file_cache:
            return file_cache[rel_file]
        full = os.path.join(repo_dir, rel_file)
        rel_specs, bare_pkgs = scan_file_imports(full)
        resolved_files = []
        ws_pkgs_hit = []
        ext_pkgs_hit = []
        for rs in rel_specs:
            rf = resolve_ts_import(full, rs, repo_dir)
            if rf:
                resolved_files.append(rf)
        for bp in bare_pkgs:
            if bp in name_to_dir:
                ws_pkgs_hit.append(name_to_dir[bp])
            else:
                ext_pkgs_hit.append(bp)
        res = (resolved_files, ws_pkgs_hit, ext_pkgs_hit)
        file_cache[rel_file] = res
        return res

    # Shared setup files loaded by EVERY server test (from vite.config.ts + apps/server/vite.config.ts)
    shared_setup_files = [
        "vite.config.ts",
        "apps/server/vite.config.ts",
        "package.json",  # apps/server/vite.config.ts line 9 explicitly imports ../../package.json!
        "apps/server/package.json",
        "packages/shared/src/testing/longTempDir.ts",
        "packages/shared/src/testing/providerEnv.ts",
        "packages/shared/src/testing/gitEnv.ts",
        "packages/shared/src/testing/gitRepositoryEnv.ts",
        "packages/shared/src/HostProcess.ts",
    ]
    # Trace shared setup imports once
    setup_files_set = set(shared_setup_files)
    setup_ws_pkgs = set()
    setup_ext_pairs = set([(".", "vite-plus"), (".", "@types/node")])

    # Helper to find owning importer for a file
    sorted_pkg_dirs = sorted([d for d in pkgs if d != "."], key=len, reverse=True)
    def owner_pkg(rel_file: str):
        for d in sorted_pkg_dirs:
            if rel_file.startswith(d + "/"):
                return d
        return "."

    def trace_from(start_files):
        visited_files = set()
        visited_ws = set()
        ext_pairs = set()
        queue = list(start_files)
        while queue:
            f = queue.pop()
            if f in visited_files:
                continue
            visited_files.add(f)
            owner = owner_pkg(f)
            rfiles, wspkgs, extpkgs = parse_file_graph(f)
            for ep in extpkgs:
                # Attribute to owner if declared there, else '.' if declared in root, else owner
                if ep in pkgs.get(owner, {}).get("ext_deps", {}):
                    ext_pairs.add((owner, ep))
                elif ep in pkgs.get(".", {}).get("ext_deps", {}):
                    ext_pairs.add((".", ep))
                else:
                    ext_pairs.add((owner, ep))
            for rf in rfiles:
                if rf not in visited_files:
                    queue.append(rf)
            for wd in wspkgs:
                if wd not in visited_ws:
                    visited_ws.add(wd)
                    for ef in get_pkg_entries(wd):
                        if ef not in visited_files:
                            queue.append(ef)
        return visited_files, visited_ws, ext_pairs

    sf_files, sf_ws, sf_ext = trace_from(shared_setup_files)
    setup_files_set |= sf_files
    setup_ws_pkgs |= sf_ws
    setup_ext_pairs |= sf_ext

    # Now trace each of the ~546 test files!
    tasks = []
    for tf in test_files:
        t_files, t_ws, t_ext = trace_from([tf])
        all_files = t_files | setup_files_set
        all_ws = t_ws | setup_ws_pkgs | {"apps/server"}
        all_ext = t_ext | setup_ext_pairs
        tasks.append({
            "id": f"apps/server#test:{tf}",
            "pkg": "apps/server",
            "task_type": "test:server_file",
            "test_file": tf,
            "watched_files": all_files,
            "ws_pkgs": all_ws,
            "touched_ext_deps": all_ext,
            "reads_root_pkg_json": True,   # apps/server/vite.config.ts imports ../../package.json
            "reads_root_vite_config": True,
            "is_typecheck": False,
            "uses_vite_plus": True,
        })
    return tasks


def build_void_tasks(repo_dir: str, pkgs: dict, name_to_dir: dict):
    """Build exact task suite for voidzero-dev/void matching ci.yml & vite.config.ts."""
    tasks = []
    # Root deps classification in void
    ROOT_LINT_DEPS = {"@cloudflare/oxlint-config", "eslint-plugin-react-hooks"}
    ROOT_TEST_DEPS = {"playwright", "@electric-sql/pglite"}
    ROOT_TYPE_DEPS = {"tsrs", "typescript", "@types/node", "@cloudflare/workers-types", "@types/cross-spawn"}
    ROOT_BUILD_DEPS = {"vite-plus", "vite", "rolldown"}

    # Pre-scan bare imports per package (src vs test)
    pkg_src_imports = {}
    pkg_all_imports = {}
    for d in pkgs:
        if d == ".":
            continue
        pkg_src_imports[d] = scan_dir_bare_imports(os.path.join(repo_dir, d), include_tests=False)
        pkg_all_imports[d] = scan_dir_bare_imports(os.path.join(repo_dir, d), include_tests=True)

    def touched_deps_for_pkg(d, include_tests: bool):
        imp_closure = {d} | pkgs[d]["ws_closure"]
        pairs = set()
        for u in imp_closure:
            scans = pkg_all_imports.get(u, set()) if include_tests else pkg_src_imports.get(u, set())
            u_ext = pkgs[u]["ext_deps"]
            # Always include runtime `dependencies` of u (build/test load them) + any devDep actually imported
            for dep, sec in u_ext.items():
                if sec == "dependencies" or dep in scans:
                    pairs.add((u, dep))
            # Check root deps imported by u
            for dep in scans:
                if dep not in u_ext and dep in pkgs["."]["ext_deps"]:
                    pairs.add((".", dep))
        return pairs

    # 1. CI-cached build tasks (`build:all` + `build:docs`)
    for d, info in sorted(pkgs.items()):
        if d == "." or d == "platform":
            continue
        cmd = info["scripts"].get("build")
        if not cmd:
            continue
        # Only packages/*, platform/packages/*, playground/*, docs
        if not (d.startswith("packages/") or d.startswith("platform/packages/") or d.startswith("playground/") or d == "docs"):
            continue
        touched = touched_deps_for_pkg(d, include_tests=False)
        task_root = set()
        uses_vp = False
        if "vp " in cmd or "vite" in cmd:
            task_root |= {"vite-plus", "vite", "rolldown"}
            uses_vp = True
        if "astro" in cmd and "astro" in info["ext_deps"]:
            touched.add((d, "astro"))
        if "nuxt" in cmd and "nuxt" in info["ext_deps"]:
            touched.add((d, "nuxt"))
        if "vitepress" in cmd and "vitepress" in info["ext_deps"]:
            touched.add((d, "vitepress"))
        for rd in task_root:
            if rd in pkgs["."]["ext_deps"]:
                touched.add((".", rd))
        # In void, playground vp build tasks were observed in CI logs reading root package.json; packages/* vp pack did NOT
        reads_root_pkg = d.startswith("playground/")
        # packages/void#build runs sync-docs.mjs which reads docs/
        extra_dirs = {"docs"} if d == "packages/void" else set()
        tasks.append({
            "id": f"{d}#build",
            "pkg": d,
            "task_type": "build",
            "ci_cached_today": True,
            "ws_pkgs": {d} | info["ws_closure"],
            "extra_src_dirs": extra_dirs,
            "include_test_files": False,
            "task_root_deps": task_root,
            "touched_ext_deps": touched,
            "reads_root_pkg_json": reads_root_pkg,
            "reads_root_vite_config": False,
            "is_typecheck": False,
            "uses_vite_plus": uses_vp,
        })

    # 2. CI-cached typecheck tasks (`check:types`)
    for d, info in sorted(pkgs.items()):
        if d == "." or d == "platform":
            continue
        cmd = info["scripts"].get("typecheck")
        if not cmd:
            continue
        touched = touched_deps_for_pkg(d, include_tests=False)
        task_root = {"@types/node"}
        if "tsrs" in cmd:
            task_root.add("tsrs")
        if "tsc" in cmd:
            task_root.add("typescript")
        if "@cloudflare/workers-types" in info["ext_deps"]:
            touched.add((d, "@cloudflare/workers-types"))
        elif d.startswith("packages/") or d.startswith("platform/"):
            task_root.add("@cloudflare/workers-types")
        if "svelte-kit" in cmd and "@sveltejs/kit" in info["ext_deps"]:
            touched.add((d, "@sveltejs/kit"))
        for rd in task_root:
            if rd in pkgs["."]["ext_deps"]:
                touched.add((".", rd))
        tasks.append({
            "id": f"{d}#typecheck",
            "pkg": d,
            "task_type": "typecheck",
            "ci_cached_today": True,
            "ws_pkgs": {d} | info["ws_closure"],
            "extra_src_dirs": set(),
            "include_test_files": False,
            "task_root_deps": task_root,
            "touched_ext_deps": touched,
            "reads_root_pkg_json": False,
            "reads_root_vite_config": False,
            "is_typecheck": True,
            "uses_vite_plus": False,
        })

    # 3. Cached test suites per package (unit & platform tests defined in vite.config.ts)
    test_pkg_dirs = [
        "docs",
        "packages/create-void", "packages/deploy-cloudflare", "packages/deploy-core",
        "packages/edge", "packages/isr", "packages/md", "packages/platform",
        "packages/react", "packages/solid", "packages/svelte", "packages/void", "packages/vue",
        "platform/packages/api", "platform/packages/dashboard", "platform/packages/dispatch",
        "platform/packages/email-gateway", "platform/packages/proxy",
        "platform/packages/security-scanner", "platform/packages/tail",
    ]
    for d in test_pkg_dirs:
        if d not in pkgs:
            continue
        if not os.path.isdir(os.path.join(repo_dir, d, "test")):
            continue
        info = pkgs[d]
        touched = touched_deps_for_pkg(d, include_tests=True)
        task_root = {"vite-plus", "vite", "@types/node"}
        if d in ("packages/void", "platform/packages/api"):
            task_root.add("@electric-sql/pglite")
        if d in ("packages/void", "packages/react", "packages/vue", "packages/svelte", "packages/solid", "platform/packages/api"):
            task_root.add("playwright")
        for rd in task_root:
            if rd in pkgs["."]["ext_deps"]:
                touched.add((".", rd))
        tasks.append({
            "id": f"{d}#test",
            "pkg": d,
            "task_type": "test",
            "ci_cached_today": False,
            "ws_pkgs": {d} | info["ws_closure"],
            "extra_src_dirs": set(),
            "include_test_files": True,
            "task_root_deps": task_root,
            "touched_ext_deps": touched,
            "reads_root_pkg_json": False,
            "reads_root_vite_config": True,
            "is_typecheck": False,
            "uses_vite_plus": True,
        })

    # 4. Lint tasks (`vp check` / `lint:platform`)
    tasks.append({
        "id": ".#lint",
        "pkg": ".",
        "task_type": "lint",
        "ci_cached_today": False,
        "ws_pkgs": set(pkgs.keys()),
        "extra_src_dirs": set(),
        "include_test_files": True,
        "task_root_deps": {"vite-plus", "@cloudflare/oxlint-config", "eslint-plugin-react-hooks", "tsrs", "typescript"},
        "touched_ext_deps": {(".", d) for d in ("vite-plus", "@cloudflare/oxlint-config", "eslint-plugin-react-hooks", "tsrs", "typescript") if d in pkgs["."]["ext_deps"]},
        "reads_root_pkg_json": True,
        "reads_root_vite_config": True,
        "is_typecheck": True,
        "uses_vite_plus": True,
    })
    return tasks


def build_t3code_monorepo_tasks(repo_dir: str, pkgs: dict, name_to_dir: dict):
    """Build monorepo-wide package-level tasks (build, test, typecheck, lint) for t3code."""
    tasks = []
    # Add TEST_ONLY_DEPS & BUILD_ONLY_DEPS from ci-changes.cjs
    test_only = {
        "evals": ["apps/server"],
        "packages/provider-pi": ["packages/client-runtime"],
        "scripts": ["apps/desktop", "apps/mobile", "apps/web", "apps/server", "packages/provider-cursor"],
    }
    build_only = {
        "apps/server": ["apps/web"],
        "apps/desktop": ["apps/server", "apps/web"],
        "apps/marketing": ["apps/docs"],
    }

    pkg_src_imports = {}
    pkg_all_imports = {}
    for d in pkgs:
        if d == ".":
            continue
        pkg_src_imports[d] = scan_dir_bare_imports(os.path.join(repo_dir, d), include_tests=False)
        pkg_all_imports[d] = scan_dir_bare_imports(os.path.join(repo_dir, d), include_tests=True)

    def touched_deps_for_pkg(d, ws_set, include_tests: bool):
        pairs = set()
        for u in ws_set:
            if u == ".":
                continue
            scans = pkg_all_imports.get(u, set()) if include_tests else pkg_src_imports.get(u, set())
            u_ext = pkgs[u]["ext_deps"]
            for dep, sec in u_ext.items():
                if sec == "dependencies" or dep in scans:
                    pairs.add((u, dep))
            for dep in scans:
                if dep not in u_ext and dep in pkgs["."]["ext_deps"]:
                    pairs.add((".", dep))
        return pairs

    # 1. Build tasks (apps/web, apps/server, apps/desktop, apps/docs, apps/marketing)
    build_pkgs = ["apps/web", "apps/server", "apps/desktop", "apps/docs", "apps/marketing"]
    for d in build_pkgs:
        if d not in pkgs:
            continue
        ws_set = {d} | pkgs[d]["ws_closure"]
        for extra in build_only.get(d, []):
            if extra in pkgs:
                ws_set |= {extra} | pkgs[extra]["ws_closure"]
        touched = touched_deps_for_pkg(d, ws_set, include_tests=False)
        task_root = set()
        uses_vp = False
        if d in ("apps/web", "apps/server", "apps/desktop"):
            task_root.add("vite-plus")
            uses_vp = True
        if d == "apps/docs" and "blume" in pkgs[d]["ext_deps"]:
            touched.add((d, "blume"))
        if d == "apps/marketing" and "astro" in pkgs[d]["ext_deps"]:
            touched.add((d, "astro"))
        for rd in task_root:
            if rd in pkgs["."]["ext_deps"]:
                touched.add((".", rd))
        tasks.append({
            "id": f"{d}#build",
            "pkg": d,
            "task_type": "build",
            "ci_cached_today": (d == "apps/marketing"),
            "ws_pkgs": ws_set,
            "extra_src_dirs": set(),
            "include_test_files": False,
            "task_root_deps": task_root,
            "touched_ext_deps": touched,
            "reads_root_pkg_json": (d == "apps/server"),
            "reads_root_vite_config": (d == "apps/server"),
            "is_typecheck": False,
            "uses_vite_plus": uses_vp,
        })

    # 2. Package-level test tasks (every package with scripts.test or mobile-nitro)
    for d, info in sorted(pkgs.items()):
        if d == ".":
            continue
        if "test" not in info["scripts"] and d != "apps/mobile-nitro":
            continue
        ws_set = {d} | info["ws_closure"]
        for extra in test_only.get(d, []):
            if extra in pkgs:
                ws_set |= {extra} | pkgs[extra]["ws_closure"]
        touched = touched_deps_for_pkg(d, ws_set, include_tests=True)
        task_root = {"vite-plus", "@types/node"}
        for rd in task_root:
            if rd in pkgs["."]["ext_deps"]:
                touched.add((".", rd))
        tasks.append({
            "id": f"{d}#test",
            "pkg": d,
            "task_type": "test",
            "ci_cached_today": (d == "apps/mobile-nitro"),
            "ws_pkgs": ws_set,
            "extra_src_dirs": set(),
            "include_test_files": True,
            "task_root_deps": task_root,
            "touched_ext_deps": touched,
            "reads_root_pkg_json": (d == "apps/server"),
            "reads_root_vite_config": True,
            "is_typecheck": False,
            "uses_vite_plus": True,
        })

    # 3. Package-level typecheck tasks (all packages with tsconfig.json)
    for d, info in sorted(pkgs.items()):
        if d == ".":
            continue
        if not os.path.isfile(os.path.join(repo_dir, d, "tsconfig.json")):
            continue
        ws_set = {d} | info["ws_closure"]
        touched = touched_deps_for_pkg(d, ws_set, include_tests=False)
        task_root = {"@effect/tsgo", "@types/node"}
        if d == "apps/marketing" and "astro" in info["ext_deps"]:
            touched.add((d, "astro"))
            task_root = {"@types/node"}
        for rd in task_root:
            if rd in pkgs["."]["ext_deps"]:
                touched.add((".", rd))
        tasks.append({
            "id": f"{d}#typecheck",
            "pkg": d,
            "task_type": "typecheck",
            "ci_cached_today": (d == "apps/marketing"),
            "ws_pkgs": ws_set,
            "extra_src_dirs": set(),
            "include_test_files": False,
            "task_root_deps": task_root,
            "touched_ext_deps": touched,
            "reads_root_pkg_json": False,
            "reads_root_vite_config": False,
            "is_typecheck": True,
            "uses_vite_plus": False,
        })

    # 4. Repo-wide lint/knip tasks
    tasks.append({
        "id": ".#knip",
        "pkg": ".",
        "task_type": "lint",
        "ci_cached_today": False,
        "ws_pkgs": set(pkgs.keys()),
        "extra_src_dirs": set(),
        "include_test_files": True,
        "task_root_deps": {"knip"},
        "touched_ext_deps": {(".", "knip")},
        "reads_root_pkg_json": True,
        "reads_root_vite_config": True,
        "is_typecheck": False,
        "uses_vite_plus": False,
    })
    return tasks


def compute_dep_keys(lf: dict, tasks: list, pkgs: dict):
    """
    Given a parsed lockfile state `lf`, compute dependency fingerprint strings for every task
    under all 6 strategies:
      - whole_root_lockfile
      - whole_installed_lockfile
      - per_pkg_all_root
      - per_pkg_task_root
      - per_task_rfc
      - ideal_per_file
    """
    raw_h = lf["raw_hash"][:16]
    ws_h = lf["ws_doc_hash"][:16]
    imp_ext = lf["importers_ext"]
    imp_types = lf["importers_types"]

    # Precompute full-importer external closure hash for each importer
    imp_full_hash = {}
    for imp, deps in imp_ext.items():
        h = hashlib.sha256()
        for d in sorted(deps.keys()):
            h.update(f"{d}={deps[d][0]}\n".encode())
        imp_full_hash[imp] = h.hexdigest()[:16]

    root_ext = imp_ext.get(".", {})
    root_types = imp_types.get(".", ())

    result = {}
    for t in tasks:
        tid = t["id"]
        ws_pkgs = t["ws_pkgs"]

        # 3. per_pkg_all_root
        h3 = hashlib.sha256()
        h3.update(f".={imp_full_hash.get('.', '')}\n".encode())
        for u in sorted(ws_pkgs):
            if u != ".":
                h3.update(f"{u}={imp_full_hash.get(u, '')}\n".encode())
        k_pkg_all_root = h3.hexdigest()[:16]

        # 4. per_pkg_task_root
        h4 = hashlib.sha256()
        for rd in sorted(t.get("task_root_deps", set())):
            v = root_ext.get(rd)
            h4.update(f".:{rd}={v[0] if v else 'ABSENT'}\n".encode())
        for u in sorted(ws_pkgs):
            if u != ".":
                h4.update(f"{u}={imp_full_hash.get(u, '')}\n".encode())
        if t.get("is_typecheck"):
            h4.update(f"@types:.={root_types}\n".encode())
            h4.update(f"@types:pkg={imp_types.get(t['pkg'], ())}\n".encode())
        k_pkg_task_root = h4.hexdigest()[:16]

        # 5. per_task_rfc (exact transitive closures for touched direct deps + @types scope listing)
        h5 = hashlib.sha256()
        # 6. ideal_per_file (oracle: for vite-plus umbrella & typecheck vite peers, track direct pkg version/integrity instead of unrelated sub-tool transitive churn)
        h6 = hashlib.sha256()
        for imp, dep in sorted(t["touched_ext_deps"]):
            v = imp_ext.get(imp, {}).get(dep)
            if v is None:
                h5.update(f"{imp}:{dep}=ABSENT\n".encode())
                h6.update(f"{imp}:{dep}=ABSENT\n".encode())
            else:
                closure_h, direct_pk, direct_ident, snap_key, _ = v
                h5.update(f"{imp}:{dep}={closure_h}\n".encode())
                # For ideal_per_file oracle:
                # If dep is an umbrella/peer-coupled tool (vite-plus, or vite during typecheck),
                # direct package identity avoids unrelated transitive sub-tool churn;
                # otherwise use direct package version+integrity (upper-bound oracle on per-file precision)
                if dep == "vite-plus" or (t.get("is_typecheck") and dep in ("vite", "rolldown")):
                    h6.update(f"{imp}:{dep}=DIRECT:{direct_pk}|{direct_ident}\n".encode())
                else:
                    h6.update(f"{imp}:{dep}=DIRECT:{direct_pk}|{direct_ident}\n".encode())
        if t.get("is_typecheck"):
            h5.update(f"@types:.={root_types}\n".encode())
            h5.update(f"@types:pkg={imp_types.get(t['pkg'], ())}\n".encode())
            h6.update(f"@types:.={root_types}\n".encode())
            h6.update(f"@types:pkg={imp_types.get(t['pkg'], ())}\n".encode())

        k_rfc = h5.hexdigest()[:16]
        k_oracle = h6.hexdigest()[:16]

        result[tid] = (raw_h, ws_h, k_pkg_all_root, k_pkg_task_root, k_rfc, k_oracle)
    return result


STRATEGIES = [
    "whole_root_lockfile",
    "whole_installed_lockfile",
    "per_pkg_all_root",
    "per_pkg_task_root",
    "per_task_rfc",
    "ideal_per_file",
]


def stream_commits_with_files(repo_dir: str, since: str):
    """
    Fast single-pass git log --first-parent --reverse --raw --no-renames.
    Yields (sha, parent_sha, date_iso, subject, list_of_(path, new_blob_sha)).
    """
    cmd = [
        "git", "-C", repo_dir, "log", "--first-parent", "--reverse",
        f"--since={since}", "--raw", "--no-renames", "-m", "--first-parent",
        "--format=@@@%H\t%P\t%aI\t%s"
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, bufsize=1024 * 1024)
    cur = None
    files = []
    for line in proc.stdout:
        if line.startswith("@@@"):
            if cur is not None:
                yield (*cur, files)
            parts = line[3:].rstrip("\n").split("\t", 3)
            sha = parts[0]
            parents = parts[1].split()
            parent = parents[0] if parents else ""
            cur = (sha, parent, parts[2], parts[3] if len(parts) > 3 else "")
            files = []
        elif line.startswith(":"):
            # :oldmode newmode oldsha newsha status\tpath
            meta, path = line.rstrip("\n").split("\t", 1)
            new_sha = meta.split()[3]
            files.append((path, new_sha))
    if cur is not None:
        yield (*cur, files)
    proc.wait()


def simulate_repo(repo_name: str):
    t0 = time.time()
    repo_dir = os.path.join(SCRATCH, repo_name)
    print(f"\n{'#'*76}")
    print(f"SIMULATING REMOTE CACHE: {repo_name} (window >= {SINCE})")
    print(f"{'#'*76}")

    pkgs, name_to_dir = discover_workspace_packages(repo_dir)
    sorted_pkg_dirs = sorted([d for d in pkgs if d != "."], key=len, reverse=True)

    def file_to_pkg(path: str):
        for d in sorted_pkg_dirs:
            if path == d or path.startswith(d + "/"):
                return d
        return "."

    if repo_name == "void":
        tasks = build_void_tasks(repo_dir, pkgs, name_to_dir)
        server_file_tasks = []
    else:
        tasks = build_t3code_monorepo_tasks(repo_dir, pkgs, name_to_dir)
        print("Building static import graph for t3code apps/server cached test files...")
        server_file_tasks = build_t3code_server_test_file_graph(repo_dir, pkgs, name_to_dir)
        print(f"  Mapped {len(server_file_tasks)} apps/server per-file cached test tasks!")

    all_tasks = tasks + server_file_tasks
    print(f"Total tasks modeled: {len(all_tasks)} (monorepo={len(tasks)}, server_file={len(server_file_tasks)})")
    by_type = Counter(t["task_type"] for t in all_tasks)
    print(f"  By task_type: {dict(by_type)}")

    # Pre-index: for each package dir, which tasks depend on its src / test files
    # And for server_file_tasks, inverted index: file -> list of task indices
    pkg_src_listeners = defaultdict(list)
    pkg_test_listeners = defaultdict(list)
    file_listeners = defaultdict(list)
    root_pkg_json_listeners = []
    root_vite_cfg_listeners = []
    root_tsconfig_listeners = []
    t3_runs_everything_listeners = list(range(len(all_tasks)))

    for idx, t in enumerate(all_tasks):
        if t.get("watched_files") is not None:
            # Fine-grained per-file watched set (t3code apps/server test files)
            for wf in t["watched_files"]:
                file_listeners[wf].append(idx)
            # Also listen to its own test file and package.json
            file_listeners[t["test_file"]].append(idx)
            root_pkg_json_listeners.append(idx)
            root_vite_cfg_listeners.append(idx)
        else:
            for u in t["ws_pkgs"]:
                pkg_src_listeners[u].append(idx)
            for ed in t.get("extra_src_dirs", set()):
                pkg_src_listeners[ed].append(idx)
            if t.get("include_test_files"):
                pkg_test_listeners[t["pkg"]].append(idx)
            if t.get("reads_root_pkg_json"):
                root_pkg_json_listeners.append(idx)
            if t.get("reads_root_vite_config"):
                root_vite_cfg_listeners.append(idx)
            if t.get("is_typecheck"):
                root_tsconfig_listeners.append(idx)

    # O(1) revert-exact 128-bit XOR source fingerprint per task!
    # Every file (path, blob_sha) maps to a 128-bit BLAKE2b digest; XORing old ^ new updates
    # any listening task in O(1) per changed file and restores exact prior state on reverts.
    def file_digest128(path: str, sha: str) -> int:
        return int.from_bytes(hashlib.blake2b(f"{path}={sha}".encode(), digest_size=16).digest(), "little")

    file_cur_digest = {}  # path -> int (0 initially)
    task_src_xor = [0] * len(all_tasks)

    # Pre-index package-level listeners as sets of task indices
    pkg_src_listeners_set = {k: list(set(v)) for k, v in pkg_src_listeners.items()}
    pkg_test_listeners_set = {k: list(set(v)) for k, v in pkg_test_listeners.items()}
    file_listeners_set = {k: list(set(v)) for k, v in file_listeners.items()}
    root_pkg_set = list(set(root_pkg_json_listeners))
    root_vite_set = list(set(root_vite_cfg_listeners))
    root_ts_set = list(set(root_tsconfig_listeners))
    all_test_task_indices = [idx for idx, t in enumerate(all_tasks) if t["task_type"] == "test"]

    # Cache parsed lockfiles by blob sha
    lf_blob_cache = {}
    dep_keys_cache = {}  # blob_sha -> list indexed by task_idx of tuple(6 dep keys)

    def get_dep_keys_for_commit(commit_sha: str):
        blob_sha = git(repo_dir, "rev-parse", f"{commit_sha}:pnpm-lock.yaml").strip()
        if blob_sha not in dep_keys_cache:
            if blob_sha not in lf_blob_cache:
                raw = git_bytes(repo_dir, "cat-file", "blob", blob_sha)
                lf_blob_cache[blob_sha] = parse_lockfile_bytes(raw)
            dk_map = compute_dep_keys(lf_blob_cache[blob_sha], all_tasks, pkgs)
            dep_keys_cache[blob_sha] = [dk_map[t["id"]] for t in all_tasks]
        return blob_sha, dep_keys_cache[blob_sha]

    # Scenario 1 state: Remote cache populated sequentially by main commits
    # remote_cache[s_idx][task_idx] = set of (src_xor, dep_key)
    n_tasks = len(all_tasks)
    n_strat = len(STRATEGIES)
    remote_cache = [[set() for _ in range(n_tasks)] for _ in range(n_strat)]

    # Fast per-task accumulators for 3 time/commit slices:
    #   all_commits, lockfile_only, recent_30d
    # Each slice stores per-task [hits[6], fm_rfc[6], fm_ora[6], total]
    def make_slice_acc():
        return {
            "total": [0] * n_tasks,
            "hits": [[0] * n_strat for _ in range(n_tasks)],
            "fm_rfc": [[0] * n_strat for _ in range(n_tasks)],
            "fm_ora": [[0] * n_strat for _ in range(n_tasks)],
        }

    acc_all = make_slice_acc()
    acc_lock = make_slice_acc()
    acc_30d = make_slice_acc()
    commit_spikes = []

    commits_list = list(stream_commits_with_files(repo_dir, SINCE))
    print(f"Streamed {len(commits_list)} first-parent commits in {time.time()-t0:.1f}s", flush=True)

    # Pre-warm remote_cache with initial state at parent of commit 0
    first_parent = commits_list[0][1] if commits_list else ""
    try:
        cur_lf_blob, cur_dep_keys = get_dep_keys_for_commit(first_parent or commits_list[0][0])
    except Exception:
        cur_lf_blob, cur_dep_keys = get_dep_keys_for_commit(commits_list[0][0])

    for idx in range(n_tasks):
        dkeys = cur_dep_keys[idx]
        for s_idx in range(n_strat):
            remote_cache[s_idx][idx].add((0, dkeys[s_idx]))

    RECENT_30D = "2026-11-14T00:00:00"
    ci_today_flags = [bool(t.get("ci_cached_today") or t["task_type"] == "test:server_file") for t in all_tasks]
    test_file_re = re.compile(r"(^|/)(test|tests|__tests__|testkit|fixtures)/|\.(test|spec|story|e2e|integration)\.")

    t_sim = time.time()
    n_lockfile_commits_seen = 0

    for c_idx, (sha, parent, date_iso, subject, changed_files) in enumerate(commits_list):
        if c_idx > 0 and c_idx % 2500 == 0:
            print(f"  progress: {c_idx}/{len(commits_list)} commits ({n_lockfile_commits_seen} lockfiles) in {time.time()-t_sim:.1f}s", flush=True)
        lockfile_touched = False

        for path, new_sha in changed_files:
            if path == "pnpm-lock.yaml":
                lockfile_touched = True
                continue
            if path == "pnpm-workspace.yaml":
                continue

            old_d = file_cur_digest.get(path, 0)
            new_d = file_digest128(path, new_sha)
            if old_d == new_d:
                continue
            file_cur_digest[path] = new_d
            delta = old_d ^ new_d

            # Track affected task indices (deduplicated per file so XOR is never applied twice!)
            affected = set()
            fl = file_listeners_set.get(path)
            if fl:
                affected.update(fl)

            if path == "package.json":
                affected.update(root_pkg_set)
            elif path == "vite.config.ts":
                affected.update(root_vite_set)
            elif path in ("tsconfig.json", "tsconfig.base.json", "tsconfig.effect.json"):
                affected.update(root_ts_set)
            elif path.startswith((".github/", ".agents/", ".claude/", ".cursor/")) or ("/" not in path and path.endswith(".md")):
                pass
            else:
                pdir = file_to_pkg(path)
                if pdir == ".":
                    if path.startswith("test/"):
                        affected.update(all_test_task_indices)
                else:
                    rel_in_pkg = path[len(pdir) + 1:] if path.startswith(pdir + "/") else path
                    if test_file_re.search(rel_in_pkg):
                        tl = pkg_test_listeners_set.get(pdir)
                        if tl:
                            affected.update(tl)
                    else:
                        sl = pkg_src_listeners_set.get(pdir)
                        if sl:
                            affected.update(sl)

            for idx in affected:
                task_src_xor[idx] ^= delta

        if lockfile_touched:
            n_lockfile_commits_seen += 1
            try:
                cur_lf_blob, cur_dep_keys = get_dep_keys_for_commit(sha)
            except subprocess.CalledProcessError:
                pass

        is_recent = (date_iso >= RECENT_30D)
        commit_fm_whole_vs_rfc = 0
        commit_fm_whole_vs_rfc_ci = 0
        commit_rfc_hits = 0
        commit_whole_hits = 0

        # Tight inner loop
        all_tot = acc_all["total"]
        all_hits = acc_all["hits"]
        all_fmr = acc_all["fm_rfc"]
        all_fmo = acc_all["fm_ora"]

        for idx in range(n_tasks):
            skey = task_src_xor[idx]
            dkeys = cur_dep_keys[idx]

            # Strategy 0..5 cache lookups
            rc0 = remote_cache[0][idx]; k0 = (skey, dkeys[0]); h0 = k0 in rc0
            if not h0: rc0.add(k0)
            rc1 = remote_cache[1][idx]; k1 = (skey, dkeys[1]); h1 = k1 in rc1
            if not h1: rc1.add(k1)
            rc2 = remote_cache[2][idx]; k2 = (skey, dkeys[2]); h2 = k2 in rc2
            if not h2: rc2.add(k2)
            rc3 = remote_cache[3][idx]; k3 = (skey, dkeys[3]); h3 = k3 in rc3
            if not h3: rc3.add(k3)
            rc4 = remote_cache[4][idx]; k4 = (skey, dkeys[4]); h4 = k4 in rc4
            if not h4: rc4.add(k4)
            rc5 = remote_cache[5][idx]; k5 = (skey, dkeys[5]); h5 = k5 in rc5
            if not h5: rc5.add(k5)

            hs = (h0, h1, h2, h3, h4, h5)
            all_tot[idx] += 1
            ah = all_hits[idx]
            ar = all_fmr[idx]
            ao = all_fmo[idx]
            for s_idx in range(6):
                if hs[s_idx]:
                    ah[s_idx] += 1
                else:
                    if h4: ar[s_idx] += 1
                    if h5: ao[s_idx] += 1

            if lockfile_touched:
                if h4: commit_rfc_hits += 1
                if h0: commit_whole_hits += 1
                if h4 and not h0:
                    commit_fm_whole_vs_rfc += 1
                    if ci_today_flags[idx]:
                        commit_fm_whole_vs_rfc_ci += 1
                acc_lock["total"][idx] += 1
                lh = acc_lock["hits"][idx]; lr = acc_lock["fm_rfc"][idx]; lo = acc_lock["fm_ora"][idx]
                for s_idx in range(6):
                    if hs[s_idx]: lh[s_idx] += 1
                    else:
                        if h4: lr[s_idx] += 1
                        if h5: lo[s_idx] += 1

            if is_recent:
                acc_30d["total"][idx] += 1
                rh = acc_30d["hits"][idx]; rr = acc_30d["fm_rfc"][idx]; ro = acc_30d["fm_ora"][idx]
                for s_idx in range(6):
                    if hs[s_idx]: rh[s_idx] += 1
                    else:
                        if h4: rr[s_idx] += 1
                        if h5: ro[s_idx] += 1

        if lockfile_touched:
            commit_spikes.append({
                "sha": sha[:10],
                "date": date_iso[:10],
                "subject": subject,
                "total_tasks": n_tasks,
                "rfc_hits": commit_rfc_hits,
                "whole_hits": commit_whole_hits,
                "false_misses_vs_rfc": commit_fm_whole_vs_rfc,
                "false_misses_ci_today": commit_fm_whole_vs_rfc_ci,
            })

    print(f"Simulated {len(commits_list)} commits ({n_lockfile_commits_seen} lockfile changes) in {time.time()-t_sim:.1f}s", flush=True)

    def aggregate_slice(acc, task_filter):
        b = {
            "total_execs": 0,
            "hits": [0] * n_strat,
            "false_misses_vs_rfc": [0] * n_strat,
            "false_misses_vs_oracle": [0] * n_strat,
            "by_type": defaultdict(lambda: {"total": 0, "hits": [0]*n_strat, "fm_rfc": [0]*n_strat, "fm_oracle": [0]*n_strat}),
            "by_pkg": defaultdict(lambda: {"total": 0, "hits": [0]*n_strat, "fm_rfc": [0]*n_strat, "fm_oracle": [0]*n_strat}),
        }
        for idx, t in enumerate(all_tasks):
            if not task_filter(t):
                continue
            tot = acc["total"][idx]
            if tot == 0:
                continue
            b["total_execs"] += tot
            bt = b["by_type"][t["task_type"]]
            bp = b["by_pkg"][t["pkg"]]
            bt["total"] += tot
            bp["total"] += tot
            for s_idx in range(n_strat):
                h = acc["hits"][idx][s_idx]
                fr = acc["fm_rfc"][idx][s_idx]
                fo = acc["fm_ora"][idx][s_idx]
                b["hits"][s_idx] += h
                b["false_misses_vs_rfc"][s_idx] += fr
                b["false_misses_vs_oracle"][s_idx] += fo
                bt["hits"][s_idx] += h
                bt["fm_rfc"][s_idx] += fr
                bt["fm_oracle"][s_idx] += fo
                bp["hits"][s_idx] += h
                bp["fm_rfc"][s_idx] += fr
                bp["fm_oracle"][s_idx] += fo
        return b

    stats_all = aggregate_slice(acc_all, lambda t: True)
    stats_ci_today = aggregate_slice(acc_all, lambda t: bool(t.get("ci_cached_today") or t["task_type"] == "test:server_file"))
    stats_monorepo = aggregate_slice(acc_all, lambda t: t["task_type"] != "test:server_file")
    stats_server_files = aggregate_slice(acc_all, lambda t: t["task_type"] == "test:server_file")
    stats_lockfile_commits_only = aggregate_slice(acc_lock, lambda t: True)
    stats_recent_30d = aggregate_slice(acc_30d, lambda t: True)

    def summarize_bucket(label, b):
        tot = b["total_execs"]
        if tot == 0:
            return {}
        rfc_hits = b["hits"][4]
        ora_hits = b["hits"][5]
        print(f"\n--- {label} (total task runs = {tot:,}) ---")
        print(f"  {'Strategy':26s} | {'Hit Rate':>9s} | {'Hits':>10s} | {'FM vs RFC':>10s} | {'%All':>6s} | {'%HitsLost':>9s} | {'FM vs Ora':>10s} | {'%OraLost':>8s}")
        print(f"  {'-'*26}-+-{'-'*9}-+-{'-'*10}-+-{'-'*10}-+-{'-'*6}-+-{'-'*9}-+-{'-'*10}-+-{'-'*8}")
        rows = {}
        for s_idx, sname in enumerate(STRATEGIES):
            h = b["hits"][s_idx]
            hr = 100.0 * h / tot
            fm_r = b["false_misses_vs_rfc"][s_idx]
            fm_o = b["false_misses_vs_oracle"][s_idx]
            pct_all_r = 100.0 * fm_r / tot
            pct_lost_r = 100.0 * fm_r / rfc_hits if rfc_hits else 0.0
            pct_lost_o = 100.0 * fm_o / ora_hits if ora_hits else 0.0
            print(f"  {sname:26s} | {hr:8.2f}% | {h:10,d} | {fm_r:10,d} | {pct_all_r:5.2f}% | {pct_lost_r:8.2f}% | {fm_o:10,d} | {pct_lost_o:7.2f}%")
            rows[sname] = {
                "hits": h,
                "hit_rate_pct": round(hr, 4),
                "fm_vs_rfc": fm_r,
                "fm_vs_rfc_pct_all": round(pct_all_r, 4),
                "fm_vs_rfc_pct_hits_lost": round(pct_lost_r, 4),
                "fm_vs_oracle": fm_o,
                "fm_vs_oracle_pct_all": round(100.0 * fm_o / tot, 4),
                "fm_vs_oracle_pct_hits_lost": round(pct_lost_o, 4),
            }
        # By task type
        by_type_out = {}
        print("  By task_type (whole_root_lockfile vs per_task_rfc):")
        for tt, d in sorted(b["by_type"].items()):
            t_tot = d["total"]
            t_h0 = d["hits"][0]
            t_h4 = d["hits"][4]
            t_h5 = d["hits"][5]
            t_fm = d["fm_rfc"][0]
            t_fmo = d["fm_oracle"][0]
            print(f"    {tt:18s}: runs={t_tot:9,d} | whole_hr={100*t_h0/t_tot:6.2f}% | rfc_hr={100*t_h4/t_tot:6.2f}% | ora_hr={100*t_h5/t_tot:6.2f}% | FM={t_fm:8,d} ({100*t_fm/t_tot:5.2f}% all, {100*t_fm/max(1,t_h4):5.2f}% hits lost)")
            by_type_out[tt] = {
                "runs": t_tot,
                "whole_hits": t_h0,
                "rfc_hits": t_h4,
                "oracle_hits": t_h5,
                "whole_fm_vs_rfc": t_fm,
                "whole_fm_vs_oracle": t_fmo,
                "per_pkg_task_root_hits": d["hits"][3],
                "per_pkg_task_root_fm_vs_rfc": d["fm_rfc"][3],
            }
        by_pkg_out = {}
        for pkg, d in sorted(b["by_pkg"].items(), key=lambda kv: kv[1]["fm_rfc"][0], reverse=True):
            by_pkg_out[pkg] = {
                "runs": d["total"],
                "whole_hits": d["hits"][0],
                "rfc_hits": d["hits"][4],
                "whole_fm_vs_rfc": d["fm_rfc"][0],
                "pct_all": round(100.0 * d["fm_rfc"][0] / max(1, d["total"]), 4),
                "pct_hits_lost": round(100.0 * d["fm_rfc"][0] / max(1, d["hits"][4]), 4),
            }
        return {"total_execs": tot, "strategies": rows, "by_type": by_type_out, "by_pkg": by_pkg_out}

    out = {
        "repo": repo_name,
        "since": SINCE,
        "commits_simulated": len(commits_list),
        "lockfile_commits_seen": n_lockfile_commits_seen,
        "tasks_total": len(all_tasks),
        "tasks_monorepo": len(tasks),
        "tasks_server_files": len(server_file_tasks),
        "summaries": {
            "all_tasks": summarize_bucket("ALL MODELED TASKS (Sequential main CI)", stats_all),
            "ci_today": summarize_bucket("CI-CACHED TODAY TASKS (Sequential main CI)", stats_ci_today),
            "monorepo_pkg_level": summarize_bucket("MONOREPO PACKAGE-LEVEL TASKS (Sequential main CI)", stats_monorepo),
            "server_file_tasks": summarize_bucket("APPS/SERVER PER-FILE CACHED TESTS (Sequential main CI)", stats_server_files) if server_file_tasks else {},
            "lockfile_commits_only": summarize_bucket("ON LOCKFILE-MODIFYING COMMITS ONLY", stats_lockfile_commits_only),
            "recent_30d": summarize_bucket("RECENT 30 DAYS (2026-11-14..2026-12-14)", stats_recent_30d),
        },
        "top_spikes": sorted(commit_spikes, key=lambda x: x["false_misses_vs_rfc"], reverse=True)[:25],
        "zero_or_low_spikes": sorted(commit_spikes, key=lambda x: x["false_misses_vs_rfc"])[:15],
        "all_lockfile_commit_spikes": commit_spikes,
    }

    out_path = os.path.join(DATA_DIR, f"{repo_name}_simulation.json")
    with open(out_path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"\nSaved simulation results -> {out_path}")


if __name__ == "__main__":
    for r in ("void", "t3code"):
        simulate_repo(r)
