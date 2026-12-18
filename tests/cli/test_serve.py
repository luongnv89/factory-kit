#!/usr/bin/env python3
"""``factorykit serve`` end to end (issue #214).

Over real HTTP against the loopback server of
:mod:`factory_kit.cli.dashboard` with a fake observation:

- the asset allowlist is exact (``/``, ``/dashboard.js``,
  ``/dashboard.css``, ``/tasks.js``, ``/tasks.css``, ``/git.js``
  and ``/git.css``) and every other path is 404, every method other
  than GET is 405, and every answer carries the no-store/nosniff/CSP
  headers;
- a missing, duplicate or foreign ``Host``, a foreign or duplicate
  ``Origin`` and a cross-site ``Sec-Fetch-Site`` are 403;
- ``/api/v1/status`` without exactly one correct
  ``Authorization: Bearer`` is 401; the answer is the count-only
  reduction — secrets injected into the observed items never cross —
  and every request observes afresh;
- a failing observation is a generic 503 that echoes nothing.

As subprocesses (``python3 -m factory_kit``): an out-of-range or
non-numeric ``--port`` is argparse's 2; a missing manifest refuses the
startup observation with 3; a busy port is 4 with the ``--port 0``
hint; SIGTERM exits 130 and deletes the access code file, which is
mode 0600 while the server runs.
"""

import http.client
import json
import os
import secrets as stdsecrets
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.cli import dashboard  # noqa: E402

from tests.cli.test_main import _env  # noqa: E402
from tests.fixtures import setup_repo  # noqa: E402

SECRET = "ghp_injectedSECRETvalue123"
CODE = "test-access-code"

STAGE_NAMES = ["triage", "plan", "implement", "review", "publish",
               "verify", "preview", "approve", "merge", "paused",
               "parked", "quarantined", "blocked", "completed",
               "canceled"]


def payload():
    """A status observation shaped like ``stage_view``'s, with secrets
    injected into the item fields the API must never repeat."""
    stages = []
    for index, name in enumerate(STAGE_NAMES):
        count = index % 3
        items = [{"work_key": f"w{index}-{n}",
                  "state_reason": SECRET,
                  "secret_field": SECRET} for n in range(count)]
        stages.append({"stage": name, "count": count, "items": items})
    stages.append({"stage": "not-a-real-stage", "count": 1,
                   "items": [{"secret": SECRET}]})
    return {"stages": stages,
            "stuck": [{"work_key": "w1", "reasons": ["parked"],
                       "detail": SECRET}] * 2}


