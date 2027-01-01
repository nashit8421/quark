import io
import os
import stat
import unittest
import zlib
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

from quark.desktop import DesktopCapabilities, desktop_cli
from quark.desktop_kwin_capture import Surface
from quark.desktop_linux import LinuxDesktop, _ACTIONS, _BLOCKED_ROLES, _CONTAINERS, _EDITS, _LEAVES, _WINDOW_ROLES
from quark.desktop_linux_session import BusError, LinuxSession
from quark.desktop_x11_capture import png_rgb


BUNDLE = "org.example.Editor"
PREFIX = "org.a11y.atspi."
PATH = "/org/a11y/atspi/accessible/"
REGISTRY = (PREFIX + "Registry", PATH + "root")
APP = (":1.24", PATH + "root")
WINDOW = (APP[0], PATH + "window")
BUTTON = (APP[0], PATH + "button")
FIELD = (APP[0], PATH + "field")
NORMAL_STATES = {"SHOWING", "VISIBLE", "SENSITIVE"}


def node(role, name, parent=None, *, states=(), children=(), interfaces=()):
    return SimpleNamespace(role=role, name=name, parent=parent, states=NORMAL_STATES | set(states),
                           children=list(children), interfaces=[PREFIX + item for item in interfaces],
                           description="", attributes={}, actions=["click"])


class AccessibilityFixture:
    roles = SimpleNamespace(**{role: index for index, role in enumerate(sorted(
        _WINDOW_ROLES | _BLOCKED_ROLES | _CONTAINERS | _LEAVES | _ACTIONS.keys() | _EDITS | {"APPLICATION"}
    ), 1)})
    states = SimpleNamespace(**{state: index for index, state in enumerate(
        ("ACTIVE", "DEFUNCT", "EDITABLE", "ENABLED", "ICONIFIED", "MODAL", "MULTI_LINE", "SENSITIVE",
         "SHOWING", "VISIBLE"), 28
    )})

    def __init__(self):
        self.nodes = {
            REGISTRY: node("APPLICATION", "", children=[APP]),
            APP: node("APPLICATION", "", REGISTRY, children=[WINDOW]),
            WINDOW: node("FRAME", "Example document", APP, children=[BUTTON, FIELD]),
            BUTTON: node("PUSH_BUTTON", "Preview", WINDOW, interfaces=["Action"]),
            FIELD: node("ENTRY", "Title", WINDOW, states=["EDITABLE"], interfaces=["EditableText"]),
        }
        self.pid = 123
        self.actions = []
        self.observed_names = []
        self.verified_session = Mock(return_value="session")
        self.connect_accessibility = Mock(return_value="a11y")

    def property(self, bus, ref, interface, name, signature):
        element = self.nodes[ref]
        if name == "Name":
            self.observed_names.append(ref)
        return {"ChildCount": len(element.children), "ToolkitName": "GTK", "Name": element.name,
                "Description": element.description, "Parent": element.parent, "NActions": len(element.actions)}[name]

    def call(self, bus, ref, interface, method, reply, signature="", args=()):
        if method == "GetConnectionUnixProcessID":
            return self.pid,
        element = self.nodes[ref]
        if method == "GetRole":
            return getattr(self.roles, element.role, 0),
        if method == "GetChildAtIndex":
            return element.children[args[0]],
        if method == "GetState":
            states = sum(1 << getattr(self.states, name) for name in element.states)
            return [states & 0xffffffff, states >> 32],
        if method == "GetInterfaces":
            return element.interfaces,
        if method == "GetName":
            return element.actions[args[0]],
        if method == "GetAttributes":
            return element.attributes,
        if method in {"GrabFocus", "DoAction", "SetTextContents"}:
            self.actions.append((ref, interface, method, args))
            if method == "GrabFocus":
                element.states.add("ACTIVE")
            return True,
        raise AssertionError(f"Unexpected AT-SPI call: {method}")


