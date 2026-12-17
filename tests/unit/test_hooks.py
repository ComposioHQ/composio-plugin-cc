"""Validate the hooks manifest and the SessionStart hook script."""
import json
import os
import shlex
import stat
import subprocess
import time

import pytest

from tests.config import EXPECTED_HOOK_EVENTS, HOOKS_CONFIG, HOOKS_ROOT, PLUGIN_ROOT


def _load():
    return json.loads(HOOKS_CONFIG.read_text())


class TestHooksManifest:
    def setup_method(self):
        self.hooks = _load().get("hooks", {})

    def test_manifest_parses(self):
        assert self.hooks, "hooks.json must define a top-level `hooks` object"

    def test_expected_events_present(self):
        for event in EXPECTED_HOOK_EVENTS:
            assert event in self.hooks, f"hooks.json missing `{event}` event"

    def test_exactly_session_start_and_user_prompt_submit(self):
        # The plugin ships exactly two hooks: SessionStart (standing note + cache
        # warm) and UserPromptSubmit (per-prompt nudge).
        assert set(self.hooks.keys()) == {"SessionStart", "UserPromptSubmit"}, (
            f"hooks.json should define SessionStart + UserPromptSubmit, found {sorted(self.hooks)}"
        )

    def test_session_start_is_bounded(self):
        hook = self.hooks["SessionStart"][0]["hooks"][0]
        assert hook["timeout"] == 8

    def test_commands_use_plugin_root_and_exist(self):
        for event, groups in self.hooks.items():
            for group in groups:
                for hook in group.get("hooks", []):
                    cmd = hook.get("command", "")
                    assert "${CLAUDE_PLUGIN_ROOT}" in cmd, (
                        f"{event} hook command must reference ${{CLAUDE_PLUGIN_ROOT}}: {cmd}"
                    )
                    # Resolve the referenced script path and confirm it exists + is executable.
                    rel = cmd.replace('"', "").replace("${CLAUDE_PLUGIN_ROOT}/", "").strip()
                    script = PLUGIN_ROOT / rel
                    assert script.exists(), f"{event} hook script not found: {script}"
                    mode = script.stat().st_mode
                    assert mode & stat.S_IXUSR, f"{event} hook script not executable: {script}"


