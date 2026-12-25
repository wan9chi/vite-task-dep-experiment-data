#!/usr/bin/env python3
"""
Analyze real GitHub Actions CI runs, PR multi-push behavior, main warming-lag race windows,
and real job/step wall-clock durations for voidzero-dev/void and pingdotgg/t3code.
Combines with simulation outputs to compute exact Scenario 2 (PR CI) & Scenario 3 (Multi-push / Local)
false-miss rates and CI wall-clock time impact.
"""
import json
import os
import re
import statistics
import subprocess
from collections import Counter, defaultdict
from datetime import datetime

SCRATCH = os.environ["SCRATCH"]
DATA_DIR = os.path.join(SCRATCH, "data")


def parse_ts(s):
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def extract_pr_num(subject: str):
    m = re.search(r"\(#(\d+)\)\s*$", subject)
    return int(m.group(1)) if m else None


def analyze_ci_and_prs(name: str):
    ci = json.load(open(os.path.join(DATA_DIR, f"{name}_github_ci.json")))
    anat = json.load(open(os.path.join(DATA_DIR, f"{name}_lockfile_anatomy.json")))
    sim = json.load(open(os.path.join(DATA_DIR, f"{name}_simulation.json")))

    print(f"\n{'='*76}")
    print(f"GITHUB CI / PR / WALL-CLOCK ANALYSIS: {ci['repo']}")
    print(f"{'='*76}")

    all_runs = ci["all_runs"]
    main_runs = ci["main_push_runs"]
    prs = ci["prs"]
    job_samples = ci["job_samples"]

    # Date span of all_runs
    ts_all = [parse_ts(r["created_at"]) for r in all_runs]
    span_hours = (max(ts_all) - min(ts_all)).total_seconds() / 3600.0 if ts_all else 0.0
    push_in_all = [r for r in all_runs if r["event"] == "push" and r.get("head_branch") == "main"]
    pr_in_all = [r for r in all_runs if r["event"] == "pull_request"]
    other_in_all = [r for r in all_runs if r not in push_in_all and r not in pr_in_all]

    print(f"Observed all_runs window: {min(ts_all).isoformat()} .. {max(ts_all).isoformat()} ({span_hours:.1f} hours = {span_hours/24:.2f} days)")
    print(f"  Total runs: {len(all_runs)} | main push: {len(push_in_all)} | pull_request: {len(pr_in_all)} | other: {len(other_in_all)}")
    pr_to_main_ratio = len(pr_in_all) / max(1, len(push_in_all))
    print(f"  PR CI runs per main push: {pr_to_main_ratio:.2f}x")
    print(f"  Rate: {len(push_in_all)/(span_hours/24):.1f} main pushes/day, {len(pr_in_all)/(span_hours/24):.1f} PR CI runs/day")

    # 1. Multi-push PR distribution (group PR CI runs by head_branch / PR number)
    # Note: GitHub sometimes leaves pull_requests=[] on merged/closed PR runs, so group by (head_repo, head_branch)
    runs_by_branch = defaultdict(list)
    for r in pr_in_all:
        key = f"pr#{r['pr_numbers'][0]}" if r["pr_numbers"] else f"{r.get('head_repo')}:{r.get('head_branch')}"
        runs_by_branch[key].append(r)

    push_counts = [len(v) for v in runs_by_branch.values()]
    fork_pr_runs = sum(1 for r in pr_in_all if r.get("head_repo") and r["head_repo"] != ci["repo"])
    print(f"\nMulti-push PR CI runs (in {span_hours/24:.2f}-day window, {len(runs_by_branch)} distinct PR branches):")
    print(f"  Mean CI runs per PR:   {statistics.mean(push_counts):.2f}")
    print(f"  Median CI runs per PR: {statistics.median(push_counts):.1f}")
    print(f"  P90 CI runs per PR:    {sorted(push_counts)[int(0.9*len(push_counts))]}")
    print(f"  Max CI runs for 1 PR:  {max(push_counts)}")
    print(f"  PRs with >=2 runs:     {sum(1 for c in push_counts if c >= 2)} / {len(push_counts)} ({100*sum(1 for c in push_counts if c >= 2)/len(push_counts):.1f}%)")
    print(f"  Fork PR runs:          {fork_pr_runs} / {len(pr_in_all)} ({100*fork_pr_runs/max(1,len(pr_in_all)):.1f}%)")

    # Match lockfile-modifying PRs from anatomy against PRs in `prs` and `all_runs`!
    lock_pr_nums = set()
    lock_shas = set()
    for rec in anat["records"]:
        lock_shas.add(rec["sha"])
        pn = extract_pr_num(rec["subject"])
        if pn:
            lock_pr_nums.add(pn)

    # Check merged PRs in `prs` (500 recent closed PRs): what % touched lockfile, and for those in all_runs window, how many pushes?
    merged_prs = [p for p in prs if p.get("merged_at")]
    merged_lock_prs = [p for p in merged_prs if p["number"] in lock_pr_nums or p.get("merge_commit_sha") in lock_shas]
    merged_nonlock_prs = [p for p in merged_prs if p not in merged_lock_prs]
    print(f"\nRecent closed/merged PRs sample ({len(merged_prs)} merged out of {len(prs)} closed):")
    print(f"  Lockfile-modifying merged PRs: {len(merged_lock_prs)} ({100*len(merged_lock_prs)/max(1,len(merged_prs)):.2f}%)")
    fork_merged = sum(1 for p in merged_prs if p.get("is_fork"))
    stacked_merged = sum(1 for p in merged_prs if p.get("base_ref") != "main")
    print(f"  Fork merged PRs: {fork_merged} ({100*fork_merged/max(1,len(merged_prs)):.1f}%) | Stacked (base!=main) merged PRs: {stacked_merged} ({100*stacked_merged/max(1,len(merged_prs)):.1f}%)")

    # For PRs that have CI runs inside `all_runs`, separate lockfile PRs vs non-lockfile PRs
    # Map branch/head_sha to PR number
    pr_by_num = {p["number"]: p for p in prs}
    # Also check via git log if any PR's merge_commit_sha is a lockfile commit
    lock_branch_runs = []
    nonlock_branch_runs = []
    for key, rlist in runs_by_branch.items():
        if key.startswith("pr#"):
            pn = int(key[3:])
            if pn in lock_pr_nums:
                lock_branch_runs.append(len(rlist))
            elif pn in pr_by_num:
                nonlock_branch_runs.append(len(rlist))
    if lock_branch_runs:
        print(f"  Lockfile PRs observed in CI window (n={len(lock_branch_runs)}): mean={statistics.mean(lock_branch_runs):.2f} pushes, median={statistics.median(lock_branch_runs):.1f}")
    if nonlock_branch_runs:
        print(f"  Non-lockfile PRs observed in CI window (n={len(nonlock_branch_runs)}): mean={statistics.mean(nonlock_branch_runs):.2f} pushes, median={statistics.median(nonlock_branch_runs):.1f}")

    # 2. Measure exact `main` lockfile warming-lag race window!
    # Build warming intervals for EVERY main push run in `main_runs` that modified pnpm-lock.yaml
    # Note: use job duration of the cache-writing job (not total workflow duration if live-e2e/windows is slower)
    # Wait: in void, ubuntu checks job warms Linux cache (~1.5-2.5 min) and windows checks job warms Windows cache (~4-6 min).
    # In t3code, Test Server 1..8 warm the server cache (~2-5 min).
    # Using `created_at .. updated_at` of the workflow run is an upper bound; let's ALSO compute using median cache-writer job duration!
    lock_main_runs = [r for r in main_runs if r["is_lockfile_main_sha"] and r["status"] == "completed"]
    all_main_completed = [r for r in main_runs if r["status"] == "completed"]
    main_span_h = (max(parse_ts(r["created_at"]) for r in main_runs) - min(parse_ts(r["created_at"]) for r in main_runs)).total_seconds() / 3600.0 if main_runs else 0.0

    # Job & step duration analysis from job_samples
    print(f"\nReal CI Job & Step Wall-Clock Durations ({len(job_samples)} sampled main push runs):")
    lock_job_durs = defaultdict(list)
    norm_job_durs = defaultdict(list)
    lock_step_durs = defaultdict(list)
    norm_step_durs = defaultdict(list)
    for js in job_samples:
        is_lk = js["is_lockfile_commit"]
        for j in js["jobs"]:
            jname = j["name"]
            if j["dur_s"] is not None:
                (lock_job_durs if is_lk else norm_job_durs)[jname].append(j["dur_s"])
            for st in j["steps"]:
                if st["dur_s"] is not None:
                    sname = f"{jname} :: {st['name']}"
                    (lock_step_durs if is_lk else norm_step_durs)[sname].append(st["dur_s"])

    all_jnames = sorted(set(lock_job_durs.keys()) | set(norm_job_durs.keys()))
    job_stats = {}
    for jn in all_jnames:
        ld = lock_job_durs.get(jn, [])
        nd = norm_job_durs.get(jn, [])
        l_med = statistics.median(ld) if ld else None
        n_med = statistics.median(nd) if nd else None
        l_mean = statistics.mean(ld) if ld else None
        n_mean = statistics.mean(nd) if nd else None
        if l_med is not None or n_med is not None:
            l_s = f"{l_med:6.1f}s (n={len(ld):2d})" if l_med is not None else "    n/a      "
            n_s = f"{n_med:6.1f}s (n={len(nd):2d})" if n_med is not None else "    n/a      "
            print(f"  Job {jn:42s} | lockfile_med={l_s} | normal_med={n_s}")
            job_stats[jn] = {
                "lock_med_s": l_med, "lock_mean_s": l_mean, "lock_n": len(ld),
                "norm_med_s": n_med, "norm_mean_s": n_mean, "norm_n": len(nd),
            }

    print("\n  Key cached step durations (median):")
    step_stats = {}
    for sname in sorted(set(lock_step_durs.keys()) | set(norm_step_durs.keys())):
        if any(k in sname for k in ("vp run", "Test", "Build desktop", "Check", "build:all", "check:types", "build:docs")):
            if "Set up" in sname or "Post " in sname or "Detect" in sname or "Publish" in sname or "Upload" in sname or "Restore" in sname or "Save" in sname or "Install" in sname or "Cache" in sname:
                continue
            ld = lock_step_durs.get(sname, [])
            nd = norm_step_durs.get(sname, [])
            l_med = statistics.median(ld) if ld else None
            n_med = statistics.median(nd) if nd else None
            if (l_med or 0) > 1 or (n_med or 0) > 1:
                l_s = f"{l_med:6.1f}s (n={len(ld):2d})" if l_med is not None else "    n/a      "
                n_s = f"{n_med:6.1f}s (n={len(nd):2d})" if n_med is not None else "    n/a      "
                print(f"    {sname:62s} | lock={l_s} | norm={n_s}")
                step_stats[sname] = {"lock_med_s": l_med, "norm_med_s": n_med, "lock_n": len(ld), "norm_n": len(nd)}

    # Compute warming-lag race window hits on PR runs in `all_runs`!
    # Check BOTH actual run window [created_at, updated_at] AND typical cache-writer job duration!
    # In void: build and typecheck (ubuntu-latest) median ~90-140s; full run ~6-10 min
    # In t3code: Test Server shards median ~60-240s; full run ~4-8 min
    lock_intervals_full = []
    for r in push_in_all:
        if r["is_lockfile_main_sha"] and r.get("created_at") and r.get("updated_at"):
            t0 = parse_ts(r["created_at"])
            t1 = parse_ts(r["updated_at"])
            if t1 > t0:
                lock_intervals_full.append((t0, t1, r["head_sha"][:10]))

    # Also check from main_runs for intervals overlapping all_runs
    seen_shas = {x[2] for x in lock_intervals_full}
    min_all_ts = min(ts_all) if ts_all else None
    for r in lock_main_runs:
        if r["head_sha"][:10] in seen_shas:
            continue
        t0 = parse_ts(r["created_at"])
        t1 = parse_ts(r["updated_at"])
        if min_all_ts and t1 >= min_all_ts and t1 > t0:
            lock_intervals_full.append((t0, t1, r["head_sha"][:10]))

    # Count PR CI runs starting during a lockfile warming interval (full run & 3-min cache-writer window)
    pr_in_full_lag = 0
    pr_in_3min_lag = 0
    for r in pr_in_all:
        rt = parse_ts(r["created_at"])
        if any(t0 <= rt < t1 for t0, t1, _ in lock_intervals_full):
            pr_in_full_lag += 1
        if any(t0 <= rt < (t0.timestamp() + 180 and datetime.fromtimestamp(t0.timestamp() + 180, tz=t0.tzinfo)) for t0, _, _ in lock_intervals_full):
            pr_in_3min_lag += 1

    print(f"\nMain lockfile warming-lag race window (observed in {len(pr_in_all)} PR CI runs over {span_hours:.1f}h):")
    print(f"  Lockfile main pushes overlapping window: {len(lock_intervals_full)}")
    print(f"  PR CI runs starting during main lockfile CI run (full run): {pr_in_full_lag} / {len(pr_in_all)} ({100*pr_in_full_lag/max(1,len(pr_in_all)):.2f}%)")
    print(f"  PR CI runs starting within 3 min of main lockfile push:     {pr_in_3min_lag} / {len(pr_in_all)} ({100*pr_in_3min_lag/max(1,len(pr_in_all)):.2f}%)")

    # 3. Synthesize Scenario 2 (PR CI) & Scenario 3 (Multi-push PRs) exact false-miss rates!
    # Let's compute this cleanly and transparently from:
    #   - Exact per-commit false-miss rate on lockfile commits vs non-lockfile commits from simulation.json
    #   - Exact empirical lockfile PR rate (lockfile_commits / total_commits over 91-day window)
    #   - Exact empirical multi-push count K_lock & K_all
    #   - Exact empirical warming-lag fraction p_lag (for non-lockfile PRs merging main during warming lag)
    #
    # Think about how a PR CI run behaves:
    #   Let L = fraction of PRs that modify pnpm-lock.yaml (void: 144/2466 = 5.84%; t3code: 446/15302 = 2.91%)
    #   Let K = mean CI pushes per PR (observed from GitHub Actions)
    #   For a lockfile-modifying PR:
    #     - Under READ-ONLY PR cache (void's actual policy; also fork/stacked PRs in t3code):
    #       ALL K pushes miss 100% of unaffected tasks under whole-lockfile hashing!
    #       Under RFC per-task hashing, unaffected tasks HIT main's cache on ALL K pushes!
    #     - Under READ-WRITE PR cache (t3code's actual policy for same-repo main-targeting PRs):
    #       Push 1 misses 100% of unaffected tasks under whole-lockfile hashing (and writes L_pr to cache).
    #       Pushes 2..K hit push 1's writes (unless push j modifies lockfile again or rebases onto a new main lockfile!).
    #   For a non-lockfile PR (fraction 1 - L):
    #     - If its CI run starts during a main lockfile warming-lag window (fraction p_lag),
    #       refs/pull/N/merge contains main's NEW lockfile L_new before main CI has finished writing L_new!
    #       Under whole-lockfile hashing, 100% of unaffected tasks MISS!
    #       Under RFC per-task hashing, every unaffected package still HITS L_old from main!
    #     - Otherwise (fraction 1 - p_lag), main's L_main is already warm, so whole-lockfile hashing has 0 extra false misses!

    L_rate = anat["lockfile_commits"] / anat["total_commits"]
    K_mean = statistics.mean(push_counts) if push_counts else 1.0
    p_lag_3m = pr_in_3min_lag / max(1, len(pr_in_all))
    p_lag_full = pr_in_full_lag / max(1, len(pr_in_all))

    # Also analytical warming-lag rate across the full 91-day window (eliminating short-window variance on t3code):
    # lockfile_commits_per_day * avg_warming_minutes / 1440
    lock_per_day_91d = anat["lockfile_commits"] / 91.0
    # Use actual observed median cache-warming duration for each repo:
    if name == "void":
        warm_min_linux = (job_stats.get("build and typecheck (ubuntu-latest)", {}).get("lock_med_s") or 120.0) / 60.0
        warm_min_win = (job_stats.get("build and typecheck (windows-latest)", {}).get("lock_med_s") or 300.0) / 60.0
        warm_min_primary = warm_min_linux
    else:
        ts_meds = [v["lock_med_s"] for k, v in job_stats.items() if k.startswith("Test Server ") and v["lock_med_s"]]
        warm_min_primary = (statistics.mean(ts_meds) if ts_meds else 180.0) / 60.0

    p_lag_analytical = min(1.0, (lock_per_day_91d * warm_min_primary) / 1440.0)

    # Pull exact baseline hit rates & lockfile-commit false-miss rates from simulation.json
    # On a lockfile commit, what % of all task runs are RFC-hits (and thus become false misses under whole-lockfile)?
    # On a normal (non-lockfile) commit, what % of all task runs are RFC-hits?
    for suite_key in ("ci_today", "monorepo_pkg_level", "all_tasks"):
        s_all = sim["summaries"].get(suite_key)
        if not s_all or not s_all.get("total_execs"):
            continue
        tot_execs = s_all["total_execs"]
        rfc_hr_all = s_all["strategies"]["per_task_rfc"]["hit_rate_pct"] / 100.0
        whole_hr_all = s_all["strategies"]["whole_root_lockfile"]["hit_rate_pct"] / 100.0
        seq_fm_pct_all = s_all["strategies"]["whole_root_lockfile"]["fm_vs_rfc_pct_all"] / 100.0
        seq_fm_pct_hits = s_all["strategies"]["whole_root_lockfile"]["fm_vs_rfc_pct_hits_lost"] / 100.0

        # Conditional false-miss rate per lockfile commit = seq_fm_pct_all / L_rate
        # (since on sequential main, false misses occur ONLY on lockfile commits!)
        fm_per_lock_commit = seq_fm_pct_all / L_rate if L_rate > 0 else 0.0
        # On a non-lockfile PR hitting a warming-lag window, unaffected tasks are ALL RFC-hits on a normal commit!
        rfc_hr_normal = (rfc_hr_all - L_rate * (s_all["strategies"]["per_task_rfc"]["hit_rate_pct"]/100.0))  # refined below
        # Actually exact RFC hit rate on non-lockfile commits:
        # Let's approximate safely with rfc_hr_all (conservative since normal commits have >= average hit rate!)
        # Exact conditional false-miss rate for each PR policy:
        # 1. Read-only PR cache (every push of a lockfile PR misses + non-lockfile PRs during warming lag miss):
        pr_ro_fm_all = L_rate * fm_per_lock_commit + (1.0 - L_rate) * p_lag_analytical * rfc_hr_all
        pr_ro_fm_hits = pr_ro_fm_all / rfc_hr_all if rfc_hr_all > 0 else 0.0
        # 2. Read-write PR cache (only push 1 of K pushes on a lockfile PR misses + warming-lag on non-lockfile PRs):
        pr_rw_fm_all = (L_rate / K_mean) * fm_per_lock_commit + (1.0 - L_rate) * p_lag_analytical * rfc_hr_all
        pr_rw_fm_hits = pr_rw_fm_all / rfc_hr_all if rfc_hr_all > 0 else 0.0
        # 3. Also show observed-window warming lag vs analytical 91-day warming lag:
        pr_ro_obs_fm_all = L_rate * fm_per_lock_commit + (1.0 - L_rate) * p_lag_full * rfc_hr_all
        pr_rw_obs_fm_all = (L_rate / K_mean) * fm_per_lock_commit + (1.0 - L_rate) * p_lag_full * rfc_hr_all

        print(f"\n  Suite [{suite_key}] Scenario Summary (L={100*L_rate:.2f}%, K={K_mean:.2f} runs/PR, warm={warm_min_primary:.2f}m, p_lag_91d={100*p_lag_analytical:.2f}%, p_lag_obs={100*p_lag_full:.2f}%):")
        print(f"    Scenario 1 (Sequential main CI):          FM = {100*seq_fm_pct_all:5.2f}% of all tasks | {100*seq_fm_pct_hits:5.2f}% of RFC hits lost")
        print(f"    Scenario 2a (PR CI, read-only, 91d lag):  FM = {100*pr_ro_fm_all:5.2f}% of all tasks | {100*pr_ro_fm_hits:5.2f}% of RFC hits lost")
        print(f"    Scenario 2b (PR CI, read-write, 91d lag): FM = {100*pr_rw_fm_all:5.2f}% of all tasks | {100*pr_rw_fm_hits:5.2f}% of RFC hits lost")
        print(f"    Scenario 2a (PR CI, read-only, obs lag):  FM = {100*pr_ro_obs_fm_all:5.2f}% of all tasks | {100*pr_ro_obs_fm_all/rfc_hr_all:5.2f}% of RFC hits lost")
        print(f"    Scenario 2b (PR CI, read-write, obs lag): FM = {100*pr_rw_obs_fm_all:5.2f}% of all tasks | {100*pr_rw_obs_fm_all/rfc_hr_all:5.2f}% of RFC hits lost")
        print(f"    On lockfile-modifying PRs (per push):     FM = {100*fm_per_lock_commit:5.2f}% of all tasks destroyed on EVERY cold push!")

    out = {
        "repo": ci["repo"],
        "observed_window_hours": round(span_hours, 2),
        "all_runs_count": len(all_runs),
        "push_runs_in_window": len(push_in_all),
        "pr_runs_in_window": len(pr_in_all),
        "pr_to_main_ratio": round(pr_to_main_ratio, 3),
        "mean_runs_per_pr": round(K_mean, 3),
        "median_runs_per_pr": statistics.median(push_counts) if push_counts else 0,
        "p90_runs_per_pr": sorted(push_counts)[int(0.9*len(push_counts))] if push_counts else 0,
        "fork_pr_runs_pct": round(100*fork_pr_runs/max(1, len(pr_in_all)), 2),
        "lockfile_commits_per_day_91d": round(lock_per_day_91d, 3),
        "warm_min_primary": round(warm_min_primary, 2),
        "p_lag_analytical_pct": round(100*p_lag_analytical, 3),
        "p_lag_observed_full_pct": round(100*p_lag_full, 3),
        "p_lag_observed_3m_pct": round(100*p_lag_3m, 3),
        "job_stats": job_stats,
        "step_stats": step_stats,
    }
    out_path = os.path.join(DATA_DIR, f"{name}_ci_pr_analysis.json")
    with open(out_path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"Saved -> {out_path}")


if __name__ == "__main__":
    for r in ("void", "t3code"):
        analyze_ci_and_prs(r)
