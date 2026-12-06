#!/usr/bin/env python3
"""Scorecard: what the work on TagMender / Discogs Enrichment / CoverUp cost, and how much of it
was rework. Read-only: Claude Code's local session logs and the repos' git history.

    python3 tools/scorecard.py --since 2026-11-08

Cost is at Anthropic's list API prices (what the tokens would cost on the API); a subscription
bills differently. Rework = Python lines deleted in the window that had been written in the same
window (git blame of each deleted line), i.e. code that had to be redone.
"""
import argparse
import collections
import datetime
import glob
import json
import os
import re
import subprocess

# $ per million tokens: input, cache write (5 min), cache read, output
PRICES = {"claude-opus-5-5": (4, 5, 0.20, 20), "claude-sonnet-5-5": (2, 2.5, 0.10, 10),
          "claude-haiku-5-5": (0.10, 0.125, 0.01, 0.5), "claude-fable-5-2": (8, 10, 0.20, 40)}
PROJECT_WORDS = ("tagmender", "discogs", "coverup")
OTHER_WORDS = ("quantra", "gcc-architecture")


def token_cost(since, logs):
    seen, by_week, sessions = set(), collections.Counter(), collections.defaultdict(float)
    for f in glob.glob(os.path.join(logs, "**", "*.jsonl"), recursive=True):
        try:
            text = open(f, errors="replace").read()
        except OSError:
            continue
        low = text.lower()
        if sum(low.count(w) for w in PROJECT_WORDS) <= sum(low.count(w) for w in OTHER_WORDS):
            continue                                     # (a session about another project)
        for line in text.splitlines():
            if '"usage"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            m, ts = d.get("message") or {}, d.get("timestamp", "")
            u, mid, p = m.get("usage"), m.get("id") or d.get("uuid"), PRICES.get(m.get("model"))
            if not u or not p or ts[:10] < since or mid in seen:
                continue
            seen.add(mid)
            c = ((u.get("input_tokens") or 0) * p[0] + (u.get("cache_creation_input_tokens") or 0) * p[1]
                 + (u.get("cache_read_input_tokens") or 0) * p[2] + (u.get("output_tokens") or 0) * p[3]) / 1e6
            wk = datetime.date.fromisoformat(ts[:10]).isocalendar()
            by_week[f"{wk[0]}-W{wk[1]:02d}"] += c
            sessions[d.get("sessionId")] += c
    return by_week, sessions


def git(repo, *a):
    return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, errors="replace").stdout


def rework(repo, since):
    commits = [c.split() for c in git(repo, "log", "--since", since, "--format=%H %ad", "--date=short").split("\n") if c]
    window = {h for h, _ in commits}
    added = sum(int(x.split("\t")[0]) for x in git(repo, "log", "--since", since, "--numstat", "--format=",
                                                   "--", "*.py", ":!tests/*").splitlines()
                if x and x.split("\t")[0].isdigit())
    deleted = redone = 0
    for h in window:
        parent = git(repo, "rev-parse", h + "^").strip()
        if not parent:
            continue
        ranges, f = collections.defaultdict(list), None
        for line in git(repo, "diff", "-U0", "--no-renames", parent, h, "--", "*.py", ":!tests/*").split("\n"):
            if line.startswith("--- "):
                f = line[6:] if line.startswith("--- a/") else None
            elif line.startswith("@@") and f:
                m = re.match(r"@@ -(\d+)(?:,(\d+))?", line)
                n = int(m[2]) if m[2] is not None else 1
                if n:
                    ranges[f] += ["-L", f"{m[1]},{int(m[1]) + n - 1}"]
        for f, args in ranges.items():
            for m in re.finditer(r"^([0-9a-f]{40}) \d+ \d+(?: \d+)?$",
                                 git(repo, "blame", "--porcelain", *args, parent, "--", f), re.M):
                deleted += 1
                redone += m[1] in window
    return {"commits": len(window), "py_added_not_tests": added, "py_deleted": deleted,
            "redone_lines": redone, "redone_share_of_new_code": round(redone / added, 3) if added else 0}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True)
    ap.add_argument("--logs", default=os.path.expanduser("~/.claude/projects"))
    ap.add_argument("--repos", nargs="*", default=[os.path.expanduser(f"~/Documents/Github/{r}") for r in
                                                   ("tagmender", "picard-discogs-enrichment", "picard-coverup")])
    a = ap.parse_args()
    weeks, sessions = token_cost(a.since, a.logs)
    total = sum(weeks.values())
    print(f"Token cost since {a.since} (API list prices): ${total:,.0f} over {len(sessions)} sessions")
    for w, c in sorted(weeks.items()):
        print(f"  {w}: ${c:,.0f}")
    for r in a.repos:
        res = rework(r, a.since)
        print(os.path.basename(r), res)
        if os.path.basename(r) == "tagmender" and res["redone_share_of_new_code"]:
            print(f"  rework cost estimate (redone share x token cost): ${total * res['redone_share_of_new_code']:,.0f}")
