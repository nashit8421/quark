import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quark.hosts import STATUS_PREFIX, hosts_cli


class HostsCLI(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state"
        self.run = self.enterContext(
            patch("quark.hosts.subprocess.run", side_effect=AssertionError("Unexpected SSH command"))
        )
        self.call = self.enterContext(
            patch("quark.hosts.subprocess.call", side_effect=AssertionError("Unexpected interactive SSH"))
        )

    def cli(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = hosts_cli(list(arguments), self.state)
        return code, json.loads(output.getvalue()) if output.getvalue() else None, errors.getvalue()

    def assert_ssh(self, command, *, batch=False):
        self.assertEqual(command[0], "ssh")
        self.assertIn("StrictHostKeyChecking=ask", command)
        self.assertIn("ForwardAgent=no", command)
        self.assertIn("ForwardX11=no", command)
        self.assertIn("ClearAllForwardings=yes", command)
        self.assertIn("ControlPath=none", command)
        self.assertIn(f"BatchMode={'yes' if batch else 'no'}", command)

    @staticmethod
    def script(command):
        interpreter, flag, script = shlex.split(command[-1])
        if (interpreter, flag) != ("/bin/sh", "-c"):
            raise AssertionError("Expected a quoted POSIX shell command")
        return script

    def simulate_start(self, command, **kwargs):
        self.assert_ssh(command)
        self.assertEqual(command[-3], "-T")
        script = self.script(command)
        backend = re.search(r"new-session -d -s (quark-[a-z0-9-]+)", script)[1]
        return subprocess.CompletedProcess(command, 0, f"{STATUS_PREFIX}{backend} 0\n", "")

    def test_alias_import_visits_nested_quoted_includes_and_persists_only_candidates(self):
        ssh_home = self.root / ".ssh"
        (ssh_home / "config.d").mkdir(parents=True)
        config = ssh_home / "config"
        config.write_text(
            "Host = Obelix *.internal !old old\n"
            "  HostName private-host.example\n"
            'Include "config.d/site *.conf"\n'
            'Match exec "exit 1"\n'
            '  Include "${QUARK_TEST_SSH_INCLUDE}" "%d/.ssh/absolute include"\n'
            "Host _local another\n"
            "  ProxyCommand never-display-this\n"
        )
        (ssh_home / "config.d/site a.conf").write_text(
            "hOsT obelix moon !moon\n"
            'Include "nested config"\n'
        )
        (ssh_home / "nested config").write_text("Host sun # comment\n")
        (ssh_home / "extra").write_text("Host cloud\n")
        (ssh_home / "absolute include").write_text("Host jupiter\n")
        with patch("quark.hosts.Path.home", return_value=self.root), patch.dict(
            os.environ, QUARK_TEST_SSH_INCLUDE=str(ssh_home / "extra"),
        ):
            code, imported, _ = self.cli("import")
            self.assertEqual(code, 0)
            self.assertEqual(
                imported, {"aliases": ["_local", "another", "cloud", "jupiter", "Obelix", "sun"], "warnings": []}
            )
            self.assertEqual([row["alias"] for row in self.cli("list")[1]["aliases"]], imported["aliases"])
            config.write_text("Host new\nInclude config\n")
            code, imported, _ = self.cli("import")
            self.assertEqual(code, 1)
            self.assertIn("recursive", imported["warnings"][0])
            self.assertIn("cloud", [row["alias"] for row in self.cli("list")[1]["aliases"]])
            config.write_text("Host replacement\n")
            self.assertEqual(self.cli("import")[0], 0)
            self.assertEqual([row["alias"] for row in self.cli("list")[1]["aliases"]], ["replacement"])

    def test_two_hosts_can_start_detach_and_reconnect_after_a_client_restart(self):
        self.run.side_effect = self.simulate_start
        config = self.root / "ssh config"
        path = "/srv/Quark's project; $(echo danger)"
        saved = self.cli("--ssh-config", str(config), "profile", "set", "work", "obelix",
                         "--path", path, "--group", "home", "--favorite",
                         "--engine", "native", "--project", "Quark")[1]
        self.assertTrue(saved["favorite"])
        code, first, _ = self.cli("start", "--profile", "work")
        self.assertEqual((code, first["state"], first["project"]), (0, "detached", "Quark"))
        self.assertTrue(first["last_seen"])
        command = self.run.call_args.args[0]
        self.assertEqual(command[1:3], ["-F", str(config)])
        self.assertEqual(command[-2], "obelix")
        self.assertIn(f"cd {shlex.quote(path)} || exit 72", self.script(command))
        self.assertNotIn("-A", shlex.split(self.script(command)))
        code, second, _ = self.cli("start", "cloud", "--name", "Build")
        self.assertEqual((code, second["host"], second["state"]), (0, "cloud", "detached"))
        self.assertNotEqual(first["backend_id"], second["backend_id"])
        self.assertEqual({entry["id"] for entry in self.cli("sessions")[1]}, {first["id"], second["id"]})

        # Editing defaults never repoints an existing session.
        self.cli("profile", "set", "work", "replacement", "--path", "/somewhere-else")

        def observe(command, **kwargs):
            self.assert_ssh(command, batch=True)
            self.assertEqual(kwargs["timeout"], 30)
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(kwargs["env"]["SSH_ASKPASS_REQUIRE"], "never")
            self.assertIn("list-sessions", self.script(command))
            session = {"obelix": first, "cloud": second}[command[-2]]
            return subprocess.CompletedProcess(command, 0, f"{STATUS_PREFIX}{session['backend_id']} 0\n", "")

        self.run.side_effect = observe
        self.call.side_effect = None
        self.call.return_value = 0
        for record in (first, second):
            self.assertEqual(self.cli("attach", record["id"])[0], 0)
            command = self.call.call_args.args[0]
            self.assert_ssh(command)
            self.assertEqual(command[-3:-1], ["-tt", record["host"]])
            self.assertEqual(self.script(command), "exec tmux -L quark attach-session -t =" + record["backend_id"])
        self.assertEqual(self.cli("rename", second["id"], "Build 2")[1]["name"], "Build 2")
        self.assertEqual(self.cli("sessions", "--search", "build")[1][0]["id"], second["id"])
        operation_count = self.run.call_count
        self.assertTrue(self.cli("archive", first["id"])[1]["archived"])
        self.assertEqual(self.run.call_count, operation_count)
        self.assertEqual([row["id"] for row in self.cli("sessions")[1]], [second["id"]])
        self.assertEqual(len(self.cli("sessions", "--archived")[1]), 2)

    def test_observations_distinguish_disconnect_auth_failure_and_confirmed_absence(self):
        self.run.side_effect = self.simulate_start
        first = self.cli("start", "obelix")[1]
        second = self.cli("start", "obelix")[1]
        self.run.side_effect = [
            subprocess.CompletedProcess([], 0, f"{STATUS_PREFIX}{first['backend_id']} 2\n", ""),
            subprocess.CompletedProcess([], 255, "", "ssh: connect to host obelix: Connection timed out"),
            subprocess.CompletedProcess([], 255, "", "user@obelix: Permission denied (publickey)."),
            subprocess.TimeoutExpired("ssh", 30),
            subprocess.CompletedProcess([], 1, "", "error connecting to /tmp/tmux/quark (Permission denied)\n"),
            subprocess.CompletedProcess([], 1, "", "error connecting to /tmp/tmux/quark (No such file or directory)\n"),
        ]
        before = self.run.call_count
        statuses = {row["id"]: row for row in self.cli("status")[1]}
        self.assertEqual(self.run.call_count, before + 1)
        self.assertEqual(statuses[first["id"]]["state"], "attached")
        self.assertEqual(statuses[second["id"]]["state"], "missing")
        for state, error in (
            ("disconnected", "transport"), ("unknown", "authentication"), ("unknown", "timeout"),
            ("unknown", "remote_error"), ("missing", None),
        ):
            status = self.cli("status", first["id"])[1]
            self.assertEqual(status["state"], state)
            self.assertEqual(status["error"]["code"] if status["error"] else None, error)
            self.assertEqual(status["last_seen_state"], "attached")
            self.assertTrue(status["last_seen"])

    def test_failed_start_retains_same_backend_id_and_returns_structured_error(self):
        self.run.side_effect = [
            subprocess.CompletedProcess([], 255, "", "Host key verification failed.\n"),
            subprocess.CompletedProcess([], 69, "", ""),
        ]
        code, session, diagnostic = self.cli("start", "cloud")
        self.assertEqual(code, 1)
        self.assertEqual(session["state"], "unknown")
        self.assertEqual(session["error"]["code"], "host_key")
        self.assertIn(session["id"], diagnostic)
        code, retry, _ = self.cli("retry", session["id"])
        self.assertEqual(code, 1)
        self.assertEqual(retry["error"]["code"], "tmux_unavailable")
        self.run.side_effect = self.simulate_start
        code, retry, _ = self.cli("retry", session["id"])
        self.assertEqual((code, retry["backend_id"], retry["state"]), (0, session["backend_id"], "detached"))
        self.assertIn(f"has-session -t ={session['backend_id']}", self.script(self.run.call_args.args[0]))
        with self.assertRaisesRegex(ValueError, "already been observed"):
            self.cli("retry", session["id"])

    def test_raw_shell_warns_about_persistence_and_rejects_non_absolute_path(self):
        self.call.side_effect = None
        self.call.return_value = 0
        code, output, stderr = self.cli("shell", "user@shell-host", "--path", "/path with spaces")
        self.assertEqual((code, output), (0, None))
        self.assertIn("no Quark persistence", stderr)
        command = self.call.call_args.args[0]
        self.assert_ssh(command)
        self.assertIn("cd '/path with spaces'", self.script(command))
        self.assertIn('exec "${SHELL:-/bin/sh}" -l', self.script(command))
        with self.assertRaisesRegex(ValueError, "absolute POSIX path"):
            self.cli("shell", "user@shell-host", "--path", "relative")
        self.assertEqual(self.call.call_count, 1)
        self.assertEqual(self.cli("sessions")[1], [])


if __name__ == "__main__":
    unittest.main()
