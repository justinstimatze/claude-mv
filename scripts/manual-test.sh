#!/usr/bin/env bash
# Manual end-to-end test for descendant (worktree) project-dir migration.
#
# Builds a throwaway HOME (mktemp) that mirrors a real layout — a main project,
# four git-worktree project dirs under it, a sibling sharing its encoded prefix —
# then runs claude-mv --dry-run, a real migration and --json against it, printing
# PASS/FAIL per check. The temp dir is removed on exit.
#
# Optional last step (asked interactively, default No): a READ-ONLY --dry-run
# against your real ~/.claude, showing which project dirs a rename would touch.
# Nothing in this script writes to your real ~/.claude.
#
# Usage: scripts/manual-test.sh            (PYTHON=python3.12 to pick an interpreter)
# Works on macOS (bash 3.2) and Linux.

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
CLAUDE_MV="$SCRIPT_DIR/../claude-mv"
PYTHON="${PYTHON:-python3}"

WORKTREES="fix-login-redirect-3a9c1e refactor-audio-engine-7d2b40 add-dark-mode-5e8f13 update-dependencies-b41c02"

pass=0
fail=0
check() { # check <description> <command...>
  local desc="$1"
  shift
  if "$@" >/dev/null 2>&1; then
    printf 'PASS  %s\n' "$desc"
    pass=$((pass + 1))
  else
    printf 'FAIL  %s\n' "$desc"
    fail=$((fail + 1))
  fi
}

enc() { "$PYTHON" -c 'import sys; print("".join("-" if c in "/._-" else c for c in sys.argv[1]))' "$1"; }

# Content fingerprint of a tree: every path plus a hash of every file.
fingerprint() {
  (cd "$1" && find . -print | LC_ALL=C sort && find . -type f -print0 | LC_ALL=C sort -z |
    xargs -0 cat | cksum)
}

"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
  echo "Needs Python 3.11+ (set PYTHON=...)" >&2
  exit 1
}

# Resolve symlinks (macOS /var -> /private/var): claude-mv realpaths its arguments.
# Each step must succeed, so the cleanup trap can only ever target the mktemp dir.
TMP_RAW="$(mktemp -d "${TMPDIR:-/tmp}/claude-mv-manual.XXXXXX")" || exit 1
TMP="$(cd "$TMP_RAW" && pwd -P)" || exit 1
case "$TMP" in
*/claude-mv-manual.??????) ;;
*)
  echo "Unexpected temp dir: $TMP" >&2
  exit 1
  ;;
esac
trap 'rm -rf "$TMP"' EXIT

# ── Fixture ──────────────────────────────────────────────────────────
# build_home <home>: lays out ~/.claude for <home>/WOODSHED and its worktrees, then
# "moves" the repo to <home>/WOODSHED-RENAMED. One worktree is deleted before the move
# (its project dir must still migrate).
build_home() {
  local H="$1"
  mkdir -p "$H/.claude/projects" "$H/.claude/sessions"
  "$PYTHON" - "$H" $WORKTREES <<'PY'
import json, os, subprocess, sys

home, wts = sys.argv[1], sys.argv[2:]
old = os.path.join(home, "WOODSHED")
sibling = os.path.join(home, "WOODSHED-old")
enc = lambda p: "".join("-" if c in "/._-" else c for c in p)
projects = os.path.join(home, ".claude", "projects")
wt_paths = [os.path.join(old, ".claude", "worktrees", w) for w in wts]

def transcript(cwd, sid, branch):
    return [
        {"parentUuid": None, "isSidechain": False, "userType": "external", "cwd": cwd,
         "sessionId": sid, "version": "2.1.0", "gitBranch": branch, "type": "user",
         "message": {"role": "user", "content": "check the scheduler tests"},
         "uuid": sid + "-1", "timestamp": "2026-10-17T09:00:00.000Z"},
        {"parentUuid": sid + "-1", "cwd": cwd, "sessionId": sid, "gitBranch": branch,
         "type": "assistant", "uuid": sid + "-2", "timestamp": "2026-10-17T09:00:05.000Z",
         "message": {"role": "assistant", "content": [
             {"type": "tool_use", "id": "toolu_1", "name": "Read",
              "input": {"file_path": cwd + "/src/engine/scheduler.js"}}]}},
        {"parentUuid": sid + "-2", "cwd": cwd, "sessionId": sid, "type": "user",
         "uuid": sid + "-3", "toolUseResult": {"filePath": cwd + "/src/engine/scheduler.js"},
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "toolu_1", "content": "..."}]}},
    ]