class DesktopLinuxTests(unittest.TestCase):
    def setUp(self):
        self.api = AccessibilityFixture()
        self.backend = LinuxDesktop(self.api)
        self.now = 0
        executable = Path("/usr/bin/editor")
        self.backend._executable = Mock(return_value=executable)
        self.backend._process = Mock(return_value=(executable, 456))
        self.desktop = DesktopCapabilities([BUNDLE], backend=self.backend, clock=lambda: self.now)
        self.approve = Mock(return_value=True)

    def observe(self):
        window = self.desktop.windows(BUNDLE, self.approve)["windows"][0]["window"]
        return window, self.desktop.controls(window, self.approve)["controls"]

    def test_list_controls_focus_press_and_exact_native_text_replacement(self):
        window, controls = self.observe()
        self.assertEqual([row["label"] for row in controls], ["Preview", "Title"])
        self.assertEqual(self.desktop.focus(window, self.approve)["status"], "window_focused")
        self.assertEqual(self.api.actions, [(WINDOW, PREFIX + "Component", "GrabFocus", ())])
        controls = self.desktop.controls(window, self.approve)["controls"]
        self.desktop.press(controls[0]["target"], self.approve)
        controls = self.desktop.controls(window, self.approve)["controls"]
        self.desktop.type_text(controls[1]["text_target"], "Example 🙂", self.approve)
        self.assertEqual(self.api.actions[1:], [
            (BUTTON, PREFIX + "Action", "DoAction", (0,)),
            (FIELD, PREFIX + "EditableText", "SetTextContents", ("Example 🙂",)),
        ])
        self.assertEqual(self.approve.call_args.args[1]["text"], "Example 🙂")

    def test_invalid_native_target_cannot_press(self):
        for change, expected in (
            (lambda: setattr(self.api.nodes[BUTTON], "name", "Changed"), "changed"),
            (lambda: setattr(self.api.nodes[BUTTON], "parent", (":1.99", PATH + "foreign")), "outside"),
            (lambda: self.api.nodes[BUTTON].actions.append("press"), "changed"),
            (lambda: setattr(self.api, "pid", 124), "identity changed"),
        ):
            with self.subTest(expected=expected):
                self.setUp()
                self.api.nodes[WINDOW].states.add("ACTIVE")
                _, controls = self.observe()
                change()
                with self.assertRaisesRegex(ValueError, expected):
                    self.desktop.press(controls[0]["target"], self.approve)
                self.assertFalse(self.api.actions)

    def test_secure_modal_and_embedded_trees_do_not_supply_targets(self):
        self.api.nodes[FIELD].role = "PASSWORD_TEXT"
        _, controls = self.observe()
        self.assertEqual(controls, [])
        self.assertNotIn(FIELD, self.api.observed_names)
        self.api.nodes[FIELD].role = "DOCUMENT_WEB"
        _, controls = self.observe()
        self.assertEqual(controls, [{"label": "Preview", "role": "AXButton"}])
        self.api.nodes[WINDOW].states.add("MODAL")
        self.assertEqual(self.desktop.windows(BUNDLE, self.approve)["windows"], [])

    def test_locked_session_denied_approval_and_expiry_do_not_mutate(self):
        _, controls = self.observe()
        self.approve.return_value = False
        with self.assertRaisesRegex(ValueError, "not authorized"):
            self.desktop.press(controls[0]["target"], self.approve)
        self.assertFalse(self.api.actions)
        self.approve.return_value = True
        _, controls = self.observe()
        self.api.verified_session.side_effect = BusError("locked")
        with self.assertRaisesRegex(ValueError, "unlocked"):
            self.desktop.type_text(controls[1]["text_target"], "Never written", self.approve)
        self.assertFalse(self.api.actions)
        self.api.verified_session.side_effect = None
        self.api.nodes[WINDOW].states.add("ACTIVE")
        _, controls = self.observe()
        revalidate = self.backend._revalidate_control

        def expire(*args):
            index = revalidate(*args)
            self.now += 46
            return index

        self.backend._revalidate_control = expire
        with self.assertRaisesRegex(ValueError, "expired"):
            self.desktop.press(controls[0]["target"], self.approve)
        self.assertFalse(self.api.actions)

    def test_status_and_schemas_report_no_window_only_capture(self):
        self.assertFalse(self.desktop._status()["window_screenshots"])
        schemas = [item["function"]["name"] for item in self.desktop.schemas]
        self.assertEqual(schemas, ["desktop_status", "desktop_windows", "desktop_controls", "desktop_focus",
                                   "desktop_press", "desktop_type"])
        with self.assertRaisesRegex(ValueError, "local X11 compositor"):
            self.desktop.screenshot("not-observed", self.approve)
        self.approve.assert_not_called()
        with patch("quark.desktop.sys.platform", "linux"), redirect_stderr(io.StringIO()) as error:
            result = desktop_cli(["screenshot", BUNDLE, "--window", "1", "--output", "unused.png"],
                                 approve=self.approve)
        self.assertEqual(result, 1)
        self.assertIn("local X11 compositor", error.getvalue())
        self.approve.assert_not_called()

    def test_x11_screenshot_requires_two_approvals_and_revalidates_native_target(self):
        bounds = (20, 40, 80, 60)
        self.backend._bounds = Mock(side_effect={WINDOW: bounds, BUTTON: (30, 53, 20, 20)}.__getitem__)
        bitmap = png_rgb(1, 1, b"\x56\x34\x12\x00")
        capture = Mock(side_effect=lambda pid, actual, identify=False: (47, b"" if identify else bitmap))
        original = self.api.call

        def call(bus, ref, interface, method, reply, signature="", args=()):
            if method == "GetAccessibleAtPoint":
                self.assertEqual((ref, args), (WINDOW, (30, 53, 0)))
                return BUTTON,
            return original(bus, ref, interface, method, reply, signature, args)

        self.api.call = call
        with (patch("quark.desktop_linux.x11_visual_session", return_value=True),
              patch.object(self.backend, "_capture_surface", capture)):
            window = self.desktop.windows(BUNDLE, self.approve)["windows"][0]["window"]
            self.approve.reset_mock()
            self.approve.side_effect = [True, False]
            refused = self.desktop.screenshot(window, self.approve)
            self.assertEqual(refused["status"], "transmission_not_authorized")
            self.assertNotIn("image_data_url", refused)
            self.assertEqual([entry.args[0] for entry in self.approve.call_args_list],
                             ["desktop_screenshot", "desktop_screenshot_transmit"])
            self.approve.side_effect = None
            shot = self.desktop.screenshot(window, self.approve)
            target = self.desktop.target(shot["screenshot"], 10, 13, self.approve)
            self.desktop.click(target["target"], self.approve)
            self.assertEqual(self.api.actions[-1], (BUTTON, PREFIX + "Action", "DoAction", (0,)))
            capture.assert_called_with(self.api.pid, bounds, identify=True)

            shot = self.desktop.screenshot(window, self.approve)
            capture.side_effect = None
            capture.return_value = (48, b"")
            with self.assertRaisesRegex(ValueError, "scope changed"):
                self.desktop.target(shot["screenshot"], 10, 13, self.approve)

    def test_x11_png_has_rgb_order_and_ignores_unused_pixel_byte(self):
        bitmap = png_rgb(2, 1, bytes((3, 2, 1, 0xff, 6, 5, 4, 0)))
        offset = bitmap.index(b"IDAT")
        length = int.from_bytes(bitmap[offset - 4:offset], "big")
        self.assertEqual(zlib.decompress(bitmap[offset + 4:offset + 4 + length]), bytes(range(7)))

    def test_kwin_pixels_resolve_in_window_coordinates_and_reject_changed_uuid(self):
        bounds = (0, 0, 80, 60)
        self.backend._bounds = Mock(side_effect={WINDOW: bounds, BUTTON: (10, 13, 20, 20)}.__getitem__)
        surface = Surface(UUID(int=41), 200, 80, 60)
        bitmap = png_rgb(1, 1, bytes(4))
        original = self.api.call

        def call(bus, ref, interface, method, reply, signature="", args=()):
            if method == "GetAccessibleAtPoint":
                self.assertEqual((ref, args), (WINDOW, (10, 13, 1)))
                return BUTTON,
            return original(bus, ref, interface, method, reply, signature, args)

        self.api.call = call
        with (patch("quark.desktop_linux.kwin.kwin_visual_session", return_value=True),
              patch("quark.desktop_linux.kwin.identify", return_value=surface) as identity,
              patch("quark.desktop_linux.kwin.capture", return_value=bitmap)):
            window = self.desktop.windows(BUNDLE, self.approve)["windows"][0]["window"]
            shot = self.desktop.screenshot(window, self.approve)
            target = self.desktop.target(shot["screenshot"], 10, 13, self.approve)
            identity.return_value = Surface(UUID(int=42), 200, 80, 60)
            with self.assertRaisesRegex(ValueError, "scope changed"):
                self.desktop.click(target["target"], self.approve)
            self.assertFalse(any(action[2] == "DoAction" for action in self.api.actions))

    def test_linux_selection_and_missing_bindings_do_not_affect_macos(self):
        with patch("quark.desktop.sys.platform", "linux"), patch("quark.desktop_linux.LinuxSession",
                                                                 side_effect=ImportError):
            desktop = DesktopCapabilities(["mousepad"])
            self.assertEqual(desktop._status()["status"], "native_api_unavailable")
            with self.assertRaisesRegex(ValueError, "without .desktop"):
                DesktopCapabilities(["mousepad.desktop"])
        with patch("quark.desktop.sys.platform", "darwin"):
            with self.assertRaisesRegex(ValueError, "macOS app bundle"):
                DesktopCapabilities(["mousepad"])