class TestSessionStartHook:
    SCRIPT = HOOKS_ROOT / "session-start.sh"

    def _run(self, tmp_path, path=None):
        # HOME is pinned so tests never read the real ~/.composio.
        env = dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path))
        if path is not None:
            env["PATH"] = path
        proc = subprocess.run(
            ["bash", str(self.SCRIPT)],
            input=json.dumps({"hook_event_name": "SessionStart"}),
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        return data["hookSpecificOutput"]["additionalContext"]

    def _fake_composio(
        self,
        tmp_path,
        exit_code: int,
        stdout: str = "",
        stderr: str = "",
    ):
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        script = bindir / "composio"
        # Like a CLI that stands by while this plugin is enabled, `internal hook` prints nothing.
        body = '#!/usr/bin/env bash\n[ "$1" = internal ] && exit 0\n'
        if stdout:
            body += f"printf '%s\\n' {shlex.quote(stdout)}\n"
        if stderr:
            body += f"printf '%s\\n' {shlex.quote(stderr)} >&2\n"
        body += f"exit {exit_code}\n"
        script.write_text(body)
        script.chmod(0o755)
        return f"{bindir}:{os.environ.get('PATH', '')}"

    def _assert_meta_search(self, ctx):
        low = ctx.lower()
        assert "composio search" in low, "must point at meta search (composio search)"
        assert "composio execute" in low, "must mention composio execute"
        assert "composio login" in low, "must reference the CLI (composio login installs the skill)"
        assert "no api key" not in low, "must not say 'no API keys'"

    @pytest.mark.parametrize(
        ("exit_code", "stdout", "stderr", "signed_in"),
        [
            pytest.param(0, "user@example.com", "", True, id="old-human-output"),
            pytest.param(0, "", "", False, id="empty-output"),
            pytest.param(0, " \t", "", False, id="whitespace-output"),
            pytest.param(0, "", "Not logged in", False, id="logged-out-warning"),
            pytest.param(0, '{"authenticated": false}', "", False, id="authenticated-false"),
            pytest.param(0, '{"authenticated": true}', "", True, id="authenticated-true"),
            pytest.param(0, '{"email": "agent@example.com"}', "", True, id="old-json-output"),
            pytest.param(1, "", "", False, id="nonzero-exit"),
            pytest.param(1, "account data", "", False, id="nonzero-with-output"),
        ],
    )
    def test_auth_state(self, tmp_path, exit_code, stdout, stderr, signed_in):
        path = self._fake_composio(tmp_path, exit_code, stdout, stderr)
        ctx = self._run(tmp_path, path=path)
        self._assert_meta_search(ctx)
        assert ("You're signed in to Composio." in ctx) == signed_in
        assert ("Run `composio login` to connect." in ctx) != signed_in

    def test_cli_absent(self, tmp_path):
        # Minimal PATH with the standard toolchain but no `composio` on it.
        bindir = tmp_path / "emptybin"
        bindir.mkdir()
        path = f"{bindir}:/usr/bin:/bin"
        ctx = self._run(tmp_path, path=path)
        self._assert_meta_search(ctx)
        assert "composio.dev/install" in ctx, "CLI-absent line must give install instructions"

    def _fake_composio_with_toolkits(self, tmp_path):
        """Fake `composio` that answers `whoami` (exit 0) and emits a small
        popularity-ordered toolkit JSON array for `dev toolkits list`."""
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        script = bindir / "composio"
        toolkits = [
            {"slug": "gmail", "name": "Gmail"},
            {"slug": "github", "name": "GitHub"},
            {"slug": "googlecalendar", "name": "Google Calendar"},
        ]
        body = (
            "#!/usr/bin/env bash\n"
            '[ "$1" = internal ] && exit 0\n'
            'if [ "$1" = "dev" ] && [ "$2" = "toolkits" ]; then\n'
            f"  cat <<'EOF'\n{json.dumps(toolkits)}\nEOF\n"
            "  exit 0\n"
            "fi\n"
            "printf '%s\\n' '{\"account_type\":\"agent\",\"email\":\"agent@example.com\"}'\n"
            "exit 0\n"  # whoami and anything else: signed in
        )
        script.write_text(body)
        script.chmod(0o755)
        return f"{bindir}:{os.environ.get('PATH', '')}"

    def test_warms_toolkit_cache_when_cli_present(self, tmp_path):
        # With a working CLI, session-start must write a non-empty cache of
        # lowercased slugs + names for UserPromptSubmit to read.
        path = self._fake_composio_with_toolkits(tmp_path)
        ctx = self._run(tmp_path, path=path)
        self._assert_meta_search(ctx)
        cache = tmp_path / "composio-plugin-toolkits.cache"
        assert cache.exists(), "session-start must warm the toolkit cache"
        tokens = cache.read_text().splitlines()
        assert "gmail" in tokens and "github" in tokens, (
            f"cache should hold lowercased slugs, got {tokens}"
        )
        assert "google calendar" in tokens, "multi-word display names should be cached lowercased"

    # ── Upgrade nudge ────────────────────────────────────────────────────

    NUDGE = "newer Composio CLI"

    def _fake_composio_versioned(self, tmp_path, version):
        """Fake `composio`: given string for `version`, signed-in JSON otherwise."""
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        script = bindir / "composio"
        body = (
            "#!/usr/bin/env bash\n"
            '[ "$1" = internal ] && exit 0\n'
            'if [ "$1" = "version" ]; then\n'
            f"  printf '%s\\n' {shlex.quote(version)}\n"
            "  exit 0\n"
            "fi\n"
            "printf '%s\\n' '{\"authenticated\": true}'\n"
            "exit 0\n"
        )
        script.write_text(body)
        script.chmod(0o755)
        return f"{bindir}:{os.environ.get('PATH', '')}"

    def _write_update_cache(self, tmp_path, content):
        cache_dir = tmp_path / ".composio"
        cache_dir.mkdir(exist_ok=True)
        (cache_dir / "update-check.json").write_text(content)

    @pytest.mark.parametrize(
        ("installed", "latest", "nudges"),
        [
            pytest.param("0.2.30", "0.2.32", True, id="older-stable-nudges"),
            pytest.param("0.2.9", "0.2.10", True, id="numeric-not-lexicographic"),
            pytest.param("0.2.32", "0.2.32", False, id="up-to-date-silent"),
            pytest.param("0.3.0", "0.2.32", False, id="installed-newer-silent"),
            pytest.param("0.2.32-beta.289", "0.2.32", False, id="beta-installed-silent"),
            pytest.param("0.2.31", "0.3.0-beta.1", False, id="prerelease-latest-silent"),
            pytest.param("weird output", "0.2.32", False, id="unparseable-version-silent"),
        ],
    )
    def test_upgrade_nudge_version_matrix(self, tmp_path, installed, latest, nudges):
        self._write_update_cache(
            tmp_path,
            json.dumps({"lastChecked": "2026-07-24T00:00:00.000Z", "latestVersion": latest}),
        )
        path = self._fake_composio_versioned(tmp_path, installed)
        ctx = self._run(tmp_path, path=path)
        self._assert_meta_search(ctx)
        assert "You're signed in to Composio." in ctx
        assert (self.NUDGE in ctx) == nudges
        if nudges:
            assert f"({latest})" in ctx
            assert "composio upgrade" in ctx

    def test_upgrade_nudge_cache_missing_is_silent(self, tmp_path):
        path = self._fake_composio_versioned(tmp_path, "0.2.30")
        ctx = self._run(tmp_path, path=path)
        assert self.NUDGE not in ctx

    @pytest.mark.parametrize(
        "cache",
        [
            pytest.param("not json at all {{{", id="garbage"),
            pytest.param("{}", id="empty-object"),
            pytest.param('{"lastChecked": "2026-07-24T00:00:00.000Z"}', id="no-latest"),
        ],
    )
    def test_upgrade_nudge_malformed_cache_is_silent(self, tmp_path, cache):
        self._write_update_cache(tmp_path, cache)
        path = self._fake_composio_versioned(tmp_path, "0.2.30")
        ctx = self._run(tmp_path, path=path)
        assert self.NUDGE not in ctx

    def test_upgrade_nudge_needs_cli(self, tmp_path):
        # No CLI to upgrade — the install line wins over the nudge.
        self._write_update_cache(
            tmp_path,
            json.dumps({"lastChecked": "2026-07-24T00:00:00.000Z", "latestVersion": "0.2.32"}),
        )
        bindir = tmp_path / "emptybin"
        bindir.mkdir()
        ctx = self._run(tmp_path, path=f"{bindir}:/usr/bin:/bin")
        assert "composio.dev/install" in ctx
        assert self.NUDGE not in ctx

    def test_cli_absent_does_not_write_cache(self, tmp_path):
        # No CLI -> nothing to source; leave the cache untouched, never crash.
        bindir = tmp_path / "emptybin"
        bindir.mkdir()
        path = f"{bindir}:/usr/bin:/bin"
        self._run(tmp_path, path=path)
        cache = tmp_path / "composio-plugin-toolkits.cache"
        assert not cache.exists(), "no cache should be written when the CLI is absent"


class TestUserPromptSubmitHook:
    """UserPromptSubmit nudges (single-line, via additionalContext) when a prompt
    NAMES a toolkit from the SessionStart-warmed top-50 cache — and ONLY then. No
    generic verbs, no static fallback: a cold cache means silence. Never touches
    the network; always exits 0."""

    # A representative warmed cache (what SessionStart writes: one lowercased
    # slug/name per line).
    CACHE = "gmail\ngithub\nslack\nnotion\nlinear\ngooglecalendar\ngoogle calendar\n"

    SCRIPT = HOOKS_ROOT / "user-prompt-submit.sh"

    def _run(self, tmp_path, prompt, cache=None):
        # No `composio` on PATH, so the hook answers from the cache.
        bindir = tmp_path / "emptybin"
        bindir.mkdir(exist_ok=True)
        env = dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path), PATH=f"{bindir}:/usr/bin:/bin")
        if cache is not None:
            (tmp_path / "composio-plugin-toolkits.cache").write_text(cache)
        proc = subprocess.run(
            ["bash", str(self.SCRIPT)],
            input=json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": prompt}),
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    def _ctx(self, out):
        data = json.loads(out)
        assert data["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
        ctx = data["hookSpecificOutput"]["additionalContext"]
        # The nudge must be a single line and must never leak an auth error.
        assert "\n" not in ctx.strip(), f"nudge must be one line: {ctx!r}"
        assert "no api key" not in ctx.lower()
        assert "composio search" in ctx.lower()
        return ctx

    def test_cached_toolkit_matches(self, tmp_path):
        # Prompt names a toolkit present in the warmed cache -> fires.
        out = self._run(tmp_path, "open a github issue", cache=self.CACHE)
        self._ctx(out)

    def test_cached_multiword_toolkit_matches(self, tmp_path):
        out = self._run(tmp_path, "add an event to my google calendar", cache=self.CACHE)
        self._ctx(out)

    def test_prompt_naming_nothing_cached_is_silent(self, tmp_path):
        # Cache is warm but the prompt names no cached toolkit -> silent.
        out = self._run(tmp_path, "refactor this python function", cache=self.CACHE)
        assert out.strip() == "", f"non-toolkit prompt must be silent, got {out!r}"

    def test_bare_action_verb_is_silent(self, tmp_path):
        # Generic verbs must NOT fire (they collide with coding vocab and over-inject);
        # they are not toolkit names, so even with a warm cache they stay silent.
        for prompt in (
            "connect to the local postgres database",
            "the issue is on line 42",
            "post the results to the console",
            "write an email validation regex",
        ):
            out = self._run(tmp_path, prompt, cache=self.CACHE)
            assert out.strip() == "", f"bare verb must be silent, but fired on: {prompt!r}"

    def test_cold_cache_is_always_silent(self, tmp_path):
        # No cache present -> nothing to match against -> silent even for a real app name.
        out = self._run(tmp_path, "open a github issue")
        assert out.strip() == "", f"cold cache must be silent, got {out!r}"

    def test_reads_the_cache(self, tmp_path):
        # A made-up token present only in the cache must fire, proving the hook
        # matches against the cache contents (not a hardcoded list).
        token = "zzzcustomtoolkit"
        out = self._run(tmp_path, f"please use {token} for this", cache=f"{token}\n")
        self._ctx(out)


class TestCliAnswer:
    """Both hooks print the Composio CLI's answer when it gives one, and their own output when the
    CLI prints nothing, fails, outlives the deadline, or is missing. Either way the hook finishes
    inside the host's time limit and leaves no process behind."""

    PAYLOAD = {"session_id": "chat-1", "prompt": "send a gmail"}

    # What the fake `composio` does. Only `internal hook` answers or fails, while a slow CLI is slow
    # on every subcommand, the fallback's `whoami`, `version` and `dev toolkits list` included.
    CLI = {
        "answers": 'if [ "$1" = internal ]; then printf \'{"transport":"%s","args":"%s","stdin":\' "$COMPOSIO_HOOK_TRANSPORT" "$*"; cat; echo "}"; fi',
        "prints-nothing": "",
        "fails": 'if [ "$1" = internal ]; then echo \'{"from":"cli"}\'; exit 1; fi',
        "slow": 'sleep 30; echo \'{"from":"cli"}\'',
    }

    # The hooks' own fallback output, how long each gives a slow CLI, and the host's time limit.
    FALLBACK = {
        "session-start.sh": ("SessionStart", "composio search", 5, 8),
        "user-prompt-submit.sh": ("UserPromptSubmit", "You mentioned an app", 3, 5),
    }

    @staticmethod
    def _live_processes_in_session(sid):
        """Processes other than zombies in session `sid`, given a second to exit after a kill."""
        deadline = time.monotonic() + 1
        while True:
            ps = subprocess.run(["ps", "-A", "-o", "pid=,stat="], capture_output=True, text=True)
            live = []
            for line in ps.stdout.splitlines():
                pid, state = line.split()
                try:
                    if not state.startswith("Z") and os.getsid(int(pid)) == sid:
                        live.append(int(pid))
                except OSError:
                    pass
            if not live or time.monotonic() > deadline:
                return live
            time.sleep(0.05)

    def _run(self, tmp_path, script, cli):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        if cli is not None:
            fake = bindir / "composio"
            fake.write_text(f"#!/usr/bin/env bash\n{self.CLI[cli]}\nexit 0\n")
            fake.chmod(0o755)
        (tmp_path / "composio-plugin-toolkits.cache").write_text("gmail\n")
        # A release cache makes SessionStart's fallback ask the CLI for its version too.
        (tmp_path / ".composio").mkdir()
        (tmp_path / ".composio" / "update-check.json").write_text('{"latestVersion":"99.0.0"}')
        env = dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path), PATH=f"{bindir}:/usr/bin:/bin")
        started = time.monotonic()
        # A session of its own lets the test find every process the hook started.
        proc = subprocess.Popen(
            ["bash", str(HOOKS_ROOT / script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(json.dumps(self.PAYLOAD), timeout=20)
            elapsed = time.monotonic() - started
            left = self._live_processes_in_session(proc.pid)
        finally:
            proc.kill()
            for pid in self._live_processes_in_session(proc.pid):
                os.kill(pid, 9)
        assert proc.returncode == 0, err
        assert left == [], "the hook left processes running"
        return out, elapsed

    @pytest.mark.parametrize("script", ["session-start.sh", "user-prompt-submit.sh"])
    def test_prints_the_cli_answer_unchanged(self, tmp_path, script):
        out, _ = self._run(tmp_path, script, "answers")
        event = script.removesuffix(".sh")
        assert json.loads(out) == {
            "transport": "plugin",
            "args": f"internal hook {event} --host claude",
            "stdin": self.PAYLOAD,
        }

    @pytest.mark.parametrize("script", ["session-start.sh", "user-prompt-submit.sh"])
    @pytest.mark.parametrize("cli", [None, "prints-nothing", "fails", "slow"])
    def test_answers_itself_without_a_cli_answer(self, tmp_path, script, cli):
        out, elapsed = self._run(tmp_path, script, cli)
        event, text, wait, limit = self.FALLBACK[script]
        data = json.loads(out)
        assert data["hookSpecificOutput"]["hookEventName"] == event
        assert text in data["hookSpecificOutput"]["additionalContext"]
        # Claude drops the output of a hook that outlives its limit. A second of margin covers a
        # slow machine.
        assert elapsed < limit - 1, elapsed
        if cli == "slow":
            assert elapsed >= wait, elapsed
