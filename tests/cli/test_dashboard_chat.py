"""Loopback operator transport against a real control store and lane."""

from http.client import HTTPConnection
import json
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

from control.test_actions import ControlFixture
from factory_kit.cli import dashboard
from factory_kit.cli.dashboard_chat import DashboardChat
from factory_kit.cli.tasks import task_view


class DashboardThread(ControlFixture):
    def setUp(self):
        super().setUp()
        self.work = self._accept(1)
        self.store.activate_work(self.work)
        self.store.begin_attempt(self.work, "implementation", "private-attempt")
        self.chat = DashboardChat(None)
        self.driver = SimpleNamespace(
            registrations=self.registrations,
            effective=self.eff,
            store=self.store,
            services=SimpleNamespace(lane=self.lane, preview=None),
        )
        self.login = self.enterContext(
            patch("factory_kit.run.cli._verified_login", return_value="luongnv89")
        )
        self.target = self.chat.reference(self.work)
        self.code = dashboard.new_access_code()
        self.server = dashboard.make_server(
            0,
            self.code,
            dict,
            chat=lambda ref, cmd: self.chat._request(self.driver, ref, cmd),
        )
        thread = Thread(target=self.server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.headers = {"Authorization": "Bearer " + self.code, "X-Task": self.target}

    def request(self, command=None, **headers):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(conn.close)
        merged = {**self.headers, **headers}
        conn.request(
            "GET" if command is None else "POST",
            "/api/v1/thread",
            None if command is None else json.dumps(command),
            merged,
        )
        response = conn.getresponse()
        body = response.read()
        if response.status != 200:
            self.assertEqual(body, b"error\n")
            return response.status, None
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertNotIn(self.work.encode(), body)
        self.assertNotIn(b"private-attempt", body)
        return response.status, json.loads(body)

    def open_thread(self):
        status, view = self.request()
        self.assertEqual(status, 200)
        self.headers.update(
            {
                "Origin": f"http://127.0.0.1:{self.server.server_port}",
                "X-CSRF": view["csrf"],
                "Content-Type": "application/json",
            }
        )
        return view

    def test_loopback_rejects_missing_auth_origin_csrf_and_untrusted_identity(self):
        self.assertEqual(self.request(Authorization="")[0], 401)
        self.assertEqual(self.request(**{"X-Task": "0" * 64})[0], 403)
        view = self.open_thread()
        cmd = dict(id="1", revision=view["revision"], action="pause", confirmed=True)
        for headers, status in [
            ({"Origin": "null"}, 403),
            ({"X-CSRF": "wrong"}, 403),
            ({"Origin": "http://localhost"}, 403),
            ({"Content-Type": "text/plain"}, 400),
            ({"Authorization": "Bearer invalid"}, 401),
            ({"Sec-Fetch-Site": "cross-site"}, 403),
        ]:
            self.assertEqual(self.request(cmd, **headers)[0], status)
        self.headers.pop("Origin")
        self.assertEqual(self.request(cmd)[0], 403)
        self.login.return_value = "outsider"
        self.assertEqual(self.request()[0], 403)
        self.assertFalse(self.store.control_rows())

    def test_opaque_selection_duplicate_reconnect_and_no_approval(self):
        board = task_view(
            self.store,
            self.eff,
            self.tmp.name,
            now=self._now(),
            reference=self.chat.reference,
        )
        self.assertEqual(board["tasks"][0]["target"], self.target)
        self.assertNotIn(self.work, json.dumps(board))
        view = self.open_thread()
        self.assertIn("message", view["actions"])
        cmd = dict(
            id="1",
            action="message",
            revision=view["revision"],
            text="/approve 42",
            confirmed=True,
        )
        self.assertEqual(self.request(cmd)[1]["outcome"], "queued")
        self.assertEqual(self.request(cmd)[1]["outcome"], "duplicate")
        self.assertEqual(
            self.open_thread()["history"],
            [dict(attempt_id=view["attempt"], state="queued", text="/approve 42")],
        )
        for action in ("approve", "reject", "steer", "unknown"):
            self.assertEqual(
                self.request(dict(cmd, action=action))[1]["reason"],
                "unsupported-action",
            )
        self.assertFalse(self.request(dict(cmd, actor="luongnv89"))[1]["ok"])
        self.assertFalse(self.store.control_rows())

    def test_completed_work_requires_explicit_follow_up(self):
        self.store.end_attempt("private-attempt")
        self.store.set_work_state(self.work, "completed")
        view = self.open_thread()
        self.assertNotIn("message", view["actions"])
        cmd = dict(
            id="note",
            action="message",
            confirmed=False,
            text="question",
            revision=view["revision"],
        )
        self.assertFalse(self.request(cmd)[1]["ok"])
        cmd["action"] = "follow-up"
        self.assertEqual(self.request(cmd)[1]["reason"], "confirmation-required")
        cmd["confirmed"] = True
        self.assertEqual(self.request(cmd)[1]["outcome"], "follow-up")
        self.assertEqual(self.store.get_work(self.work)["state"], "completed")

    def test_controls_stale_boundary_and_uncertain_exit(self):
        view = self.open_thread()
        for action in ("pause", "resume", "cancel"):
            self.assertIn(action, view["actions"])
            cmd = dict(
                id=action, action=action, confirmed=False, revision=view["revision"]
            )
            self.assertFalse(self.request(cmd)[1]["ok"])
            cmd["confirmed"] = True
            result = self.request(cmd)[1]
            self.assertTrue(result["ok"])
            self.assertFalse(self.request(dict(cmd, id="stale"))[1]["ok"])
            view = self.open_thread()
        self.assertEqual(result["termination"], "quarantined")
        self.assertEqual(view["state"], "quarantined")
        self.assertNotIn("retry", view["actions"])

    def test_retry_requires_authorization_and_new_generation(self):
        self.store.end_attempt("private-attempt")
        self.store.set_work_state(self.work, "completed")
        view = self.open_thread()
        self.assertIn("retry", view["actions"])
        cmd = dict(
            id="again", action="retry", revision=view["revision"], confirmed=True
        )
        self.assertTrue(self.request(cmd)[1]["ok"])
        self.assertEqual(self.request(cmd)[0], 403)
        self.assertEqual(self.registrations.get(self.repo_id)["active_generation"], 2)
