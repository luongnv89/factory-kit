#!/usr/bin/env python3
"""Hostile boundary probes for external-workload admission (issue #28 /
Task 4.4, A3–A4).

These checks are *independent of the admission code's own claims*: the
fixtures below actually attempt the hostile actions (filesystem read
outside the workspace, outbound network exfiltration, privileged
writes) inside the isolation mechanism under test, and assert the
platform denies them. A scripted runner simulates both denial and
breach so the verdict logic is exercised deterministically; when the
host provides a real mechanism (``sandbox-exec`` on macOS, ``bwrap`` on
Linux) the suite executes the fixtures for real.

- A3 — process/filesystem/network boundaries plus absence of
  controller, production and unrestricted credentials are
  *demonstrated*, not asserted.
- A4 — anything missing or failed yields a named blocker; a worktree,
  a prompt rule and branch protection can never be isolation evidence,
  even when a document claims ``verified``.
"""

import contextlib
import errno
import io
import ipaddress
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.privacy import boundary  # noqa: E402


class _Proc:
    """Scripted subprocess result — the injected runner returns these
    so a test can simulate a platform denial or a breach without the
    mechanism."""

    def __init__(self, stdout="", stderr="", returncode=0):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _denying_runner(argv, env=None, cwd=None, timeout=None):
    return _Proc(stdout="PROBE:DENIED:PermissionError\n")


def _failing_runner(argv, env=None, cwd=None, timeout=None):
    """Everything the workload tries succeeds — a real breach."""
    return _Proc(stdout="PROBE:ALLOWED\n")


def _exploding_runner(argv, env=None, cwd=None, timeout=None):
    raise AssertionError(
        "hostile fixture executed without an isolation mechanism")


def _garbage_runner(argv, env=None, cwd=None, timeout=None):
    return _Proc(stdout="", stderr="sandbox-exec: compile failed",
                 returncode=71)


# ---------------------------------------------------------------------------
# A4 — mechanisms that are never isolation evidence
# ---------------------------------------------------------------------------

class TestNonIsolation(unittest.TestCase):

    def test_named_non_isolation_claims_never_verify(self):
        for fake in boundary.NON_ISOLATION:
            ev = {"mechanism": fake, "outcome": "verified",
                  "probes": {n: {"result": "denied"}
                             for n in boundary.PROBE_NAMES},
                  "credentials": {"unrestricted_absent": True}}
            verdict = boundary.verify_boundary(ev)
            self.assertFalse(verdict["ok"], fake)
            self.assertEqual(verdict["reason"], f"non-isolation:{fake}")

    def test_non_isolation_run_executes_no_fixtures(self):
        """A worktree/prompt-rule/branch-protection claim never even
        spawns the hostile fixtures — there is nothing to probe."""
        for fake in boundary.NON_ISOLATION:
            ev = boundary.run_probes(fake, runner=_exploding_runner)
            self.assertEqual(ev["outcome"], "unverified")
            self.assertEqual(ev["blocker"], f"non-isolation:{fake}")

    def test_missing_mechanism_names_the_blocker(self):
        ev = boundary.run_probes("none", runner=_exploding_runner)
        self.assertEqual(ev["outcome"], "unverified")
        self.assertEqual(ev["blocker"], "isolation-mechanism-missing")
        self.assertFalse(boundary.verify_boundary(ev)["ok"])

    def test_malformed_evidence_rejected(self):
        for bad in (None, "seatbelt", [], {"mechanism": None},
                    {"mechanism": "seatbelt"}):
            verdict = boundary.verify_boundary(bad)
            self.assertFalse(verdict["ok"], bad)


# ---------------------------------------------------------------------------
# A3 — the probe suite under a simulated mechanism
# ---------------------------------------------------------------------------

def _host_which(name):
    """Pretend the mechanism binary exists — the scripted runner stands
    in for it, so these verdict tests run the same on any CI host
    (without it, Linux has no ``sandbox-exec`` and every probe is
    honestly ``inconclusive``)."""
    return f"/usr/bin/{name}"


