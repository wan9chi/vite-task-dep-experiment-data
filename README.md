# `node_modules` Layout & Lockfile Experiment Data

Raw empirical data collected across JavaScript/TypeScript package managers, `node_modules` linker configurations, `fspy` filesystem traces, and real-world open-source monorepo lockfile histories.

All local filesystem paths in traces and package-manager state files have been sanitized (`/workspace` for each experiment workspace root, `/home/user` for the user home directory).

---

## Directory Structure

### 1. `layouts/` — Package Manager Layouts & `fspy` Traces (14 Workspaces)

Each subdirectory is a small monorepo (`packages/lib`, `packages/app`, `packages/other`) installed under a different package manager or linker configuration:

| Directory | Package Manager / Configuration | `fspy` Traces Included |
|---|---|---|
| `pnpm-isolated` | pnpm 11 (`node-linker=isolated`, `enable-global-virtual-store=false`) | `trace_run.csv`, `trace_esbuild.csv`, `trace_bin_esbuild.csv` |
| `pnpm-gvs` | pnpm 11 (`enable-global-virtual-store=true`) | `trace_run.csv`, `trace_esbuild.csv`, `trace_bin_esbuild.csv` |
| `pnpm-hoisted` | pnpm 11 (`node-linker=hoisted`) | `trace_run.csv`, `trace_esbuild.csv` |
| `pnpm-v10` | pnpm 10 | — |
| `pnpm-v12` | pnpm 12 | — |
| `pnpm-tsc` | pnpm 11 with TypeScript (`tsc --noEmit`) | `trace_tsc.csv` |
| `pnpm-advanced` | pnpm 11 with `patchedDependencies`, `file:`, and `link:` dependencies | `trace_run.csv` |
| `npm-ws` | npm workspaces | `trace_run.csv`, `trace_esbuild.csv`, `trace_bin_esbuild.csv` |
| `yarn-v1` | Yarn Classic (v1) | `trace_run.csv`, `trace_esbuild.csv` |
| `yarn-v4-nm` | Yarn Berry (v4, `nodeLinker: node-modules`) | `trace_run.csv`, `trace_esbuild.csv` |
| `yarn-v4-pnpm` | Yarn Berry (v4, `nodeLinker: pnpm`) | `trace_run.csv`, `trace_esbuild.csv` |
| `yarn-v4-pnp` | Yarn Berry (v4, `nodeLinker: pnp`) | `trace_run.csv` |
| `bun-isolated` | Bun (`linker = "isolated"`) | `trace_run.csv`, `trace_esbuild.csv` |
| `bun-hoisted` | Bun (`linker = "hoisted"`) | `trace_run.csv`, `trace_esbuild.csv` |

Inside each workspace directory:
- Source files, `package.json` manifests, PM config files (`.npmrc`, `.yarnrc.yml`, `bunfig.toml`, `pnpm-workspace.yaml`), and root lockfiles (`pnpm-lock.yaml`, `package-lock.json`, `yarn.lock`, `bun.lock`, `.pnp.cjs`).
- `node_modules_tree.txt`: Complete sorted snapshot of `node_modules/` directories (`D`), files (`F`), and symlinks (`L path -> target`) across the root and workspace packages.
- `node_modules_state/`: Extracted package-manager state files inside `node_modules/` (such as `.pnpm/lock.yaml`, `.modules.yaml`, `.package-map.json`, `.package-lock.json`, `.yarn-state.yml`, `.yarn-integrity`, `.pnpm-workspace-state-v1.json`) and generated text `.bin/*` shims where applicable.
- `traces/*.csv`: Raw `fspy` path-access logs captured on macOS arm64 for:
  - `trace_run.csv`: running `node packages/app/run.mjs` (imports workspace dep `@exp/lib` → `debug` → `ms`, aliased `my-ms`, `postcss`, `postcss-nested`)
  - `trace_esbuild.csv`: running `node packages/app/run_esbuild.mjs` (imports `esbuild` with platform-specific optional binary)
  - `trace_bin_esbuild.csv`: executing `esbuild` via `node_modules/.bin/esbuild`
  - `trace_tsc.csv`: running `tsc --noEmit` in `pnpm-tsc`