class ServerFixture(unittest.TestCase):
    """A real loopback server over a controllable observation."""

    def make_server(self, observe, repo=None, tasks=None):
        # The server must never resolve a name: prove creation does not
        # even ask for one.
        with mock.patch("socket.getfqdn",
                        side_effect=AssertionError("getfqdn called")):
            server = dashboard.make_server(0, CODE, observe, repo=repo,
                                           tasks=tasks)
        thread = threading.Thread(target=server.serve_forever,
                                  daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def request(self, server, path, method="GET", headers=(),
                host="auto"):
        conn = http.client.HTTPConnection("127.0.0.1",
                                          server.server_port, timeout=10)
        conn.putrequest(method, path, skip_host=True,
                        skip_accept_encoding=True)
        if host == "auto":
            host = f"127.0.0.1:{server.server_port}"
        for value in ([host] if isinstance(host, str) else host):
            conn.putheader("Host", value)
        for name, value in headers:
            conn.putheader(name, value)
        conn.endheaders()
        response = conn.getresponse()
        body = response.read()
        result = (response.status, dict(response.getheaders()), body)
        conn.close()
        return result


class AssetAllowlist(ServerFixture):

    def test_exact_assets_and_security_headers(self):
        server = self.make_server(payload)
        for path, kind in (("/", "text/html"),
                           ("/dashboard.js", "text/javascript"),
                           ("/dashboard.css", "text/css"),
                           ("/tasks.js", "text/javascript"),
                           ("/tasks.css", "text/css"),
                           ("/git.js", "text/javascript"),
                           ("/git.css", "text/css")):
            status, headers, body = self.request(server, path)
            self.assertEqual(status, 200, path)
            self.assertTrue(headers["Content-Type"].startswith(kind))
            self.assertTrue(body, path)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["X-Content-Type-Options"],
                             "nosniff")
            self.assertEqual(
                headers["Content-Security-Policy"],
                "default-src 'self'; form-action 'none'; "
                "frame-ancestors 'none'")
            self.assertNotIn("Access-Control-Allow-Origin", headers)
        status, _, html = self.request(server, "/")
        page = html.decode("utf-8")
        self.assertIn('method="post"', page)
        self.assertNotIn('name="code"', page,
                         "the code input must never be a fallback GET "
                         "parameter")
        self.assertIn('<section id="git" aria-label="Git"></section>', page)
        self.assertIn('id="tasks"', page)
        self.assertLess(page.index("/tasks.css"), page.index("</head>"))
        self.assertLess(page.index("/git.css"), page.index("</head>"))
        self.assertLess(page.index("/tasks.js"), page.index("/dashboard.js"))
        self.assertLess(page.index("/git.js"), page.index("/dashboard.js"))
        for path in ("/favicon.ico", "/index.html", "/api/v1/statusx",
                     "/../dashboard.py", "/static/index.html"):
            status, _, body = self.request(server, path)
            self.assertEqual(status, 404, path)
            self.assertEqual(body, b"error\n")

    def test_methods_other_than_get_are_405(self):
        server = self.make_server(payload)
        for method in ("POST", "PUT", "DELETE", "PATCH", "HEAD",
                       "OPTIONS"):
            status, _, body = self.request(server, "/", method=method)
            self.assertEqual(status, 405, method)


class RequestGuards(ServerFixture):

    def test_host_must_be_the_server_itself(self):
        server = self.make_server(payload)
        port = server.server_port
        for host in (f"localhost:{port}", f"127.0.0.1:{port + 1}",
                     "example.com", f"127.0.0.1:{port} evil"):
            status, _, _ = self.request(server, "/", host=host)
            self.assertEqual(status, 403, host)
        status, _, _ = self.request(
            server, "/", host=[f"127.0.0.1:{port}", f"127.0.0.1:{port}"])
        self.assertEqual(status, 403, "duplicate Host")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.putrequest("GET", "/", skip_host=True,
                        skip_accept_encoding=True)
        conn.endheaders()
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, 403, "missing Host")
        conn.close()

    def test_origin_must_be_the_server_origin(self):
        server = self.make_server(payload)
        port = server.server_port
        good = f"http://127.0.0.1:{port}"
        status, _, _ = self.request(server, "/",
                                    headers=[("Origin", good)])
        self.assertEqual(status, 200)
        for origin in ("https://evil.example", "null",
                       f"http://localhost:{port}",
                       f"http://127.0.0.1:{port}/extra"):
            status, _, _ = self.request(server, "/",
                                        headers=[("Origin", origin)])
            self.assertEqual(status, 403, origin)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.putrequest("GET", "/", skip_host=True,
                        skip_accept_encoding=True)
        conn.putheader("Host", f"127.0.0.1:{port}")
        conn.putheader("Origin", good)
        conn.putheader("Origin", good)
        conn.endheaders()
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, 403, "duplicate Origin")
        conn.close()

    def test_sec_fetch_site(self):
        server = self.make_server(payload)
        for value in (None, "none", "same-origin"):
            headers = [] if value is None else [("Sec-Fetch-Site", value)]
            status, _, _ = self.request(server, "/", headers=headers)
            self.assertEqual(status, 200, value)
        for value in ("cross-site", "same-site"):
            status, _, _ = self.request(
                server, "/", headers=[("Sec-Fetch-Site", value)])
            self.assertEqual(status, 403, value)
        status, _, _ = self.request(
            server, "/", headers=[("Sec-Fetch-Site", "same-origin"),
                                  ("Sec-Fetch-Site", "same-origin")])
        self.assertEqual(status, 403, "duplicate Sec-Fetch-Site")


