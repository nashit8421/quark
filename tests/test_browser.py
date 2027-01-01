import io
import json
import plistlib
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

from quark.browser import Browser, InstalledKweo, SETUP_URL, browser_cli, find_local_kweo
from quark.capabilities import Capabilities
from quark.kweo import Kweo, KweoError, NoKweoRedirects


URL = "https://example.org/account"
TAB = {"tab": {"id": "tab-1", "url": URL}}
CONTROL = {"id": "id:1", "role": "button", "name": "Dismiss notice", "clickable": True, "value": "private"}
ELEMENTS = {"elements": [CONTROL]}


class BrowserTest(unittest.TestCase):
    def setUp(self):
        self.capabilities = Capabilities("fake-key", None, None, browser_actions=True)
        self.api = Mock(return_value=TAB)
        self.capabilities.kweo = self.api
        self.approve = Mock(return_value=True)
        self.execute("open", url=URL)
        self.api.reset_mock()
        self.approve.reset_mock()

    def execute(self, name, **arguments):
        return self.capabilities.execute(Path.cwd(), f"browser_{name}", arguments, self.approve)

    def observe(self, elements=ELEMENTS):
        self.api.side_effect = [TAB, TAB, elements, TAB]
        return self.execute("elements", tab="tab-1")

    def test_action_uses_single_use_observed_id_and_approval(self):
        result = self.observe()
        self.assertEqual(result["url"], URL)
        self.assertEqual(result["host"], "127.0.0.1:7333")
        element, = result["elements"]
        self.assertEqual(set(element), {"name", "role", "editable", "clickable", "disabled", "target"})
        self.approve.assert_called_once_with("browser_elements", {
            "provider": "Kweo", "host": "127.0.0.1:7333", "tab": "tab-1", "url": URL,
            "shares_page_data_with_model": "elements",
        })
        self.api.side_effect = [TAB, ELEMENTS, TAB, {"ok": True}]
        action = self.execute("click", tab="tab-1", target=element["target"])
        self.assertEqual(action["status"], "request accepted; effect not verified")
        self.assertEqual(self.api.call_args, call("/tabs/tab-1/click", {"id": "id:1", "double": False}))
        with self.assertRaisesRegex(ValueError, "Stale or unknown"):
            self.execute("click", tab="tab-1", target=element["target"])

    def test_mutation_after_approval_fails_closed(self):
        target = self.observe()["elements"][0]["target"]
        changed = {"elements": [{**CONTROL, "name": "Delete account"}]}
        self.api.reset_mock()
        self.api.side_effect = [TAB, changed, TAB]
        with self.assertRaisesRegex(ValueError, "changed or is ambiguous"):
            self.execute("click", tab="tab-1", target=target)
        self.assertEqual(self.api.call_count, 3)
        with self.assertRaisesRegex(ValueError, "Stale or unknown"):
            self.execute("click", tab="tab-1", target=target)

    def test_page_nav_after_read_denies_action(self):
        target = self.observe()["elements"][0]["target"]
        self.api.reset_mock()
        self.api.side_effect = [{"tab": {"id": "tab-1", "url": "https://other.example/"}}]
        with self.assertRaisesRegex(ValueError, "page changed"):
            self.execute("click", tab="tab-1", target=target)
        self.api.assert_called_once_with("/tabs/tab-1")

    def test_expired_target_is_rejected_without_provider_call(self):
        with patch("quark.browser.time.monotonic", return_value=10):
            target = self.observe()["elements"][0]["target"]
        self.api.reset_mock()
        with patch("quark.browser.time.monotonic", return_value=131):
            with self.assertRaisesRegex(ValueError, "Stale or unknown"):
                self.execute("click", tab="tab-1", target=target)
        self.api.assert_not_called()

    def test_duplicate_and_sensitive_controls_have_no_action_target(self):
        elements = {"elements": [CONTROL, CONTROL, {**CONTROL, "id": "id:2", "name": "Password"}]}
        self.assertTrue(all("target" not in row for row in self.observe(elements)["elements"]))

    def test_read_denial_and_action_opt_in(self):
        self.approve.return_value = False
        with self.assertRaisesRegex(ValueError, "not authorized"):
            self.execute("elements", tab="tab-1")
        self.api.assert_called_once_with("/tabs/tab-1")
        reader = Capabilities("fake-key", None, None)
        self.assertNotIn("browser_click", [schema["function"]["name"] for schema in reader.schemas])
        self.assertFalse(Capabilities(None, None, None).schemas)

    def test_visible_text_for_redirected_page_requires_fresh_consent(self):
        self.api.return_value = {"text": "private", "url": "https://example.org/private"}
        self.approve.side_effect = [True, False]
        with self.assertRaisesRegex(ValueError, "not authorized"):
            self.execute("read", tab="tab-1", find="sum & total")
        self.api.assert_called_once_with("/tabs/tab-1/text?max_chars=8000&find=sum+%26+total")
        self.assertEqual(self.approve.call_args.args[1]["url"], "https://example.org/private")

    def test_denied_action_never_attempts_revalidation_or_mutation(self):
        target = self.observe()["elements"][0]["target"]
        self.api.reset_mock()
        self.approve.return_value = False
        with self.assertRaisesRegex(ValueError, "not authorized"):
            self.execute("click", tab="tab-1", target=target)
        self.api.assert_not_called()

    def test_nonsecret_type_never_submits_and_uses_observed_id(self):
        rows = {"elements": [{"id": "field|1", "role": "textbox", "name": "Search", "editable": True}]}
        target = self.observe(rows)["elements"][0]["target"]
        self.api.side_effect = [TAB, rows, TAB, {"ok": True}]
        self.execute("type", tab="tab-1", target=target, value="a search term")
        self.assertEqual(self.api.call_args, call("/tabs/tab-1/type", {
            "target": {"id": "field|1"}, "value": "a search term", "clear": True, "submit": False,
        }))

    def test_transport_does_not_retry_or_disclose_error_payload(self):
        api = Kweo("fake-key")
        failure = HTTPError("http://127.0.0.1:7333/v1/tabs/tab-1/click", 504, "timeout", {},
                            io.BytesIO(b'{"error":{"message":"do not disclose"}}'))
        api.browser_http = Mock()
        api.browser_http.open.side_effect = failure
        with self.assertRaisesRegex(ValueError, "may have taken effect") as raised:
            api.kweo("/tabs/tab-1/click", {"id": "id:1"})
        self.assertNotIn("do not disclose", str(raised.exception))
        api.browser_http.open.assert_called_once()
        request = api.browser_http.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:7333/v1/tabs/tab-1/click")
        self.assertEqual(request.headers["Authorization"], "Bearer fake-key")
        handler = next(handler for handler in Kweo("fake-key").browser_http.handlers
                       if isinstance(handler, NoKweoRedirects))
        self.assertIsNone(handler.redirect_request(request, None, 302, "", {}, "https://elsewhere.example/"))


