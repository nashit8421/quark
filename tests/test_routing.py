import io
import json
import os
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from quark.desktop import DesktopCapabilities
from quark.native import ModelUnavailable, RunError, run
from quark.routing import ProviderTarget, Rate, RoutingPolicy


def answer(text, usage=None):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": usage}


class RoutingTests(unittest.TestCase):
    @patch("quark.native.request_completion")
    def test_approved_same_endpoint_fallback_uses_remaining_budget(self, completion):
        completion.side_effect = [
            ModelUnavailable("fixture"),
            {"choices": [{"message": {"content": "Done."}, "finish_reason": "stop"}]},
        ]
        events = io.StringIO()
        seen = []
        endpoint = "http://127.0.0.1:8000/v1/chat/completions"
        result = run("Read the project", Path.cwd(), endpoint, "primary", None, 2, events,
                     fallbacks=("fallback",), announce_switch=lambda old, new: seen.append((old, new)))
        self.assertEqual(result, "Done.")
        self.assertEqual(seen, [("primary", "fallback")])
        self.assertEqual([call.args[0] for call in completion.call_args_list], [endpoint, endpoint])
        self.assertEqual([json.loads(line)["model"] for line in events.getvalue().splitlines()],
                         ["primary", "fallback"])

    @patch("quark.native.request_completion", side_effect=RunError("HTTP 401"))
    def test_authentication_failure_does_not_switch_models(self, completion):
        with self.assertRaisesRegex(RunError, "HTTP 401"):
            run("Inspect", Path.cwd(), "http://127.0.0.1:8000/v1", "primary", None, 2, io.StringIO(),
                fallbacks=("fallback",))
        completion.assert_called_once()

    @patch("quark.native.request_completion")
    def test_opt_in_routing_keeps_simple_work_economical_and_promotes_broader_work(self, completion):
        completion.side_effect = [answer("Routine."), answer("Broader."), answer("Pinned.")]
        endpoint = "http://127.0.0.1:8000/v1/chat/completions"
        policy = RoutingPolicy("advanced", "high")
        notices = []

        def route(old, new, reason):
            notices.append((old, new, reason))

        run("Read the README.", Path.cwd(), endpoint, "primary", None, 3, io.StringIO(),
            routing=policy, announce_route=route)
        run("Plan a backwards compatible database migration.", Path.cwd(), endpoint, "primary", None, 3,
            io.StringIO(), routing=policy, announce_route=route)
        run("Plan a backwards compatible database migration.", Path.cwd(), endpoint, "primary", None, 1,
            io.StringIO(), routing=policy, announce_route=route)
        payloads = [item.args[2] for item in completion.call_args_list]
        self.assertEqual([payload["model"] for payload in payloads], ["primary", "advanced", "primary"])
        self.assertEqual(payloads[1]["reasoning_effort"], "high")
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0][:2], ("primary", "advanced"))

    @patch("quark.native.tool_result", return_value={"exit_code": 1, "output": "Failed check."})
    @patch("quark.native.request_completion")
    def test_failed_check_promotes_only_at_review_boundary_and_preserves_explicit_effort(self, completion, tool):
        completion.side_effect = [
            {"choices": [{"message": {"tool_calls": [{
                "id": "check", "type": "function",
                "function": {"name": "bash", "arguments": '{"command":"exit 1"}'},
            }]}}]},
            answer("The test failed."),
            answer("Reviewed the remaining failure."),
        ]
        endpoint = "http://127.0.0.1:8000/v1/chat/completions"
        events = io.StringIO()
        result = run(
            "Make a small change.", Path.cwd(), endpoint, "primary", None, 4, events, effort="low",
            routing=RoutingPolicy("advanced", "high"), refine=True, image="fixture", permissions="ask",
        )
        self.assertEqual(result, "Reviewed the remaining failure.")
        rows = [json.loads(line) for line in events.getvalue().splitlines()]
        model_rows = [row for row in rows if row["event"] == "model"]
        self.assertEqual([row["model"] for row in model_rows], ["primary", "primary", "advanced"])
        self.assertEqual(model_rows[-1]["phase"], "refine")
        self.assertEqual(model_rows[-1]["reasoning_effort"], "low")
        self.assertEqual(completion.call_args_list[-1].args[2]["reasoning_effort"], "low")

    @patch("quark.native.tool_result")
    @patch("quark.native.request_completion")
    def test_token_budget_stops_before_tool_dispatch_if_usage_disappears(self, completion, tool):
        completion.return_value = {"choices": [{"message": {"tool_calls": [{
            "id": "read", "type": "function",
            "function": {"name": "read", "arguments": '{"path":"README.md"}'},
        }]}}]}
        events = io.StringIO()
        with self.assertRaisesRegex(RunError, "did not report usage"):
            run("Read the file.", Path.cwd(), "http://127.0.0.1:8000/v1", "primary", None, 4,
                events, token_limit=6500)
        completion.assert_called_once()
        tool.assert_not_called()
        self.assertFalse(json.loads(events.getvalue())["token_budget"]["complete"])

    @patch("quark.native.request_completion", return_value=answer("Done", {"total_tokens": 100}))
    def test_token_budget_bounds_request_and_tiny_budget_makes_no_request(self, completion):
        endpoint = "http://127.0.0.1:8000/v1/chat/completions"
        with self.assertRaisesRegex(RunError, "estimated request context"):
            run("Inspect", Path.cwd(), endpoint, "primary", None, 4, io.StringIO(), token_limit=50)
        completion.assert_not_called()
        events = io.StringIO()
        self.assertEqual(run("Inspect", Path.cwd(), endpoint, "primary", None, 4, events,
                             token_limit=2000, output_token_cap=500, turn_seconds=10), "Done")
        self.assertLessEqual(completion.call_args.args[2]["max_tokens"], 500)
        self.assertIn("deadline", completion.call_args.kwargs)
        self.assertEqual(json.loads(events.getvalue())["token_budget"]["reported_used"], 100)

    @patch.object(DesktopCapabilities, "execute")
    @patch("quark.native.request_completion")
    def test_read_only_native_turn_keeps_desktop_press_unavailable_even_if_model_asks(self, completion, action):
        completion.side_effect = [
            {"choices": [{"message": {"tool_calls": [{
                "id": "control", "type": "function",
                "function": {"name": "desktop_press", "arguments": '{"target":"invented"}'},
            }]}}]},
            answer("No action taken."),
        ]
        run("Inspect the app.", Path.cwd(), "http://127.0.0.1:8000/v1", "primary", None, 4, io.StringIO(),
            desktop=DesktopCapabilities(["com.example.Editor"]))
        tool_names = {tool["function"]["name"] for tool in completion.call_args_list[0].args[2]["tools"]}
        self.assertIn("desktop_controls", tool_names)
        self.assertNotIn("desktop_press", tool_names)
        action.assert_not_called()

    @patch("quark.native.request_completion")
    def test_cross_provider_route_only_shares_context_after_destination_approval(self, completion):
        completion.return_value = answer("Reviewed.")
        alternate = ProviderTarget(
            "review", "https://review.example.invalid/v1/chat/completions", "reviewer",
            api_key_env="QUARK_ROUTING_TEST_KEY",
        )
        policy = RoutingPolicy("reviewer", provider=alternate)
        endpoint = "http://127.0.0.1:8000/v1/chat/completions"
        events = io.StringIO()
        approvals = []
        with patch.dict(os.environ, {"QUARK_ROUTING_TEST_KEY": "approved-secondary-key"}):
            run("Review an authentication change.", Path.cwd(), endpoint, "primary", "primary-key", 3, events,
                routing=policy, approve=lambda name, detail: approvals.append((name, detail)) or True)
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0][1]["profile"], "review")
        self.assertNotIn("approved-secondary-key", json.dumps(approvals))
        self.assertEqual(completion.call_args.args[:2], (alternate.endpoint, "approved-secondary-key"))
        self.assertNotIn("primary-key", events.getvalue())
        row = json.loads(events.getvalue())
        self.assertEqual(row["provider_profile"], "review")
        self.assertEqual(row["endpoint"], "https://review.example.invalid/v1")

    @patch("quark.native.request_completion", return_value=answer("Stayed local."))
    def test_declined_advanced_route_stays_primary_and_saved_foreign_history_needs_approval(self, completion):
        endpoint = "http://127.0.0.1:8000/v1/chat/completions"
        alternate = ProviderTarget("review", "https://review.example.invalid/v1/chat/completions", "reviewer")
        policy = RoutingPolicy("reviewer", provider=alternate)
        run("Review an authentication change.", Path.cwd(), endpoint, "primary", None, 3, io.StringIO(),
            routing=policy, approve=lambda *_: False)
        self.assertEqual(completion.call_args.args[0], endpoint)
        completion.reset_mock()
        with self.assertRaisesRegex(RunError, "not authorized"):
            run("Continue.", Path.cwd(), endpoint, "primary", None, 3, io.StringIO(), approve=lambda *_: False,
                history=[{"role": "assistant", "content": "Foreign result",
                          "quark_endpoint": alternate.endpoint, "quark_provider": "review"}])
        completion.assert_not_called()

    @patch("quark.native.request_completion")
    def test_each_fallback_provider_is_approved_and_primary_cap_stops_unknown_spend(self, completion):
        endpoint = "http://127.0.0.1:8000/v1/chat/completions"
        backup = ProviderTarget("backup", "https://backup.example.invalid/v1/chat/completions", "backup")
        completion.side_effect = [ModelUnavailable("fixture"), answer("Backup used.")]
        run("Inspect.", Path.cwd(), endpoint, "primary", None, 3, io.StringIO(),
            fallback_providers=(backup,), approve=lambda *_: True)
        self.assertEqual([call.args[0] for call in completion.call_args_list], [endpoint, backup.endpoint])
        completion.reset_mock()
        completion.side_effect = [ModelUnavailable("fixture"), answer("Should not be called.")]
        with self.assertRaises(ModelUnavailable):
            run("Inspect.", Path.cwd(), endpoint, "primary", None, 3, io.StringIO(),
                dollar_limit=Decimal("0.01"), price_rates={"primary": Rate(Decimal("1"), Decimal("2"))},
                fallback_providers=(backup,), approve=lambda *_: True)
        completion.assert_called_once()

    @patch("quark.native.request_completion", return_value=answer("Complete.", {
        "prompt_tokens": 250, "completion_tokens": 20, "cost_usd": "0.0009",
    }))
    def test_usd_budget_limits_output_and_distinguishes_estimate_from_reported_cost(self, completion):
        endpoint = "http://127.0.0.1:8000/v1/chat/completions"
        rates = {"primary": Rate(Decimal("0.1"), Decimal("2"))}
        events = io.StringIO()
        with self.assertRaisesRegex(RunError, "configured input and output prices"):
            run("Inspect.", Path.cwd(), endpoint, "primary", None, 3, events, dollar_limit=Decimal("0.002"))
        completion.assert_not_called()
        run("Inspect.", Path.cwd(), endpoint, "primary", None, 3, events,
            dollar_limit=Decimal("0.002"), price_rates=rates)
        self.assertLess(completion.call_args.args[2]["max_tokens"], 1000)
        record = json.loads(events.getvalue())
        self.assertEqual(Decimal(record["estimated_cost_usd"]), Decimal("0.000065"))
        self.assertEqual(record["reported_cost_usd"], "0.0009")
        self.assertEqual(record["usd_budget"]["accounted_usd"], "0.0009")

    @patch.object(DesktopCapabilities, "execute")
    @patch("quark.native.request_completion")
    def test_desktop_image_uses_multimodal_content_and_never_falls_back_to_another_provider(self, completion, desktop):
        url = "http://127.0.0.1:8000/v1/chat/completions"
        alternative = ProviderTarget("backup", "https://backup.example.invalid/v1/chat/completions", "backup")
        bitmap = "data:image/png;base64,iVBORw0KGgo="
        completion.side_effect = [
            {"choices": [{"message": {"tool_calls": [{
                "id": "screenshot", "type": "function",
                "function": {"name": "desktop_screenshot", "arguments": '{"window":"fresh"}'},
            }]}}]},
            ModelUnavailable("fixture"),
        ]
        desktop.return_value = {"status": "screenshot_captured", "screenshot": "handle", "image_data_url": bitmap}
        approval = unittest.mock.Mock(return_value=True)
        events = io.StringIO()
        with self.assertRaises(ModelUnavailable):
            run("Inspect a window.", Path.cwd(), url, "primary", None, 4, events,
                desktop=DesktopCapabilities(["com.example.Editor"]), desktop_images=True,
                fallback_providers=(alternative,), approve=approval)
        self.assertEqual([item.args[0] for item in completion.call_args_list], [url, url])
        payload = completion.call_args_list[-1].args[2]
        self.assertNotIn("image_data_url", payload["messages"][-2]["content"])
        self.assertEqual(payload["messages"][-1]["content"][-1], {
            "type": "image_url", "image_url": {"url": bitmap},
        })
        self.assertNotIn(bitmap, events.getvalue())
        approval.assert_not_called()
