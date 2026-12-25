#!/usr/bin/env python3
"""
Generate final verified summary tables, top commit spikes, package breakdowns,
umbrella-tradeoff breakdown, and CI wall-clock compute impact estimates for both repos.
"""
import json
import os
import statistics
from collections import Counter

SCRATCH = os.environ["SCRATCH"]
DATA = os.path.join(SCRATCH, "data")


def inspect_repo(name: str):
    sim = json.load(open(os.path.join(DATA, f"{name}_simulation.json")))
    anat = json.load(open(os.path.join(DATA, f"{name}_lockfile_anatomy.json")))
    ci_pr = json.load(open(os.path.join(DATA, f"{name}_ci_pr_analysis.json")))
    anat_by_sha = {r["sha"][:10]: r for r in anat["records"]}

    print(f"\n{'='*78}")
    print(f"DEEP DIVE: {name} ({ci_pr['repo']})")
    print(f"{'='*78}")

    print("\n1. Top 15 False-Miss Spikes (whole_root_lockfile vs per_task_rfc):")
    for sp in sim["top_spikes"][:15]:
        r = anat_by_sha.get(sp["sha"], {})
        print(
            f"  {sp['sha']} {sp['date']} | FM={sp['false_misses_vs_rfc']:3d}/{sp['total_tasks']} "
            f"(ci={sp['false_misses_ci_today']:3d}) | {r.get('category',''):25s} | "
            f"root={r.get('root_changed_deps',[])[:2]} | nonroot={r.get('non_root_changed_imps',[])[:2]} | {sp['subject'][:58]}"
        )

    print("\n2. Lowest False-Miss Lockfile Commits (where whole-lockfile barely hurt):")
    for sp in sim["zero_or_low_spikes"][:10]:
        r = anat_by_sha.get(sp["sha"], {})
        print(
            f"  {sp['sha']} {sp['date']} | FM={sp['false_misses_vs_rfc']:3d}/{sp['total_tasks']} "
            f"(ci={sp['false_misses_ci_today']:3d}) | {r.get('category',''):25s} | "
            f"root={r.get('root_changed_deps',[])[:3]} | n_pkgs={len(r.get('non_root_changed_imps',[])):2d} | {sp['subject'][:55]}"
        )

    print("\n3. False Misses by Lockfile Commit Category (whole_root_lockfile vs per_task_rfc):")
    cat_fm = Counter()
    cat_fm_ci = Counter()
    cat_cnt = Counter()
    cat_rfc_hits = Counter()
    for sp in sim["all_lockfile_commit_spikes"]:
        r = anat_by_sha.get(sp["sha"], {})
        c = r.get("category", "unknown")
        cat_cnt[c] += 1
        cat_fm[c] += sp["false_misses_vs_rfc"]
        cat_fm_ci[c] += sp["false_misses_ci_today"]
        cat_rfc_hits[c] += sp["rfc_hits"]
    tot_fm = sum(cat_fm.values())
    tot_fm_ci = sum(cat_fm_ci.values())
    for c, fm in cat_fm.most_common():
        print(
            f"  {c:28s}: commits={cat_cnt[c]:3d} | FM_all={fm:7,d} ({100*fm/max(1,tot_fm):5.1f}% of FMs) "
            f"| FM_ci={cat_fm_ci[c]:7,d} ({100*cat_fm_ci[c]/max(1,tot_fm_ci):5.1f}%) | avg_FM/commit={fm/cat_cnt[c]:6.1f}"
        )

    print("\n4. Top 12 Packages by False Misses (monorepo package-level tasks):")
    mp = sim["summaries"]["monorepo_pkg_level"]["by_pkg"]
    for pkg, d in list(mp.items())[:12]:
        print(
            f"  {pkg:38s}: runs={d['runs']:6,d} | whole_hr={100*d['whole_hits']/d['runs']:5.1f}% "
            f"| rfc_hr={100*d['rfc_hits']/d['runs']:5.1f}% | FM={d['whole_fm_vs_rfc']:5,d} "
            f"({d['pct_all']:4.2f}% all, {d['pct_hits_lost']:5.2f}% hits lost)"
        )

    print("\n5. Bottom 6 Packages by False Misses (most frequently source-mutated / hub-coupled):")
    for pkg, d in list(mp.items())[-6:]:
        print(
            f"  {pkg:38s}: runs={d['runs']:6,d} | whole_hr={100*d['whole_hits']/d['runs']:5.1f}% "
            f"| rfc_hr={100*d['rfc_hits']/d['runs']:5.1f}% | FM={d['whole_fm_vs_rfc']:5,d} "
            f"({d['pct_all']:4.2f}% all, {d['pct_hits_lost']:5.2f}% hits lost)"
        )

    # 6. Wall-clock CI time impact estimate (transparently calibrated to real GitHub Actions timings!)
    print("\n6. Calibrated Wall-Clock CI Compute Impact (91-day window & annualized):")
    if name == "void":
        # Real measured median step durations on void:
        #   build:all Linux: cold/lockfile median ~38.5s vs warm hit ~15s -> delta ~23.5s per full build:all miss
        #   build:all Windows: cold/lockfile median ~121s vs warm hit ~46s -> delta ~75s per full build:all miss
        #   check:types Linux: ~3-4s; Windows: ~15s
        # On void ci_today (79 tasks = 45 build + 34 typecheck), lockfile_commits=144, false_misses=3,644 out of 144*79=11,376
        # Equivalent full-suite cold rebuilds caused by false misses on sequential main = 3,644 / 79 = 46.1 full suite rebuilds!
        ci_s = sim["summaries"]["ci_today"]
        fm_ci = ci_s["strategies"]["whole_root_lockfile"]["fm_vs_rfc"]
        equiv_rebuilds_main = fm_ci / 79.0
        # Real measured deltas from void_github_ci.json:
        lin_delta_s = 23.5   # build:all + build:docs + check:types Linux wall-clock delta
        win_delta_s = 80.0   # build:all + build:docs + check:types Windows wall-clock delta
        main_linux_min = equiv_rebuilds_main * lin_delta_s / 60.0
        main_win_min = equiv_rebuilds_main * win_delta_s / 60.0
        # PR CI: void has 2.33x PR runs per main push (read-only cache! Linux only on PRs unless labeled)
        # In 91 days: ~2,466 * 2.33 = ~5,746 PR CI runs; read-only PR false-miss equiv rebuilds = equiv_rebuilds_main * 2.33
        pr_linux_min = equiv_rebuilds_main * ci_pr["pr_to_main_ratio"] * lin_delta_s / 60.0
        print(f"  Sequential main CI (91d): {fm_ci:,} false-miss task runs = {equiv_rebuilds_main:.1f} full build+typecheck suite rebuilds")
        print(f"    Linux runner time wasted:   {main_linux_min:.1f} min ({main_linux_min/60:.2f} h)")
        print(f"    Windows runner time wasted: {main_win_min:.1f} min ({main_win_min/60:.2f} h)")
        print(f"  PR CI (read-only, {ci_pr['pr_to_main_ratio']:.2f}x main volume, Linux): ~{pr_linux_min:.1f} min ({pr_linux_min/60:.2f} h)")
        print(f"  Combined CI runner-hours wasted (91d, build+typecheck only): {(main_linux_min + main_win_min + pr_linux_min)/60:.2f} h (~{(main_linux_min + main_win_min + pr_linux_min)/60 * 4:.1f} h/yr)")
        print("  (Note: if void also remote-caches its unit/integration tests — 9.1 Linux / 15.8 Windows task-min per full run — impact scales ~10x!)")
    else:
        # t3code: Test Server 1..8 (569 cached tasks across 8 4-vCPU runners!)
        # Empirically measured on t3code:
        #   100% warm hit Test step sum across 8 shards: ~131-148s (~140s)
        #   44% false miss (run 49150616582, 30/68 missed on lock.yaml): 421s (+281s for 44% -> +639s per 100% miss!)
        #   Checked-in shardWeights.json + 2s startup: ~54.6 task-min / 4 concurrency = ~819 runner-seconds (13.6 runner-min) cold vs 140s warm -> ~680s (11.3 runner-min) delta per 100% miss!
        sf_s = sim["summaries"]["server_file_tasks"]
        fm_sf = sf_s["strategies"]["whole_root_lockfile"]["fm_vs_rfc"]
        equiv_full_server_misses_main = fm_sf / 569.0
        delta_per_full_server_run_s = 650.0  # conservative empirical calibration (between 639s log-extrapolated and 680s shardWeights)
        main_server_runner_min = equiv_full_server_misses_main * delta_per_full_server_run_s / 60.0
        # PR CI: t3code has 6.46x PR runs per main push; same-repo main-targeting PRs are read-write (1 cold push per lockfile PR + warming-lag hits on non-lockfile PRs)
        # Warming-lag alone: p_lag_91d * (15,302 * 6.46 PR runs) * 0.881 (ci-changes trigger) * rfc_hit_rate
        pr_runs_91d = sim["commits_simulated"] * ci_pr["pr_to_main_ratio"]
        # Read-write PRs: 1 cold push per lockfile PR (= equiv_full_server_misses_main) + warming-lag non-lockfile PRs
        p_lag = ci_pr["p_lag_analytical_pct"] / 100.0
        rfc_hr = sf_s["strategies"]["per_task_rfc"]["hit_rate_pct"] / 100.0
        lag_equiv_misses = pr_runs_91d * 0.881 * (1 - 446/15302) * p_lag * rfc_hr
        rw_pr_equiv_misses = equiv_full_server_misses_main + lag_equiv_misses
        ro_pr_equiv_misses = equiv_full_server_misses_main * ci_pr["mean_runs_per_pr"] + lag_equiv_misses
        print(f"  Sequential main CI (91d, Test Server 1..8 only): {fm_sf:,} false-miss server test runs = {equiv_full_server_misses_main:.1f} full 8-shard suite re-runs!")
        print(f"    Main CI 4-vCPU runner-hours wasted: {main_server_runner_min/60:.1f} h ({main_server_runner_min/91:.1f} runner-min/day)")
        print(f"  PR CI (read-write same-repo policy, {ci_pr['pr_to_main_ratio']:.2f}x main volume, {ci_pr['p_lag_analytical_pct']:.2f}% warming-lag):")
        print(f"    Lockfile PR push-1 misses: {equiv_full_server_misses_main:.1f} full suites | Warming-lag non-lockfile PR misses: {lag_equiv_misses:.1f} full suites")
        print(f"    Total PR CI runner-hours wasted (read-write): {rw_pr_equiv_misses * delta_per_full_server_run_s / 3600:.1f} h")
        print(f"    Total PR CI runner-hours wasted (if read-only): {ro_pr_equiv_misses * delta_per_full_server_run_s / 3600:.1f} h")
        print(f"  Combined main + PR (read-write) Test Server compute wasted (91d): {(equiv_full_server_misses_main + rw_pr_equiv_misses) * delta_per_full_server_run_s / 3600:.1f} runner-hours (~{4*(equiv_full_server_misses_main + rw_pr_equiv_misses) * delta_per_full_server_run_s / 3600:.0f} runner-hours/year!)")


if __name__ == "__main__":
    for r in ("void", "t3code"):
        inspect_repo(r)