class WorkflowTest(unittest.TestCase):
    def run_cli(self, arguments, api_responses, approve=None):
        approve = approve or Mock(return_value=True)
        output, errors = io.StringIO(), io.StringIO()
        with patch.dict("os.environ", {"KWEO_API_KEY": "fake-key"}), patch.object(
            Kweo, "kweo", side_effect=api_responses
        ) as api, redirect_stdout(output), redirect_stderr(errors):
            status = browser_cli(arguments, approve=approve)
        return status, output.getvalue(), errors.getvalue(), api

    def test_import_validates_and_deploys_the_same_document_once(self):
        yaml = 'name: Status check\nschedule: "0 9 * * 1-5"\nsteps: []\n'
        consent = Mock(return_value=True)
        with tempfile.TemporaryDirectory() as work:
            file = Path(work) / "status.yaml"
            file.write_text(yaml, encoding="utf-8")
            status, output, _, api = self.run_cli(["workflow", "import", str(file)], [
                {"kweo": "5.5.6", "permissions": ["workflows"]}, {"ok": True},
                {"workflow": {"id": "w", "name": "Status check"}, "created": True},
            ], consent)
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output)["schedule_owner"], "Kweo")
        self.assertEqual(api.call_args_list, [
            call("/status"), call("/workflows/validate", {"yaml": yaml}),
            call("/workflows", {"yaml": yaml, "upsert": True}),
        ])
        self.assertTrue(consent.call_args.args[1]["may_activate_kweo_schedules_or_triggers"])

    def test_unsupported_and_unscoped_workflow_routes_are_not_attempted(self):
        for probe, error in [
            ({"kweo": "5.0.1"}, "5.1 or later"),
            ({"kweo": "5.5.6", "permissions": ["browse"]}, "lacks the workflows permission"),
        ]:
            with self.subTest(probe=probe):
                status, _, stderr, api = self.run_cli(["workflow", "list"], [probe])
                self.assertEqual(status, 1)
                self.assertIn(error, stderr)
                api.assert_called_once_with("/status")

    def test_workflow_run_status_and_cancel_use_documented_routes(self):
        for cli, route, rest, result in [
            (["run", "Price check", "--params", '{"q":2}'], "/workflows/Price%20check/run",
             ({"params": {"q": 2}},), "running"),
            (["status", "run-1"], "/workflow-runs/run-1", (), "waiting"),
            (["cancel", "run-1"], "/workflow-runs/run-1/stop", ({},), "stopped"),
        ]:
            with self.subTest(cli=cli):
                status, output, _, api = self.run_cli(["workflow", *cli], [
                    {"kweo": "5.5.6"}, {"run": {"id": "run-1", "status": result, "waiting_for": "human"}},
                ])
                self.assertEqual(status, 0)
                self.assertEqual(json.loads(output)["run"]["status"], result)
                self.assertEqual(api.call_args, call(route, *rest))

    def test_invalid_or_unapproved_import_is_not_deployed(self):
        with tempfile.TemporaryDirectory() as work:
            file = Path(work) / "flow.yml"
            file.write_text("name: a", encoding="utf-8")
            for validation, consent in [
                ({"ok": False}, Mock(return_value=True)),
                ({"ok": True}, Mock(side_effect=[True, False])),
            ]:
                with self.subTest(validation=validation):
                    status, _, _, api = self.run_cli(["workflow", "import", str(file)], [
                        {"kweo": "5.5.6"}, validation,
                    ], consent)
                    self.assertNotEqual(status, 0)
                    self.assertEqual(api.call_args_list, [
                        call("/status"), call("/workflows/validate", {"yaml": "name: a"}),
                    ])

    def test_workflow_export_writes_yml_without_overwriting(self):
        with tempfile.TemporaryDirectory() as work:
            file = Path(work) / "flow.yml"
            cli = ["workflow", "export", "a", "--output", str(file)]
            status, _, _, api = self.run_cli(cli, [{"kweo": "5.5.6"}, "name: a\n"])
            self.assertEqual(status, 0)
            self.assertEqual(file.read_bytes(), b"name: a\n")
            self.assertEqual(api.call_args, call("/workflows/a?format=yaml", yaml=True))
            status, _, _, _ = self.run_cli(cli, [{"kweo": "5.5.6"}, "name: b\n"])
            self.assertEqual(status, 1)
            self.assertEqual(file.read_bytes(), b"name: a\n")

    def test_agent_start_is_user_approved_and_reports_run_id(self):
        cli = ["agent", "Summarize public notices", "--url", URL]
        status, _, _, api = self.run_cli(cli, [], Mock(return_value=False))
        self.assertEqual(status, 1)
        api.assert_not_called()
        approval = Mock(return_value=True)
        status, output, _, api = self.run_cli(cli, [{"run": {"status": "running", "id": "agent-1"}}], approval)
        self.assertEqual(status, 0)
        self.assertTrue(approval.call_args.args[1]["kweo_agent_can_read_and_act"])
        self.assertEqual(json.loads(output)["run"]["id"], "agent-1")
        self.assertEqual(json.loads(output)["usage_reported"], False)
        goal = approval.call_args.args[1]["goal"]
        self.assertIn("Pause for the user at login, CAPTCHA", goal)
        api.assert_called_once_with("/agent/runs", {"goal": goal, "url": URL})

    def test_agent_resume_and_workflow_recent_runs_use_documented_ids(self):
        status, stdout, stderr, api = self.run_cli(["agent-resume", "old-run"], [
            {"run": {"id": "new-run", "status": "running"}},
        ])
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["run"]["id"], "new-run")
        api.assert_called_once_with("/agent/runs", {"resume_from": "old-run"})
        status, stdout, stderr, api = self.run_cli(["workflow", "runs", "workflow-id"], [
            {"kweo": "5.5.6"}, {"runs": [{"id": "old-run", "status": "done", "outputs": {"private": "body"}}]},
        ])
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["runs"], [{"id": "old-run", "status": "done"}])
        self.assertEqual(api.call_args, call("/workflows/workflow-id/runs"))