def write(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")

for d in [old, sibling, *wt_paths]:
    os.makedirs(d, exist_ok=True)
write(os.path.join(projects, enc(old), "0a1b-main.jsonl"), transcript(old, "main", "main"))
os.makedirs(os.path.join(projects, enc(old), "memory"))
with open(os.path.join(projects, enc(old), "memory", "MEMORY.md"), "w") as f:
    f.write(f"- Repo lives at {old}\n")
for i, wt in enumerate(wt_paths):
    sid = f"wt{i}"
    write(os.path.join(projects, enc(wt), f"{sid}.jsonl"), transcript(wt, sid, f"claude/{wts[i]}"))
    write(os.path.join(projects, enc(wt), sid, "subagents", "agent-1.jsonl"),
          transcript(wt, sid, f"claude/{wts[i]}"))
write(os.path.join(projects, enc(sibling), "sib.jsonl"), transcript(sibling, "sib", "main"))

all_paths = [old, *wt_paths, sibling]
write(os.path.join(home, ".claude", "history.jsonl"),
      [{"display": "hello", "pastedContents": {}, "timestamp": 1760000000000 + i, "project": p}
       for i, p in enumerate(all_paths)])
with open(os.path.join(home, ".claude.json"), "w") as f:
    json.dump({"numStartups": 42, "projects": {
        p: {"allowedTools": [], "hasTrustDialogAccepted": True, "lastSessionId": "x"}
        for p in all_paths}}, f, indent=2)
proc = subprocess.Popen([sys.executable, "-c", "pass"]); proc.wait()  # a dead pid
for i, wt in enumerate(wt_paths):
    with open(os.path.join(home, ".claude", "sessions", f"{proc.pid}{i}.json"), "w") as f:
        json.dump({"pid": proc.pid, "sessionId": f"wt{i}", "cwd": wt}, f)
PY
  rm -rf "$H/WOODSHED/.claude/worktrees/update-dependencies-b41c02" # deleted worktree
  mv "$H/WOODSHED" "$H/WOODSHED-RENAMED"
}

run_mv() { # run_mv <home> <args...>
  local H="$1"
  shift
  HOME="$H" "$PYTHON" "$CLAUDE_MV" "$@"
}

# ── 1. Dry run ───────────────────────────────────────────────────────
echo "== Throwaway HOME: $TMP"
H="$TMP/a"
build_home "$H"
OLD="$H/WOODSHED"
NEW="$H/WOODSHED-RENAMED"
P="$H/.claude/projects"
before="$(fingerprint "$H")"

echo
echo "== 1. claude-mv --dry-run"
run_mv "$H" "$OLD" "$NEW" --dry-run 2>"$TMP/dry.err"
dry_rc=$?
sed 's/^/    /' "$TMP/dry.err"
check "dry run exits 0" test "$dry_rc" -eq 0
check "dry run lists 4 descendant dirs" grep -q "Descendant project dirs (would migrate): 4" "$TMP/dry.err"
for w in $WORKTREES; do
  check "dry run names $w" grep -q -- "$(enc "$OLD/.claude/worktrees/$w")" "$TMP/dry.err"
done
check "dry run changed nothing on disk" test "$before" = "$(fingerprint "$H")"