class LinuxSessionTests(unittest.TestCase):
    def setUp(self):
        self.session = LinuxSession.__new__(LinuxSession)
        self.session.gio = SimpleNamespace(BusType=SimpleNamespace(SYSTEM="system", SESSION="session"))
        self.session._bus = Mock(side_effect=lambda kind: kind)
        self.session._logind = Mock(return_value=("login", "/session"))
        self.session._unlocked = Mock(return_value=True)
        self.login_properties = {
            "User": (1000, "/user"), "Type": "x11", "Active": True, "Remote": False, "Class": "user",
            "Seat": ("seat0", "/seat"), "Display": ":0", "LockedHint": False,
        }
        self.session.property = Mock(side_effect=lambda bus, endpoint, interface, name, signature:
                                     self.login_properties[name])
        self.environment = {"DISPLAY": ":0.0", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"}
        for target in ("os.getuid", "os.geteuid"):
            handle = patch(target, return_value=1000)
            handle.start()
            self.addCleanup(handle.stop)

    def test_refuses_unverified_wayland_and_remote_displays_before_bus_access(self):
        for key, value in (("WAYLAND_DISPLAY", "wayland-0"), ("XDG_SESSION_TYPE", "wayland"),
                           ("SSH_CONNECTION", "remote"), ("DISPLAY", "remote:0"),
                           ("DBUS_SESSION_BUS_ADDRESS", "tcp:host=remote")):
            with self.subTest(key=key), patch.dict(os.environ, {**self.environment, key: value}, clear=True):
                with self.assertRaises(BusError):
                    self.session.verified_session()
        self.session._bus.assert_not_called()

    def test_wayland_requires_a_user_owned_socket_and_matching_local_login(self):
        environment = {
            "WAYLAND_DISPLAY": "wayland-1", "XDG_SESSION_TYPE": "wayland",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "DBUS_SESSION_BUS_ADDRESS": self.environment["DBUS_SESSION_BUS_ADDRESS"],
        }
        socket = SimpleNamespace(st_mode=stat.S_IFSOCK, st_uid=1000)
        with (patch.dict(os.environ, environment, clear=True),
              patch.dict(self.login_properties, {"Type": "wayland", "Display": ""}),
              patch("quark.desktop_linux_session.Path.lstat", return_value=socket)):
            self.assertEqual(self.session.verified_session(), "session")
            socket.st_uid = 1001
            with self.assertRaisesRegex(BusError, "verified local socket"):
                self.session.verified_session()

    def test_requires_logind_and_existing_screen_locker_to_confirm_unlocked(self):
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(self.session.verified_session(), "session")
            for name, value in (("LockedHint", True), ("Type", "wayland"), ("Display", ":12"), ("Active", False)):
                with self.subTest(name=name), patch.dict(self.login_properties, {name: value}):
                    with self.assertRaises(BusError):
                        self.session.verified_session()
            self.session._unlocked.return_value = False
            with self.assertRaisesRegex(BusError, "screen locker"):
                self.session.verified_session()

    def test_logind_fallback_requires_the_callers_per_user_service_scope(self):
        logind = LinuxSession.__new__(LinuxSession)
        logind.call = Mock(side_effect=[BusError("not in a session"), ("/user",)])
        logind.property = Mock(return_value=("active", "/session"))
        with patch("quark.desktop_linux_session.Path.read_text", return_value="0::/system.slice/cron.service"):
            with self.assertRaisesRegex(BusError, "login scope"):
                logind._logind("system", 1000)
        logind.call.assert_called_once()
        logind.call.side_effect = [BusError("not in a session"), ("/user",)]
        with patch("quark.desktop_linux_session.Path.read_text",
                   return_value="0::/user.slice/user-1000.slice/user@1000.service/app.slice/terminal.scope"):
            self.assertEqual(logind._logind("system", 1000), ("org.freedesktop.login1", "/session"))


if __name__ == "__main__":
    unittest.main()
