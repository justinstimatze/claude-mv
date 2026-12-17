# Changelog

All notable changes to claude-mv are documented here. This project adheres to
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- **Layer 4 rewrites memory files line by line.** A line that already names both
  the old and the new path (literal or encoded) describes the two of them, such as
  "`<new>` is a symlink to `<old>`", so it is left unchanged and named in a warning
  with `file:line`. Every rewritten line is printed under `L4:` and recorded as
  `lines: [{line, before, after}]` in the `--json` change entry, `--dry-run`
  included.

### Added

- **claude-mv moves the directory too when it hasn't been moved yet (Layer 0).**
  `claude-mv <old> <new>` with `<old>` an existing directory and `<new>` absent now
  moves the directory and then migrates Claude Code's state, so one command does the
  whole relocation. Previously this case failed with "New path does not exist (move
  the repo first, then run claude-mv)". The move runs only after every preflight check
  passes, inside the migration window, and is reverted by `rollback()` on any later
  layer failure or SIGINT/SIGTERM. `--dry-run` previews it (and previews Layers 7-8
  from the directory's current location). The already-moved workflow is unchanged.
  Refused (nothing touched) when `<new>`'s parent doesn't exist, when `<new>` exists
  but isn't a directory, in copy mode (`--copy`/`--from-home`), and in single-path
  auto-detect mode. Warns when the caller's working directory was inside `<old>`.
  Descendant project dirs (git worktrees, which live inside the moved directory) are
  discovered and migrated in the same run, and a rollback moves the directory back too.

- **Descendant project directories (git worktrees) are migrated.** Paths under the
  moved project, such as `<project>/.claude/worktrees/<name>`, have their own
  `~/.claude/projects/<encoded>/` directories. Layers 5, 6 and 9 already repointed
  their `history.jsonl`, `~/.claude.json` and `sessions/` entries by path prefix,
  but Layer 1 only renamed the project's own directory. So the descendants'
  transcripts were orphaned under their old names, and the residual scan (which
  only rescans files it rewrote) still reported "Clean". Layers 1-4 now also run
  for every directory named `<old_encoded>-…` whose real path is *confirmed* to
  lie under the old path. The evidence is transcript `cwd` fields, `~/.claude.json`
  keys or `history.jsonl` projects, and a confirmed path must also encode exactly
  to that directory name. Only a transcript `cwd` in the directory itself can move
  it: a key or history entry alone, which a stale entry for a deleted worktree
  provides for a sibling's memory-only directory, leaves it skipped as
  `unconfirmed`. A skipped directory's paths keep their `history.jsonl`,
  `~/.claude.json` and `sessions/` entries, so those still point at it, and a run
  aborts if any target name is a skipped directory. Nothing is guessed from the name, which is lossy:
  `/x/app-old` and `/x/app/old` encode alike. Unconfirmable directories, and
  directories holding sessions for both a descendant and another path, are
  skipped with a warning; sibling projects are left alone. Descendants need not
  exist on disk. Each descendant gets the encoding-collision check, and a run
  aborts before changing anything if a target name is another project's source
  name in the same migration. Rollback covers descendants: copy mode tracks every
  directory it creates (`copy_created_root` became a list). After a move, any
  confirmed descendant directory still at its old name is reported as residual.
- **`--no-descendants`** restores the previous behaviour (only the project's own
  directory; references to paths under it are still repointed).
- **`--json`** gains `descendants` (`oldEncoded`, `newEncoded`, `oldPaths`,
  `newPaths`) and `descendantsSkipped` (`encoded`, `reason`: `unrelated` /
  `shared` / `unconfirmed`, `paths`). The human report lists them too.
- **`scripts/manual-test.sh`**: an end-to-end check against a throwaway `HOME`
  (dry run, real run, re-run, `--json`), with an opt-in read-only `--dry-run`
  against the real `~/.claude`.

### Fixed

- **Re-running, or migrating onto a directory that already has sessions, no
  longer doubles the new suffix.** When the new path extends the old one
  (`app` → `app-renamed`), every new path contains the old one. Layers 2-4, 7
  and 8 rewrote with two sequential `str.replace` calls, so a second run (or a
  Layer 1 deep merge into a directory already holding new-path transcripts)
  turned `app-renamed` into `app-renamed-renamed`, in both the literal and the
  encoded form. `rewrite_paths_in_file` now makes one regex pass over all four
  forms, longest first, with the new forms mapped to themselves, so an old path
  that is really the start of a new one is left alone. The single pass also
  replaces the "replace the encoded form first" ordering rule.

## [0.9.0]

### Added

- **`--with-history`.** In copy mode, also carries the project's `history.jsonl`
  lines (the reverse-search prompt history) to the new location. It is purely
  *additive*: the source's lines are read, their `project` field is rewritten to the
  new path, and the copies are **appended** to the destination history — originals
  are never modified. Cross-account (`--from-home`) pulls from the source account's
  history; same-account `--copy` duplicates within the one file. Off by default
  (the project's history doesn't carry unless asked), and rejected outside copy mode
  (a move carries history automatically).

### Fixed

- **`--copy` no longer strips the source's history association.** Same-account
  `--copy` previously ran Layer 5's in-place rewrite, which changed the *preserved*
  source project's `history.jsonl` lines to point at the new path — so the source
  you intentionally kept lost its reverse-search history. Copy mode now leaves
  `history.jsonl` untouched by default, and only *adds* lines under `--with-history`.
  Layer 5 is now copy-aware: rewrite-in-place on a move, append-or-skip on a copy.

### Changed

- Version bumped to 0.9.0; `pyproject.toml` and the in-script `VERSION` kept in
  lockstep.

## [0.8.0]

### Added

- **Cross-account copy mode (`--from-home`).** claude-mv can now relocate a
  project's state from *another account's* home into the current account, for the
  cross-user copy case (`/home/alice/Documents/app` →
  `/home/bob/Documents/app`). `--from-home SRC_HOME` reads source state from
  `SRC_HOME/.claude` and `SRC_HOME/.claude.json` and **implies `--copy`** (the
  source is left intact). Two layers gain a source/destination split:
  - **Layer 1** copies the source project directory into the destination
    (`shutil.copy2`, read-only on the source) instead of moving it. Rollback removes
    only what was created in the destination; the source is never touched.
  - **Layer 6** *injects* the source's `~/.claude.json` project entry into the
    destination under the new key. Previously this layer only **renamed** an existing
    key — in a fresh cross-account copy there is no key to rename, so the migrated
    project never got a `.claude.json` entry. Missing source entry is a no-op; a
    missing destination `.claude.json` is created minimally.

  The readability preflight now targets the correct source (source project dir and
  source `.claude.json`), so an unreadable source still fails up front rather than
  silently migrating zero references.
- **`--copy` flag.** Same-account copy: behaves like a move but copies the project
  directory and leaves the source state in place. Suppresses the "old directory
  still exists" warning (for a copy, the source is the intended end state) in favor
  of an informational note.
- **Source-account session warning.** Cross-account runs cannot reliably verify
  whether a live Claude session is running as the *source* user (the active-session
  check only sees the current account, and the source `sessions/` dir may be
  unreadable). claude-mv now emits a best-effort warning — never a block — when it
  finds, or cannot rule out, a source-account session on the project.

### Changed

- Version bumped to 0.8.0; `pyproject.toml` and the in-script `VERSION` kept in
  lockstep.

## [0.7.0]

### Added

- **Readability preflight.** Before mutating anything, claude-mv now scans every
  file it must *read* (project transcripts, subagent metadata, memory files,
  `history.jsonl`, `~/.claude.json`, `.mcp.json`, project settings) for
  readability by the current user. If any are unreadable it aborts up front
  instead of silently leaving stale paths — the rewrite helpers return 0 on a
  read error, so an unreadable transcript would otherwise be migrated to 0
  references with no hard failure. Each unreadable file is classified to give
  *correct* remediation rather than a one-size guess:
  - **mask** — `getfacl` confirms an ACL mask is clamping read off an entry
    (a 0600 create forcing `mask::` to `---` clamps a named-user grant to
    effective `---`). Recommends `setfacl -R -m mask::rwx`, and explains why
    `chmod o+r` is a no-op here (you match the named-user ACL entry, not
    `other`).
  - **mask?** — same mode signature but `getfacl` isn't installed to confirm;
    steers toward `setfacl` and suggests installing the `acl` package.
  - **ownership** — owned by another account; steers to fixing it *as that
    account*.
  - **mode** — you own it but the mode is too restrictive; recommends
    `chmod -R u+rX`.

  This replaces an earlier mode-bit-only heuristic that over-claimed "ACL mask
  clamp" for any group/other read bit. Reading an ACL needs only inode
  metadata, so detection works even on files whose content can't be read. Not
  bypassable by `--force`: an unreadable file can only be mis-migrated.
- **Completeness manifest in `--json`.** The machine-readable report now carries
  a `manifest` array of `{file, refs, bytesBefore, bytesAfter, linesBefore,
  linesAfter}` per rewritten file, so external pre-removal verification is
  trivial and correct. A naive byte-size diff falsely flags data loss because
  path rewrites change file size (usually *growing* it, since the new path is
  typically longer). The robust, direction-independent integrity check is
  **line-count preservation** (`linesAfter == linesBefore`) — paths contain no
  newlines, so rewriting can never add or drop a line — combined with a
  basename-set match. `bytesBefore`/`bytesAfter` are still reported for size
  accounting.

### Changed

- Version bumped to 0.7.0; `pyproject.toml` and the in-script `VERSION` kept in
  lockstep.
