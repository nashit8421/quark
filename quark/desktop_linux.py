"""Scoped Linux accessibility operations over the official AT-SPI D-Bus interfaces."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

from .desktop import (
    BITMAP_BYTE_LIMIT, BITMAP_EDGE_LIMIT, RESTRICTED_ACTION, RESTRICTED_FIELD, RESTRICTED_VISUAL_APP,
    SENSITIVE, _LINUX_NO_VISUAL, Application, Control, Observation, Screenshot, ScreenshotScope, Window,
    validate_text, visible_label,
)
from .desktop_linux_session import BusError, LinuxSession, x11_visual_session
from . import desktop_gnome_capture as gnome, desktop_grim_capture as grim, desktop_kwin_capture as kwin


_PREFIX = "org.a11y.atspi."
_ROOT = "/org/a11y/atspi/accessible/root"
_REGISTRY = (_PREFIX + "Registry", _ROOT)
_BUS_NAME = re.compile(r":[0-9]+\.[0-9]+", re.ASCII)
_WINDOW_ROLES = {"FRAME", "WINDOW"}
_BLOCKED_ROLES = {"ALERT", "DIALOG", "FILE_CHOOSER", "PASSWORD_TEXT", "AUTHENTICATION", "INFO_BAR"}
_CONTAINERS = {
    "FILLER", "PANEL", "GROUPING", "SECTION", "FORM", "SPLIT_PANE", "SCROLL_PANE", "VIEWPORT",
    "TOOL_BAR", "LAYERED_PANE", "PAGE_TAB_LIST", "PAGE_TAB", "TABLE", "TABLE_ROW", "TABLE_CELL",
    "LIST", "LIST_BOX", "LIST_ITEM", "TREE", "TREE_TABLE", "HEADER", "FOOTER",
}
_LEAVES = {
    "LABEL", "STATIC", "SEPARATOR", "SCROLL_BAR", "STATUS_BAR", "IMAGE", "ICON", "MENU_BAR",
    "MENU", "TOOL_TIP", "PROGRESS_BAR", "SLIDER", "SPIN_BUTTON", "COMBO_BOX", "TITLE_BAR",
}
_ACTIONS = {
    "PUSH_BUTTON": ("AXButton", {"click", "press", "activate"}),
    "TOGGLE_BUTTON": ("AXCheckBox", {"click", "press", "toggle"}),
    "CHECK_BOX": ("AXCheckBox", {"click", "press", "toggle", "check"}),
    "RADIO_BUTTON": ("AXRadioButton", {"click", "press", "toggle", "select"}),
}
_EDITS = {"ENTRY", "TEXT", "PARAGRAPH"}
_RESTRICTED_LINUX = re.compile(
    r"(?:terminal|konsole|xterm|urxvt|alacritty|wezterm|ghostty|kitty|tilix|guake|"
    r"blackbox|qterminal|xfce4-terminal|ptyxis|kgx|foot|"
    r"polkit|policykit|kdesu|pkexec|sudo|gdm|sddm|lightdm|greeter|screensaver|"
    r"screenlocker|kscreenlocker|login|logind|systemsettings|control.center|settings|"
    r"gnome.shell|plasmashell|kwin|mutter|xfwm|labwc|openbox|"
    r"nautilus|dolphin|thunar|nemo|caja|pcmanfm|filemanager|"
    r"synaptic|packagekit|discover|software.center|gnome.software|"
    r"chrome|chromium|firefox|waterfox|librewolf|brave|vivaldi|opera|duckduckgo|browser|"
    r"remote.desktop|remmina|rustdesk|anydesk|teamviewer|vnc|"
    r"password|keyring|keepass|bitwarden|lastpass|dashlane|1password|onepassword|vault|"
    r"virt-manager|virtualbox|gparted|disk.utility|"
    r"(?:^|[._-])(?:sh|bash|zsh|fish|dash|env|flatpak|snap|wine|xdg-open|"
    r"python[0-9.]*|node|ruby|perl|java|electron|busybox)(?:$|[._-]))",
    re.IGNORECASE,
)
_WINDOW_ACTION = re.compile(r"\b(?:close|quit|exit|minimize|maximize|restore|fullscreen|full screen)\b", re.I)
_NODE_LIMIT = 160
_DEPTH_LIMIT = 16
_TIME_LIMIT = 4


class LinuxDesktop:
    platform = "linux"

    def __init__(self, session=None):
        self.session = session or LinuxSession()
        self.bus = None
        self.session_bus = None
        self.roles = {
            int(getattr(self.session.roles, role)): role
            for role in (_WINDOW_ROLES | _BLOCKED_ROLES | _CONTAINERS | _LEAVES | _ACTIONS.keys()
                         | _EDITS | {"APPLICATION"})
            if hasattr(self.session.roles, role)
        }

    @property
    def supports_visual(self):
        return x11_visual_session() or self._wayland_visual()

    @staticmethod
    def _wayland_visual():
        return kwin.kwin_visual_session() or gnome.gnome_visual_session() or grim.compositor() is not None

    def status(self):
        self.bus = None
        self.session_bus = None
        try:
            session = self.session.verified_session()
        except BusError:
            status = "desktop_session_unavailable"
        else:
            self.session_bus = session
            try:
                self.bus = self.session.connect_accessibility(session)
                status = "ready"
            except BusError:
                status = "accessibility_permission_required"
        return {"platform": "linux", "backend": "at-spi", "status": status,
                "window_screenshots": status == "ready" and self.supports_visual}

    def _require_ready(self):
        if self.status()["status"] != "ready":
            raise ValueError("Linux AT-SPI or a verified unlocked local graphical session is unavailable.")

    def _call(self, ref, interface, method, reply, signature="", args=()):
        return self.session.call(self.bus, ref, _PREFIX + interface, method, reply, signature, args)[0]

    def _property(self, ref, interface, name, signature):
        return self.session.property(self.bus, ref, _PREFIX + interface, name, signature)

    def _role(self, ref):
        return self.roles.get(self._call(ref, "Accessible", "GetRole", "(u)"))

    def _states(self, ref):
        words = self._call(ref, "Accessible", "GetState", "(au)")
        if len(words) != 2:
            raise ValueError("AT-SPI returned an invalid state set.")
        bits = words[0] | (words[1] << 32)
        return {name for name in ("ACTIVE", "DEFUNCT", "EDITABLE", "ENABLED", "ICONIFIED", "MODAL",
                                   "MULTI_LINE", "SENSITIVE", "SHOWING", "VISIBLE")
                if bits & (1 << int(getattr(self.session.states, name)))}

    def _children(self, ref, limit, deadline, *, registry=False):
        count = self._property(ref, "Accessible", "ChildCount", "i")
        if not 0 <= count <= limit:
            raise ValueError("The AT-SPI element list is unavailable or exceeds the observation limit.")
        for index in range(count):
            if time.monotonic() >= deadline:
                raise ValueError("The AT-SPI observation exceeded its time limit.")
            child = self._call(ref, "Accessible", "GetChildAtIndex", "((so))", "(i)", (index,))
            owner, path = child
            if registry:
                valid = _BUS_NAME.fullmatch(owner) and path == _ROOT
            else:
                valid = owner == ref[0] and path.startswith("/org/a11y/atspi/accessible/") and path != _ROOT
            if not valid or path.endswith("/null"):
                raise ValueError("An AT-SPI element escaped the selected desktop scope.")
            yield child

    @staticmethod
    def _process(pid):
        """Read only process identity, never app arguments or environment."""
        directory = Path("/proc") / str(pid)
        if pid <= 0 or directory.stat().st_uid != os.getuid():
            return None
        start = (directory / "stat").read_bytes().rsplit(b") ", 1)[1].split()[19]
        executable = (directory / "exe").readlink()
        if not executable.is_absolute() or executable.name.endswith(" (deleted)"):
            return None
        return executable, int(start)

    def _executable(self, bundle):
        if _RESTRICTED_LINUX.search(bundle):
            raise ValueError("That app is outside the Linux desktop control scope.")
        entry = self.session.desktop_info.new(bundle + ".desktop")
        if (entry is None or entry.get_id() != bundle + ".desktop" or entry.get_is_hidden()
                or entry.get_boolean("Terminal")):
            raise ValueError("Select an installed native app by its desktop-entry ID without .desktop.")
        command = entry.get_executable()
        executable = shutil.which(command) if command else None
        if not executable:
            raise ValueError("The selected desktop entry does not resolve to a direct executable.")
        resolved = Path(executable).resolve(strict=True)
        if any(_RESTRICTED_LINUX.search(name) for name in (Path(command).name, resolved.name)):
            raise ValueError("That app executable is outside the Linux desktop control scope.")
        return resolved

    def _pid(self, ref):
        service = "org.freedesktop.DBus"
        return self.session.call(self.bus, (service, "/org/freedesktop/DBus"), service,
                                 "GetConnectionUnixProcessID", "(u)", "(s)", (ref[0],))[0]

    def _application(self, bundle, deadline):
        executable = self._executable(bundle)
        matches = []
        for ref in self._children(_REGISTRY, _NODE_LIMIT, deadline, registry=True):
            pid = self._pid(ref)
            try:
                process = self._process(pid)
            except (OSError, ValueError, IndexError):
                continue
            if process is not None and process[0] == executable:
                matches.append((Application(bundle, pid, process[1]), ref))
        if len(matches) != 1:
            raise ValueError("Exactly one AT-SPI app matching the installed desktop executable is required.")
        app, ref = matches[0]
        if self._role(ref) != "APPLICATION":
            raise ValueError("The selected desktop app did not expose a native AT-SPI application root.")
        toolkit = self._property(ref, "Application", "ToolkitName", "s").casefold()
        if toolkit not in {"gtk", "gtk+", "qt"}:
            raise ValueError("The selected desktop app does not expose a supported GTK or Qt toolkit.")
        return app, ref

    def _windows(self, root, deadline):
        windows = []
        modal = False
        for ref in self._children(root, 20, deadline):
            states = self._states(ref)
            if "SHOWING" not in states or states & {"DEFUNCT", "ICONIFIED"}:
                continue
            role = self._role(ref)
            if "MODAL" in states or role in _BLOCKED_ROLES:
                modal = True
            if role not in _WINDOW_ROLES or "VISIBLE" not in states:
                continue
            name = self._property(ref, "Accessible", "Name", "s")
            if SENSITIVE.search(name):
                modal = True
                continue
            label = visible_label(name)
            if label and "MODAL" not in states:
                windows.append(Window(ref, label))
        return tuple(windows), modal

    def windows(self, bundle):
        self._require_ready()
        deadline = time.monotonic() + _TIME_LIMIT
        app, root = self._application(bundle, deadline)
        windows, modal = self._windows(root, deadline)
        return app, () if modal else windows

    def _verify_window(self, app, window, deadline, *, active=False):
        current, root = self._application(app.bundle, deadline)
        if current != app:
            raise ValueError("The Linux application identity changed.")
        windows, modal = self._windows(root, deadline)
        if modal or windows.count(window) != 1:
            raise ValueError("The observed Linux window changed or the app has a restricted dialog.")
        if active:
            focused = [item for item in windows if "ACTIVE" in self._states(item.reference)]
            if focused != [window]:
                raise ValueError("The selected Linux window is no longer active.")
        return root

    def _action(self, ref, role):
        count = self._property(ref, "Action", "NActions", "i")
        if not 0 < count <= 8:
            return None
        names = _ACTIONS[role][1]
        indices = [index for index in range(count)
                   if self._call(ref, "Action", "GetName", "(s)", "(i)", (index,)).casefold() in names]
        return indices[0] if len(indices) == 1 else None

    def _control(self, ref, role, states, metadata, label):
        interfaces = self._call(ref, "Accessible", "GetInterfaces", "(as)")
        # SENSITIVE is the interaction state; GTK4 omits the legacy ENABLED flag.
        enabled = "SENSITIVE" in states
        if role in _ACTIONS:
            action = None
            if (enabled and not RESTRICTED_ACTION.search(metadata) and not _WINDOW_ACTION.search(metadata)
                    and _PREFIX + "Action" in interfaces):
                action = self._action(ref, role)
            return Control(ref, _ACTIONS[role][0], label, action is not None), action
        if _PREFIX + "EditableText" not in interfaces:
            return None, None
        attributes = self._call(ref, "Accessible", "GetAttributes", "(a{ss})")
        metadata += " " + " ".join(attributes.get(key, "") for key in (
            "placeholder-text", "placeholder", "id", "class", "input-purpose",
        ))
        if SENSITIVE.search(metadata) or attributes.get("input-purpose") in {"pin", "password"}:
            raise ValueError("The Linux window contains a restricted native text control.")
        writable = (enabled and "EDITABLE" in states and not RESTRICTED_ACTION.search(metadata)
                    and not RESTRICTED_FIELD.search(metadata))
        role = "AXTextArea" if "MULTI_LINE" in states else "AXTextField"
        return Control(ref, role, label, False, writable), None

    def _labels(self, ref):
        name = self._property(ref, "Accessible", "Name", "s")
        description = self._property(ref, "Accessible", "Description", "s")
        return f"{name} {description}", visible_label(name or description)

    def controls(self, app, window):
        self._require_ready()
        deadline = time.monotonic() + _TIME_LIMIT
        self._verify_window(app, window, deadline)
        controls = []
        complete = True
        queue = deque([(window.reference, 0)])
        seen = set()
        while queue:
            if len(seen) >= _NODE_LIMIT or time.monotonic() >= deadline:
                return Observation(tuple(controls), False)
            ref, depth = queue.popleft()
            if ref in seen:
                return Observation((), False)
            seen.add(ref)
            role = self._role(ref)
            states = self._states(ref)
            if not {"SHOWING", "VISIBLE"} <= states or "DEFUNCT" in states:
                continue
            if role in _BLOCKED_ROLES or "MODAL" in states or (depth and role in _WINDOW_ROLES):
                return Observation((), False)
            if role in _LEAVES:
                continue
            if role is None or role == "APPLICATION":
                complete = False
                continue
            metadata, label = self._labels(ref)
            if SENSITIVE.search(metadata):
                return Observation((), False)
            if role in _ACTIONS.keys() | _EDITS:
                control, _ = self._control(ref, role, states, metadata, label)
                if control is not None and label:
                    controls.append(control)
            if depth >= _DEPTH_LIMIT:
                return Observation(tuple(controls), False)
            remaining = _NODE_LIMIT - len(seen) - len(queue)
            queue.extend((child, depth + 1) for child in self._children(ref, remaining, deadline))
        return Observation(tuple(controls), complete and time.monotonic() < deadline)

    def focus(self, app, window):
        self._require_ready()
        deadline = time.monotonic() + _TIME_LIMIT
        self._verify_window(app, window, deadline)
        if "ACTIVE" not in self._states(window.reference):
            if not self._call(window.reference, "Component", "GrabFocus", "(b)"):
                raise ValueError("AT-SPI could not focus that window. Activate it manually and observe it again.")
            stop = time.monotonic() + 0.5
            while time.monotonic() < stop and "ACTIVE" not in self._states(window.reference):
                time.sleep(0.05)
        self._require_ready()
        self._verify_window(app, window, time.monotonic() + _TIME_LIMIT, active=True)

    def _revalidate_control(self, app, window, control):
        observed = self.controls(app, window)
        matches = [item for item in observed.controls if item.label.casefold() == control.label.casefold()]
        if not observed.complete or matches != [control]:
            raise ValueError("The observed Linux control changed before it could be used.")
        self._require_ready()
        self._verify_window(app, window, time.monotonic() + _TIME_LIMIT, active=True)
        ref = control.reference
        visited = set()
        while ref != window.reference:
            if ref[0] != window.reference[0] or ref in visited or len(visited) >= _DEPTH_LIMIT:
                raise ValueError("The native control is outside the selected Linux window.")
            visited.add(ref)
            ref = self._property(ref, "Accessible", "Parent", "(so)")
        ref = control.reference
        role, states = self._role(ref), self._states(ref)
        if (role not in _ACTIONS.keys() | _EDITS or not {"SHOWING", "VISIBLE"} <= states
                or states & {"MODAL", "DEFUNCT"}):
            raise ValueError("The observed Linux control is no longer actionable.")
        metadata, label = self._labels(ref)
        if SENSITIVE.search(metadata):
            raise ValueError("The observed Linux control is no longer actionable.")
        current, index = self._control(ref, role, states, metadata, label)
        if current != control:
            raise ValueError("The observed Linux control changed before it could be used.")
        return index

    def press(self, app, window, control):
        self.press_with_freshness(app, window, control, lambda: True)

    def press_with_freshness(self, app, window, control, fresh):
        if (not control.pressable
                or any(pattern.search(control.label) for pattern in (SENSITIVE, RESTRICTED_ACTION, _WINDOW_ACTION))):
            raise ValueError("This control is outside the Linux press scope.")
        index = self._revalidate_control(app, window, control)
        if index is None or not fresh():
            raise ValueError("The selected Linux press target expired or changed.")
        if not self._call(control.reference, "Action", "DoAction", "(b)", "(i)", (index,)):
            raise ValueError("AT-SPI did not confirm the press. The action may have occurred; observe again.")

    def type_text(self, app, window, control, text, fresh):
        if (not control.editable or control.role not in {"AXTextField", "AXTextArea"}
                or any(pattern.search(control.label) for pattern in (SENSITIVE, RESTRICTED_FIELD, RESTRICTED_ACTION))):
            raise ValueError("This control is outside the Linux text-entry scope.")
        validate_text(text, control.role)
        self._revalidate_control(app, window, control)
        if not fresh():
            raise ValueError("The selected Linux text target expired or changed.")
        if not self._call(control.reference, "EditableText", "SetTextContents", "(b)", "(s)", (text,)):
            raise ValueError("AT-SPI did not confirm text entry. The value may have changed; observe again.")

    def _bounds(self, ref):
        coordinates = 1 if self._wayland_visual() else 0
        return self._call(ref, "Component", "GetExtents", "((iiii))", "(u)", (coordinates,))

    def _visual_state(self, app, window):
        if not self.supports_visual:
            raise ValueError(_LINUX_NO_VISUAL)
        if RESTRICTED_VISUAL_APP.search(app.bundle):
            raise ValueError("This app is outside the screenshot scope.")
        observed = self.controls(app, window)
        if not observed.complete:
            raise ValueError("The Linux window is not a fully inspectable native surface.")
        self._verify_window(app, window, time.monotonic() + _TIME_LIMIT, active=True)
        bounds = self._bounds(window.reference)
        left, top, width, height = bounds
        if not 0 < width <= BITMAP_EDGE_LIMIT or not 0 < height <= BITMAP_EDGE_LIMIT:
            raise ValueError("Resize the selected Linux window to fit the screenshot size limit.")
        controls = []
        for control in observed.controls:
            if not control.pressable:
                continue
            x, y, w, h = self._bounds(control.reference)
            if w > 0 and h > 0 and left <= x and top <= y and x + w <= left + width and y + h <= top + height:
                controls.append((control, (x, y, w, h)))
        return bounds, tuple(controls)

    @staticmethod
    def _capture_surface(pid, bounds, *, identify=False):
        command = [
            sys.executable, "-I", "-c",
            "import runpy, sys; sys.path.insert(0, sys.argv.pop()); "
            "runpy.run_module('quark.desktop_x11_capture', run_name='__main__', alter_sys=True)",
            json.dumps([pid, bounds, identify]), str(Path(__file__).resolve().parent.parent),
        ]
        try:
            data = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, check=True, timeout=2).stdout
        except (OSError, subprocess.SubprocessError):
            raise ValueError("No verified XComposite window surface is available.") from None
        if not 8 <= len(data) <= 8 + BITMAP_BYTE_LIMIT or (identify and len(data) != 8):
            raise ValueError("The XComposite helper returned invalid window evidence.")
        window_id = int.from_bytes(data[:8], "big")
        if not window_id or (not identify and not data[8:].startswith(b"\x89PNG\r\n\x1a\n")):
            raise ValueError("The XComposite helper did not return a bounded window capture.")
        return window_id, data[8:]

    def screenshot(self, app, window):
        bounds, controls = self._visual_state(app, window)
        if self._wayland_visual():
            surface, window_id = self._wayland_identity(app, window, bounds)
            if isinstance(surface, gnome.Surface):
                bitmap = gnome.capture(self.session, self.session_bus, app, window.label, surface)
            elif isinstance(surface, grim.Surface):
                bitmap = grim.capture(surface)
            else:
                bitmap = kwin.capture(self.session, self.session_bus, surface)
        else:
            surface = None
            window_id, bitmap = self._capture_surface(app.pid, bounds)
        if self._visual_state(app, window) != (bounds, controls):
            raise ValueError("The selected Linux window changed while capturing it.")
        if surface is not None and self._wayland_identity(app, window, bounds)[0] != surface:
            raise ValueError("The compositor changed the selected window while capturing it.")
        return Screenshot(ScreenshotScope(window_id, bounds, *bounds[2:], controls), bitmap)

    def _wayland_identity(self, app, window, bounds):
        if bounds[:2] != (0, 0):
            raise ValueError("The native Wayland control coordinates do not match the window content.")
        if kwin.kwin_visual_session():
            surface = kwin.identify(app, window.label, bounds)
            return surface, surface.identifier.int
        if gnome.gnome_visual_session():
            surface = gnome.identify(self.session, self.session_bus, app, window.label, bounds)
        else:
            surface = grim.identify(app, window.label, bounds)
        return surface, surface.identifier

    def hit_test(self, app, window, scope, x, y):
        bounds, controls = self._visual_state(app, window)
        if ((bounds, controls) != (scope.bounds, scope.controls) or not 0 <= x < scope.width
                or not 0 <= y < scope.height):
            raise ValueError("The Linux screenshot scope changed; capture the window again.")
        wayland = self._wayland_visual()
        if wayland:
            _, identity = self._wayland_identity(app, window, bounds)
        else:
            identity = self._capture_surface(app.pid, bounds, identify=True)[0]
        if identity != scope.window_id:
            raise ValueError("The Linux screenshot scope changed; capture the window again.")
        screen_x, screen_y = bounds[0] + x, bounds[1] + y
        matches = [control for control, (left, top, w, h) in controls
                   if left <= screen_x < left + w and top <= screen_y < top + h]
        point = self._call(window.reference, "Component", "GetAccessibleAtPoint", "((so))", "(iiu)",
                           (screen_x, screen_y, 1 if wayland else 0))
        if len(matches) != 1 or matches[0].reference != point:
            raise ValueError("No unambiguous native press control matches the Linux screenshot pixel.")
        return matches[0]

    def click(self, app, window, target, fresh):
        if self.hit_test(app, window, target.scope, target.x, target.y) != target.control:
            raise ValueError("The Linux screenshot target changed before activation.")
        self.press_with_freshness(app, window, target.control, fresh)
