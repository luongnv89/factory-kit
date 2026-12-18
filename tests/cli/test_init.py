#!/usr/bin/env python3
"""``factorykit init --local`` and the default-port dashboard singleton.

End-to-end subprocess coverage over a disposable HOME, XDG cache/state
and a git repository without a remote: init prepares exactly one
checkout binding without creating durable intake state or changing the
worktree/policy; the default-port serve singleton reuses the owner's URL
and access-code-file path; the authenticated APIs answer locally; SIGTERM
cleans up and a fresh server can reopen; bad repositories and malformed
state fail closed without ever printing the access code.
"""

import hashlib
import http.client
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.cli import dashboard_session  # noqa: E402
from factory_kit.cli.exitcodes import UnableError  # noqa: E402

from tests.cli.test_main import _env  # noqa: E402
from tests.fixtures import setup_repo  # noqa: E402


def _tree_hashes(root):
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name != ".git"]
        for name in filenames:
            path = Path(dirpath) / name
            out[str(path.relative_to(root))] = hashlib.sha256(
                path.read_bytes()).hexdigest()
    return out


class InitFixture(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        self.home = self.cwd / "home"
        self.home.mkdir()
        self.xdg_cache = self.cwd / "cache"
        self.xdg_state = self.cwd / "xdg-state"
        self.processes = []

    def tearDown(self):
        for proc in self.processes:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)

    def env(self, **extra):
        env = _env(HOME=str(self.home), XDG_CACHE_HOME=str(self.xdg_cache),
                   XDG_STATE_HOME=str(self.xdg_state), **extra)
        return env

    def run_cli(self, *args, timeout=60):
        return subprocess.run(
            [sys.executable, "-m", "factory_kit", *args],
            capture_output=True, text=True, cwd=str(self.cwd),
            env=self.env(), timeout=timeout)

    def build_repo(self, *, manifest=True):
        repo = self.cwd / "repo"
        setup_repo.build_repo(repo)
        if manifest:
            (repo / ".factory-kit.yml").write_text(
                setup_repo.manifest_text(), encoding="utf-8")
        return repo

    def init(self, repo, *extra):
        return self.run_cli("init", "--local", "--repo", str(repo), *extra)

    def state_from_init(self, proc):
        for line in proc.stdout.splitlines():
            if line.startswith("State directory: "):
                return Path(line.split(": ", 1)[1])
        self.fail(f"no state directory in {proc.stdout!r}")

    def bindings(self, repo):
        return sorted((repo / ".git").glob(".factory-kit-state-*.json"))

    def start_serve(self, repo, *extra):
        proc = subprocess.Popen(
            [sys.executable, "-m", "factory_kit", "serve", "--repo",
             str(repo), *extra],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=str(self.cwd), env=self.env())
        self.processes.append(proc)
        url = proc.stdout.readline().strip()
        keyline = proc.stdout.readline().strip()
        self.assertTrue(url.startswith("http://127.0.0.1:"), url)
        self.assertTrue(keyline.startswith("Access code file: "), keyline)
        keyfile = Path(keyline.split(": ", 1)[1])
        return proc, url, keyfile

    def get(self, url, path, code=None):
        port = int(url.rsplit(":", 1)[1].rstrip("/"))
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        headers = {} if code is None else {
            "Authorization": f"Bearer {code}"}
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response.status, dict(response.getheaders()), body

    def test_init_twice_one_binding_no_db_no_worktree_or_policy_change(self):
        repo = self.build_repo()
        policy = (repo / ".factory-kit.yml").read_bytes()
        before_files = _tree_hashes(repo)
        before_status = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"],
            capture_output=True, text=True, check=True).stdout

        first = self.init(repo)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("does not enable execution", first.stdout)
        self.assertIn("factorykit serve --repo", first.stdout)
        state = self.state_from_init(first)
        second = self.init(repo)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.state_from_init(second), state)

        bindings = self.bindings(repo)
        self.assertEqual(len(bindings), 1)
        self.assertEqual(len(list(bindings[0].parent.glob(
            bindings[0].name + ".*"))), 0)
        payload = json.loads(bindings[0].read_text(encoding="utf-8"))
        self.assertEqual(state.name, payload["id"])
        self.assertTrue(state.is_dir())
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
        self.assertFalse((state / "intake.db").exists())
        self.assertEqual(_tree_hashes(repo), before_files)
        after_status = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"],
            capture_output=True, text=True, check=True).stdout
        self.assertEqual(after_status, before_status)
        self.assertEqual((repo / ".factory-kit.yml").read_bytes(), policy)
        self.assertEqual(first.stderr, "")
        self.assertNotIn("token", first.stdout.lower())

    def test_init_json_reports_observation_only_and_reopen_command(self):
        repo = self.build_repo(manifest=False)
        proc = self.init(repo, "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["observation_only"], True)
        self.assertEqual(data["state_owner"], "checkout")
        self.assertTrue(Path(data["state_dir"]).is_dir())
        self.assertEqual(data["serve"],
                         f"factorykit serve --repo {repo}")
        self.assertIn("Ctrl+C", data["stop"])
        self.assertIn("separate explicit approval", data["execution"])
        self.assertIn("separate explicit approval", data["hosted_writes"])

    def test_default_serve_singleton_apis_cleanup_and_reopen(self):
        repo = self.build_repo(manifest=False)
        proc = self.init(repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        state = self.state_from_init(proc)
        binding_bytes = [path.read_bytes() for path in self.bindings(repo)]

        first, url, keyfile = self.start_serve(repo)
        repeated = self.init(repo)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(self.state_from_init(repeated), state)
        self.assertEqual([path.read_bytes() for path in self.bindings(repo)],
                         binding_bytes)
        code = keyfile.read_text(encoding="utf-8")
        self.assertNotIn(code, url)
        mode = stat.S_IMODE(os.stat(keyfile).st_mode)
        self.assertEqual(mode, 0o600, oct(mode))

        status, _, body = self.get(url, "/")
        self.assertEqual(status, 200)
        self.assertNotIn(code.encode(), body)
        for path in ("/api/v1/status", "/api/v1/git", "/api/v1/tasks"):
            status, _, body = self.get(url, path)
            self.assertEqual(status, 401, path)
            self.assertEqual(body, b"error\n")
            status, headers, body = self.get(url, path, code)
            self.assertEqual(status, 200, (path, body))
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertNotIn(code.encode(), body)
            self.assertEqual(json.loads(body)["version"], 1)

        second = self.run_cli("serve", "--repo", str(repo), timeout=20)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn(url, second.stdout)
        self.assertIn(f"Access code file: {keyfile}", second.stdout)
        self.assertIn("Already running", second.stdout)
        self.assertNotIn(code, second.stdout)
        self.assertNotIn(code, second.stderr)
        self.assertIsNone(first.poll(), "the contender replaced the owner")

        first.send_signal(signal.SIGTERM)
        _, stderr = first.communicate(timeout=30)
        self.assertEqual(first.returncode, 130, stderr)
        self.assertFalse(keyfile.exists())
        self.assertNotIn(code, stderr)
        locks = list((self.xdg_cache / "factory-kit" / "dashboard").glob("*"))
        self.assertEqual(len(locks), 1)
        self.assertEqual(locks[0].read_bytes(), b"")

        reopened, new_url, new_keyfile = self.start_serve(repo)
        try:
            new_code = new_keyfile.read_text(encoding="utf-8")
            self.assertNotEqual(new_code, code)
            status, _, body = self.get(new_url, "/api/v1/status", new_code)
            self.assertEqual(status, 200)
            self.assertNotIn(new_code.encode(), body)
        finally:
            reopened.send_signal(signal.SIGTERM)
            _, reopen_err = reopened.communicate(timeout=30)
        self.assertEqual(reopened.returncode, 130, reopen_err)

    def test_invalid_current_policy_refuses_before_singleton_reuse(self):
        repo = self.build_repo(manifest=False)
        proc = self.init(repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        first, url, keyfile = self.start_serve(repo)
        try:
            (repo / ".factory-kit.yml").write_text(
                "factory_kit: definitely-not-a-version\n",
                encoding="utf-8")
            repeat = self.run_cli("serve", "--repo", str(repo), timeout=20)
            self.assertEqual(repeat.returncode, 3, repeat.stderr)
            self.assertEqual(repeat.stdout, "")
            self.assertIn("manifest-", repeat.stderr)
            self.assertIsNone(first.poll())
        finally:
            first.send_signal(signal.SIGTERM)
            _, stderr = first.communicate(timeout=30)
        self.assertEqual(first.returncode, 130, stderr)

    def test_existing_explicit_state_is_reused_without_a_binding(self):
        repo = self.build_repo(manifest=False)
        explicit = self.cwd / "chosen-state"
        explicit.mkdir()
        ledger = explicit / "setup-state.json"
        ledger.write_text("{}\n", encoding="utf-8")
        before = ledger.read_bytes()
        proc = self.init(repo, "--state-dir", str(explicit))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.state_from_init(proc), explicit)
        self.assertEqual(self.bindings(repo), [])
        self.assertEqual(ledger.read_bytes(), before)
        self.assertFalse((explicit / "intake.db").exists())
        self.assertIn(f"--state-dir {explicit}", proc.stdout)

    def test_manifest_state_is_reused_in_place(self):
        repo = self.build_repo(manifest=False)
        state = self.cwd / "manifest-state"
        state.mkdir()
        ledger = state / "setup-state.json"
        ledger.write_text("{}\n", encoding="utf-8")
        manifest = (setup_repo.manifest_text() +
                    f"cli:\n  state_dir: {state}\n")
        (repo / ".factory-kit.yml").write_text(manifest, encoding="utf-8")
        before = ledger.read_bytes()
        proc = self.init(repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.state_from_init(proc), state)
        self.assertEqual(self.bindings(repo), [])
        self.assertEqual(ledger.read_bytes(), before)
        self.assertFalse((state / "intake.db").exists())
        self.assertEqual((repo / ".factory-kit.yml").read_text(
            encoding="utf-8"), manifest)

    def test_legacy_state_is_reused_in_place(self):
        repo = self.build_repo(manifest=False)
        legacy = self.home / ".hermes" / "factory-kit"
        legacy.mkdir(parents=True)
        (legacy / "setup-state.json").write_text("{}\n", encoding="utf-8")
        before = (legacy / "setup-state.json").read_bytes()
        proc = self.init(repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.state_from_init(proc), legacy)
        self.assertEqual(self.bindings(repo), [])
        self.assertEqual((legacy / "setup-state.json").read_bytes(), before)
        self.assertFalse((legacy / "intake.db").exists())

    def test_non_git_and_malformed_binding_fail_closed(self):
        plain = self.cwd / "plain"
        plain.mkdir()
        proc = self.init(plain)
        self.assertEqual(proc.returncode, 3)
        self.assertIn("not a git checkout", proc.stderr)
        self.assertEqual(proc.stdout, "")

        repo = self.build_repo(manifest=False)
        good = self.init(repo)
        self.assertEqual(good.returncode, 0, good.stderr)
        binding = self.bindings(repo)[0]
        original = binding.read_bytes()
        binding.write_text("not json", encoding="utf-8")
        bad = self.init(repo)
        self.assertEqual(bad.returncode, 3)
        self.assertIn("malformed", bad.stderr)
        self.assertEqual(bad.stdout, "")
        binding.write_bytes(original)

    def test_session_contender_reads_bounded_publication_and_stale_is_cleared(self):
        cache = self.xdg_cache / "factory-kit" / "dashboard"
        key = json.dumps([os.path.realpath("repo"),
                          os.path.realpath("state")],
                         separators=(",", ":"))
        lock = cache / hashlib.sha256(key.encode("utf-8")).hexdigest()
        cache.mkdir(parents=True)
        os.chmod(cache.parent, 0o700)
        os.chmod(cache, 0o700)
        lock.write_text(json.dumps([1, "/stale/key"]), encoding="utf-8")
        os.chmod(lock, 0o600)
        env = {"XDG_CACHE_HOME": str(self.xdg_cache),
               "HOME": str(self.home)}
        with mock.patch.dict(os.environ, env, clear=False):
            with dashboard_session.session("repo", "state") as owner:
                self.assertTrue(owner.owner)
                self.assertEqual(lock.read_bytes(), b"",
                                 "stale bytes survive startup")
                with self.assertRaises(UnableError):
                    with dashboard_session.session("repo", "state"):
                        pass
                owner.publish(45678, "/tmp/key-file")
                with dashboard_session.session("repo", "state") as other:
                    self.assertFalse(other.owner)
                    self.assertEqual((other.port, other.key_file),
                                     (45678, "/tmp/key-file"))
            self.assertTrue(lock.exists(), "the lock file was unlinked")
            self.assertEqual(lock.read_bytes(), b"")

    def test_fixed_nonzero_port_does_not_join_the_singleton(self):
        repo = self.build_repo(manifest=False)
        proc = self.init(repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        first, first_url, first_key = self.start_serve(repo)
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        second, second_url, second_key = self.start_serve(
            repo, "--port", str(port))
        try:
            self.assertNotEqual(second_url, first_url)
            self.assertNotEqual(second_key, first_key)
            self.assertIsNone(first.poll())
            self.assertIsNone(second.poll())
        finally:
            second.send_signal(signal.SIGTERM)
            second.communicate(timeout=30)
            first.send_signal(signal.SIGTERM)
            first.communicate(timeout=30)

    def test_session_rejects_an_unsafe_cache_or_lock_file(self):
        cache = self.xdg_cache / "factory-kit" / "dashboard"
        cache.mkdir(parents=True)
        os.chmod(cache, 0o755)
        env = {"XDG_CACHE_HOME": str(self.xdg_cache),
               "HOME": str(self.home)}
        with mock.patch.dict(os.environ, env, clear=False):
            with self.assertRaises(UnableError):
                with dashboard_session.session("repo", "state"):
                    pass
            os.chmod(cache, 0o700)
            os.chmod(cache.parent, 0o777)
            with self.assertRaises(UnableError):
                with dashboard_session.session("repo", "state"):
                    pass
            os.chmod(cache.parent, 0o755)
            key = json.dumps([os.path.realpath("repo"),
                              os.path.realpath("state")],
                             separators=(",", ":"))
            lock = cache / hashlib.sha256(
                key.encode("utf-8")).hexdigest()
            lock.write_text("", encoding="utf-8")
            os.chmod(lock, 0o600)
            twin = cache / "twin"
            os.link(lock, twin)
            with self.assertRaises(UnableError):
                with dashboard_session.session("repo", "state"):
                    pass
            twin.unlink()
            lock.unlink()
            lock.symlink_to(cache / "elsewhere")
            with self.assertRaises(UnableError):
                with dashboard_session.session("repo", "state"):
                    pass

    def test_serve_observes_the_bound_state_and_refuses_malformed_db(self):
        repo = self.build_repo(manifest=False)
        proc = self.init(repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        state = self.state_from_init(proc)
        (state / "intake.db").write_bytes(b"not sqlite")
        serve = self.run_cli("serve", "--repo", str(repo), timeout=20)
        self.assertEqual(serve.returncode, 1, serve.stderr)
        self.assertIn("status-state-unreadable", serve.stderr)
        self.assertEqual(serve.stdout, "")


if __name__ == "__main__":
    unittest.main()