class StatusApi(ServerFixture):

    def api(self, server, headers=()):
        return self.request(server, "/api/v1/status", headers=headers)

    def auth(self, code=CODE):
        return [("Authorization", f"Bearer {code}")]

    def test_wrong_or_missing_authorization_is_401(self):
        server = self.make_server(payload)
        status, _, _ = self.api(server)
        self.assertEqual(status, 401, "missing")
        for header in (f"Bearer wrong-{CODE}", f"bearer {CODE}",
                       f"Bearer  {CODE}", CODE, "Bearer"):
            status, _, _ = self.api(
                server, headers=[("Authorization", header)])
            self.assertEqual(status, 401, header)

    def test_duplicate_authorization_is_401(self):
        server = self.make_server(payload)
        conn = http.client.HTTPConnection("127.0.0.1",
                                          server.server_port, timeout=10)
        conn.putrequest("GET", "/api/v1/status", skip_host=True,
                        skip_accept_encoding=True)
        conn.putheader("Host", f"127.0.0.1:{server.server_port}")
        conn.putheader("Authorization", f"Bearer {CODE}")
        conn.putheader("Authorization", f"Bearer {CODE}")
        conn.endheaders()
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, 401)
        conn.close()

    def test_exact_redacted_answer(self):
        server = self.make_server(payload)
        status, headers, body = self.api(server, headers=self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertNotIn(SECRET.encode(), body)
        data = json.loads(body)
        self.assertEqual(sorted(data), ["stages", "stuck", "version"])
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["stuck"], 2)
        expected = [{"stage": name, "count": index % 3}
                    for index, name in enumerate(STAGE_NAMES)]
        self.assertEqual(data["stages"], expected)
        for group in data["stages"]:
            self.assertEqual(sorted(group), ["count", "stage"])

    def test_every_request_observes_afresh(self):
        calls = []
        server = self.make_server(lambda: (calls.append(1), payload())[1])
        for _ in range(3):
            status, _, _ = self.api(server, headers=self.auth())
            self.assertEqual(status, 200)
        self.assertEqual(len(calls), 3)
        status, _, _ = self.request(server, "/")
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 3, "assets never observe")

    def test_observation_failure_is_a_generic_503(self):
        detail = f"boom {SECRET} {stdsecrets.token_hex(8)}"

        def broken():
            raise RuntimeError(detail)

        server = self.make_server(broken)
        status, _, body = self.api(server, headers=self.auth())
        self.assertEqual(status, 503)
        self.assertEqual(body, b"error\n")
        self.assertNotIn(detail.encode(), body)


class TasksApi(ServerFixture):

    def api(self, server, headers=()):
        return self.request(server, "/api/v1/tasks", headers=headers)

    def auth(self, code=CODE):
        return [("Authorization", f"Bearer {code}")]

    def test_unconfigured_tasks_fails_closed_after_authorization(self):
        server = self.make_server(payload)
        status, _, body = self.api(server, headers=self.auth())
        self.assertEqual(status, 503)
        self.assertEqual(body, b"error\n")
        status, _, _ = self.api(server)
        self.assertEqual(status, 401)

    def test_configured_tasks_answer_is_exact_and_observed_afresh(self):
        calls = []
        answer = {"version": 1, "hosted": "unknown",
                  "tasks": [{"display": "local:0123456789ab"}]}

        def tasks():
            calls.append(1)
            return dict(answer)

        server = self.make_server(payload, tasks=tasks)
        for _ in range(2):
            status, headers, body = self.api(server, headers=self.auth())
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(json.loads(body), answer)
        self.assertEqual(len(calls), 2)
        status, _, _ = self.api(server)
        self.assertEqual(status, 401)
        self.assertEqual(len(calls), 2)

    def test_tasks_failure_is_a_generic_503(self):
        detail = f"boom {SECRET} {stdsecrets.token_hex(8)}"

        def broken():
            raise RuntimeError(detail)

        server = self.make_server(payload, tasks=broken)
        status, _, body = self.api(server, headers=self.auth())
        self.assertEqual(status, 503)
        self.assertEqual(body, b"error\n")
        self.assertNotIn(detail.encode(), body)


