"""Tests for claude-mv."""

import json
import os
import shutil
import subprocess
import sys
import tempfile

import pytest

IS_WINDOWS = sys.platform == "win32"
# os.geteuid does not exist on Windows; evaluating it lazily keeps collection safe there.
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0

needs_mode_bits = pytest.mark.skipif(
    IS_WINDOWS, reason="POSIX mode bits: Windows chmod only toggles the read-only flag"
)
not_root = pytest.mark.skipif(IS_ROOT, reason="root bypasses file permissions")

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "claude-mv")


def run_claude_mv(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    """Run claude-mv with given args."""
    return subprocess.run(
        [sys.executable, SCRIPT, *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _encode(path: str) -> str:
    chars = "/\\:._-" if IS_WINDOWS else "/._-"
    return "".join("-" if ch in chars else ch for ch in path)


def _j(path: str) -> str:
    """A path as it appears inside a JSON string (backslashes doubled on Windows)."""
    return json.dumps(path)[1:-1]


def _fake_home_env(home: str) -> dict[str, str]:
    """Child environment whose home directory is `home` on every platform.

    POSIX reads HOME; Windows' expanduser reads USERPROFILE (HOME is ignored).
    """
    env = os.environ.copy()
    env["HOME"] = home
    env["USERPROFILE"] = home
    drive, tail = os.path.splitdrive(home)
    if drive:
        env["HOMEDRIVE"] = drive
        env["HOMEPATH"] = tail
    return env


def run_in_home(
    home: str, *args: str, env_overrides: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    """Run claude-mv with HOME overridden to an isolated fake home.

    env_overrides lets a test alter the child environment — e.g. PATH="" to
    hide getfacl and exercise the no-acl-tools fallback path.
    """
    env = _fake_home_env(home)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, SCRIPT, *args],
        capture_output=True,
        text=True,
        env=env,
    )


def _load_module():
    """Import the hyphen-named claude-mv script as a module for unit tests."""
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader("claude_mv_mod", SCRIPT)
    spec = importlib.util.spec_from_loader("claude_mv_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _acl_supported(tmpdir: str) -> bool:
    """True if setfacl exists and the filesystem honors ACLs here."""
    if shutil.which("setfacl") is None:
        return False
    probe = os.path.join(tmpdir, "_aclprobe")
    with open(probe, "w") as f:
        f.write("x")
    r = subprocess.run(["setfacl", "-m", "u:0:r", probe], capture_output=True, text=True)
    return r.returncode == 0


# ── Unit tests for encode_path ───────────────────────────────────────


class TestEncodePath:
    """Test the encoding function matches Claude Code's scheme."""

    @staticmethod
    def encode(path: str) -> str:
        """Replicate encode_path for testing."""
        return "".join("-" if ch in "/._-" else ch for ch in path)

    def test_basic_path(self):
        assert self.encode("/home/user/project") == "-home-user-project"

    def test_dots(self):
        assert self.encode("/home/user/.config") == "-home-user--config"

    def test_underscores(self):
        assert self.encode("/home/user/my_project") == "-home-user-my-project"

    def test_hyphens(self):
        assert self.encode("/home/user/my-project") == "-home-user-my-project"

    def test_mixed(self):
        assert self.encode("/home/user/my.project_v2-beta") == "-home-user-my-project-v2-beta"

    def test_lossy_collision(self):
        """Paths differing only in /._- encode identically."""
        assert self.encode("/a.b") == self.encode("/a-b") == self.encode("/a_b")


# ── CLI interface tests ──────────────────────────────────────────────


class TestCLI:
    def test_version(self):
        r = run_claude_mv("--version")
        assert r.returncode == 0
        assert "claude-mv" in r.stdout

    def test_help(self):
        r = run_claude_mv("--help")
        assert r.returncode == 0
        assert "old-path" in r.stdout or "PATH" in r.stdout

    def test_no_args(self):
        r = run_claude_mv()
        assert r.returncode == 2  # argparse error

    def test_root_path_guard(self):
        r = run_claude_mv("/", "/tmp/foo", "--json")  # noqa: S108
        assert r.returncode == 1
        data = json.loads(r.stdout)
        assert "too short" in data["errors"][0]

    def test_identical_paths(self):
        with tempfile.TemporaryDirectory() as d:
            r = run_claude_mv(d, d, "--json")
            assert r.returncode == 2  # NOOP
            data = json.loads(r.stdout)
            assert data["success"] is True

    def test_ancestor_descendant_guard(self):
        with tempfile.TemporaryDirectory() as parent:
            child = os.path.join(parent, "child")
            os.makedirs(child)
            r = run_claude_mv(parent, child, "--json")
            assert r.returncode == 1
            data = json.loads(r.stdout)
            assert "not supported" in data["errors"][0]

    def test_new_path_must_exist(self):
        r = run_claude_mv("/home/fake/old", "/home/fake/new", "--json")
        assert r.returncode == 1
        data = json.loads(r.stdout)
        assert "does not exist" in data["errors"][0]


# ── Dry run tests ────────────────────────────────────────────────────


class TestDryRun:
    def test_dry_run_no_modifications(self):
        """Dry run should not create any backup or modify files."""
        with tempfile.TemporaryDirectory() as d:
            old = os.path.join(d, "subdir", "old")
            new = os.path.join(d, "subdir", "new")
            os.makedirs(new)
            r = run_claude_mv(old, new, "--dry-run", "--json")
            data = json.loads(r.stdout)
            assert data["dryRun"] is True
            assert data["backupDir"] is None


# ── Replacement logic tests ──────────────────────────────────────────


class TestReplacementOrdering:
    """Verify replacement ordering handles edge cases."""

    @staticmethod
    def encode(path: str) -> str:
        return "".join("-" if ch in "/._-" else ch for ch in path)

    def test_old_encoded_in_new_path(self):
        """When old_encoded appears in new_path, encoded must be replaced first."""
        old_path = "/x"
        new_path = "/y-x"  # contains old_encoded "-x"
        old_encoded = self.encode(old_path)  # "-x"
        new_encoded = self.encode(new_path)  # "-y-x"
        assert old_encoded in new_path
        # Simulate: content has both forms
        content = f'cwd: "{old_path}", encoded: "{old_encoded}"'
        # Correct order: encoded first
        result = content.replace(old_encoded, new_encoded).replace(old_path, new_path)
        assert old_path not in result or old_path in new_path
        assert old_encoded not in result or old_encoded in new_encoded


# ── History.jsonl splice tests ───────────────────────────────────────


class TestHistorySplice:
    """Test the Layer 5 key-anchored splice logic."""

    def test_splice_correct_field(self):
        """Should only replace the 'project' field, not other fields with same value."""
        import re as re_mod

        old_path = "/home/user/app"
        new_path = "/home/user/app-v2"
        line = json.dumps({"cwd": old_path, "project": old_path, "title": "test"})

        old_fragment = json.dumps(old_path)
        new_fragment = json.dumps(new_path)
        replacement = '"project": ' + new_fragment
        patched = re_mod.sub(
            r'"project"\s*:\s*' + re_mod.escape(old_fragment),
            lambda m: replacement,
            line,
            count=1,
        )
        data = json.loads(patched)
        assert data["project"] == new_path
        assert data["cwd"] == old_path  # should NOT be changed

    def test_splice_preserves_other_keys(self):
        """Original key ordering and formatting should be preserved."""
        old_path = "/home/user/app"
        new_path = "/home/user/newapp"
        import re as re_mod

        # Compact JSON (no spaces)
        line = f'{{"project":"{old_path}","other":"value"}}'
        old_fragment = json.dumps(old_path)
        new_fragment = json.dumps(new_path)
        replacement = '"project": ' + new_fragment
        patched = re_mod.sub(
            r'"project"\s*:\s*' + re_mod.escape(old_fragment),
            lambda m: replacement,
            line,
            count=1,
        )
        data = json.loads(patched)
        assert data["project"] == new_path
        assert data["other"] == "value"


# ── End-to-end migration test ───────────────────────────────────────


class TestEndToEnd:
    """Full migration with mock ~/.claude structure."""

    def setup_method(self):
        """Create a fake ~/.claude directory structure."""
        self.tmpdir = tempfile.mkdtemp()
        self.fake_home = os.path.join(self.tmpdir, "home")
        self.claude_dir = os.path.join(self.fake_home, ".claude")
        self.old_path = os.path.join(self.fake_home, "projects", "myapp")
        self.new_path = os.path.join(self.fake_home, "projects", "myapp-v2")

        # Create directories
        os.makedirs(self.new_path)  # new path must exist
        os.makedirs(self.claude_dir)

    def teardown_method(self):
        shutil.rmtree(self.tmpdir)

    def test_no_claude_dir(self):
        """Should handle missing ~/.claude gracefully."""
        # Use a path where ~/.claude doesn't exist
        nohome = os.path.join(self.tmpdir, "nohome")
        os.makedirs(nohome)
        env = _fake_home_env(nohome)
        r = subprocess.run(
            [sys.executable, SCRIPT, self.old_path, self.new_path, "--json"],
            capture_output=True,
            text=True,
            env=env,
        )
        assert r.returncode == 1
        data = json.loads(r.stdout)
        assert any("~/.claude" in e or ".claude" in e for e in data["errors"])


# ── Directory move (Layer 0) ────────────────────────────────────────


class TestMoveDirectory:
    """When <old> exists and <new> doesn't, claude-mv moves the directory too."""

    def _build(self, tmp: str):
        home = os.path.join(tmp, "home")
        work = os.path.realpath(os.path.join(tmp, "work"))
        old_path = os.path.join(work, "my_app")
        new_path = os.path.join(work, "moved", "my_app")
        os.makedirs(old_path)
        os.makedirs(os.path.dirname(new_path))
        with open(os.path.join(old_path, "README.md"), "w") as f:
            f.write("hello\n")
        proj = os.path.join(home, ".claude", "projects", _encode(old_path))
        os.makedirs(proj)
        with open(os.path.join(proj, "session.jsonl"), "w") as f:
            f.write(json.dumps({"cwd": old_path, "type": "user"}) + "\n")
        return home, old_path, new_path

    def test_moves_directory_and_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            mcp = json.dumps({"mcpServers": {"x": {"command": "x", "cwd": "PLACEHOLDER"}}})
            home, old, new = self._build(tmp)
            with open(os.path.join(old, ".mcp.json"), "w") as f:
                f.write(mcp.replace("PLACEHOLDER", old))
            r = run_in_home(home, old, new, "--json")
            assert r.returncode == 0, r.stderr
            data = json.loads(r.stdout)
            assert any(c["layer"] == 0 for c in data["changes"])
            assert not os.path.exists(old)
            with open(os.path.join(new, "README.md")) as f:
                assert f.read() == "hello\n"
            with open(os.path.join(new, ".mcp.json")) as f:
                assert json.load(f)["mcpServers"]["x"]["cwd"] == new
            proj = os.path.join(home, ".claude", "projects", _encode(new))
            with open(os.path.join(proj, "session.jsonl")) as f:
                assert json.loads(f.readline())["cwd"] == new

    def test_dry_run_moves_nothing_but_previews(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new = self._build(tmp)
            with open(os.path.join(old, ".mcp.json"), "w") as f:
                f.write(json.dumps({"cwd": old}))
            r = run_in_home(home, old, new, "--dry-run", "--json")
            assert r.returncode == 0, r.stderr
            layers = {c["layer"] for c in json.loads(r.stdout)["changes"]}
            assert {0, 1, 7} <= layers  # Layer 7 previewed from the old location
            assert os.path.isdir(old)
            assert not os.path.exists(new)
            with open(os.path.join(old, ".mcp.json")) as f:
                assert json.load(f)["cwd"] == old

    def test_rollback_moves_directory_back(self):
        # Invalid .mcp.json referencing old path → Layer 7 validation fails → rollback.
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new = self._build(tmp)
            with open(os.path.join(old, ".mcp.json"), "w") as f:
                f.write('{"cwd": "' + old + '"')
            r = run_in_home(home, old, new, "--json")
            assert r.returncode == 4, r.stderr
            assert os.path.isfile(os.path.join(old, "README.md"))
            assert not os.path.exists(new)
            assert os.path.isdir(os.path.join(home, ".claude", "projects", _encode(old)))
            assert not os.path.exists(os.path.join(home, ".claude", "projects", _encode(new)))

    def test_missing_parent_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, old, _ = self._build(tmp)
            new = os.path.join(os.path.dirname(old), "nope", "deeper", "my_app")
            r = run_in_home(home, old, new, "--json")
            assert r.returncode == 1
            assert "Parent of new path does not exist" in json.loads(r.stdout)["errors"][0]
            assert os.path.isdir(old)

    def test_new_path_that_is_a_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new = self._build(tmp)
            with open(new, "w") as f:
                f.write("x")
            r = run_in_home(home, old, new, "--json")
            assert r.returncode == 1
            assert "not a directory" in json.loads(r.stdout)["errors"][0]
            assert os.path.isdir(old)

    def test_copy_mode_never_moves_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new = self._build(tmp)
            r = run_in_home(home, old, new, "--copy", "--json")
            assert r.returncode == 1
            assert "copy mode" in json.loads(r.stdout)["errors"][0]
            assert os.path.isdir(old)
            assert not os.path.exists(new)


# ── Readability preflight tests (#2) ─────────────────────────────────


class TestReadabilityPreflight:
    """Layer-0 preflight must fail up front on files it can't read, rather
    than silently leaving stale paths (rewrite helpers return 0 on read error)."""

    def _build(self, tmp: str, transcript_mode: int):
        home = os.path.join(tmp, "home")
        old_path = os.path.realpath(os.path.join(home, "work", "myapp"))
        new_path = os.path.realpath(os.path.join(home, "work", "myapp-renamed"))
        proj = os.path.join(home, ".claude", "projects", _encode(old_path))
        os.makedirs(proj)
        os.makedirs(new_path)
        transcript = os.path.join(proj, "session.jsonl")
        with open(transcript, "w") as f:
            f.write(json.dumps({"cwd": old_path, "type": "user"}) + "\n")
        os.chmod(transcript, transcript_mode)
        return home, old_path, new_path, transcript

    @needs_mode_bits
    @not_root
    def test_unreadable_blocks_migration(self):
        # 0o000, owned by us → 'mode' category → chmod remediation, no false
        # ACL-mask claim.
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new, transcript = self._build(tmp, 0o000)
            try:
                r = run_in_home(home, old, new, "--json")
                assert r.returncode == 1
                data = json.loads(r.stdout)
                assert data["success"] is False
                joined = " ".join(data["errors"])
                assert "silent partial migration" in joined
                assert "session.jsonl" in joined
                assert "chmod -R u+rX" in joined
            finally:
                os.chmod(transcript, 0o600)  # let TemporaryDirectory clean up

    @needs_mode_bits
    @not_root
    def test_fallback_heuristic_recommends_setfacl_without_getfacl(self):
        # Mode 0o044 (owner no read, group/other read advertised) with getfacl
        # hidden via PATH="" → 'mask?' fallback → must steer to setfacl, since
        # chmod o+r is a no-op against a named-user ACL entry.
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new, transcript = self._build(tmp, 0o044)
            try:
                r = run_in_home(home, old, new, "--json", env_overrides={"PATH": ""})
                assert r.returncode == 1
                joined = " ".join(json.loads(r.stdout)["errors"])
                assert "setfacl" in joined
                assert "mask" in joined
            finally:
                os.chmod(transcript, 0o600)

    @not_root
    def test_readable_files_pass_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new, _ = self._build(tmp, 0o600)
            r = run_in_home(home, old, new, "--json")
            assert r.returncode == 0
            data = json.loads(r.stdout)
            assert data["success"] is True


class TestAclMaskDetection:
    """Precise getfacl-based mask-clamp detection (replaces the old mode-bit
    heuristic that over-claimed 'mask' for any group/other read bit)."""

    @pytest.mark.skipif(IS_WINDOWS, reason="POSIX ACLs (setfacl/getfacl) do not exist on Windows")
    @not_root
    def test_detects_real_mask_clamp_and_clears_normal_file(self):
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            if not _acl_supported(tmp):
                pytest.skip("setfacl unavailable or filesystem lacks ACL support")
            normal = os.path.join(tmp, "normal")
            with open(normal, "w") as f:
                f.write("x")
            # No ACL clamp → False (getfacl ran, found nothing).
            assert mod.acl_mask_clamps_read(normal) is False

            clamped = os.path.join(tmp, "clamped")
            with open(clamped, "w") as f:
                f.write("x")
            # Named-user grant of read, then clamp the mask to nothing → the
            # entry's #effective perms lose read: the exact mask-clamp signature.
            subprocess.run(["setfacl", "-m", "u:0:r", clamped], check=True)
            subprocess.run(["setfacl", "-m", "mask::---", clamped], check=True)
            assert mod.acl_mask_clamps_read(clamped) is True
            # And classify_unreadable routes it to the 'mask' category.
            assert mod.classify_unreadable(clamped) == "mask"

    def test_returns_none_without_getfacl(self):
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            f = os.path.join(tmp, "f")
            with open(f, "w") as fh:
                fh.write("x")
            orig = os.environ.get("PATH", "")
            try:
                os.environ["PATH"] = ""  # hide getfacl from shutil.which
                assert mod.acl_mask_clamps_read(f) is None
            finally:
                os.environ["PATH"] = orig


# ── Completeness manifest tests (#4) ─────────────────────────────────


class TestManifest:
    """--json must carry a structured per-file manifest so external pre-rm
    verification (basename-set + size-delta-direction + tail-parses-JSON) is
    trivial — a naive byte-diff falsely flags loss because rewrites GROW files."""

    def test_manifest_records_refs_and_sizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            old_path = os.path.realpath(os.path.join(home, "work", "app"))
            # new path strictly longer → every rewritten file must grow
            new_path = os.path.realpath(os.path.join(home, "work", "app-much-longer"))
            proj = os.path.join(home, ".claude", "projects", _encode(old_path))
            os.makedirs(proj)
            os.makedirs(new_path)
            transcript = os.path.join(proj, "session.jsonl")
            with open(transcript, "w") as f:
                f.write(json.dumps({"cwd": old_path, "type": "user"}) + "\n")
                f.write(json.dumps({"file_path": old_path + "/main.py"}) + "\n")
            # history.jsonl exercises the layer-5 manifest path
            with open(os.path.join(home, ".claude", "history.jsonl"), "w") as f:
                f.write(json.dumps({"project": old_path, "display": "hi"}) + "\n")

            r = run_in_home(home, old_path, new_path, "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            man = data["manifest"]
            assert man, "manifest should not be empty"
            for entry in man:
                assert set(entry) >= {
                    "file",
                    "refs",
                    "bytesBefore",
                    "bytesAfter",
                    "linesBefore",
                    "linesAfter",
                }
                assert entry["refs"] >= 1
                # rewrite grows the file here (new path is longer than old)...
                assert entry["bytesAfter"] >= entry["bytesBefore"]
                # ...but the direction-independent no-truncation invariant is
                # that line count is preserved (paths contain no newlines).
                assert entry["linesAfter"] == entry["linesBefore"]
            files = {os.path.basename(e["file"]) for e in man}
            assert "session.jsonl" in files
            assert "history.jsonl" in files

    def test_dry_run_manifest_empty(self):
        """Dry run writes nothing, so the manifest stays empty (no false record)."""
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            old_path = os.path.realpath(os.path.join(home, "work", "app"))
            new_path = os.path.realpath(os.path.join(home, "work", "app2"))
            proj = os.path.join(home, ".claude", "projects", _encode(old_path))
            os.makedirs(proj)
            os.makedirs(new_path)
            with open(os.path.join(proj, "session.jsonl"), "w") as f:
                f.write(json.dumps({"cwd": old_path}) + "\n")
            r = run_in_home(home, old_path, new_path, "--dry-run", "--json")
            data = json.loads(r.stdout)
            assert data["manifest"] == []


# ── Cross-account copy tests (#1, #3, #5) ────────────────────────────


class TestCrossAccount:
    """--from-home reads another account's state and COPIES it in, injecting the
    source's .claude.json project entry (rename-only would no-op cross-account)."""

    def _build(self, tmp: str):
        src_home = os.path.join(tmp, "src_home")
        dst_home = os.path.join(tmp, "dst_home")
        old_path = os.path.realpath(os.path.join(src_home, "Documents", "calque"))
        new_path = os.path.realpath(os.path.join(dst_home, "Documents", "calque"))

        # Source: a project dir with a transcript + a .claude.json project entry.
        src_proj = os.path.join(src_home, ".claude", "projects", _encode(old_path))
        os.makedirs(src_proj)
        with open(os.path.join(src_proj, "session.jsonl"), "w") as f:
            f.write(json.dumps({"cwd": old_path, "type": "user"}) + "\n")
            f.write(json.dumps({"file_path": old_path + "/main.py"}) + "\n")
        with open(os.path.join(src_home, ".claude.json"), "w") as f:
            json.dump({"projects": {old_path: {"history": [], "root": old_path}}}, f)

        # Destination account exists with its own (unrelated) state.
        os.makedirs(os.path.join(dst_home, ".claude", "projects"))
        os.makedirs(new_path)
        with open(os.path.join(dst_home, ".claude.json"), "w") as f:
            json.dump({"projects": {"/some/other/proj": {}}}, f)
        return src_home, dst_home, old_path, new_path

    def test_cross_account_copy_injects_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_home, dst_home, old, new = self._build(tmp)
            src_proj = os.path.join(src_home, ".claude", "projects", _encode(old))

            r = run_in_home(dst_home, "--from-home", src_home, old, new, "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            assert data["success"] is True

            # Destination project dir populated with the rewritten transcript.
            dst_proj = os.path.join(dst_home, ".claude", "projects", _encode(new))
            dst_transcript = os.path.join(dst_proj, "session.jsonl")
            assert os.path.isfile(dst_transcript)
            with open(dst_transcript) as f:
                body = f.read()
            assert _j(new) in body
            assert _j(old) not in body

            # Source is untouched (copy, not move).
            assert os.path.isfile(os.path.join(src_proj, "session.jsonl"))
            with open(os.path.join(src_proj, "session.jsonl")) as f:
                assert _j(old) in f.read()

            # Destination .claude.json gained the injected project key, kept its own.
            with open(os.path.join(dst_home, ".claude.json")) as f:
                dst_cj = json.load(f)
            assert new in dst_cj["projects"]
            assert dst_cj["projects"][new]["root"] == new
            assert "/some/other/proj" in dst_cj["projects"]

            # No "old directory still exists" warning under copy semantics.
            assert not any("still exists" in w for w in data["warnings"])

    def test_cross_account_missing_src_home_claude_dir_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, dst_home, old, new = self._build(tmp)
            empty_src = os.path.join(tmp, "empty_src")
            os.makedirs(empty_src)
            r = run_in_home(dst_home, "--from-home", empty_src, old, new, "--json")
            assert r.returncode == 1
            assert any(".claude" in e for e in json.loads(r.stdout)["errors"])

    def test_cross_account_requires_both_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_home, dst_home, _, new = self._build(tmp)
            r = run_in_home(dst_home, "--from-home", src_home, new, "--json")
            assert r.returncode == 1
            assert any("both paths" in e for e in json.loads(r.stdout)["errors"])

    def test_rollback_removes_copy_and_preserves_source_on_failure(self):
        # Force a Layer 6 failure (corrupt destination .claude.json) AFTER Layer 1
        # has copied the project in, then assert rollback removed the copied tree
        # and never touched the source — the core data-safety property of copy mode.
        with tempfile.TemporaryDirectory() as tmp:
            src_home, dst_home, old, new = self._build(tmp)
            src_proj = os.path.join(src_home, ".claude", "projects", _encode(old))
            with open(os.path.join(dst_home, ".claude.json"), "w") as f:
                f.write("{ this is not valid json")

            r = run_in_home(dst_home, "--from-home", src_home, old, new, "--json")
            assert r.returncode == 4  # EXIT_ROLLBACK
            assert json.loads(r.stdout)["success"] is False

            # Copied destination tree is gone (rollback removed what it created).
            dst_proj = os.path.join(dst_home, ".claude", "projects", _encode(new))
            assert not os.path.exists(dst_proj)
            # Source is fully intact.
            with open(os.path.join(src_proj, "session.jsonl")) as f:
                assert _j(old) in f.read()

    def test_rollback_merge_case_keeps_preexisting_dst_files(self):
        # When the destination project dir ALREADY exists, rollback must unlink only
        # the files/dirs we copied in and leave the pre-existing ones intact (the
        # copy_created_root==None branch via created_files/created_dirs).
        with tempfile.TemporaryDirectory() as tmp:
            src_home, dst_home, old, new = self._build(tmp)
            dst_proj = os.path.join(dst_home, ".claude", "projects", _encode(new))
            os.makedirs(os.path.join(dst_proj, "sub"))
            keeper = os.path.join(dst_proj, "sub", "preexisting.jsonl")
            with open(keeper, "w") as f:
                f.write("keep me\n")
            with open(os.path.join(dst_home, ".claude.json"), "w") as f:
                f.write("{ invalid")  # force Layer 6 failure → rollback

            r = run_in_home(dst_home, "--from-home", src_home, old, new, "--json")
            assert r.returncode == 4
            # Pre-existing dst content survives; copied-in transcript is gone.
            assert os.path.isfile(keeper)
            assert not os.path.exists(os.path.join(dst_proj, "session.jsonl"))

    def test_inject_creates_minimal_dst_claude_json_when_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_home, dst_home, old, new = self._build(tmp)
            os.remove(os.path.join(dst_home, ".claude.json"))  # fresh dst account

            r = run_in_home(dst_home, "--from-home", src_home, old, new, "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            with open(os.path.join(dst_home, ".claude.json")) as f:
                cj = json.load(f)
            assert new in cj["projects"]
            assert cj["projects"][new]["root"] == new

    def test_missing_source_claude_json_is_noop_not_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_home, dst_home, old, new = self._build(tmp)
            os.remove(os.path.join(src_home, ".claude.json"))  # source has no entry

            r = run_in_home(dst_home, "--from-home", src_home, old, new, "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            # Project dir still copied; dst .claude.json simply gains no new key.
            dst_proj = os.path.join(dst_home, ".claude", "projects", _encode(new))
            assert os.path.isfile(os.path.join(dst_proj, "session.jsonl"))
            with open(os.path.join(dst_home, ".claude.json")) as f:
                assert new not in json.load(f)["projects"]


class TestCopyMode:
    """Same-account --copy: behaves like a move but leaves the source dir intact
    and suppresses the 'old directory still exists' warning."""

    def test_copy_preserves_source_project_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            old_path = os.path.realpath(os.path.join(home, "work", "app"))
            new_path = os.path.realpath(os.path.join(home, "work", "app-copy"))
            proj = os.path.join(home, ".claude", "projects", _encode(old_path))
            os.makedirs(proj)
            os.makedirs(new_path)
            with open(os.path.join(proj, "session.jsonl"), "w") as f:
                f.write(json.dumps({"cwd": old_path}) + "\n")

            r = run_in_home(home, old_path, new_path, "--copy", "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)

            # Source project dir survives; destination got a copy.
            assert os.path.isfile(os.path.join(proj, "session.jsonl"))
            dst_proj = os.path.join(home, ".claude", "projects", _encode(new_path))
            assert os.path.isfile(os.path.join(dst_proj, "session.jsonl"))
            assert not any("still exists" in w for w in data["warnings"])


class TestWithHistory:
    """Layer 5 is copy-aware: move rewrites in place, copy leaves history alone by
    default (fixing the source-history-stripping bug), --with-history appends."""

    def _build_same_account(self, tmp: str):
        home = os.path.join(tmp, "home")
        old = os.path.realpath(os.path.join(home, "work", "a"))
        new = os.path.realpath(os.path.join(home, "work", "b"))
        proj = os.path.join(home, ".claude", "projects", _encode(old))
        os.makedirs(proj)
        os.makedirs(new)
        with open(os.path.join(proj, "s.jsonl"), "w") as f:
            f.write(json.dumps({"cwd": old}) + "\n")
        with open(os.path.join(home, ".claude", "history.jsonl"), "w") as f:
            f.write(json.dumps({"project": old, "display": "p1"}) + "\n")
            f.write(json.dumps({"project": "/other", "display": "unrelated"}) + "\n")
        return home, old, new

    def _history_projects(self, home: str):
        out = []
        with open(os.path.join(home, ".claude", "history.jsonl")) as f:
            for line in f:
                line = line.strip()
                if line:
                    out.append(json.loads(line)["project"])
        return out

    def test_copy_without_with_history_preserves_source_history(self):
        # The bug fix: --copy must NOT rewrite the preserved source's history line.
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new = self._build_same_account(tmp)
            r = run_in_home(home, old, new, "--copy", "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            projects = self._history_projects(home)
            assert old in projects  # source association intact
            assert new not in projects  # nothing carried without the flag
            assert "/other" in projects

    def test_copy_with_history_appends_and_keeps_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new = self._build_same_account(tmp)
            r = run_in_home(home, old, new, "--copy", "--with-history", "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            projects = self._history_projects(home)
            assert old in projects  # original preserved
            assert new in projects  # rewritten copy appended
            assert "/other" in projects

    def test_move_still_rewrites_history_in_place(self):
        # Regression guard: a plain move must keep rewriting in place (old -> new).
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new = self._build_same_account(tmp)
            r = run_in_home(home, old, new, "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            projects = self._history_projects(home)
            assert old not in projects
            assert new in projects

    def test_cross_account_with_history_carries_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_home = os.path.join(tmp, "src")
            dst_home = os.path.join(tmp, "dst")
            old = os.path.realpath(os.path.join(src_home, "Documents", "calque"))
            new = os.path.realpath(os.path.join(dst_home, "Documents", "calque"))
            src_proj = os.path.join(src_home, ".claude", "projects", _encode(old))
            os.makedirs(src_proj)
            os.makedirs(new)
            os.makedirs(os.path.join(dst_home, ".claude", "projects"))
            with open(os.path.join(src_proj, "s.jsonl"), "w") as f:
                f.write(json.dumps({"cwd": old}) + "\n")
            with open(os.path.join(src_home, ".claude", "history.jsonl"), "w") as f:
                f.write(json.dumps({"project": old, "display": "p1"}) + "\n")
            with open(os.path.join(dst_home, ".claude", "history.jsonl"), "w") as f:
                f.write(json.dumps({"project": "/dst/native", "display": "keep"}) + "\n")

            r = run_in_home(dst_home, "--from-home", src_home, old, new, "--with-history", "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            # Destination history gained the rewritten line, kept its own.
            dst_projects = self._history_projects(dst_home)
            assert new in dst_projects
            assert "/dst/native" in dst_projects
            # Source history is untouched (still references old, no new line).
            with open(os.path.join(src_home, ".claude", "history.jsonl")) as f:
                src_body = f.read()
            assert _j(old) in src_body
            assert _j(new) not in src_body

    def test_with_history_rejected_outside_copy_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new = self._build_same_account(tmp)
            r = run_in_home(home, old, new, "--with-history", "--json")
            assert r.returncode == 1
            assert any("copy mode" in e for e in json.loads(r.stdout)["errors"])

    def test_rollback_deletes_freshly_created_dst_history(self):
        # Layer 5 (--with-history) creates a dst history.jsonl that did not exist,
        # then Layer 6 fails (corrupt SOURCE .claude.json) -> rollback must delete
        # the freshly-created file rather than leave a partial one behind.
        with tempfile.TemporaryDirectory() as tmp:
            src_home = os.path.join(tmp, "src")
            dst_home = os.path.join(tmp, "dst")
            old = os.path.realpath(os.path.join(src_home, "Documents", "p"))
            new = os.path.realpath(os.path.join(dst_home, "Documents", "p"))
            src_proj = os.path.join(src_home, ".claude", "projects", _encode(old))
            os.makedirs(src_proj)
            os.makedirs(new)
            os.makedirs(os.path.join(dst_home, ".claude", "projects"))
            with open(os.path.join(src_proj, "s.jsonl"), "w") as f:
                f.write(json.dumps({"cwd": old}) + "\n")
            with open(os.path.join(src_home, ".claude", "history.jsonl"), "w") as f:
                f.write(json.dumps({"project": old, "display": "p1"}) + "\n")
            # Corrupt source .claude.json so Layer 6 fails after Layer 5 appended.
            with open(os.path.join(src_home, ".claude.json"), "w") as f:
                f.write("{ not json")
            dst_history = os.path.join(dst_home, ".claude", "history.jsonl")
            assert not os.path.exists(dst_history)

            r = run_in_home(dst_home, "--from-home", src_home, old, new, "--with-history", "--json")
            assert r.returncode == 4  # EXIT_ROLLBACK
            # Freshly-created dst history removed; copied project tree removed too.
            assert not os.path.exists(dst_history)
            assert not os.path.exists(os.path.join(dst_home, ".claude", "projects", _encode(new)))


# ── Backslash safety tests ──────────────────────────────────────────


class TestBackslashSafety:
    """Verify re.sub lambda replacement prevents backslash interpretation."""

    def test_regex_replacement_no_backreference(self):
        """Lambda replacement should not interpret \\1 as backreference."""
        import re as re_mod

        pattern = re_mod.compile(r"old")
        replacement = r"new\1path"
        result = pattern.sub(lambda m: replacement, "old stuff")
        assert result == r"new\1path stuff"  # literal, not backreference


# ── Layer 4: memory lines that describe a path relationship ─────────


class TestMemoryRelationshipLines:
    """A memory line holding both the old and the new path is about the two
    paths ("<new> is a symlink to <old>"). Rewriting it collapses both halves
    into one string, so it is left alone and named in a warning. Every other
    line rewrites as before, and each rewritten line is reported."""

    def _setup(self, tmp: str) -> tuple[str, str, str, str]:
        home = os.path.join(tmp, "home")
        old_path = os.path.realpath(os.path.join(home, "work", "town", "app"))
        new_path = os.path.realpath(os.path.join(home, "work", "app"))
        proj = os.path.join(home, ".claude", "projects", _encode(old_path))
        os.makedirs(os.path.join(proj, "memory"))
        os.makedirs(new_path)
        with open(os.path.join(proj, "session.jsonl"), "w") as f:
            f.write(json.dumps({"cwd": old_path}) + "\n")
        mem = os.path.join(proj, "memory", "relationship.md")
        with open(mem, "w") as f:
            f.write(f"`{new_path}` is a symlink to `{old_path}`.\n")
            f.write(f"The corpus lives at {old_path}/corpus.\n")
            f.write(f"cp {old_path}/a {old_path}/b\n")
            f.write(f"Transcripts moved from {_encode(old_path)} to {_encode(new_path)}.\n")
        return home, old_path, new_path, mem

    def _l4(self, data: dict) -> dict:
        l4 = [c for c in data["changes"] if c["layer"] == 4]
        assert len(l4) == 1, data["changes"]
        return l4[0]

    def test_relationship_line_kept_and_warned(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new, _ = self._setup(tmp)
            r = run_in_home(home, old, new, "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            mem = os.path.join(
                home, ".claude", "projects", _encode(new), "memory", "relationship.md"
            )
            with open(mem) as f:
                lines = f.read().splitlines()
            assert lines[0] == f"`{new}` is a symlink to `{old}`."
            assert lines[1] == f"The corpus lives at {new}/corpus."
            assert lines[2] == f"cp {new}/a {new}/b"
            assert lines[3] == f"Transcripts moved from {_encode(old)} to {_encode(new)}."
            named = [w for w in data["warnings"] if "relationship.md:1" in w]
            assert named, data["warnings"]
            assert any("relationship.md:4" in w for w in data["warnings"]), data["warnings"]
            got = self._l4(data)["lines"]
            assert [e["line"] for e in got] == [2, 3]
            assert got[0]["before"] == f"The corpus lives at {old}/corpus."
            assert got[0]["after"] == f"The corpus lives at {new}/corpus."

    def test_dry_run_reports_lines_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new, mem = self._setup(tmp)
            with open(mem) as f:
                before = f.read()
            r = run_in_home(home, old, new, "--dry-run", "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            with open(mem) as f:
                assert f.read() == before
            assert any("relationship.md:1" in w for w in data["warnings"]), data["warnings"]
            assert [e["line"] for e in self._l4(data)["lines"]] == [2, 3]

    def test_human_output_shows_changed_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new, _ = self._setup(tmp)
            r = run_in_home(home, old, new, "--dry-run")
            assert r.returncode == 0, r.stdout + r.stderr
            assert f"- The corpus lives at {old}/corpus." in r.stderr
            assert f"+ The corpus lives at {new}/corpus." in r.stderr


# ── Descendant project dirs (worktrees) ──────────────────────────────


WORKTREES = [
    "fix-login-redirect-3a9c1e",
    "refactor-audio-engine-7d2b40",
    "add-dark-mode-5e8f13",
    "update-dependencies-b41c02",
]


def _dead_pid() -> int:
    """A pid that just exited, so Layer 9 treats its session file as stale."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _transcript_lines(cwd: str, session_id: str) -> list[str]:
    return [
        json.dumps(
            {
                "type": "user",
                "cwd": cwd,
                "sessionId": session_id,
                "gitBranch": "main",
                "message": {"role": "user", "content": "look at the README"},
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "cwd": cwd,
                "sessionId": session_id,
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Read",
                            "input": {"file_path": cwd + "/README.md"},
                        }
                    ],
                },
            }
        ),
    ]


def _write_lines(path: str, lines: list[str]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")


def _read(path: str) -> str:
    with open(path) as f:
        return f.read()


def _snapshot(root: str) -> dict[str, str]:
    """Every file under root (relative path -> content), plus dir names."""
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for d in dirnames:
            out[os.path.relpath(os.path.join(dirpath, d), root) + "/"] = ""
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            out[os.path.relpath(full, root)] = _read(full)
    return out


class TestDescendants:
    """Project dirs for paths UNDER the moved project (git worktrees) move with it.

    Layers 5/6/9 repoint descendant entries by prefix; without this, layers 1-4
    left the descendants' transcript dirs behind under their old encoded names.
    """

    def _build(self, tmp: str, new_name: str = "WOODSHED", create_worktrees: bool = True):
        home = os.path.realpath(os.path.join(tmp, "home"))
        claude = os.path.join(home, ".claude")
        projects = os.path.join(claude, "projects")
        old = os.path.join(home, "WOODSHED")
        new = os.path.join(home, "MOVED", new_name)
        sibling = os.path.join(home, "WOODSHED-old")
        wts = [os.path.join(old, ".claude", "worktrees", w) for w in WORKTREES]

        os.makedirs(new)  # the main move has happened
        if create_worktrees:
            for w in WORKTREES:
                os.makedirs(os.path.join(new, ".claude", "worktrees", w))

        _write_lines(
            os.path.join(projects, _encode(old), "main-session.jsonl"),
            _transcript_lines(old, "s-main"),
        )
        _write_lines(
            os.path.join(projects, _encode(old), "memory", "MEMORY.md"),
            [f"- see {old}/README.md"],
        )
        for i, wt in enumerate(wts):
            _write_lines(
                os.path.join(projects, _encode(wt), f"wt{i}.jsonl"),
                _transcript_lines(wt, f"s-wt{i}"),
            )
        # A subagent transcript in one worktree dir, nested like Claude Code's.
        _write_lines(
            os.path.join(projects, _encode(wts[0]), "wt0", "subagents", "agent-a.jsonl"),
            _transcript_lines(wts[0], "s-wt0"),
        )
        # The sibling shares the encoded prefix but is a different project.
        _write_lines(
            os.path.join(projects, _encode(sibling), "sib.jsonl"),
            _transcript_lines(sibling, "s-sib"),
        )

        _write_lines(
            os.path.join(claude, "history.jsonl"),
            [json.dumps({"project": p, "display": "hi"}) for p in [old, *wts, sibling]],
        )
        with open(os.path.join(home, ".claude.json"), "w") as f:
            json.dump(
                {"projects": {p: {"allowedTools": [], "root": p} for p in [old, *wts, sibling]}},
                f,
            )
        os.makedirs(os.path.join(claude, "sessions"))
        pid = _dead_pid()
        for i, wt in enumerate(wts):
            with open(os.path.join(claude, "sessions", f"{i}.json"), "w") as fh:
                json.dump({"pid": pid, "sessionId": f"s-wt{i}", "cwd": wt}, fh)

        return {
            "home": home,
            "projects": projects,
            "old": old,
            "new": new,
            "sibling": sibling,
            "wts": wts,
            "new_wts": [new + wt[len(old) :] for wt in wts],
        }

    # ── the main property ────────────────────────────────────────────

    def test_worktree_dirs_renamed_and_rewritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)

            assert len(data["descendants"]) == len(WORKTREES)
            for i, (wt, new_wt) in enumerate(zip(f["wts"], f["new_wts"], strict=True)):
                assert not os.path.exists(os.path.join(f["projects"], _encode(wt)))
                new_dir = os.path.join(f["projects"], _encode(new_wt))
                body = _read(os.path.join(new_dir, f"wt{i}.jsonl"))
                lines = [json.loads(line) for line in body.splitlines()]
                assert lines[0]["cwd"] == new_wt
                assert lines[1]["message"]["content"][0]["input"]["file_path"] == (
                    new_wt + "/README.md"
                )
                assert _j(f["old"]) + "/" not in body
            # Nested subagent transcript rewritten too.
            sub = os.path.join(
                f["projects"], _encode(f["new_wts"][0]), "wt0", "subagents", "agent-a.jsonl"
            )
            assert _j(f["new_wts"][0]) in _read(sub)
            # Main project still migrates exactly as before.
            assert os.path.isfile(
                os.path.join(f["projects"], _encode(f["new"]), "main-session.jsonl")
            )
            # (The file rescan's "Residual" hits here come from the WOODSHED-old
            # sibling's paths containing the old path — pre-existing behaviour.)
            assert not any("descendant project dir still present" in w for w in data["warnings"])

    def test_missing_worktree_dirs_still_migrate(self):
        # The worktrees were deleted before the move: only the main new path exists.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp, create_worktrees=False)
            for new_wt in f["new_wts"]:
                assert not os.path.exists(new_wt)
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            assert len(json.loads(r.stdout)["descendants"]) == len(WORKTREES)
            for wt, new_wt in zip(f["wts"], f["new_wts"], strict=True):
                assert not os.path.exists(os.path.join(f["projects"], _encode(wt)))
                assert os.path.isdir(os.path.join(f["projects"], _encode(new_wt)))

    def test_sibling_with_shared_prefix_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            sib_dir = os.path.join(f["projects"], _encode(f["sibling"]))
            before = _snapshot(sib_dir)
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            assert _snapshot(sib_dir) == before
            skipped = {s["encoded"]: s for s in data["descendantsSkipped"]}
            assert skipped[_encode(f["sibling"])]["reason"] == "unrelated"
            assert f["sibling"] not in str(data["descendants"])
            # The sibling's history and .claude.json entries keep their path.
            assert _j(f["sibling"]) in _read(os.path.join(f["home"], ".claude", "history.jsonl"))
            with open(os.path.join(f["home"], ".claude.json")) as fh:
                assert f["sibling"] in json.load(fh)["projects"]

    def test_unconfirmable_dir_skipped_with_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            # Shares the prefix, but nothing names its real path.
            mystery = os.path.join(f["projects"], _encode(f["old"]) + "-mystery")
            _write_lines(os.path.join(mystery, "x.jsonl"), [json.dumps({"type": "summary"})])
            before = _snapshot(mystery)
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            assert _snapshot(mystery) == before
            assert any(os.path.basename(mystery) in w for w in data["warnings"])
            skipped = {s["encoded"]: s["reason"] for s in data["descendantsSkipped"]}
            assert skipped[os.path.basename(mystery)] == "unconfirmed"

    def test_dir_shared_with_a_sibling_skipped_with_warning(self):
        # <old>/old and <old>-old encode alike; one dir holding both can't be moved.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            sib_dir = os.path.join(f["projects"], _encode(f["sibling"]))
            _write_lines(
                os.path.join(sib_dir, "inner.jsonl"),
                _transcript_lines(os.path.join(f["old"], "old"), "s-inner"),
            )
            before = _snapshot(sib_dir)
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            assert _snapshot(sib_dir) == before
            skipped = {s["encoded"]: s["reason"] for s in data["descendantsSkipped"]}
            assert skipped[_encode(f["sibling"])] == "shared"
            assert any("both under" in w for w in data["warnings"])

    def test_dry_run_lists_descendants_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            before = _snapshot(f["home"])
            r = run_in_home(f["home"], f["old"], f["new"], "--dry-run", "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            assert _snapshot(f["home"]) == before
            assert data["dryRun"] is True
            listed = {d["oldEncoded"]: d for d in data["descendants"]}
            for wt, new_wt in zip(f["wts"], f["new_wts"], strict=True):
                assert listed[_encode(wt)]["newEncoded"] == _encode(new_wt)
                assert listed[_encode(wt)]["oldPaths"] == [wt]
                assert listed[_encode(wt)]["newPaths"] == [new_wt]
            renames = [c for c in data["changes"] if c["layer"] == 1]
            assert len(renames) == 1 + len(WORKTREES)
            # Layer 2 preview counts the descendant transcripts' refs too.
            l2_files = {
                os.path.basename(str(c["file"])) for c in data["changes"] if c["layer"] == 2
            }
            assert {f"wt{i}.jsonl" for i in range(len(WORKTREES))} <= l2_files

    def test_dry_run_human_report_lists_descendants(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            r = run_in_home(f["home"], f["old"], f["new"], "--dry-run")
            assert r.returncode == 0, r.stderr
            assert f"Descendant project dirs (would migrate): {len(WORKTREES)}" in r.stderr
            for wt in f["wts"]:
                assert _encode(wt) in r.stderr

    def test_no_descendants_restores_old_behaviour(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            r = run_in_home(f["home"], f["old"], f["new"], "--no-descendants", "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            assert data["descendants"] == []
            assert data["descendantsSkipped"] == []
            for wt in f["wts"]:
                assert os.path.isdir(os.path.join(f["projects"], _encode(wt)))
            assert [c for c in data["changes"] if c["layer"] == 1] == [
                c
                for c in data["changes"]
                if c["layer"] == 1 and _encode(f["old"]) in c["description"]
            ]

    def test_existing_target_dir_is_deep_merged(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            target = os.path.join(f["projects"], _encode(f["new_wts"][1]))
            _write_lines(
                os.path.join(target, "already-there.jsonl"),
                _transcript_lines(f["new_wts"][1], "s-x"),
            )
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            assert os.path.isfile(os.path.join(target, "already-there.jsonl"))
            assert _j(f["new_wts"][1]) in _read(os.path.join(target, "wt1.jsonl"))
            assert not os.path.exists(os.path.join(f["projects"], _encode(f["wts"][1])))
            assert any(
                "Deep-merged" in str(c["description"]) and c["layer"] == 1 for c in data["changes"]
            )

    def test_copy_leaves_source_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            before = {wt: _snapshot(os.path.join(f["projects"], _encode(wt))) for wt in f["wts"]}
            r = run_in_home(f["home"], f["old"], f["new"], "--copy", "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            for i, (wt, new_wt) in enumerate(zip(f["wts"], f["new_wts"], strict=True)):
                assert _snapshot(os.path.join(f["projects"], _encode(wt))) == before[wt]
                copied = _read(os.path.join(f["projects"], _encode(new_wt), f"wt{i}.jsonl"))
                assert _j(new_wt) in copied
                assert _j(wt) not in copied

    def test_rollback_restores_everything_on_later_failure(self):
        # Corrupt .claude.json makes Layer 6 fail AFTER every project dir moved.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            with open(os.path.join(f["home"], ".claude.json"), "w") as fh:
                fh.write("{ not json")
            before = _snapshot(f["home"])
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 4, r.stdout + r.stderr  # EXIT_ROLLBACK
            assert len(json.loads(r.stdout)["descendants"]) == len(WORKTREES)
            assert _snapshot(f["home"]) == before

    def test_copy_rollback_removes_every_copied_dir(self):
        # copy_created_roots is a list: each descendant copy must be removed.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            with open(os.path.join(f["home"], ".claude.json"), "w") as fh:
                fh.write("{ not json")
            before = _snapshot(f["home"])
            r = run_in_home(f["home"], f["old"], f["new"], "--copy", "--json")
            assert r.returncode == 4, r.stdout + r.stderr
            assert _snapshot(f["home"]) == before

    def test_history_claude_json_and_sessions_match_renamed_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            claude = os.path.join(f["home"], ".claude")

            history = [
                json.loads(line)["project"]
                for line in _read(os.path.join(claude, "history.jsonl")).splitlines()
            ]
            with open(os.path.join(f["home"], ".claude.json")) as fh:
                keys = set(json.load(fh)["projects"])
            cwds = set()
            for name in os.listdir(os.path.join(claude, "sessions")):
                with open(os.path.join(claude, "sessions", name)) as fh:
                    cwds.add(json.load(fh)["cwd"])

            for wt, new_wt in zip(f["wts"], f["new_wts"], strict=True):
                for found in (history, keys, cwds):
                    assert new_wt in found
                    assert wt not in found
                # ...and each of them names a dir that now exists.
                assert os.path.isdir(os.path.join(f["projects"], _encode(new_wt)))
            # No project dir is left under a descendant's old encoded name.
            leftovers = [
                d
                for d in os.listdir(f["projects"])
                if d.startswith(_encode(f["old"]) + "-") and d != _encode(f["sibling"])
            ]
            assert leftovers == []

    def test_new_name_extending_old_name(self):
        # WOODSHED -> WOODSHED-v2 in the same parent: the main target dir shares the
        # old prefix and must never be treated as a descendant.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            new = f["old"] + "-v2"
            os.makedirs(new)
            target = os.path.join(f["projects"], _encode(new))
            _write_lines(os.path.join(target, "pre.jsonl"), _transcript_lines(new, "s-pre"))
            r = run_in_home(f["home"], f["old"], new, "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            reasons = {s["encoded"]: s["reason"] for s in data["descendantsSkipped"]}
            assert reasons.get(_encode(new), "unrelated") == "unrelated"
            assert not any(_encode(new) in w for w in data["warnings"])
            assert _encode(new) not in {d["oldEncoded"] for d in data["descendants"]}
            assert os.path.isfile(os.path.join(target, "pre.jsonl"))
            assert len(data["descendants"]) == len(WORKTREES)
            for wt in f["wts"]:
                assert os.path.isdir(
                    os.path.join(f["projects"], _encode(new + wt[len(f["old"]) :]))
                )

    def test_target_that_is_another_source_aborts(self):
        # A real descendant <old>/v2 encodes exactly like the main target <old>-v2.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            inner = os.path.join(f["old"], "v2")
            _write_lines(
                os.path.join(f["projects"], _encode(inner), "i.jsonl"),
                _transcript_lines(inner, "s-i"),
            )
            new = f["old"] + "-v2"
            os.makedirs(new)
            before = _snapshot(f["home"])
            r = run_in_home(f["home"], f["old"], new, "--json")
            assert r.returncode == 1, r.stdout + r.stderr
            assert any("collision" in e.lower() for e in json.loads(r.stdout)["errors"])
            assert _snapshot(f["home"]) == before


class TestMoveDirectoryWithDescendants:
    """Layer 0 (claude-mv moves the directory) combined with worktree descendants.

    The worktrees live inside the project directory, so they move with it; the
    descendant project dirs under ~/.claude are found from transcript cwd fields and
    must migrate in the same run, and a rollback must undo all of it.
    """

    def _build(self, tmp: str) -> dict:
        """TestDescendants' fixture, with the project not yet moved: it sits at old."""
        f = TestDescendants()._build(tmp)
        shutil.move(f["new"], f["old"])  # worktree dirs now physically under old
        assert os.path.isdir(os.path.join(f["old"], ".claude", "worktrees", WORKTREES[0]))
        assert not os.path.exists(f["new"])
        return f

    def test_moves_directory_and_migrates_worktree_descendants(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            _write_lines(os.path.join(f["old"], ".mcp.json"), [json.dumps({"cwd": f["old"]})])
            sib_dir = os.path.join(f["projects"], _encode(f["sibling"]))
            sib_before = _snapshot(sib_dir)
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            assert any(c["layer"] == 0 for c in data["changes"])
            # Layer 7 runs after Layer 0, so it finds .mcp.json at the new location.
            assert json.loads(_read(os.path.join(f["new"], ".mcp.json")))["cwd"] == f["new"]
            assert not os.path.exists(f["old"])
            for w in WORKTREES:  # worktree working dirs travelled with the directory
                assert os.path.isdir(os.path.join(f["new"], ".claude", "worktrees", w))
            assert len(data["descendants"]) == len(WORKTREES)
            for i, (wt, new_wt) in enumerate(zip(f["wts"], f["new_wts"], strict=True)):
                assert not os.path.exists(os.path.join(f["projects"], _encode(wt)))
                body = _read(os.path.join(f["projects"], _encode(new_wt), f"wt{i}.jsonl"))
                assert json.loads(body.splitlines()[0])["cwd"] == new_wt
                assert f["old"] + "/" not in body
            assert os.path.isfile(
                os.path.join(f["projects"], _encode(f["new"]), "main-session.jsonl")
            )
            assert _snapshot(sib_dir) == sib_before

    def test_held_paths_left_unchanged(self):
        # A dir shared with a sibling is skipped, and its path stays as it was in
        # history.jsonl even though the directory itself moved.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            held = os.path.join(f["old"], "old")
            sib_dir = os.path.join(f["projects"], _encode(f["sibling"]))
            _write_lines(os.path.join(sib_dir, "inner.jsonl"), _transcript_lines(held, "s-in"))
            with open(os.path.join(f["home"], ".claude", "history.jsonl"), "a") as fh:
                fh.write(json.dumps({"project": held, "display": "hi"}) + "\n")
            before = _snapshot(sib_dir)
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            assert not os.path.exists(f["old"])
            assert _snapshot(sib_dir) == before
            projects = [
                json.loads(line)["project"]
                for line in _read(os.path.join(f["home"], ".claude", "history.jsonl")).splitlines()
            ]
            assert held in projects
            assert f["new"] + "/old" not in projects

    def test_target_that_is_another_source_aborts_before_the_move(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            inner = os.path.join(f["old"], "v2")
            os.makedirs(inner)
            _write_lines(
                os.path.join(f["projects"], _encode(inner), "i.jsonl"),
                _transcript_lines(inner, "s-i"),
            )
            new = f["old"] + "-v2"  # absent: Layer 0 would create it
            before = _snapshot(f["home"])
            r = run_in_home(f["home"], f["old"], new, "--json")
            assert r.returncode == 1, r.stdout + r.stderr
            assert any("collision" in e.lower() for e in json.loads(r.stdout)["errors"])
            assert not os.path.exists(new)
            assert _snapshot(f["home"]) == before

    def test_encoding_collision_aborts_before_the_move(self):
        # <new> encodes like another project's dir, which already has transcripts.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            new = os.path.join(f["home"], "MOVED", "WOOD-SHED")
            other = os.path.join(f["home"], "MOVED", "WOOD_SHED")
            assert _encode(new) == _encode(other)
            _write_lines(
                os.path.join(f["projects"], _encode(other), "o.jsonl"),
                _transcript_lines(other, "s-o"),
            )
            with open(os.path.join(f["home"], ".claude", "history.jsonl"), "a") as fh:
                fh.write(json.dumps({"project": other, "display": "hi"}) + "\n")
            before = _snapshot(f["home"])
            r = run_in_home(f["home"], f["old"], new, "--json")
            assert r.returncode == 1, r.stdout + r.stderr
            assert any("collision" in e.lower() for e in json.loads(r.stdout)["errors"])
            assert not os.path.exists(new)
            assert _snapshot(f["home"]) == before

    @pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses file permissions")
    def test_unreadable_project_file_aborts_before_the_move(self):
        # Preflight must look for .mcp.json at old (the dir has not moved yet).
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            mcp = os.path.join(f["old"], ".mcp.json")
            _write_lines(mcp, [json.dumps({"cwd": f["old"]})])
            os.chmod(mcp, 0o000)
            try:
                r = run_in_home(f["home"], f["old"], f["new"], "--json")
                assert r.returncode == 1, r.stdout + r.stderr
                assert ".mcp.json" in " ".join(json.loads(r.stdout)["errors"])
                assert os.path.isdir(f["old"])
                assert not os.path.exists(f["new"])
            finally:
                os.chmod(mcp, 0o600)

    def test_rollback_after_layer0_restores_directory_and_descendants(self):
        # Corrupt .claude.json: Layer 6 fails after Layer 0 and every project dir moved.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            with open(os.path.join(f["home"], ".claude.json"), "w") as fh:
                fh.write("{ not json")
            before = _snapshot(f["home"])
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 4, r.stdout + r.stderr  # EXIT_ROLLBACK
            data = json.loads(r.stdout)
            assert len(data["descendants"]) == len(WORKTREES)
            assert os.path.isdir(os.path.join(f["old"], ".claude", "worktrees", WORKTREES[0]))
            assert not os.path.exists(f["new"])
            assert _snapshot(f["home"]) == before

    def test_dry_run_previews_descendants_and_moves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._build(tmp)
            before = _snapshot(f["home"])
            r = run_in_home(f["home"], f["old"], f["new"], "--dry-run", "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            assert {c["layer"] for c in data["changes"]} >= {0, 1}
            assert len(data["descendants"]) == len(WORKTREES)
            assert _snapshot(f["home"]) == before


class TestRewriteIdempotent:
    """rewrite_paths_in_file must never rewrite an old path that is really the start
    of a new one. When new_path extends old_path (app -> app-renamed) every new path
    contains the old one, and two blind str.replace passes turned a re-run — or a
    deep merge into a dir that already held new-path transcripts — into
    app-renamed-renamed."""

    def _home(self, tmp: str, old_name: str, new_name: str):
        home = os.path.realpath(os.path.join(tmp, "home"))
        old = os.path.join(home, "work", old_name)
        new = os.path.join(home, "work", new_name)
        os.makedirs(new)
        _write_lines(
            os.path.join(home, ".claude", "projects", _encode(old), "s.jsonl"),
            _transcript_lines(old, "s1")
            + [json.dumps({"memory": f"{home}/.claude/projects/{_encode(old)}/memory/m.md"})],
        )
        return home, old, new

    def _transcript(self, home: str, new: str) -> str:
        return _read(os.path.join(home, ".claude", "projects", _encode(new), "s.jsonl"))

    @pytest.mark.parametrize(
        ("old_name", "new_name"),
        [
            ("app", "app-renamed"),  # new extends old: literal and encoded
            ("app-renamed", "app"),  # old extends new
            ("x", "y-x"),  # old_encoded inside new_path (the ordering case)
        ],
    )
    def test_second_run_changes_nothing(self, old_name, new_name):
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new = self._home(tmp, old_name, new_name)
            r = run_in_home(home, old, new, "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            after_first = self._transcript(home, new)
            assert _j(new) + "/README.md" in after_first
            assert _encode(new) + "/memory" in after_first
            assert new_name + "-" + new_name.split("-")[-1] not in after_first

            r = run_in_home(home, old, new, "--json")
            assert self._transcript(home, new) == after_first
            assert r.returncode == 2, r.stdout + r.stderr  # EXIT_NOOP

    def test_merge_keeps_existing_new_path_transcripts(self):
        # A session already started at the new path before claude-mv ran: its
        # transcript is deep-merged into and must not be rewritten.
        with tempfile.TemporaryDirectory() as tmp:
            home, old, new = self._home(tmp, "app", "app-renamed")
            already = os.path.join(home, ".claude", "projects", _encode(new), "new.jsonl")
            _write_lines(already, _transcript_lines(new, "s2"))
            before = _read(already)
            r = run_in_home(home, old, new, "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            assert _read(already) == before
            assert _j(new) + "/README.md" in self._transcript(home, new)


class TestDescendantConfirmation:
    """Which prefix-sharing dirs move, and what happens to the references of those that don't."""

    def _home(self, tmp: str) -> dict[str, str]:
        home = os.path.realpath(os.path.join(tmp, "home"))
        old = os.path.join(home, "W")
        new = os.path.join(home, "M", "W")
        os.makedirs(new)
        claude = os.path.join(home, ".claude")
        projects = os.path.join(claude, "projects")
        _write_lines(
            os.path.join(projects, _encode(old), "main.jsonl"), _transcript_lines(old, "s-main")
        )
        return {"home": home, "old": old, "new": new, "claude": claude, "projects": projects}

    def _history(self, f: dict[str, str], paths: list[str]) -> None:
        _write_lines(
            os.path.join(f["claude"], "history.jsonl"),
            [json.dumps({"project": p, "display": "hi"}) for p in paths],
        )

    def _claude_json(self, f: dict[str, str], paths: list[str]) -> None:
        with open(os.path.join(f["home"], ".claude.json"), "w") as fh:
            json.dump({"projects": {p: {"allowedTools": []} for p in paths}}, fh)

    def test_key_only_dir_is_not_moved_and_its_references_stay(self):
        # A sibling W-old with a memory-only dir, and a stale .claude.json key for a
        # deleted descendant W/old: both encode to -…-W-old. The key alone must not move it.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._home(tmp)
            stale = os.path.join(f["old"], "old")
            sib_dir = os.path.join(f["projects"], _encode(stale))
            _write_lines(os.path.join(sib_dir, "memory", "MEMORY.md"), ["- notes"])
            self._claude_json(f, [f["old"], stale])
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            data = json.loads(r.stdout)
            assert data["descendants"] == []
            assert {"encoded": _encode(stale), "reason": "unconfirmed", "paths": [stale]} in data[
                "descendantsSkipped"
            ]
            assert os.path.isdir(sib_dir)
            assert not os.path.exists(os.path.join(f["projects"], _encode(os.path.join(f["new"], "old"))))
            keys = json.loads(_read(os.path.join(f["home"], ".claude.json")))["projects"]
            assert stale in keys  # held: still points at the dir that is still there
            assert f["new"] in keys

    def test_shared_dir_references_stay(self):
        # W/x and the sibling W-x share one dir name; the dir is skipped, so history and
        # session entries for W/x must keep pointing at it.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._home(tmp)
            desc = os.path.join(f["old"], "x")
            sib = f["old"] + "-x"
            shared = os.path.join(f["projects"], _encode(desc))
            _write_lines(os.path.join(shared, "a.jsonl"), _transcript_lines(desc, "s-a"))
            _write_lines(os.path.join(shared, "b.jsonl"), _transcript_lines(sib, "s-b"))
            self._history(f, [f["old"], desc])
            os.makedirs(os.path.join(f["claude"], "sessions"))
            with open(os.path.join(f["claude"], "sessions", "1.json"), "w") as fh:
                json.dump({"pid": _dead_pid(), "sessionId": "s-a", "cwd": desc}, fh)
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            reasons = {
                s["encoded"]: s["reason"] for s in json.loads(r.stdout)["descendantsSkipped"]
            }
            assert reasons[_encode(desc)] == "shared"
            hist = [
                json.loads(line)["project"]
                for line in _read(os.path.join(f["claude"], "history.jsonl")).splitlines()
            ]
            assert desc in hist and f["new"] in hist
            sess = json.loads(_read(os.path.join(f["claude"], "sessions", "1.json")))
            assert sess["cwd"] == desc

    def test_skipped_dir_that_is_the_main_target_aborts(self):
        # app -> app-v2, where -…-app-v2 is a key-only dir for the descendant app/v2:
        # moving the main project into it would merge two projects.
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.realpath(os.path.join(tmp, "home"))
            old, new = os.path.join(home, "app"), os.path.join(home, "app-v2")
            os.makedirs(new)
            projects = os.path.join(home, ".claude", "projects")
            _write_lines(
                os.path.join(projects, _encode(old), "m.jsonl"), _transcript_lines(old, "s")
            )
            held = os.path.join(projects, _encode(os.path.join(old, "v2")))
            _write_lines(os.path.join(held, "memory", "MEMORY.md"), ["- v2 notes"])
            with open(os.path.join(home, ".claude.json"), "w") as fh:
                json.dump({"projects": {old: {}, os.path.join(old, "v2"): {}}}, fh)
            before = _snapshot(home)
            r = run_in_home(home, old, new)
            assert r.returncode != 0
            assert "Encoding collision" in r.stdout + r.stderr
            assert _snapshot(home) == before

    def test_cwd_that_does_not_encode_to_the_dir_is_ignored(self):
        # A session that later ran from elsewhere records that cwd too; it says nothing
        # about which project the dir belongs to.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._home(tmp)
            wt = os.path.join(f["old"], "wt")
            d = os.path.join(f["projects"], _encode(wt))
            _write_lines(
                os.path.join(d, "s.jsonl"),
                _transcript_lines(wt, "s") + _transcript_lines("/elsewhere/else", "s"),
            )
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            assert [x["oldPaths"] for x in json.loads(r.stdout)["descendants"]] == [[wt]]
            assert os.path.isdir(os.path.join(f["projects"], _encode(os.path.join(f["new"], "wt"))))

    def test_descendant_target_owned_by_another_project_aborts(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._home(tmp)
            wt = os.path.join(f["old"], "wt")
            _write_lines(
                os.path.join(f["projects"], _encode(wt), "s.jsonl"), _transcript_lines(wt, "s")
            )
            other = f["new"] + "-wt"  # encodes like new/wt
            _write_lines(
                os.path.join(f["projects"], _encode(other), "o.jsonl"),
                _transcript_lines(other, "o"),
            )
            self._history(f, [f["old"], wt, other])
            before = _snapshot(f["home"])
            r = run_in_home(f["home"], f["old"], f["new"])
            assert r.returncode != 0
            assert "collision detected for descendant" in r.stdout + r.stderr
            assert _snapshot(f["home"]) == before

    def test_second_confirmed_path_in_one_dir_is_not_a_collision(self):
        # W/a.b and W/a-b share a dir; the target already holds a session for the
        # moved M/W/a.b. That is this migration's own path (also_ok), not another project.
        with tempfile.TemporaryDirectory() as tmp:
            f = self._home(tmp)
            p1, p2 = os.path.join(f["old"], "a-b"), os.path.join(f["old"], "a.b")
            d = os.path.join(f["projects"], _encode(p1))
            _write_lines(os.path.join(d, "1.jsonl"), _transcript_lines(p1, "s1"))
            _write_lines(os.path.join(d, "2.jsonl"), _transcript_lines(p2, "s2"))
            moved = os.path.join(f["new"], "a.b")
            _write_lines(
                os.path.join(f["projects"], _encode(moved), "3.jsonl"),
                _transcript_lines(moved, "s3"),
            )
            self._history(f, [f["old"], p1, p2, moved])
            r = run_in_home(f["home"], f["old"], f["new"], "--json")
            assert r.returncode == 0, r.stdout + r.stderr
            assert [x["oldPaths"] for x in json.loads(r.stdout)["descendants"]] == [[p1, p2]]

    @needs_mode_bits
    @not_root
    def test_unreadable_descendant_transcript_blocks_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = self._home(tmp)
            wt = os.path.join(f["old"], "wt")
            d = os.path.join(f["projects"], _encode(wt))
            _write_lines(os.path.join(d, "ok.jsonl"), _transcript_lines(wt, "s"))
            locked = os.path.join(d, "locked.jsonl")
            _write_lines(locked, _transcript_lines(wt, "t"))
            os.chmod(locked, 0o000)
            try:
                r = run_in_home(f["home"], f["old"], f["new"])
                assert r.returncode != 0
                assert locked in r.stdout + r.stderr
                assert os.path.isdir(d)
            finally:
                os.chmod(locked, 0o600)
