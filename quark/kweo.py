"""Kweo's documented local developer API (https://kweo.ai/developers)."""

import http.client
import json
import re
import socket
from contextlib import contextmanager
from errno import ECONNREFUSED
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


KWEO_HOST = "127.0.0.1:7333"
RESPONSE_LIMIT = 128 * 1024
PROVENANCE = {"provider": "Kweo", "host": KWEO_HOST}
UNCERTAIN = " The operation may have taken effect; check Kweo before attempting it again."
API_PERMISSIONS = ("browse", "act", "script", "ai", "agent", "workflows")


class KweoError(ValueError):
    def __init__(self, message: str, kind: str):
        super().__init__(message)
        self.kind = kind


class NoKweoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_id(identifier, label: str = "ID") -> str:
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identifier):
        raise ValueError(f"Expected a valid Kweo {label}.")
    return identifier


def workflow_ref(name: str) -> str:
    if not isinstance(name, str) or not (0 < len(name) <= 200) or not name.isprintable():
        raise ValueError("Expected a Kweo workflow name or ID.")
    # Dot segments are unsafe even when passed through urllib.parse.quote.
    if name in {".", ".."} or any(character in name for character in "/\\"):
        raise ValueError("A workflow name containing a slash must be addressed by ID.")
    return quote(name, safe="")


def object_field(response: dict, name: str) -> dict:
    result = response.get(name)
    if not isinstance(result, dict):
        raise ValueError(f"Kweo did not return the expected {name} object.")
    return result


def list_field(response: dict, name: str) -> list:
    result = response.get(name)
    if not isinstance(result, list):
        raise ValueError(f"Kweo did not return the expected {name} list.")
    return result


def error_message(status: int, code: str) -> str:
    if status == 401:
        return "Kweo rejected the key. Select an authorized developer API key."
    if code == "api_off":
        return "Kweo's developer API is disabled. Enable it in Kweo Settings → Developers."
    if status == 403:
        return "Kweo denied access. Check the key's scope, site settings, or pending approvals in Kweo."
    if status in {404, 410}:
        return "Kweo could not find the resource. The tab or target may be stale, or this API may be unsupported."
    if status == 409:
        return "Kweo could not resolve the operation safely. Refresh the tab or inspect the run in Kweo."
    if 300 <= status < 400:
        return "Kweo returned a redirect; requests stay on the local developer endpoint."
    return f"Kweo refused the request (HTTP {status})."


