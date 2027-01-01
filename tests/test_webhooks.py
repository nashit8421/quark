import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from quark.jobs import Jobs
from quark.sessions import Sessions
from quark.webhooks import HookFailure, Hooks


class WebhookTests(unittest.TestCase):
    def test_signed_event_is_durable_and_rejected_if_replayed(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"QUARK_TEST_HOOK": "k" * 32}):
            root = Path(directory)
            state = Sessions(root / "state")
            jobs = Jobs(state)
            identifier = jobs.add({
                "name": "Fixture", "workspace": str(root),
                "steps": [{"type": "report", "message": "Received."}],
            }, None, None)
            hooks = Hooks(state)
            hooks.add("fixture", identifier, "QUARK_TEST_HOOK", True)
            body = json.dumps({"event_id": str(uuid4())}).encode()
            current = str(int(time.time()))
            signature = hmac.new(b"k" * 32, f"fixture.{current}.".encode() + body, hashlib.sha256).hexdigest()
            with self.assertRaisesRegex(HookFailure, "invalid"):
                hooks.accept("fixture", body, current, "0" * 64)
            with self.assertRaisesRegex(HookFailure, "stale"):
                hooks.accept("fixture", body, "1", signature)
            run_id = hooks.accept("fixture", body, current, signature)
            restarted = Hooks(Sessions(state.directory))
            with self.assertRaisesRegex(HookFailure, "already accepted"):
                restarted.accept("fixture", body, current, signature)
            self.assertTrue(jobs.work_once())
            self.assertFalse(jobs.work_once())
            row, = jobs.history(identifier)
            self.assertEqual((row["id"], row["origin"], row["status"]), (run_id, "webhook", "done"))
            restarted.disable("fixture")
            with self.assertRaisesRegex(HookFailure, "not found"):
                restarted.accept("fixture", body, current, signature)