class GitApi(ServerFixture):
    """The authorized shallow git endpoint over a disposable repository."""

    def api(self, server, headers=()):
        return self.request(server, "/api/v1/git", headers=headers)

    def auth(self, code=CODE):
        return [("Authorization", f"Bearer {code}")]

    def make_repo(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name) / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args],
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, check=True,
                                  timeout=10)

        git("init", "-q", "-b", "main")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "Test User")
        return repo, git

    def commit_file(self, repo, git, subject="initial"):
        (repo / "file.txt").write_text("one\n", encoding="utf-8")
        git("add", "file.txt")
        git("commit", "-qm", subject)

    def test_authorization_is_checked_before_either_observation(self):
        repo, _ = self.make_repo()
        calls = []
        server = self.make_server(
            lambda: (calls.append(1), payload())[1], repo=str(repo))
        with mock.patch.object(dashboard.git_view, "snapshot") as snapshot:
            status, _, body = self.api(server)
            self.assertEqual(status, 401)
            self.assertEqual(body, b"error\n")
            snapshot.assert_not_called()
        self.assertEqual(calls, [])
        status, _, body = self.request(server, "/api/v1/status")
        self.assertEqual(status, 401)
        self.assertEqual(body, b"error\n")
        self.assertEqual(calls, [])

    def test_git_answer_is_a_snapshot_and_never_calls_status_observe(self):
        repo, git = self.make_repo()
        self.commit_file(repo, git)
        calls = []
        server = self.make_server(
            lambda: (calls.append(1), payload())[1], repo=str(repo))
        status, headers, body = self.api(server, headers=self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        data = json.loads(body)
        self.assertEqual(sorted(data), ["changes", "commits", "diff",
                                        "head", "version", "worktrees"])
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["head"]["branch"], "main")
        self.assertEqual(data["changes"], [])
        self.assertEqual(data["commits"][0]["subject"], "initial")
        self.assertEqual(data["diff"],
                         {"added": 0, "binary": 0, "deleted": 0})
        self.assertEqual(calls, [])
        self.assertNotIn(str(repo).encode(), body)

    def test_git_endpoint_refreshes_after_edit_and_commit(self):
        repo, git = self.make_repo()
        self.commit_file(repo, git, "first")
        server = self.make_server(payload, repo=str(repo))
        status, _, body = self.api(server, headers=self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["changes"], [])

        (repo / "file.txt").write_text("one\ntwo\n", encoding="utf-8")
        status, _, body = self.api(server, headers=self.auth())
        self.assertEqual(status, 200)
        dirty = json.loads(body)
        self.assertEqual(dirty["changes"],
                         [{"path": "file.txt", "status": ".M"}])
        self.assertEqual(dirty["diff"]["added"], 1)

        git("add", "file.txt")
        git("commit", "-qm", "second")
        status, _, body = self.api(server, headers=self.auth())
        self.assertEqual(status, 200)
        clean = json.loads(body)
        self.assertEqual(clean["changes"], [])
        self.assertEqual(clean["commits"][0]["subject"], "second")

    def test_git_without_an_explicit_repo_is_a_generic_503(self):
        calls = []
        server = self.make_server(
            lambda: (calls.append(1), payload())[1])
        status, _, body = self.api(server, headers=self.auth())
        self.assertEqual(status, 503)
        self.assertEqual(body, b"error\n")
        self.assertEqual(calls, [])

    def test_combined_dashboard_refresh(self):
        repo, git = self.make_repo()
        self.commit_file(repo, git)
        empty_tasks = {"version": 1, "hosted": "unknown", "tasks": []}
        tasks = mock.Mock(return_value=empty_tasks)
        server = self.make_server(payload, repo=str(repo), tasks=tasks)

        for path in ("/api/v1/status", "/api/v1/tasks", "/api/v1/git"):
            status, _, body = self.request(server, path)
            self.assertEqual(status, 401, path)
            self.assertEqual(body, b"error\n")
        self.assertEqual(tasks.call_count, 0)

        status, _, body = self.request(server, "/api/v1/status",
                                       headers=self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), dashboard.reduced(payload()))
        status, _, body = self.api(server, headers=self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["changes"], [])
        status, _, body = self.request(server, "/api/v1/tasks",
                                       headers=self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), empty_tasks)
        self.assertEqual(tasks.call_count, 1)

        (repo / "file.txt").write_text("one\ntwo\n", encoding="utf-8")
        populated = {"version": 1, "hosted": "unknown",
                     "tasks": [{"display": "local:0123456789ab"}]}
        tasks.return_value = populated
        status, _, body = self.request(server, "/api/v1/tasks",
                                       headers=self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), populated)
        status, _, body = self.api(server, headers=self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["changes"],
                         [{"path": "file.txt", "status": ".M"}])
        self.assertEqual(tasks.call_count, 2)

        tasks.side_effect = RuntimeError
        status, _, body = self.request(server, "/api/v1/tasks",
                                       headers=self.auth())
        self.assertEqual(status, 503)
        self.assertEqual(body, b"error\n")
        status, _, _ = self.api(server, headers=self.auth())
        self.assertEqual(status, 200)


