import csv
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from quark.handoffs import prepare_handoff
from quark.sessions import Sessions
from quark.usage import read_records, summarize
from quark.worktrees import add_worktree, list_worktrees, workspace_diff


@unittest.skipUnless(shutil.which("git"), "worktree checks require Git")
class WorktreeTests(unittest.TestCase):
    def test_new_branch_preserves_active_work_and_shows_its_own_diff(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            (repo / "main.txt").write_text("committed\n")
            subprocess.run(["git", "add", "main.txt"], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Quark Fixture",
                            "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"], cwd=repo, check=True)
            (repo / "main.txt").write_text("existing user edit\n")
            state = root / "state"
            isolated = add_worktree(state, repo, "task")
            self.assertEqual((isolated / "main.txt").read_text(), "committed\n")
            self.assertEqual((repo / "main.txt").read_text(), "existing user edit\n")
            (isolated / "main.txt").write_text("agent change\n")
            self.assertIn("+agent change", workspace_diff(isolated))
            self.assertIn("refs/heads/quark/task", [row.get("branch") for row in list_worktrees(repo)])
            with self.assertRaisesRegex(ValueError, "already exists"):
                add_worktree(state, repo, "task")


class LedgerTests(unittest.TestCase):
    def test_grouped_csv_and_unknown_usage(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            rows = [
                {"time": "2027-01-01T01:00:00+00:00", "model": "=fixture", "status": "ok",
                 "usage": {"prompt_tokens": 40, "completion_tokens_details": {"reasoning_tokens": 4}}},
                {"time": "2027-01-01T01:00:01+00:00", "model": "other", "status": "ok", "usage": None},
                {"time": "2027-01-01T01:00:02+00:00", "model": "=fixture", "event": "tool", "status": "ok"},
            ]
            (path / "run-test.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
            result = subprocess.run(
                [sys.executable, "-m", "quark", "usage", "--usage-dir", directory,
                 "--group-by", "model", "--format", "csv", "--since", "2027-01-01"],
                check=True, capture_output=True, text=True, timeout=10,
            )
            recorded, missing = csv.DictReader(io.StringIO(result.stdout))
            self.assertEqual(recorded["group"], "'=fixture")
            self.assertEqual(recorded["tool_calls"], "1")
            self.assertEqual(recorded["reasoning_tokens_reported_total"], "4")
            self.assertEqual(missing["prompt_tokens_reported_total"], "")
            self.assertEqual(summarize(read_records(path))["model_calls"], 2)

    def test_session_persists_credential_reference_without_resolving_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sessions = Sessions(root / "state")
            identifier = sessions.create(root, "http://127.0.0.1/v1", "fixture", {
                "api_key_ref": "env:QUARK_TEST_KEY", "effort": "low",
            })
            self.assertEqual(Sessions(sessions.directory).preferences(identifier), {
                "api_key_ref": "env:QUARK_TEST_KEY", "effort": "low",
            })
            old_style = sessions.create(root, "http://127.0.0.1/v1", "fixture")
            self.assertEqual(sessions.preferences(old_style), {})

    def test_handoff_keeps_transcript_opt_in(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sessions = Sessions(root / "state")
            identifier = sessions.create(root, "http://127.0.0.1/v1", "fixture")
            sessions.save(identifier, [{"role": "assistant", "content": "Fixture transcript"}], "fixture")
            preview = prepare_handoff(sessions, identifier, "Review", ["Check the plan"], [],
                                      include_last_turn=False, include_diff=False)
            self.assertNotIn("last_completed_turn", preview)
            opted_in = prepare_handoff(sessions, identifier, "Review", ["Check the plan"], [],
                                       include_last_turn=True, include_diff=False)
            self.assertEqual(opted_in["last_completed_turn"][0]["content"], "Fixture transcript")