# ── 2. Real migration ────────────────────────────────────────────────
echo
echo "== 2. claude-mv (real)"
sib_before="$(fingerprint "$P/$(enc "$H/WOODSHED-old")")"
run_mv "$H" "$OLD" "$NEW" 2>"$TMP/real.err"
real_rc=$?
sed 's/^/    /' "$TMP/real.err"
check "migration exits 0" test "$real_rc" -eq 0
check "main project dir renamed" test -d "$P/$(enc "$NEW")" -a ! -e "$P/$(enc "$OLD")"
i=0
for w in $WORKTREES; do
  o="$OLD/.claude/worktrees/$w"
  n="$NEW/.claude/worktrees/$w"
  check "$w: old dir gone" test ! -e "$P/$(enc "$o")"
  check "$w: new dir present" test -d "$P/$(enc "$n")"
  check "$w: transcript cwd rewritten" grep -q "\"cwd\": \"$n\"" "$P/$(enc "$n")/wt$i.jsonl"
  check "$w: file_path rewritten" grep -q "\"file_path\": \"$n/src/engine/scheduler.js\"" "$P/$(enc "$n")/wt$i.jsonl"
  check "$w: subagent transcript rewritten" grep -q "\"cwd\": \"$n\"" "$P/$(enc "$n")/wt$i/subagents/agent-1.jsonl"
  check "$w: no old path left in its dir" sh -c "! grep -rqF '$OLD/' '$P/$(enc "$n")'"
  i=$((i + 1))
done
check "sibling WOODSHED-old dir untouched" test "$sib_before" = "$(fingerprint "$P/$(enc "$H/WOODSHED-old")")"
check "history.jsonl, .claude.json and sessions agree with the dirs" "$PYTHON" - "$H" "$OLD" "$NEW" <<'PY'
import json, os, sys
home, old, new = sys.argv[1:]
enc = lambda p: "".join("-" if c in "/._-" else c for c in p)
projects = os.path.join(home, ".claude", "projects")
hist = [json.loads(l)["project"] for l in open(os.path.join(home, ".claude", "history.jsonl"))]
keys = list(json.load(open(os.path.join(home, ".claude.json")))["projects"])
sess = [json.load(open(os.path.join(home, ".claude", "sessions", f)))["cwd"]
        for f in os.listdir(os.path.join(home, ".claude", "sessions"))]
for group in (hist, keys, sess):
    for p in group:
        assert not p.startswith(old + "/") and p != old, p          # nothing left at old
        if p.startswith(new):
            assert os.path.isdir(os.path.join(projects, enc(p))), p  # and its dir exists
assert os.path.join(home, "WOODSHED-old") in hist and os.path.join(home, "WOODSHED-old") in keys
PY
# WOODSHED-RENAMED extends WOODSHED, so every new path contains the old one: before
# the single-pass rewrite fix a second run produced WOODSHED-RENAMED-RENAMED.
fp_migrated="$(fingerprint "$P")"
check "re-running is a no-op (exit 2)" sh -c "HOME='$H' '$PYTHON' '$CLAUDE_MV' '$OLD' '$NEW' --json >/dev/null 2>&1; test \$? -eq 2"
check "re-running left every transcript unchanged" test "$fp_migrated" = "$(fingerprint "$P")"
check "no doubled suffix anywhere" sh -c "! grep -rqF 'WOODSHED-RENAMED-RENAMED' '$H/.claude' '$H/.claude.json'"

# ── 3. --json on a fresh copy ────────────────────────────────────────
echo
echo "== 3. claude-mv --json (fresh copy of the fixture)"
H="$TMP/b"
build_home "$H"
run_mv "$H" "$H/WOODSHED" "$H/WOODSHED-RENAMED" --json >"$TMP/out.json" 2>/dev/null
json_rc=$?
"$PYTHON" - "$TMP/out.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
print(f"    success={d['success']} exitCode={d['exitCode']} changes={len(d['changes'])}")
for x in d["descendants"]:
    print(f"    descendant: {x['oldEncoded'].rsplit('-claude-', 1)[-1]}  ->  {x['newPaths'][0]}")
for s in d["descendantsSkipped"]:
    print(f"    skipped ({s['reason']}): {s['paths']}")
PY
check "--json run exits 0" test "$json_rc" -eq 0
check "--json reports 4 descendants with old/new paths" "$PYTHON" -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["success"] and len(d["descendants"]) == 4
for x in d["descendants"]:
    assert len(x["oldPaths"]) == 1 and x["newPaths"][0].startswith(sys.argv[2] + "/")