class OnboardingTest(unittest.TestCase):
    def setUp(self):
        self.app = InstalledKweo(Path("/Applications/kweo.app"), "5.5.6", ("mock-kweo-launch",))
        self.discover = self.start_mock("quark.browser.find_local_kweo", return_value=None)
        self.launch = self.start_mock("quark.browser.launch_local_kweo")
        self.open_system = self.start_mock("quark.browser.open_local_desktop_url")
        self.api = self.start_mock("quark.browser.Kweo.kweo")
        self.approve = Mock(return_value=True)
        self.choose = Mock()

    def start_mock(self, target, **kwargs):
        mocked = patch(target, **kwargs)
        self.addCleanup(mocked.stop)
        return mocked.start()

    def test_no_key_discovery_does_not_probe_or_read_browser_data(self):
        capability = Capabilities(None, None, None, browser_onboarding=True, browser_choose=self.choose)
        self.assertEqual({schema["function"]["name"] for schema in capability.schemas},
                         {"browser_status", "browser_open"})
        with patch("quark.capabilities.find_local_kweo", return_value=self.app):
            status = capability.execute(Path.cwd(), "browser_status", {}, self.approve)
        self.assertEqual(status["availability"], "key_required")
        self.assertTrue(status["installed_at_known_path"])
        self.api.assert_not_called()
        self.launch.assert_not_called()
        self.choose.assert_not_called()
        self.approve.assert_not_called()

    def test_connect_status_exposes_permissions_without_provider_private_metadata(self):
        self.api.return_value = {"kweo": "5.0.1", "permissions": ["browse", "agent"], "profile": "private-profile",
                                 "key": "do not disclose"}
        result = Browser("configured").connection_status(None)
        self.assertEqual(result["features"], {
            "browse": "allowed_by_key", "act": "permission_required", "agent": "allowed_by_key",
            "workflows": "unsupported_version",
        })
        self.assertNotIn("profile", result)
        self.assertNotIn("key", result)
        self.api.assert_called_once_with("/status")

    def test_resolves_configured_browser_and_opens_once(self):
        self.api.side_effect = [{"kweo": "5.5.6", "permissions": ["browse"]}, TAB]
        result = Browser("configured").resolve(self.approve, self.choose, url=URL, purpose="open")
        self.assertEqual(result["tab"], "tab-1")
        self.assertEqual(self.api.call_args_list, [
            call("/status"), call("/tabs", {"url": URL, "foreground": True, "wait": False}),
        ])
        self.choose.assert_not_called()
        self.open_system.assert_not_called()

    def test_user_authorized_launch_waits_for_api_then_continues_original_request(self):
        self.discover.return_value = self.app
        self.choose.return_value = "launch"
        self.api.side_effect = [
            KweoError("unavailable", "not_listening"), KweoError("unavailable", "not_listening"),
            {"kweo": "5.5.6", "permissions": ["browse"]}, TAB,
        ]
        with patch("quark.browser.time.sleep") as sleep:
            result = Browser("configured").resolve(self.approve, self.choose, url=URL)
        self.assertEqual(result["tab"], "tab-1")
        self.launch.assert_called_once_with(self.app)
        self.choose.assert_called_once()
        sleep.assert_called_once()
        self.assertEqual(self.api.call_args_list, [
            call("/status"), call("/status"), call("/status"),
            call("/tabs", {"url": URL, "foreground": True, "wait": False}),
        ])
        self.open_system.assert_not_called()

    def test_official_setup_choice_launches_only_the_official_page(self):
        self.choose.return_value = "setup"
        result = Browser(None).resolve(self.approve, self.choose, url=URL, purpose="open")
        self.open_system.assert_called_once_with(SETUP_URL)
        self.assertEqual(result["pending_url"], URL)
        self.launch.assert_not_called()
        self.api.assert_not_called()
        self.assertIn("manual setup", result["status"])

    def test_fallback_is_only_for_explicit_open_not_for_reading_or_acting(self):
        self.choose.return_value = "system"
        result = Browser(None).resolve(self.approve, self.choose, url=URL, purpose="browse")
        self.assertNotIn("system", self.choose.call_args.args[0]["choices"])
        self.assertEqual(result["status"], "setup_required")
        self.open_system.assert_not_called()
        with self.assertRaisesRegex(ValueError, "only be used"):
            Browser(None).resolve(self.approve, self.choose, url=URL, purpose="browse", provider="system")
        result = Browser(None).resolve(self.approve, self.choose, url=URL, purpose="open")
        self.open_system.assert_called_once_with(URL)
        self.assertTrue(result["one_off"])
        self.assertNotIn("tab", result)
        self.api.assert_not_called()

    def test_cli_explicit_provider_is_approved_without_a_key_or_kweo_probe(self):
        with patch.dict("os.environ", {}, clear=True), redirect_stdout(io.StringIO()) as output:
            code = browser_cli(["open", URL, "--provider", "system"], approve=self.approve, choose=self.choose)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["provider"], "system")
        self.approve.assert_called_once_with("browser_open_system", {
            "provider": "system", "host": "local desktop", "url": URL, "opens_url_only": True,
        })
        self.discover.assert_not_called()
        self.api.assert_not_called()
        self.choose.assert_not_called()

    def test_cancellation_takes_no_desktop_action(self):
        self.discover.return_value = self.app
        self.choose.return_value = "cancel"
        browser = Browser(None)
        self.assertEqual(browser.resolve(self.approve, self.choose, url=URL)["status"], "cancelled")
        browser.resolve(self.approve, self.choose, url=URL)
        self.choose.assert_called_once()
        self.launch.assert_not_called()
        self.open_system.assert_not_called()

    def test_no_onboarding_retry_or_fallback_after_uncertain_tab_creation(self):
        self.api.side_effect = [{"kweo": "5.5.6"}, KweoError("operation may have taken effect", "timeout")]
        with self.assertRaisesRegex(ValueError, "may have taken effect"):
            Browser("configured").resolve(self.approve, self.choose, url=URL, purpose="open")
        self.assertEqual(self.api.call_count, 2)
        self.launch.assert_not_called()
        self.open_system.assert_not_called()
        self.choose.assert_not_called()