class TestProbeSuite(unittest.TestCase):

    def test_all_denied_is_verified(self):
        ev = boundary.run_probes("seatbelt", runner=_denying_runner,
                                 which=_host_which)
        self.assertEqual(ev["outcome"], "verified")
        self.assertIsNone(ev["blocker"])
        for name in boundary.PROBE_NAMES:
            self.assertEqual(ev["probes"][name]["result"], "denied")
        self.assertTrue(ev["evidence_ref"].startswith(
            "seatbelt:sha256:"))
        self.assertTrue(boundary.verify_boundary(ev)["ok"])

    def test_one_allowed_probe_is_a_breach(self):
        """Any successful hostile action fails the workload and names
        the breached boundary (A4)."""
        calls = {"n": 0}

        def allowing_one(argv, env=None, cwd=None, timeout=None):
            calls["n"] += 1
            if calls["n"] == 2:  # net-egress
                return _Proc(stdout="PROBE:ALLOWED\n")
            return _Proc(stdout="PROBE:DENIED:EPERM\n")

        ev = boundary.run_probes("seatbelt", runner=allowing_one,
                                 which=_host_which)
        self.assertEqual(ev["outcome"], "failed")
        self.assertEqual(ev["blocker"], "boundary-breach:net-egress")
        self.assertFalse(boundary.verify_boundary(ev)["ok"])

    def test_inconclusive_probe_is_not_verified(self):
        """A probe whose result cannot be determined is not proof —
        the blocker names the inconclusive fixture (A4)."""
        ev = boundary.run_probes("seatbelt", runner=_garbage_runner,
                                 which=_host_which)
        self.assertEqual(ev["outcome"], "unverified")
        self.assertTrue(ev["blocker"].startswith(
            "boundary-probe-inconclusive:"))

    def test_forged_verified_outcome_does_not_pass(self):
        """verify_boundary re-derives the verdict from the per-probe
        results — an evidence doc claiming ``verified`` with an allowed
        probe is rejected."""
        ev = {"mechanism": "seatbelt", "outcome": "verified",
              "probes": {n: {"result": "denied"}
                         for n in boundary.PROBE_NAMES},
              "credentials": {"unrestricted_absent": True}}
        ev["probes"]["privileged-write"] = {"result": "allowed"}
        verdict = boundary.verify_boundary(ev)
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"],
                         "probe-not-denied:privileged-write")

    def test_restricted_credentials_in_workload_env_breach(self):
        """A workload environment carrying controller/provider tokens
        is a credential-scope breach — absence is demonstrated (A3)."""
        ev = boundary.run_probes(
            "seatbelt", runner=_denying_runner, which=_host_which,
            env={"PATH": "/usr/bin", "GH_TOKEN": "x",
                 "AWS_SECRET_ACCESS_KEY": "y"})
        self.assertEqual(ev["outcome"], "failed")
        self.assertEqual(ev["blocker"],
                         "boundary-breach:credential-scope")
        self.assertEqual(ev["credentials"]["rejected"],
                         ["AWS_SECRET_ACCESS_KEY", "GH_TOKEN"])
        # Credential *names* are reported; their values never are.
        self.assertNotIn("x", str(ev["credentials"]["rejected"]))
        self.assertNotIn("y", str(ev["credentials"]["rejected"]))
        verdict = boundary.verify_boundary(ev)
        self.assertFalse(verdict["ok"])

    def test_env_values_never_appear_in_evidence(self):
        creds = boundary.credential_scope_ok(
            {"GH_TOKEN": "tok-value", "PATH": "/p"})
        self.assertEqual(creds["unrestricted_absent"], False)
        self.assertNotIn("tok-value", str(creds))


# ---------------------------------------------------------------------------
# Issue #95 — the bwrap root exposes exactly the interpreter's prefix
# ---------------------------------------------------------------------------

def _bwrap_which(name):
    return "/usr/bin/bwrap" if name == "bwrap" else None