' "$TMP/out.json" "$H/WOODSHED-RENAMED"
check "--json reports the sibling as unrelated" "$PYTHON" -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert [s["reason"] for s in d["descendantsSkipped"]] == ["unrelated"]
assert d["descendantsSkipped"][0]["paths"] == [sys.argv[2]]
' "$TMP/out.json" "$H/WOODSHED-old"
check "--json manifest preserves line counts" "$PYTHON" -c '
import json, sys
m = json.load(open(sys.argv[1]))["manifest"]
assert m and all(e["linesAfter"] == e["linesBefore"] for e in m)
' "$TMP/out.json"

echo
echo "== Synthetic result: $pass passed, $fail failed"

# ── 4. Optional: read-only dry run against the real ~/.claude ─────────
if [ -t 0 ]; then
  echo
  printf 'Run a READ-ONLY --dry-run against your real ~/.claude? [y/N] '
  read -r answer
  case "$answer" in
  y | Y | yes | YES)
    REAL_HOME="$(cd ~ && pwd -P)"
    printf 'Project to preview [%s/WOODSHED]: ' "$REAL_HOME"
    read -r real_old
    real_old="${real_old:-$REAL_HOME/WOODSHED}"
    printf 'New name or absolute path (e.g. WOODSHED-RENAMED): '
    read -r real_new
    if [ -z "$real_new" ]; then
      echo "No new name given — skipping."
    else
      case "$real_new" in
      /*) ;;
      *) real_new="$(dirname "$real_old")/$real_new" ;;
      esac
      placeholder=""
      if [ ! -e "$real_new" ]; then
        echo "claude-mv needs the new path to exist, even for --dry-run."
        printf 'Create an EMPTY placeholder dir %s for the preview and remove it after? [y/N] ' "$real_new"
        read -r mk
        case "$mk" in
        y | Y | yes | YES) mkdir "$real_new" && placeholder="$real_new" ;;
        esac
      fi
      if [ -d "$real_new" ]; then
        projects_before="$(ls -1 "$REAL_HOME/.claude/projects" 2>/dev/null | LC_ALL=C sort)"
        echo
        echo "== 4. claude-mv --dry-run --force (your real ~/.claude; --force only lets live"
        echo "      sessions in that project be reported instead of stopping the preview)"
        "$PYTHON" "$CLAUDE_MV" "$real_old" "$real_new" --dry-run --force --json \
          >"$TMP/real.json" 2>"$TMP/real-dry.err"
        rc=$?
        "$PYTHON" - "$TMP/real.json" "$rc" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except (OSError, json.JSONDecodeError):
    print(f"    (no JSON report; exit {sys.argv[2]})"); sys.exit()
print(f"    exit {sys.argv[2]}, dryRun={d['dryRun']}, {len(d['changes'])} change(s) would be made")
print("    Project dirs it would rename/merge:")
for c in d["changes"]:
    if c["layer"] == 1:
        print(f"      {c['description']}")
files = {}
for c in d["changes"]:
    files[c["layer"]] = files.get(c["layer"], 0) + 1
print("    Changes by layer:", ", ".join(f"L{k}: {v}" for k, v in sorted(files.items())))
for s in d["descendantsSkipped"]:
    print(f"    Skipped ({s['reason']}): {s['encoded']}  {s['paths']}")
for w in d["warnings"]:
    print(f"    WARNING: {w}")
for e in d["errors"]:
    print(f"    ERROR: {e}")
PY
        projects_after="$(ls -1 "$REAL_HOME/.claude/projects" 2>/dev/null | LC_ALL=C sort)"
        missing="$(comm -23 <(echo "$projects_before") <(echo "$projects_after"))"
        if [ -z "$missing" ]; then
          echo "PASS  real ~/.claude/projects: no dir renamed or removed by the dry run"
        else
          echo "FAIL  real ~/.claude/projects changed during the dry run: $missing"
          fail=$((fail + 1))
        fi
      fi
      if [ -n "$placeholder" ]; then
        rmdir "$placeholder" && echo "Removed placeholder $placeholder"
      fi
    fi
    ;;
  esac
fi

[ "$fail" -eq 0 ]
