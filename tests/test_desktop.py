import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from quark.desktop import (
    Application, Control, DesktopCapabilities, Observation, Screenshot, ScreenshotScope, Window, desktop_cli,
)
from quark.desktop_macos import MacDesktop


BUNDLE = "org.example.QuarkFixture"
APP = Application(BUNDLE, 123, 456)
WINDOW = Window("window-identity", "Fixture document")
BUTTON = Control("button-identity", "AXButton", "Preview", True)
FIELD = Control("field-identity", "AXTextField", "Title", False, True)
SCOPE = ScreenshotScope(21, (500, 200, 800, 600), 800, 600, ((BUTTON, (510, 210, 80, 20)),))
PNG = b"\x89PNG\r\n\x1a\nfixture"


def fixture_backend():
    backend = Mock(spec=MacDesktop)
    backend.status.return_value = {"status": "ready", "accessibility_trusted": True}
    backend.windows.return_value = (APP, (WINDOW,))
    backend.controls.return_value = Observation((BUTTON,), True)
    backend.screenshot.return_value = Screenshot(SCOPE, PNG)
    backend.hit_test.return_value = BUTTON
    return backend


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.backend = fixture_backend()
        self.now = 100
        self.desktop = DesktopCapabilities([BUNDLE], backend=self.backend, clock=lambda: self.now)
        self.approve = Mock(return_value=True)

    def call(self, name, **arguments):
        return self.desktop.execute(Path("."), f"desktop_{name}", arguments, self.approve)

    def observe(self):
        window = self.call("windows", bundle=BUNDLE)["windows"][0]["window"]
        return window, self.call("controls", window=window)

    def test_tool_schemas_and_validation(self):
        self.assertEqual(DesktopCapabilities().schemas, [])
        self.assertEqual(
            [row["function"]["name"] for row in self.desktop.schemas],
            ["desktop_status", "desktop_windows", "desktop_controls", "desktop_focus", "desktop_press",
             "desktop_type", "desktop_screenshot", "desktop_target", "desktop_click"],
        )
        for name, arguments in (
            ("press", {"target": "invented", "script": "arbitrary"}),
            ("controls", {"window": []}),
            ("windows", {"bundle": "org.example.Other"}),
            ("windows", {"bundle": "com.apple.Terminal"}),
            ("click", {"x": 23, "y": 19}),
            ("target", {"screenshot": "invented", "x": True, "y": 19}),
            ("type", {"target": "invented", "text": "\t", "submit": True}),
        ):
            with self.subTest(name=name, arguments=arguments), self.assertRaises(ValueError):
                self.call(name, **arguments)
        for forbidden in ("com.apple.loginwindow", "com.apple.systempreferences", "com.1password.1password"):
            with self.subTest(forbidden=forbidden), self.assertRaises(ValueError):
                DesktopCapabilities([forbidden])
        self.approve.assert_not_called()
        self.backend.windows.assert_not_called()

    def test_os_permission_and_locked_session_are_reported_without_app_access(self):
        for status in ("accessibility_permission_required", "desktop_session_unavailable"):
            with self.subTest(status=status):
                self.backend.status.return_value = {"status": status}
                self.assertEqual(self.call("status")["status"], status)
                with self.assertRaises(ValueError):
                    self.call("windows", bundle=BUNDLE)
        self.backend.windows.assert_not_called()
        self.approve.assert_not_called()

    def test_observe_press_requires_separate_exact_approval_and_is_one_use(self):
        _, observed = self.observe()
        self.assertTrue(observed["labels_untrusted"])
        target = observed["controls"][0]["target"]
        self.assertEqual(self.call("press", target=target)["status"], "press_accepted")
        self.approve.assert_called_with("desktop_press", {
            "host": "local", "bundle": BUNDLE, "window_label": WINDOW.label,
            "role": BUTTON.role, "control_label": BUTTON.label, "brings_window_to_front": True,
        })
        self.backend.focus.assert_called_once_with(APP, WINDOW)
        self.backend.press.assert_called_once_with(APP, WINDOW, BUTTON)
        with self.assertRaisesRegex(ValueError, "fresh"):
            self.call("press", target=target)

    def test_denied_approvals_do_not_invoke_the_operation(self):
        self.approve.return_value = False
        with self.assertRaisesRegex(ValueError, "not authorized"):
            self.call("windows", bundle=BUNDLE)
        self.backend.windows.assert_not_called()
        self.approve.return_value = True
        window = self.call("windows", bundle=BUNDLE)["windows"][0]["window"]
        self.approve.return_value = False
        with self.assertRaisesRegex(ValueError, "not authorized"):
            self.call("controls", window=window)
        self.backend.controls.assert_not_called()
        self.approve.return_value = True
        target = self.call("controls", window=window)["controls"][0]["target"]
        self.approve.return_value = False
        with self.assertRaisesRegex(ValueError, "not authorized"):
            self.call("press", target=target)
        self.backend.press.assert_not_called()
        self.backend.focus.assert_not_called()

    def test_focus_failure_leaves_the_control_unpressed(self):
        _, observed = self.observe()
        self.backend.focus.side_effect = ValueError("Focus denied.")
        with self.assertRaisesRegex(ValueError, "Focus denied"):
            self.call("press", target=observed["controls"][0]["target"])
        self.backend.press.assert_not_called()

    def test_explicit_focus_invalidates_the_previous_control_handles(self):
        window, observed = self.observe()
        self.assertEqual(self.call("focus", window=window)["status"], "window_focused")
        self.backend.focus.assert_called_once_with(APP, WINDOW)
        self.assertEqual(self.approve.call_args.args[0], "desktop_focus")
        with self.assertRaisesRegex(ValueError, "fresh action target"):
            self.call("press", target=observed["controls"][0]["target"])

    def test_expired_windows_targets_and_targets_expiring_during_approval(self):
        window, observed = self.observe()
        target = observed["controls"][0]["target"]

        def expire(*_):
            self.now += 60
            return True

        self.approve.side_effect = expire
        with self.assertRaisesRegex(ValueError, "expired"):
            self.call("press", target=target)
        self.backend.press.assert_not_called()
        with self.assertRaisesRegex(ValueError, "fresh window"):
            self.call("controls", window=window)

    def test_new_window_or_control_observation_invalidates_old_targets(self):
        window, first = self.observe()
        old = first["controls"][0]["target"]
        current = self.call("controls", window=window)["controls"][0]["target"]
        self.assertNotEqual(old, current)
        self.call("windows", bundle=BUNDLE)
        with self.assertRaisesRegex(ValueError, "fresh action target"):
            self.call("press", target=current)
        with self.assertRaisesRegex(ValueError, "fresh window"):
            self.call("controls", window=window)

    def test_observation_hides_sensitive_labels_and_has_no_targets_for_ambiguous_or_restricted_controls(self):
        self.backend.windows.return_value = (APP, (WINDOW, Window(2, "Password manager")))
        self.backend.controls.return_value = Observation((
            BUTTON,
            Control(3, "AXButton", "PREVIEW", True),
            Control(4, "AXButton", "Password", True),
            Control(5, "AXTextField", "Fixture text", True),
            Control(6, "AXButton", "Export", True),
            Control(7, "AXButton", "Back", False),
            Control(8, "AXButton", "\x1bEscape", True),
            Control(9, "AXCheckBox", "Show line numbers", True),
        ), True)
        result = self.call("windows", bundle=BUNDLE)
        self.assertEqual([row["label"] for row in result["windows"]], [WINDOW.label])
        observed = self.call("controls", window=result["windows"][0]["window"])["controls"]
        self.assertEqual([row["label"] for row in observed], ["Preview", "PREVIEW", "Export", "Back",
                                                               "Show line numbers"])
        self.assertEqual([row["label"] for row in observed if "target" in row], ["Show line numbers"])
        self.backend.controls.return_value = Observation((BUTTON,), False)
        _, incomplete = self.observe()
        self.assertNotIn("target", incomplete["controls"][0])

    def test_cli_observes_fresh_window_before_pressing_exact_label(self):
        with patch("quark.desktop._default_backend", return_value=self.backend), redirect_stdout(io.StringIO()) as out:
            result = desktop_cli(["press", BUNDLE, "--window", "1", "--label", BUTTON.label], approve=self.approve)
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "press_accepted")
        self.assertEqual([call.args[0] for call in self.approve.call_args_list],
                         ["desktop_windows", "desktop_controls", "desktop_press"])
        self.backend.press.reset_mock()
        with patch("quark.desktop._default_backend", return_value=self.backend), redirect_stderr(io.StringIO()):
            result = desktop_cli(["press", BUNDLE, "--window", "1", "--label", "Unknown"], approve=self.approve)
        self.assertEqual(result, 1)
        self.backend.press.assert_not_called()

    def test_text_entry_is_one_use_and_approves_exact_replacement(self):
        self.backend.controls.return_value = Observation((BUTTON, FIELD), True)
        _, observed = self.observe()
        target = next(row["text_target"] for row in observed["controls"] if row["label"] == FIELD.label)
        payload = "New title 🙂"
        self.assertEqual(self.call("type", target=target, text=payload)["status"], "text_accepted")
        self.approve.assert_called_with("desktop_type", {
            "host": "local", "bundle": BUNDLE, "window_label": WINDOW.label,
            "role": FIELD.role, "control_label": FIELD.label, "text": payload,
            "replaces_entire_value": True, "brings_window_to_front": True, "submits": False,
        })
        self.assertEqual(self.backend.type_text.call_args.args[:4], (APP, WINDOW, FIELD, payload))
        self.backend.press.assert_not_called()
        with self.assertRaisesRegex(ValueError, "fresh text target"):
            self.call("type", target=target, text=payload)

    def test_type_refuses_sensitive_content_and_invalid_or_expired_targets(self):
        self.backend.controls.return_value = Observation((
            FIELD, Control("secret", FIELD.role, "API key", False, True),
            Control("email", FIELD.role, "Email address", False, True),
        ), True)
        for text in ("\x00", "two\nlines", "X" * 4097):
            _, observed = self.observe()
            self.assertEqual([row["label"] for row in observed["controls"] if "text_target" in row], ["Title"])
            with self.assertRaisesRegex(ValueError, "printable"):
                self.call("type", target=observed["controls"][0]["text_target"], text=text)
        _, observed = self.observe()
        self.now += 46
        with self.assertRaisesRegex(ValueError, "fresh text target"):
            self.call("type", target=observed["controls"][0]["text_target"], text="Title")
        self.backend.type_text.assert_not_called()
        self.backend.focus.assert_not_called()

    def test_browser_cannot_issue_text_handles_or_capture_pixels(self):
        browser = Application("com.google.Chrome", 42, 2)
        self.backend.windows.return_value = browser, (WINDOW,)
        self.backend.controls.return_value = Observation((BUTTON, FIELD), True)
        desktop = DesktopCapabilities([browser.bundle], backend=self.backend)
        window = desktop.windows(browser.bundle, self.approve)["windows"][0]["window"]
        observed = desktop.controls(window, self.approve)
        self.assertEqual([row["label"] for row in observed["controls"]], [BUTTON.label])
        with self.assertRaisesRegex(ValueError, "outside the screenshot scope"):
            desktop.screenshot(window, self.approve)
        self.backend.screenshot.assert_not_called()

    def test_capture_and_model_transmission_are_separate_approvals(self):
        window = self.call("windows", bundle=BUNDLE)["windows"][0]["window"]
        self.approve.side_effect = lambda name, args: name != "desktop_screenshot"
        with self.assertRaisesRegex(ValueError, "not authorized"):
            self.call("screenshot", window=window)
        self.backend.focus.assert_not_called()
        self.backend.screenshot.assert_not_called()
        self.approve.side_effect = lambda name, args: name != "desktop_screenshot_transmit"
        denied = self.call("screenshot", window=window)
        self.backend.screenshot.assert_called_once_with(APP, WINDOW)
        self.assertEqual(denied["status"], "transmission_not_authorized")
        self.assertNotIn("image_data_url", denied)
        self.assertNotIn("screenshot", denied)
        self.approve.side_effect = None
        allowed = self.call("screenshot", window=window)
        self.assertTrue(allowed["image_data_url"].startswith("data:image/png;base64,"))
        self.assertEqual((allowed["window"], allowed["width"], allowed["height"]), (window, 800, 600))
        self.assertTrue(self.approve.call_args.args[1]["sends_to_model"])

    def test_screenshot_selection_is_bounded_and_click_is_independently_approved(self):
        window = self.call("windows", bundle=BUNDLE)["windows"][0]["window"]
        screenshot = self.call("screenshot", window=window)["screenshot"]
        with self.assertRaisesRegex(ValueError, "inside the screenshot"):
            self.call("target", screenshot=screenshot, x=800, y=0)
        self.backend.hit_test.assert_not_called()
        screenshot = self.call("screenshot", window=window)["screenshot"]
        selected = self.call("target", screenshot=screenshot, x=25, y=15)
        self.backend.hit_test.assert_called_once_with(APP, WINDOW, SCOPE, 25, 15)
        self.backend.click.assert_not_called()
        self.assertEqual(selected["screenshot"], screenshot)
        self.assertEqual(self.call("click", target=selected["target"])["status"], "click_accepted")
        self.approve.assert_called_with("desktop_click", {
            "host": "local", "bundle": BUNDLE, "window_label": WINDOW.label,
            "role": BUTTON.role, "control_label": BUTTON.label, "screenshot": screenshot,
            "x": 25, "y": 15, "brings_window_to_front": True,
        })
        self.backend.click.assert_called_once()
        self.backend.press.assert_not_called()
        with self.assertRaisesRegex(ValueError, "fresh screenshot target"):
            self.call("click", target=selected["target"])

    def test_screenshot_target_rejects_changed_controls_and_denied_or_expired_clicks(self):
        window = self.call("windows", bundle=BUNDLE)["windows"][0]["window"]
        screenshot = self.call("screenshot", window=window)["screenshot"]
        self.backend.hit_test.return_value = Control("other", BUTTON.role, BUTTON.label, True)
        with self.assertRaisesRegex(ValueError, "safe native control"):
            self.call("target", screenshot=screenshot, x=25, y=15)
        self.backend.hit_test.return_value = BUTTON
        for reason in ("denied", "expired"):
            screenshot = self.call("screenshot", window=window)["screenshot"]
            selected = self.call("target", screenshot=screenshot, x=25, y=15)

            def approve(*_):
                if reason == "expired":
                    self.now += 46
                return reason != "denied"

            self.approve.side_effect = approve
            with self.assertRaisesRegex(ValueError, "not authorized|expired"):
                self.call("click", target=selected["target"])
            self.approve.side_effect = None
        self.backend.click.assert_not_called()

    def test_cli_screenshot_saves_only_local_file(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "window.png"
            with patch("quark.desktop._default_backend", return_value=self.backend), redirect_stdout(io.StringIO()):
                result = desktop_cli(["screenshot", BUNDLE, "--window", "1", "--output", str(out)],
                                     approve=self.approve)
            self.assertEqual(result, 0)
            self.assertEqual(out.read_bytes(), PNG)
            self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        self.assertEqual([call.args[0] for call in self.approve.call_args_list],
                         ["desktop_windows", "desktop_screenshot"])


class NativeDesktopTests(unittest.TestCase):
    def test_console_session_uses_macos_login_flag_and_rejects_lock(self):
        from contextlib import nullcontext

        backend = MacDesktop.__new__(MacDesktop)
        backend.session = Mock(return_value="session")
        backend._owned = nullcontext
        flags = {"kCGSSessionOnConsoleKey": True, "kCGSessionLoginDoneKey": True}
        backend._session_flag = lambda session, key: flags.get(key)
        self.assertTrue(backend._desktop_available())
        flags["CGSSessionScreenIsLocked"] = True
        self.assertFalse(backend._desktop_available())
        flags["CGSSessionScreenIsLocked"] = False
        flags["kCGSessionLoginDoneKey"] = False
        self.assertFalse(backend._desktop_available())

    def test_native_permission_status_does_not_check_desktop_without_trust(self):
        backend = MacDesktop.__new__(MacDesktop)
        backend.trusted = Mock(return_value=False)
        backend._desktop_available = Mock(return_value=False)
        self.assertEqual(backend.status()["status"], "accessibility_permission_required")
        backend._desktop_available.assert_not_called()
        backend.trusted.return_value = True
        self.assertEqual(backend.status()["status"], "desktop_session_unavailable")

    def test_native_backend_revalidates_identity_label_role_and_availability(self):
        backend = MacDesktop.__new__(MacDesktop)
        backend.controls = Mock()
        backend.perform = Mock()
        for result in (
            Observation((Control("new-identity", BUTTON.role, BUTTON.label, True),), True),
            Observation((Control(BUTTON.reference, BUTTON.role, "Changed", True),), True),
            Observation((Control(BUTTON.reference, "AXCheckBox", BUTTON.label, True),), True),
            Observation((Control(BUTTON.reference, BUTTON.role, BUTTON.label, False),), True),
            Observation((BUTTON,), False),
            Observation((BUTTON, Control("duplicate", BUTTON.role, "PREVIEW", True)), True),
        ):
            backend.controls.return_value = result
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, "changed"):
                backend.press(APP, WINDOW, BUTTON)
        backend.perform.assert_not_called()

    def test_native_observation_avoids_web_and_password_subtrees(self):
        backend = MacDesktop.__new__(MacDesktop)
        backend._windows = Mock(return_value=((WINDOW,), False))
        backend._check_pid = Mock()
        roles = {
            WINDOW.reference: ("AXWindow", "AXStandardWindow"),
            "web": ("AXWebArea", ""),
            "secure": ("AXTextField", "AXSecureTextField"),
        }

        def text(element, name):
            return {"AXRole": roles[element][0], "AXSubrole": roles[element][1],
                    "AXTitle": "", "AXDescription": ""}[name]

        backend._text = Mock(side_effect=text)
        backend._elements = Mock(return_value=("web", "secure"))
        self.assertEqual(backend.controls(APP, WINDOW), Observation((), False))
        backend._elements.assert_called_once()
        self.assertNotIn(("secure", "AXTitle"), [call.args for call in backend._text.call_args_list])

    @unittest.skipUnless(sys.platform == "darwin", "native symbols require macOS")
    def test_native_symbols_and_core_foundation_conversion_without_desktop_access(self):
        backend = MacDesktop()
        with backend._constant("AXPress") as value:
            self.assertEqual(backend.get_type(value), backend.string_type())
            self.assertEqual(backend.string_length(value), 7)


if __name__ == "__main__":
    unittest.main()