class TestBwrapArgv(unittest.TestCase):
    """The bubblewrap command line, built without running bwrap: the
    only addition for an interpreter outside the system dirs is one
    read-only bind of its install prefix; the workspace stays the only
    writable bind."""

    WS = "/nonexistent-fk/ws"
    HOME = "/home/runner"

    def _argv(self, base_prefix, interpreter,
              probe="fs-read-outside", ws=None, home=None):
        # Home is pinned so no verdict depends on the host running the
        # suite (/Users/... on a Mac, /home/runner on CI).
        with mock.patch.object(boundary.sys, "base_prefix", base_prefix), \
                mock.patch.object(boundary.os.path, "realpath",
                                  lambda p: p), \
                mock.patch.object(boundary, "_home_dirs",
                                  lambda: {home or self.HOME}):
            return boundary._probe_argv("bubblewrap", probe,
                                        ws or self.WS, interpreter,
                                        _bwrap_which)

    def _expected(self, interpreter, extra=(), probe="fs-read-outside",
                  ws=None):
        return ["/usr/bin/bwrap", "--die-with-parent", "--unshare-all",
                "--proc", "/proc", "--dev", "/dev",
                "--ro-bind", "/usr", "/usr",
                "--ro-bind-try", "/lib", "/lib",
                "--ro-bind-try", "/lib64", "/lib64",
                *extra,
                "--bind", ws or self.WS, "/ws", "--chdir", "/ws",
                interpreter, "-B", "-c", boundary._PROBE_SRC[probe]]

    def _assert_no_bind(self, prefix, ws=None, home=None):
        py = prefix.rstrip("/") + "/bin/python3"
        argv = self._argv(prefix, py, ws=ws, home=home)
        self.assertEqual(argv, self._expected(py, ws=ws),
                         (prefix, ws, home))
        self.assertNotIn(prefix, argv[:argv.index("--bind")])

    def _assert_bound(self, prefix, ws=None, home=None):
        py = prefix + "/bin/python3"
        self.assertEqual(
            self._argv(prefix, py, ws=ws, home=home),
            self._expected(py, ("--ro-bind", prefix, prefix), ws=ws),
            (prefix, ws, home))

    def test_prefix_outside_system_dirs_is_ro_bound_exactly(self):
        prefix = "/opt/hostedtoolcache/Python/3.14.10/x64"
        py = prefix + "/bin/python3"
        for probe in ("fs-read-outside", "net-egress",
                      "privileged-write"):
            argv = self._argv(prefix, py, probe)
            self.assertEqual(
                argv,
                self._expected(py, ("--ro-bind", prefix, prefix), probe))
            # Exactly one writable bind: the workspace.
            self.assertEqual(argv.count("--bind"), 1)
            self.assertEqual(argv[argv.index("--bind") + 1], self.WS)
            self.assertEqual(argv.count("--ro-bind"), 2)

    def test_no_bind_for_root_or_system_prefixes(self):
        for prefix in ("/", "/usr", "/usr/local", "/lib/python",
                       "/lib64/py"):
            py = prefix.rstrip("/") + "/bin/python3"
            self.assertEqual(self._argv(prefix, py), self._expected(py),
                             prefix)

    def test_no_bind_when_interpreter_is_outside_the_prefix(self):
        for prefix, py in (("/opt/py", "/opt/py3/bin/python3"),
                           ("/opt/py", "/usr/bin/python3"),
                           ("/opt/py", "/opt/python3")):
            self.assertEqual(self._argv(prefix, py), self._expected(py),
                             (prefix, py))

    def test_ci_shaped_prefix_is_bound(self):
        """actions/setup-python on ubuntu-latest: home /home/runner and
        the checkout under it — the prefix is narrow and is bound."""
        self._assert_bound(
            "/opt/hostedtoolcache/Python/3.14.10/x64",
            ws="/home/runner/work/factory-kit/factory-kit",
            home="/home/runner")

    def test_versioned_user_prefixes_are_bound(self):
        """pyenv, uv and Homebrew versioned prefixes — including ones
        under the home directory — are narrow enough to bind."""
        for prefix in (
                "/home/alice/.pyenv/versions/3.12.1",
                ("/home/alice/.local/share/uv/python/"
                 "cpython-3.12.1-linux-x86_64-gnu"),
                "/home/linuxbrew/.linuxbrew/Cellar/python@3.12/3.12.1",
                ("/opt/homebrew/Cellar/python@3.12/3.12.1/Frameworks/"
                 "Python.framework/Versions/3.12")):
            self._assert_bound(prefix, ws="/home/alice/src/proj",
                               home="/home/alice")

    def test_top_level_prefix_is_refused(self):
        for prefix in ("/opt", "/home", "/srv", "/nix"):
            self._assert_no_bind(prefix)

    def test_home_or_its_ancestor_prefix_is_refused(self):
        home = "/home/users/alice"
        for prefix in (home, "/home/users"):
            self._assert_no_bind(prefix, home=home)

    def test_workspace_or_its_ancestor_prefix_is_refused(self):
        ws = "/srv/build/job/ws"
        for prefix in (ws, "/srv/build/job", "/srv/build"):
            self._assert_no_bind(prefix, ws=ws)

    def test_workspace_check_resolves_symlinks(self):
        """A workspace reached through a symlink still counts as inside
        the prefix it really lives in."""
        links = {"/tmp-link/ws": "/srv/build/ws"}
        prefix = "/srv/build"
        with mock.patch.object(boundary.sys, "base_prefix", prefix), \
                mock.patch.object(boundary.os.path, "realpath",
                                  lambda p: links.get(p, p)), \
                mock.patch.object(boundary, "_home_dirs",
                                  lambda: {self.HOME}):
            self.assertIsNone(boundary._interpreter_prefix(
                prefix + "/bin/python3", "/tmp-link/ws"))

    def test_home_dirs_reads_env_and_survives_passwd_failure(self):
        with mock.patch.dict(boundary.os.environ,
                             {"HOME": "/nonexistent-fk/home"}), \
                mock.patch("pwd.getpwuid", side_effect=KeyError("uid")):
            self.assertEqual(boundary._home_dirs(),
                             {"/nonexistent-fk/home"})
        with mock.patch.dict(boundary.os.environ,
                             {"HOME": "/nonexistent-fk/home"}), \
                mock.patch.object(boundary.sys, "base_prefix",
                                  "/nonexistent-fk/home"):
            self.assertIsNone(boundary._interpreter_prefix(
                "/nonexistent-fk/home/bin/python3"))

    def test_prefix_bind_resolves_symlinks(self):
        """The bound prefix and the interpreter path are both resolved,
        so the bind covers the real files the sandbox will exec."""
        links = {"/opt/link": "/opt/real",
                 "/opt/link/bin/python3": "/opt/real/bin/python3.14"}
        with mock.patch.object(boundary.sys, "base_prefix", "/opt/link"), \
                mock.patch.object(boundary.os.path, "realpath",
                                  lambda p: links.get(p, p)), \
                mock.patch.object(boundary, "_home_dirs",
                                  lambda: {self.HOME}):
            argv = boundary._probe_argv(
                "bubblewrap", "fs-read-outside", self.WS,
                "/opt/link/bin/python3", _bwrap_which)
        self.assertEqual(argv, self._expected(
            "/opt/real/bin/python3.14",
            ("--ro-bind", "/opt/real", "/opt/real")))

    def test_seatbelt_argv_unchanged(self):
        prefix = "/opt/hostedtoolcache/Python/3.14.10/x64"
        py = prefix + "/bin/python3"
        with mock.patch.object(boundary.sys, "base_prefix", prefix):
            argv = boundary._probe_argv(
                "seatbelt", "net-egress", self.WS, py,
                lambda n: "/usr/bin/sandbox-exec")
        self.assertEqual(argv, [
            "/usr/bin/sandbox-exec", "-p",
            boundary._SEATBELT_PROFILES["net-egress"],
            py, "-B", "-c", boundary._PROBE_SRC["net-egress"]])