class ServeCli(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)

    def run_cli(self, *args, **extra_env):
        return subprocess.run(
            [sys.executable, "-m", "factory_kit", *args],
            capture_output=True, text=True, cwd=str(self.cwd),
            env=_env(**extra_env), timeout=60)

    def build_repo(self):
        repo = self.cwd / "repo"
        setup_repo.build_repo(repo)
        (repo / ".factory-kit.yml").write_text(
            setup_repo.manifest_text(), encoding="utf-8")
        state = self.cwd / "state"
        state.mkdir()
        return repo, state

    def test_invalid_port_is_a_usage_error(self):
        for value in ("65536", "-1", "abc", "8.0"):
            proc = self.run_cli("serve", "--port", value)
            self.assertEqual(proc.returncode, 2, value)
            self.assertEqual(proc.stdout, "")

    def test_missing_manifest_refuses_at_startup(self):
        repo = self.cwd / "plain"
        repo.mkdir()
        proc = self.run_cli("serve", "--repo", str(repo))
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertIn("manifest-missing", proc.stderr)

    def test_busy_port_is_unable_with_port_zero_hint(self):
        repo, state = self.build_repo()
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        self.addCleanup(blocker.close)
        port = blocker.getsockname()[1]
        proc = self.run_cli("serve", "--repo", str(repo),
                            "--state-dir", str(state), "--port",
                            str(port))
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertIn("--port 0", proc.stderr)

    def test_sigterm_exits_130_and_removes_the_code_file(self):
        repo, state = self.build_repo()
        proc = subprocess.Popen(
            [sys.executable, "-m", "factory_kit", "serve", "--repo",
             str(repo), "--state-dir", str(state)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=str(self.cwd), env=_env())
        try:
            url = proc.stdout.readline().strip()
            keyline = proc.stdout.readline().strip()
            self.assertTrue(url.startswith("http://127.0.0.1:"), url)
            self.assertTrue(keyline.startswith("Access code file: "),
                            keyline)
            keyfile = Path(keyline.split(": ", 1)[1])
            self.assertTrue(keyfile.exists())
            mode = stat.S_IMODE(os.stat(keyfile).st_mode)
            self.assertEqual(mode, 0o600, oct(mode))
            code = keyfile.read_text(encoding="utf-8")
            port = int(url.rsplit(":", 1)[1].rstrip("/"))
            conn = http.client.HTTPConnection("127.0.0.1", port,
                                              timeout=10)
            conn.request("GET", "/api/v1/status",
                         headers={"Authorization": f"Bearer {code}"})
            response = conn.getresponse()
            body = response.read()
            conn.close()
            self.assertEqual(response.status, 200)
            data = json.loads(body)
            self.assertEqual(data["version"], 1)
            self.assertNotIn(code.encode(), body)
        finally:
            proc.send_signal(signal.SIGTERM)
        _, stderr = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 130, stderr)
        self.assertFalse(keyfile.exists(),
                         "the access code file survived shutdown")


if __name__ == "__main__":
    unittest.main()