class Kweo:
    def __init__(self, browser_key: str | None, no_redirects=None):
        self.browser_key = browser_key
        self.browser_http = build_opener(ProxyHandler({}), no_redirects or NoKweoRedirects())

    @contextmanager
    def _response(self, route: str, body: dict | None = None, *, method: str | None = None,
                  accept: str = "application/json", timeout: float = 15):
        key = self.browser_key
        if not key or not key.isascii() or not key.isprintable() or " " in key:
            raise KweoError("Select a printable Kweo developer API key via an environment variable.", "key_required")
        if not route.startswith("/") or route.startswith("//") or "#" in route:
            raise ValueError("Invalid local Kweo API route.")
        data = json.dumps(body, allow_nan=False).encode() if body is not None else None
        request = Request(f"http://{KWEO_HOST}/v1{route}", data=data, method=method, headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": accept,
        })
        changes_state = request.get_method() != "GET" and route != "/workflows/validate"
        uncertain = UNCERTAIN if changes_state else ""
        try:
            with self.browser_http.open(request, timeout=timeout) as response:
                yield response
        except HTTPError as exc:
            code = ""
            try:
                error = json.loads(exc.read(4096))
                if isinstance(error, dict) and isinstance(error.get("error"), dict):
                    code = error["error"].get("code")
            except (ValueError, RecursionError, OSError, http.client.HTTPException):
                pass
            finally:
                exc.close()
            ambiguous_outcome = exc.code >= 500 or exc.code == 408 or 300 <= exc.code < 400
            kind = {401: "unauthorized", 403: "forbidden", 404: "not_found", 410: "not_found"}.get(exc.code, "http")
            if code == "api_off":
                kind = "api_off"
            raise KweoError(error_message(exc.code, code) + (uncertain if ambiguous_outcome else ""), kind) from None
        except (OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, ConnectionRefusedError) or getattr(reason, "errno", None) == ECONNREFUSED:
                kind = "not_listening"
            elif isinstance(reason, (TimeoutError, socket.timeout)):
                kind = "timeout"
            else:
                kind = "unavailable"
            raise KweoError(
                "Kweo is unavailable or timed out. Confirm it is open and its developer API is enabled." + uncertain,
                kind,
            ) from None

    def kweo(self, route: str, body: dict | None = None, *, method: str | None = None,
             yaml: bool = False) -> dict | str:
        changes_state = (method or ("POST" if body is not None else "GET")) != "GET" and route != "/workflows/validate"
        uncertain = UNCERTAIN if changes_state else ""
        with self._response(route, body, method=method, accept="*/*" if yaml else "application/json") as response:
            raw = response.read(RESPONSE_LIMIT + 1)
        if len(raw) > RESPONSE_LIMIT:
            raise ValueError("Kweo response exceeded the size limit." + uncertain)
        try:
            if yaml:
                return raw.decode("utf-8")
            result = json.loads(raw) if raw else ({} if method == "DELETE" else None)
        except (ValueError, RecursionError):
            raise ValueError("Kweo returned an invalid response." + uncertain) from None
        if not isinstance(result, dict) or (changes_state and result.get("ok") is False) or result.get("error"):
            raise ValueError("Kweo did not confirm the request." + uncertain)
        return result

    def run_events(self, route: str, *, timeout: float = 60):
        """Read one local event stream. Reconnecting is always an explicit new request."""
        if not re.fullmatch(r"/(?:agent/runs|workflow-runs)/[A-Za-z0-9_-]{1,128}/events", route):
            raise ValueError("Invalid Kweo run event route.")
        with self._response(route, accept="text/event-stream", timeout=timeout) as response:
            if response.headers.get_content_type() != "text/event-stream":
                raise ValueError("Kweo did not return an event stream.")
            event, data, size = "message", [], 0
            while line := response.readline(RESPONSE_LIMIT + 1):
                if len(line) > RESPONSE_LIMIT:
                    raise ValueError("A Kweo event line exceeded the size limit.")
                try:
                    text = line.decode("utf-8").rstrip("\r\n")
                except UnicodeDecodeError:
                    raise ValueError("Kweo sent an invalid event stream.") from None
                if not text:
                    if data:
                        try:
                            payload = json.loads("\n".join(data))
                        except (ValueError, RecursionError):
                            raise ValueError("Kweo sent an invalid run event.") from None
                        if not isinstance(payload, dict):
                            raise ValueError("Kweo sent an invalid run event.")
                        yield event, payload
                    event, data, size = "message", [], 0
                elif text.startswith("event:"):
                    event = text[6:].lstrip(" ")[:128] or "message"
                elif text.startswith("data:"):
                    size += len(line)
                    if size > RESPONSE_LIMIT:
                        raise ValueError("A Kweo run event exceeded the size limit.")
                    value = text[5:]
                    data.append(value.removeprefix(" "))

    def version_status(self) -> dict:
        status = self.kweo("/status")
        version = status.get("kweo")
        if not isinstance(version, str) or not re.fullmatch(r"\d{1,4}\.\d{1,4}(?:[.\w+-]{0,32})", version, re.ASCII):
            raise ValueError("Kweo did not report a recognized developer API version.")
        result = {**PROVENANCE, "version": version}
        # A build may not report scopes. Don't infer permissions from its version.
        if isinstance(status.get("permissions"), list):
            result["permissions"] = [
                name for name in API_PERMISSIONS
                if name in status["permissions"] or "*" in status["permissions"]
            ]
        major, minor = re.match(r"(\d+)\.(\d+)", version).groups()
        api_version = int(major), int(minor)
        available = {
            "browse": (5, 0), "act": (5, 0), "agent": (5, 0), "workflows": (5, 1),
        }
        result["features"] = {
            feature: ("unsupported_version" if api_version < minimum else
                      "permission_unknown" if "permissions" not in result else
                      "allowed_by_key" if feature in result["permissions"] else "permission_required")
            for feature, minimum in available.items()
        }
        return result

    def require_workflows(self) -> None:
        status = self.version_status()
        if status["features"]["workflows"] == "unsupported_version":
            raise ValueError("Kweo workflows require developer API version 5.1 or later.")
        if status["features"]["workflows"] == "permission_required":
            raise ValueError("The Kweo key lacks the workflows permission.")