### 2. `pnpm-install-variants/` — Same `pnpm-lock.yaml` Under 9 Install Flags/Configs

Captures `node_modules_tree.txt` and `node_modules_state/` (`.pnpm/lock.yaml`, `.modules.yaml`, `.package-map.json`) for the exact same workspace and `pnpm-lock.yaml` installed under different pnpm flags:
- `baseline`, `filter_app` (`--filter @exp/app...`), `prod` (`--prod`), `hoisted_linker` (`node-linker=hoisted`), `no_hoist` (`hoist=false`), `shamefully_hoist` (`shamefully-hoist=true`), `os_linux_x64`, `linux_x64_flag`, `win32_x64_flag`.

### 3. `real-world-lockfile-data/` — Real Open-Source Monorepo Measurements

- `churn_stats.json`: Lockfile commit frequency, bot vs. human share, PR straddle rate, and open-PR staleness across 13 open-source repositories (`voidzero-dev/vite-task`, `voidzero-dev/vite-plus`, `vitejs/vite`, `vitest-dev/vitest`, `withastro/astro`, `pnpm/pnpm`, `vercel/turborepo`, `vercel/next.js`, `nrwl/nx`, `storybookjs/storybook`, `calcom/cal.com`, `npm/cli`, `anomalyco/opencode`).
- `commit_impact/*.json`: Per-commit dependency-graph change measurements across sampled lockfile commits in `voidzero-dev/vite-plus`, `vitejs/vite`, `vitest-dev/vitest`, `withastro/astro`, `voidzero-dev/vite-task`, `vercel/next.js`, `pnpm/pnpm`, and `npm/cli`:
  - `workspace_pkg_closures_changed_pct`: percentage of non-root workspace packages whose combined transitive dependency closure changed.
  - `workspace_pkg_plus_root_global_changed_pct`: same, if any root dependency change is treated as invalidating all packages.
  - `direct_dep_entries_changed_pct`: percentage of `(importer, direct_dep)` pairs whose transitive dependency closure changed.
  - `lockfile_snapshots_changed_pct`: percentage of individual lockfile snapshots whose identity/dependencies changed.
- `sample_lockfiles/`: Real-world lockfile samples (`vite-task` 227 KB, `npm/cli` 427 KB, `astro` 882 KB, `nx` 2.1 MB) for parser benchmarking and format inspection.

### 4. `real-world-remote-cache/` — Remote-Cache Workloads of Two Live `vp run` Monorepos

Measurements from two public pnpm v12 monorepos that use `vp run` remote caching in GitHub Actions (`pingdotgg/t3code` and `voidzero-dev/void`), over a 91-day window (`2026-09-14` – `2026-12-14`):

- `data/*_lockfile_anatomy.json`: Every lockfile-modifying first-parent commit on `main`, with changed importers, changed direct/transitive dependencies per importer, and a change category (single package, narrow subset, root toolchain, bulk/automated update, metadata-only).
- `data/*_github_ci.json`: Sampled GitHub Actions workflow runs (push and pull request), PR metadata, and per-job timing samples.
- `data/*_ci_pr_analysis.json`: Derived PR/CI statistics (PR-to-main run ratio, runs per PR, fork share, lockfile change rate, cache-lag probabilities).
- `data/*_simulation.json`: Simulated cache hit/miss outcomes per commit and task under several dependency-fingerprint granularities, including per-lockfile-commit spikes.
- `scripts/`: The fetch, analysis, and simulation scripts that produced the data (expect local clones of both repositories and a `SCRATCH` environment variable).

### 5. `scripts/`

- `setup_workspaces.py`: Script that generates the base 6 multi-PM monorepo fixtures (`pnpm-isolated`, `pnpm-gvs`, `pnpm-hoisted`, `npm-ws`, `bun-isolated`, `bun-hoisted`).