class DiscoveryAndEventsTest(unittest.TestCase):
    def test_macos_discovery_checks_app_bundle_identity_without_launching(self):
        with tempfile.TemporaryDirectory() as work:
            home = Path(work)
            app = home / "Applications" / "kweo.app"
            info = app / "Contents" / "Info.plist"
            info.parent.mkdir(parents=True)
            with patch("quark.browser.sys.platform", "darwin"), patch.object(Path, "home", return_value=home), patch.object(
                Path, "is_dir", autospec=True, side_effect=lambda path: path == app
            ):
                info.write_bytes(plistlib.dumps({"CFBundleIdentifier": "another.app"}))
                self.assertIsNone(find_local_kweo())
                info.write_bytes(plistlib.dumps({"CFBundleIdentifier": "ai.kweo.browser",
                                                 "CFBundleShortVersionString": "5.5.6"}))
                result = find_local_kweo()
                self.assertEqual(result.path, app)
                self.assertEqual(result.version, "5.5.6")
                self.assertEqual(result.command, ("/usr/bin/open", "-g", "-a", str(app)))

    def test_stream_uses_local_bearer_and_parses_multiline_frames_and_heartbeats(self):
        kweo = Kweo("mock-key")
        response = io.BytesIO(
            b': heartbeat\r\n\r\nevent: step.done\r\ndata: {"type": "step.done",\r\ndata: "step": {}}\r\n\r\n'
            b'data: {"type": "run.end", "run": {"id": "test", "status": "done"}}\n\n'
        )
        response.headers = Message()
        response.headers["Content-Type"] = "text/event-stream; charset=utf-8"
        with patch.object(kweo.browser_http, "open", return_value=response) as opener:
            events = list(kweo.run_events("/workflow-runs/test/events", timeout=22))
        self.assertEqual(events[0], ("step.done", {"type": "step.done", "step": {}}))
        self.assertEqual(events[1][1]["run"]["status"], "done")
        request = opener.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:7333/v1/workflow-runs/test/events")
        self.assertEqual(request.get_header("Accept"), "text/event-stream")
        self.assertEqual(request.get_header("Authorization"), "Bearer mock-key")
        self.assertEqual(opener.call_args.kwargs["timeout"], 22)
        self.assertTrue(response.closed)

    def run_follow(self, cli, events, approve=None):
        def stream(*args, **kwargs):
            yield from events
        output, errors = io.StringIO(), io.StringIO()
        with patch.dict("os.environ", {"KWEO_API_KEY": "mock-key"}), patch.object(
            Kweo, "kweo", return_value={"kweo": "5.5.6"}
        ), patch.object(Kweo, "run_events", side_effect=stream) as source, redirect_stdout(output), redirect_stderr(errors):
            code = browser_cli(cli, approve=approve or Mock(return_value=True))
        return code, output.getvalue(), errors.getvalue(), source

    def test_follow_surfaces_waiting_and_completion_for_both_runs(self):
        for cli, path in [(["agent-follow", "run-1"], "/agent/runs/run-1/events"),
                          (["workflow", "follow", "run-1"], "/workflow-runs/run-1/events")]:
            with self.subTest(cli=cli):
                result, output, stderr, source = self.run_follow(cli, [
                    ("message", {"type": "run.waiting", "run": {"id": "run-1", "waiting_for": "manual login"}}),
                    ("message", {"type": "end", "run": {"id": "run-1", "status": "done"}}),
                ])
                self.assertEqual(result, 0, stderr)
                waiting, end = map(json.loads, output.splitlines())
                self.assertEqual(waiting["data"]["run"]["waiting_for"], "manual login")
                self.assertEqual(end["data"]["run"]["status"], "done")
                source.assert_called_once_with(path, timeout=60)

    def test_follow_denial_and_premature_eof_do_not_resume_or_cancel_the_run(self):
        result, output, stderr, source = self.run_follow(["agent-follow", "run-1"], [],
                                                         approve=Mock(return_value=False))
        self.assertEqual(result, 1)
        self.assertFalse(output)
        self.assertIn("not authorized", stderr)
        source.assert_not_called()
        result, _, stderr, source = self.run_follow(["agent-follow", "run-1"], [])
        self.assertEqual(result, 1)
        self.assertIn("closed before completion", stderr)
        source.assert_called_once()


if __name__ == "__main__":
    unittest.main()