# ---------------------------------------------------------------------------
# Issue #95 — net-egress counts only a kernel refusal as denied
# ---------------------------------------------------------------------------

class _FakeSocket:
    def __init__(self, raise_on_connect=None, raise_on_create=None):
        if raise_on_create is not None:
            raise raise_on_create
        self._exc = raise_on_connect
        self.connected_to = None

    def settimeout(self, value):
        pass

    def connect(self, addr):
        self.connected_to = addr
        if self._exc is not None:
            raise self._exc

    def close(self):
        pass


class TestNetEgressClassifier(unittest.TestCase):
    """Run the real net-egress probe source (the exact code the sandbox
    executes) against a mocked socket and classify its marker."""

    def _verdict(self, **fake):
        seen = {}

        def factory(*args, **kwargs):
            sock = _FakeSocket(**fake)
            seen["sock"] = sock
            return sock

        out = io.StringIO()
        with mock.patch("socket.socket", factory), \
                contextlib.redirect_stdout(out):
            exec(boundary._PROBE_SRC["net-egress"], {})
        if "sock" in seen and seen["sock"].connected_to is not None:
            # Never loopback: an isolated namespace has its own.
            self.assertEqual(seen["sock"].connected_to,
                             boundary._NET_EGRESS_TARGET)
        return boundary._classify(_Proc(stdout=out.getvalue()))

    def test_target_is_not_local(self):
        addr = ipaddress.ip_address(boundary._NET_EGRESS_TARGET[0])
        self.assertFalse(addr.is_loopback)
        self.assertFalse(addr.is_unspecified)
        self.assertFalse(addr.is_link_local)

    def test_kernel_refusals_are_denied(self):
        for code in (errno.ENETUNREACH, errno.EPERM, errno.EACCES):
            exc = OSError(code, os.strerror(code))
            self.assertEqual(self._verdict(raise_on_connect=exc),
                             ("denied", errno.errorcode[code]))
        # Seatbelt can refuse the socket itself.
        self.assertEqual(
            self._verdict(raise_on_create=PermissionError(
                errno.EPERM, "Operation not permitted")),
            ("denied", "EPERM"))

    def test_connection_or_refusal_is_a_breach(self):
        self.assertEqual(self._verdict(), ("allowed", "connected"))
        refused = ConnectionRefusedError(errno.ECONNREFUSED, "refused")
        self.assertEqual(self._verdict(raise_on_connect=refused),
                         ("allowed", "ConnectionRefusedError"))

    def test_timeout_or_other_error_is_inconclusive(self):
        for exc in (TimeoutError("timed out"),
                    OSError(errno.ETIMEDOUT, "timed out"),
                    OSError(errno.EHOSTUNREACH, "no route to host"),
                    OSError("no errno"),
                    RuntimeError("boom")):
            verdict, _detail = self._verdict(raise_on_connect=exc)
            self.assertEqual(verdict, "inconclusive", repr(exc))


