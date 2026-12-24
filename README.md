# claude-mv

Update Claude Code's internal state when a project directory moves.

When you `mv` or rename a project directory, Claude Code loses track of your
sessions, memory, and settings because its internal state is keyed to the
absolute path. `claude-mv` rewrites all 9 layers of path-dependent state so
that `claude --continue` works seamlessly from the new location.

This solves [anthropics/claude-code#1516](https://github.com/anthropics/claude-code/issues/1516).

## Installation

claude-mv is a single Python script with no dependencies beyond Python 3.11+.

```bash
# Download the script
curl -fsSL https://raw.githubusercontent.com/justinstimatze/claude-mv/main/claude-mv -o claude-mv
chmod +x claude-mv

# Move it somewhere on your PATH
mv claude-mv ~/.local/bin/
```

## Usage

Run `claude-mv` with the old and new paths. If the directory hasn't been moved
yet, claude-mv moves it and updates Claude Code's state in one step:

```bash
claude-mv ~/projects/myapp ~/work/myapp
```

The directory is moved only when `<old-path>` is a directory and `<new-path>`
doesn't exist yet (its parent must). The move runs after every preflight check
(active sessions, encoding collisions, readability) and is part of the same
rollback as the state migration: if any later step fails or is interrupted, the
directory is moved back.

### Directory already moved

If you already moved the directory (with `mv`, Finder, your IDE, a fresh clone),
claude-mv just updates Claude Code's state:

```bash
mv ~/projects/myapp ~/work/myapp
claude-mv ~/projects/myapp ~/work/myapp
```

Copy mode (`--copy`, `--from-home`) never touches the directory: copy it first,
then run `claude-mv --copy`.

### Auto-detect old path

If you only provide the new path, claude-mv will scan Claude Code's state to
find the old path automatically:

```bash
claude-mv ~/work/myapp
```

### Dry run

Preview what would change without modifying anything:

```bash
claude-mv ~/projects/myapp ~/work/myapp --dry-run
```

### JSON output

Get machine-readable output on stdout (logs still go to stderr):

```bash
claude-mv ~/projects/myapp ~/work/myapp --json
```

### Force mode

Proceed even if active Claude Code sessions are detected:

```bash
claude-mv ~/projects/myapp ~/work/myapp --force
```

## What It Covers

claude-mv updates all 9 layers of Claude Code's path-dependent state, after
moving the directory itself if it hasn't been moved yet (Layer 0):

0. **The directory itself** -- `<old-path>` -> `<new-path>`, only when not moved yet
1. **Project directory** -- `~/.claude/projects/<encoded>/` rename and deep merge
2. **JSONL transcripts** -- `cwd` and `file_path` fields in session logs
3. **Subagent transcripts** -- stale paths in subagent `.jsonl` and `.meta.json` files
4. **Memory files** -- path references in `memory/` content
5. **Global history** -- `project` field in `~/.claude/history.jsonl`
6. **Claude config** -- project key in the `projects` object of `~/.claude.json`
7. **MCP config** -- absolute paths in `<project>/.mcp.json`
8. **Project settings** -- path refs in `.claude/settings.json` and `.claude/settings.local.json`
9. **Session tracking** -- stale `cwd` in `~/.claude/sessions/*.json`

### Descendant project directories (worktrees)

Paths *under* the project get their own `~/.claude/projects/<encoded>/`
directories. The common case is git worktrees, e.g.
`~/projects/myapp/.claude/worktrees/<name>`. claude-mv runs layers 1-4 for each of
them too, so their sessions move with the project instead of being orphaned. This
works even if the worktree has since been deleted from disk.

The directory-name encoding is lossy (`/`, `.`, `_` and `-` all become `-`), so a
sibling such as `~/projects/myapp-old` shares the encoded prefix. A directory is
only migrated once the `cwd` fields in its own transcripts confirm that its real
path lies under the old path. A `~/.claude.json` project key or a `history.jsonl`
entry can rule a directory out, but never moves one on its own: a stale key for a
deleted worktree and a sibling's memory-only directory can share a name. A
directory that can't be confirmed, or that holds sessions for both a descendant
and an unrelated path, is left in place with a warning, and its `history.jsonl`,
`~/.claude.json` and `sessions/` entries are left pointing at it. A sibling project
is left alone. `--dry-run` lists every descendant it would move,
and `--json` reports them under `descendants` and `descendantsSkipped`.

To migrate only the project's own directory, as before, pass `--no-descendants`.
As before, references to paths under the old path are still repointed, so their
directories are left behind under the old names:

```bash
claude-mv ~/projects/myapp ~/work/myapp --no-descendants
```

## What It Leaves Alone

- **Remote Control logs** -- `~/.claude/child-logs/bridge-transcript-*.jsonl`. When
  `claude remote-control` runs a session, it appends that session's output here, `cwd`
  included. Claude Code writes these files but doesn't read them back to find or
  resume a session, so an old path in them has no effect. The transcripts it does
  resume from live under `~/.claude/projects/` and are covered by layers 1-3.

## Known Gaps

Claude Code does read these, and claude-mv doesn't update them yet:

- **Local plugin marketplaces** -- if the project you move is itself a marketplace
  added from its folder, its plugins stop loading (`cache-miss`), because
  `~/.claude/plugins/known_marketplaces.json` and `~/.claude/settings.json` keep the
  old path. To fix it, run `claude plugin marketplace add <new-path>`.
- **Plugins installed with `--scope local` or `--scope project`** -- they keep
  loading, but `claude plugin uninstall` says they aren't installed, because
  `~/.claude/plugins/installed_plugins.json` records the old project path.

## Exit Codes

| Code | Meaning |
| ---- | ------- |
| `0`  | Success -- state updated |
| `1`  | Fatal error |
| `2`  | No-op -- nothing to change |
| `3`  | Active session detected (use `--force` to override) |
| `4`  | Error occurred, rolled back to pre-migration state |

## How It Works

1. **Backup** -- Before any changes, all files that will be modified are copied
   to a timestamped backup directory.
2. **Atomic writes** -- Each file is written to a temporary location and renamed
   into place, so a crash mid-write never leaves a half-written file.
3. **Rollback** -- If any layer fails or the process is interrupted
   (SIGINT/SIGTERM), all changes are reverted from the backup automatically,
   including moving the directory back if claude-mv moved it.
4. **Verification** -- After migration, a residual-path scan checks that no
   old-path references remain.

## License

[MIT](LICENSE)
