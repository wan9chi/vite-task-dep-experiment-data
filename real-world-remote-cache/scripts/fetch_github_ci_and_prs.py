#!/usr/bin/env python3
"""
Fetch real GitHub Actions CI workflow runs, job/step durations, and PR metadata
for voidzero-dev/void and pingdotgg/t3code to measure:
  1. Real PR vs main push CI run cadence and multi-push distributions (especially lockfile-touching PRs).
  2. Real warming-lag race windows (PR CI runs starting while a main lockfile CI run is still in progress).
  3. Real CI job & step wall-clock durations (cold/lockfile-miss vs warm/hit).
"""
import json
import os
import subprocess
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

SCRATCH = os.environ["SCRATCH"]
DATA_DIR = os.path.join(SCRATCH, "data")
os.makedirs(DATA_DIR, exist_ok=True)


def gh_json(endpoint: str):
    out = subprocess.check_output(["gh", "api", endpoint], text=True)
    return json.loads(out)


def fetch_runs(owner_repo: str, workflow: str, max_pages: int = 10, extra_query: str = ""):
    runs = []
    for page in range(1, max_pages + 1):
        sep = "&" if extra_query else ""
        ep = f"repos/{owner_repo}/actions/workflows/{workflow}/runs?per_page=100&page={page}{sep}{extra_query}"
        data = gh_json(ep)
        batch = data.get("workflow_runs", [])
        if not batch:
            break
        runs.extend(batch)
        if len(batch) < 100:
            break
    return runs


def fetch_prs(owner_repo: str, max_pages: int = 5):
    prs = []
    for page in range(1, max_pages + 1):
        ep = f"repos/{owner_repo}/pulls?state=closed&sort=updated&direction=desc&per_page=100&page={page}"
        batch = gh_json(ep)
        if not batch:
            break
        prs.extend(batch)
        if len(batch) < 100:
            break
    return prs


def parse_ts(s):
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def dur_s(start, end):
    t0, t1 = parse_ts(start), parse_ts(end)
    if not t0 or not t1:
        return None
    return (t1 - t0).total_seconds()


def collect_repo_ci(name: str, owner_repo: str, max_run_pages: int = 10):
    print(f"\n=== Collecting GitHub CI & PR data for {owner_repo} ===")
    t0 = time.time()

    # Fetch recent CI runs (both push and pull_request)
    all_runs = fetch_runs(owner_repo, "ci.yml", max_pages=max_run_pages)
    push_runs = [r for r in all_runs if r["event"] == "push" and r.get("head_branch") == "main"]
    pr_runs = [r for r in all_runs if r["event"] == "pull_request"]

    # Also fetch dedicated push runs on main (in case PR volume swamps push runs!)
    main_push_runs = fetch_runs(owner_repo, "ci.yml", max_pages=5, extra_query="event=push&branch=main")

    # Fetch recent closed/merged PRs
    prs = fetch_prs(owner_repo, max_pages=5)

    print(f"  all_runs={len(all_runs)} (push_main={len(push_runs)}, pr={len(pr_runs)}) | main_push_runs={len(main_push_runs)} | prs={len(prs)}")
    if all_runs:
        print(f"  all_runs date range: {all_runs[-1]['created_at']} .. {all_runs[0]['created_at']}")
    if main_push_runs:
        print(f"  main_push_runs date range: {main_push_runs[-1]['created_at']} .. {main_push_runs[0]['created_at']}")

    # Inspect job & step timings on 20 completed main push runs (try to include both lockfile & non-lockfile commits!)
    repo_dir = os.path.join(SCRATCH, name)
    lock_shas = set(subprocess.check_output(
        ["git", "-C", repo_dir, "log", "--first-parent", "--since=2026-09-14", "--format=%H", "--", "pnpm-lock.yaml"],
        text=True
    ).splitlines())

    completed_main = [r for r in main_push_runs if r["status"] == "completed" and r["conclusion"] == "success"]
    lock_main = [r for r in completed_main if r["head_sha"] in lock_shas][:12]
    nonlock_main = [r for r in completed_main if r["head_sha"] not in lock_shas][:15]
    sample_runs = lock_main + nonlock_main
    print(f"  Sampling job/step durations for {len(lock_main)} lockfile-change main runs + {len(nonlock_main)} normal main runs...")

    job_samples = []
    for r in sample_runs:
        jobs_data = gh_json(f"repos/{owner_repo}/actions/runs/{r['id']}/jobs?per_page=100")
        jobs_summary = []
        for j in jobs_data.get("jobs", []):
            steps_summary = []
            for st in j.get("steps", []):
                steps_summary.append({
                    "name": st["name"],
                    "dur_s": dur_s(st.get("started_at"), st.get("completed_at")),
                    "conclusion": st.get("conclusion"),
                })
            jobs_summary.append({
                "name": j["name"],
                "dur_s": dur_s(j.get("started_at"), j.get("completed_at")),
                "conclusion": j.get("conclusion"),
                "steps": steps_summary,
            })
        job_samples.append({
            "run_id": r["id"],
            "head_sha": r["head_sha"],
            "is_lockfile_commit": r["head_sha"] in lock_shas,
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "commit_subject": (r.get("head_commit") or {}).get("message", "").splitlines()[0] if r.get("head_commit") else "",
            "jobs": jobs_summary,
        })

    # Compact run summaries
    def compact_run(r):
        return {
            "id": r["id"],
            "event": r["event"],
            "head_branch": r.get("head_branch"),
            "head_sha": r["head_sha"],
            "status": r["status"],
            "conclusion": r["conclusion"],
            "created_at": r["created_at"],
            "run_started_at": r.get("run_started_at"),
            "updated_at": r["updated_at"],
            "pr_numbers": [p["number"] for p in (r.get("pull_requests") or [])],
            "head_repo": (r.get("head_repository") or {}).get("full_name"),
            "is_lockfile_main_sha": r["head_sha"] in lock_shas,
        }

    def compact_pr(p):
        return {
            "number": p["number"],
            "state": p["state"],
            "merged_at": p.get("merged_at"),
            "created_at": p["created_at"],
            "base_ref": p["base"]["ref"],
            "base_sha": p["base"]["sha"],
            "head_sha": p["head"]["sha"],
            "merge_commit_sha": p.get("merge_commit_sha"),
            "title": p["title"],
            "is_fork": (p["head"].get("repo") or {}).get("full_name") != owner_repo,
        }

    out = {
        "repo": owner_repo,
        "all_runs": [compact_run(r) for r in all_runs],
        "main_push_runs": [compact_run(r) for r in main_push_runs],
        "prs": [compact_pr(p) for p in prs],
        "job_samples": job_samples,
    }
    out_path = os.path.join(DATA_DIR, f"{name}_github_ci.json")
    with open(out_path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"  Saved -> {out_path} in {time.time()-t0:.1f}s")


if __name__ == "__main__":
    collect_repo_ci("void", "voidzero-dev/void", max_run_pages=10)
    collect_repo_ci("t3code", "pingdotgg/t3code", max_run_pages=10)