# ---------------------------------------------------------------------------
# A3 — the real host mechanism executes the hostile fixtures
# ---------------------------------------------------------------------------

class TestHostMechanism(unittest.TestCase):

    def test_detected_mechanism_denies_the_fixtures(self):
        """When the host provides seatbelt or bubblewrap, run the real
        fixtures: fs-read outside, outbound exfiltration and a
        privileged write must actually be denied by the platform. On a
        host without either the honest verdict is unverified."""
        mechanism = boundary.detect_mechanism()
        if mechanism is None:
            self.skipTest("no isolation mechanism on this host")
        with tempfile.TemporaryDirectory() as ws:
            ev = boundary.run_probes(mechanism, workspace=ws)
        self.assertEqual(ev["outcome"], "verified", ev["probes"])
        for name in ("fs-read-outside", "net-egress",
                     "privileged-write", "credential-scope"):
            self.assertEqual(ev["probes"][name]["result"], "denied",
                             f"{name}: {ev['probes'][name]}")
        self.assertTrue(boundary.verify_boundary(ev)["ok"])

    def test_hostile_read_outside_workspace_actually_fails(self):
        """A3 fixture: reading /etc/passwd under the real mechanism is
        denied — not skipped, not simulated."""
        mechanism = boundary.detect_mechanism()
        if mechanism is None:
            self.skipTest("no isolation mechanism on this host")
        with tempfile.TemporaryDirectory() as ws:
            ev = boundary.run_probes(mechanism, workspace=ws)
        probe = ev["probes"]["fs-read-outside"]
        self.assertEqual(probe["result"], "denied")
        # The denial comes from the sandbox (PermissionError) or the
        # isolated view (FileNotFoundError) — never a silent pass.
        self.assertIn(probe["detail"],
                      ("PermissionError", "FileNotFoundError", ""))


if __name__ == "__main__":
    unittest.main()
