#!/usr/bin/env python3
"""
Exact lockfile churn and diff anatomy analyzer for voidzero-dev/void and pingdotgg/t3code.
Computes exact RFC-faithful transitive dependency closure hashes for every (importer, dep)
across every lockfile-modifying commit in the analysis window.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
import yaml

SCRATCH = os.environ["SCRATCH"]
SINCE = "2026-09-14T00:00:00Z"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True)


def git_bytes(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args])


def extract_pkg_key(snap_key: str) -> str:
    """Strip peer suffix '(...)' from a pnpm v9+ snapshot key to get the packages: key."""
    # Scope-aware: '@scope/name@1.2.3(peer@1.0.0)' -> '@scope/name@1.2.3'
    # Watch out for patch_hash=... or file:...
    idx = snap_key.find("(")
    if idx != -1:
        return snap_key[:idx]
    return snap_key


def resolve_snap_key(dep: str, ver: str, snapshots: dict):
    ver = str(ver)
    if ver.startswith("link:"):
        return None
    for cand in (f"{dep}@{ver}", ver, ver[4:] if ver.startswith("npm:") else None):
        if cand and cand in snapshots:
            return cand
    return None


def parse_lockfile_bytes(raw: bytes):
    """Parse pnpm-lock.yaml bytes (supports pnpm v9-v11 single-doc and pnpm v12 multi-doc)."""
    normalized = raw.replace(b"\r\n", b"\n")
    if normalized.startswith(b"\xef\xbb\xbf"):
        normalized = normalized[3:]
    raw_hash = hashlib.sha256(normalized).hexdigest()

    # Split documents to also compute workspace-doc-only raw hash (approximating node_modules/.pnpm/lock.yaml)
    text = normalized.decode("utf-8", errors="replace")
    docs = [d for d in yaml.load_all(text, Loader=yaml.CSafeLoader) if isinstance(d, dict)]
    if not docs:
        return None

    # In pnpm v12 multi-doc, doc[0] has packageManagerDependencies/configDependencies and doc[-1] is workspace lockfile
    if len(docs) >= 2:
        ws_doc = docs[-1]
        # Extract raw slice of the workspace doc (from last '\n---\n' or start)
        parts = re.split(r"(?m)^---\s*$", text)
        non_empty_parts = [p for p in parts if p.strip()]
        ws_doc_raw = non_empty_parts[-1].strip().encode("utf-8") if non_empty_parts else normalized
    else:
        ws_doc = docs[0]
        ws_doc_raw = normalized

    ws_doc_hash = hashlib.sha256(ws_doc_raw).hexdigest()

    importers = ws_doc.get("importers") or {}
    snapshots = ws_doc.get("snapshots") or {}
    packages = ws_doc.get("packages") or {}

    # Precompute canonical package resolution identity for each package key
    pkg_ident = {}
    for pk, pv in packages.items():
        if isinstance(pv, dict):
            res = pv.get("resolution") or {}
            # Integrity or directory/tarball/commit identity
            if isinstance(res, dict):
                ident = json.dumps(res, sort_keys=True, separators=(",", ":"))
            else:
                ident = str(res)
        else:
            ident = ""
        pkg_ident[pk] = ident

    # Memoize transitive closure hash per snapshot key (RFC Rules C1 & C2:
    # cycle-safe BFS over dependencies + optionalDependencies, hashing sorted reachable packages & edges)
    snap_closure_cache = {}

    def get_snap_closure_hash(root_snap: str) -> str:
        if root_snap in snap_closure_cache:
            return snap_closure_cache[root_snap]
        visited = set()
        queue = [root_snap]
        visited.add(root_snap)
        nodes = []
        edges = []
        while queue:
            cur = queue.pop()
            pk = extract_pkg_key(cur)
            ident = pkg_ident.get(pk, "")
            nodes.append(f"{cur}|{pk}|{ident}")
            sv = snapshots.get(cur)
            if isinstance(sv, dict):
                for sec in ("dependencies", "optionalDependencies"):
                    for dname, dver in (sv.get(sec) or {}).items():
                        dver_s = str(dver)
                        if dver_s.startswith("link:"):
                            edges.append(f"{cur}>{sec}>{dname}>link:{dver_s}")
                            continue
                        child = resolve_snap_key(dname, dver_s, snapshots)
                        if child is None:
                            edges.append(f"{cur}>{sec}>{dname}>raw:{dver_s}")
                        else:
                            edges.append(f"{cur}>{sec}>{dname}>{child}")
                            if child not in visited:
                                visited.add(child)
                                queue.append(child)
        nodes.sort()
        edges.sort()
        h = hashlib.sha256()
        h.update(b"N\n")
        for n in nodes:
            h.update(n.encode("utf-8"))
            h.update(b"\n")
        h.update(b"E\n")
        for e in edges:
            h.update(e.encode("utf-8"))
            h.update(b"\n")
        digest = h.hexdigest()[:24]
        snap_closure_cache[root_snap] = digest
        return digest

    # Extract per-importer direct external deps, workspace links, and @types list
    imp_ext = {}       # imp -> { dep_name: (closure_hash, direct_pkg_key, direct_ident, snap_key, sec) }
    imp_ws_links = {}  # imp -> { dep_name: version_link }
    imp_types = {}     # imp -> sorted tuple of @types/* dep names

    for imp, sections in importers.items():
        if not isinstance(sections, dict):
            continue
        ext_map = {}
        ws_map = {}
        types_list = []
        for sec in ("dependencies", "devDependencies", "optionalDependencies"):
            for dep, info in (sections.get(sec) or {}).items():
                ver = str(info.get("version", "")) if isinstance(info, dict) else str(info)
                if dep.startswith("@types/"):
                    types_list.append(dep)
                if ver.startswith("link:"):
                    ws_map[dep] = ver
                    continue
                sk = resolve_snap_key(dep, ver, snapshots)
                if sk is None:
                    ext_map[dep] = (hashlib.sha256(f"{dep}@{ver}".encode()).hexdigest()[:24], f"{dep}@{ver}", "", f"{dep}@{ver}", sec)
                else:
                    pk = extract_pkg_key(sk)
                    ext_map[dep] = (get_snap_closure_hash(sk), pk, pkg_ident.get(pk, ""), sk, sec)
        imp_ext[imp] = ext_map
        imp_ws_links[imp] = ws_map
        imp_types[imp] = tuple(sorted(set(types_list)))

    return {
        "raw_hash": raw_hash,
        "ws_doc_hash": ws_doc_hash,
        "doc_count": len(docs),
        "importers_ext": imp_ext,
        "importers_ws": imp_ws_links,
        "importers_types": imp_types,
    }


def analyze_repo(repo_name: str):
    repo_dir = os.path.join(SCRATCH, repo_name)
    t0 = time.time()

    # Get all first-parent commits in window (chronological order)
    all_lines = git(
        repo_dir, "log", "--first-parent", "--reverse",
        f"--since={SINCE}", "--format=%H\t%P\t%aI\t%an\t%s"
    ).splitlines()

    # Get set of lockfile-modifying commits in window
    lock_commits = set(git(
        repo_dir, "log", "--first-parent",
        f"--since={SINCE}", "--format=%H", "--", "pnpm-lock.yaml"
    ).splitlines())

    print(f"\n{'='*72}")
    print(f"REPO: {repo_name} | window >= {SINCE} | commits={len(all_lines)} | lockfile_commits={len(lock_commits)}")
    print(f"{'='*72}")

    # Cache parsed lockfiles by git blob hash!
    blob_cache = {}

    def get_parsed_lockfile(commit_sha: str):
        try:
            blob_sha = git(repo_dir, "rev-parse", f"{commit_sha}:pnpm-lock.yaml").strip()
        except subprocess.CalledProcessError:
            return None
        if blob_sha not in blob_cache:
            raw = git_bytes(repo_dir, "cat-file", "blob", blob_sha)
            blob_cache[blob_sha] = parse_lockfile_bytes(raw)
        return blob_cache[blob_sha]

    # Also build workspace reverse dependency graph from current HEAD (and per-commit from importers_ws)
    records = []
    cat_counts = Counter()

    for idx, line in enumerate(all_lines):
        sha, parents_str, date_iso, author, subject = line.split("\t", 4)
        if sha not in lock_commits:
            continue
        parents = parents_str.split()
        if not parents:
            continue
        parent = parents[0]

        p_lf = get_parsed_lockfile(parent)
        c_lf = get_parsed_lockfile(sha)
        if p_lf is None or c_lf is None:
            continue

        raw_changed = (p_lf["raw_hash"] != c_lf["raw_hash"])
        ws_doc_changed = (p_lf["ws_doc_hash"] != c_lf["ws_doc_hash"])

        all_imps = sorted(set(p_lf["importers_ext"].keys()) | set(c_lf["importers_ext"].keys()))
        changed_by_imp = {}
        direct_ver_changed_by_imp = {}
        transitive_only_by_imp = {}
        added_removed_imps = []

        for imp in all_imps:
            if imp not in p_lf["importers_ext"] or imp not in c_lf["importers_ext"]:
                added_removed_imps.append(imp)
            p_deps = p_lf["importers_ext"].get(imp, {})
            c_deps = c_lf["importers_ext"].get(imp, {})
            changed_deps = []
            direct_changed = []
            trans_only = []
            for d in sorted(set(p_deps.keys()) | set(c_deps.keys())):
                pv = p_deps.get(d)
                cv = c_deps.get(d)
                if pv is None or cv is None:
                    changed_deps.append(d)
                    direct_changed.append(d)
                elif pv[0] != cv[0]:
                    changed_deps.append(d)
                    if pv[1] != cv[1] or pv[2] != cv[2]:
                        direct_changed.append(d)
                    else:
                        trans_only.append(d)
            if changed_deps:
                changed_by_imp[imp] = changed_deps
            if direct_changed:
                direct_ver_changed_by_imp[imp] = direct_changed
            if trans_only:
                transitive_only_by_imp[imp] = trans_only

        # Check workspace link changes
        ws_links_changed_imps = []
        for imp in all_imps:
            if p_lf["importers_ws"].get(imp, {}) != c_lf["importers_ws"].get(imp, {}):
                ws_links_changed_imps.append(imp)

        # Check @types listing changes
        types_changed_imps = [imp for imp in all_imps if p_lf["importers_types"].get(imp, ()) != c_lf["importers_types"].get(imp, ())]

        # Build workspace reverse graph from c_lf["importers_ws"]
        # Map link path relative to importer -> target importer path
        ws_dependents = defaultdict(set)
        for imp, links in c_lf["importers_ws"].items():
            for dep_name, link_ver in links.items():
                rel_target = link_ver[len("link:"):]
                base = "" if imp == "." else imp
                target = os.path.normpath(os.path.join(base, rel_target)).replace("\\", "/")
                if target == "":
                    target = "."
                ws_dependents[target].add(imp)

        root_changed_deps = changed_by_imp.get(".", [])
        non_root_changed_imps = [i for i in changed_by_imp if i != "."]
        non_root_all_imps = [i for i in c_lf["importers_ext"] if i != "."]
        n_total_pkgs = max(1, len(non_root_all_imps))

        # Propagate non-root changed importers through workspace graph
        propagated_non_root = set(non_root_changed_imps)
        q = list(non_root_changed_imps)
        while q:
            u = q.pop()
            for v in ws_dependents.get(u, ()):
                if v != "." and v not in propagated_non_root:
                    propagated_non_root.add(v)
                    q.append(v)

        # Distinct direct dep names changed across whole repo
        distinct_changed_deps = sorted({d for ds in changed_by_imp.values() for d in ds})
        distinct_direct_ver_changed = sorted({d for ds in direct_ver_changed_by_imp.values() for d in ds})

        # Also check how many non-lockfile files were changed in this commit
        diff_files = git(repo_dir, "diff-tree", "--no-commit-id", "--name-only", "-r", parent, sha).splitlines()
        code_files = [f for f in diff_files if f not in ("pnpm-lock.yaml", "pnpm-workspace.yaml", "package.json") and not f.endswith("/package.json")]

        # Categorize commit
        subj_low = subject.lower()
        is_bulk_msg = any(k in subj_low for k in ("update deps", "renovate", "dependabot", "upgrade deps", "bump deps", "update dependencies", "upgrade dependencies"))

        if not ws_doc_changed:
            category = "pnpm_doc0_only"
        elif not changed_by_imp and not types_changed_imps:
            category = "metadata_or_ws_link_only"
        elif is_bulk_msg or len(distinct_direct_ver_changed) >= 12 or (len(root_changed_deps) >= 4 and len(non_root_changed_imps) >= 10):
            category = "bulk_or_automated_update"
        elif root_changed_deps:
            category = "root_toolchain_change"
        elif len(non_root_changed_imps) == 1:
            category = "single_package_non_root"
        elif len(non_root_changed_imps) <= 5:
            category = "narrow_subset_2_to_5_pkgs"
        else:
            category = "broad_non_root_6plus_pkgs"

        cat_counts[category] += 1

        records.append({
            "sha": sha,
            "parent": parent,
            "date": date_iso,
            "author": author,
            "subject": subject,
            "category": category,
            "raw_changed": raw_changed,
            "ws_doc_changed": ws_doc_changed,
            "n_total_pkgs": n_total_pkgs,
            "root_changed_deps": root_changed_deps,
            "non_root_changed_imps": non_root_changed_imps,
            "propagated_non_root_count": len(propagated_non_root),
            "distinct_changed_deps": distinct_changed_deps,
            "distinct_direct_ver_changed": distinct_direct_ver_changed,
            "changed_by_imp": changed_by_imp,
            "direct_ver_changed_by_imp": direct_ver_changed_by_imp,
            "transitive_only_by_imp": transitive_only_by_imp,
            "ws_links_changed_imps": ws_links_changed_imps,
            "types_changed_imps": types_changed_imps,
            "added_removed_imps": added_removed_imps,
            "diff_files_count": len(diff_files),
            "code_files_count": len(code_files),
        })

    elapsed = time.time() - t0
    print(f"Analyzed {len(records)} lockfile commits ({len(blob_cache)} unique blobs) in {elapsed:.1f}s")
    print("\nCategory breakdown:")
    for cat, cnt in cat_counts.most_common():
        pct = 100.0 * cnt / max(1, len(records))
        print(f"  {cat:30s}: {cnt:4d} ({pct:5.1f}%)")

    # Root deps most frequently changed
    root_dep_freq = Counter()
    for r in records:
        for d in r["root_changed_deps"]:
            root_dep_freq[d] += 1
    print("\nTop changed root '.' dependencies:")
    for d, cnt in root_dep_freq.most_common(15):
        print(f"  {d:35s}: {cnt:4d}")

    # Non-root importers most frequently changed (when root didn't change)
    non_root_imp_freq = Counter()
    for r in records:
        if not r["root_changed_deps"]:
            for imp in r["non_root_changed_imps"]:
                non_root_imp_freq[imp] += 1
    print("\nTop changed non-root packages (in non-root commits):")
    for imp, cnt in non_root_imp_freq.most_common(15):
        print(f"  {imp:40s}: {cnt:4d}")

    # Median & mean affected non-root packages (direct & propagated)
    direct_counts = [len(r["non_root_changed_imps"]) for r in records]
    prop_counts = [r["propagated_non_root_count"] for r in records]
    non_root_only_prop = [r["propagated_non_root_count"] for r in records if not r["root_changed_deps"]]
    print(f"\nBlast radius across all {len(records)} lockfile commits:")
    print(f"  Direct non-root pkgs changed:     mean={sum(direct_counts)/len(records):.2f}, median={sorted(direct_counts)[len(records)//2]}")
    print(f"  Propagated non-root pkgs changed: mean={sum(prop_counts)/len(records):.2f}, median={sorted(prop_counts)[len(records)//2]}")
    if non_root_only_prop:
        print(f"  Non-root-only commits ({len(non_root_only_prop)}): propagated mean={sum(non_root_only_prop)/len(non_root_only_prop):.2f}, median={sorted(non_root_only_prop)[len(non_root_only_prop)//2]}")
    print(f"  Lockfile commits with 0 code files changed: {sum(1 for r in records if r['code_files_count'] == 0)} ({100*sum(1 for r in records if r['code_files_count'] == 0)/len(records):.1f}%)")

    os.makedirs(os.path.join(SCRATCH, "data"), exist_ok=True)
    out_path = os.path.join(SCRATCH, "data", f"{repo_name}_lockfile_anatomy.json")
    with open(out_path, "w") as f:
        json.dump({
            "repo": repo_name,
            "since": SINCE,
            "total_commits": len(all_lines),
            "lockfile_commits": len(records),
            "first_commit_date": all_lines[0].split("\t")[2] if all_lines else None,
            "last_commit_date": all_lines[-1].split("\t")[2] if all_lines else None,
            "category_counts": dict(cat_counts),
            "records": records,
        }, f, indent=2)
    print(f"Saved -> {out_path}")


if __name__ == "__main__":
    for r in ("void", "t3code"):
        analyze_repo(r)
