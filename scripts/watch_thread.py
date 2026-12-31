#!/usr/bin/env python3
"""Wait until a T3 Code thread needs attention, without spending any LLM tokens.

Polls ``t3_thread_read`` and prints exactly one compact JSON line when the thread
has a pending request, finished a run, the timeout expired, or polling keeps
failing. It uses whichever transport T3 Code gives the calling session:

- ACP agents: ``T3_ACP_MCP_CALL`` or ``T3_ACP_MCP_NODE`` (``acp-mcp-call``).
- Pi sessions: ``T3_MCP_URL`` and ``T3_MCP_BEARER_TOKEN`` (MCP over loopback HTTP).

Exit codes: 0 = pending_request / terminal, 1 = error, 2 = timeout.

Server error text, child output and environment variables are never printed:
they may carry credentials.
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import math
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

TOOL_NAME = "t3_thread_read"  # read-only; the only tool this script can call
MCP_PROTOCOL_VERSION = "2025-06-18"
TERMINAL_STATUSES = frozenset(
    {"completed", "failed", "interrupted", "cancelled", "rolled_back", "idle"}
)
KNOWN_STATUSES = TERMINAL_STATUSES | {"preparing", "queued", "starting", "running", "waiting"}
# The only server fields printed: an enum, counts and a flag, never free text that
# could carry a credential.
OUTPUT_FIELDS = ("status", "runCount", "pendingRequestCount", "settled")
DEFAULT_INTERVAL = 60.0
MIN_INTERVAL = 15.0
DEFAULT_TIMEOUT = 1800.0
DEFAULT_MAX_ERRORS = 3
MAX_RPC_SECONDS = 60.0
MIN_RPC_SECONDS = 10.0
CLEANUP_SECONDS = 2.0
FATAL_REASONS = frozenset({"transport_unavailable", "endpoint_not_allowed"})
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_TIMEOUT = 2


class PollError(Exception):
    """A failed poll. The message is a fixed reason code, never external text."""


def build_command(
    env: Mapping[str, str], os_name: str, arguments_json: str
) -> tuple[list[str], str | None, dict[str, str]]:
    """Return (argv, stdin text, environment overrides) for one tool call."""
    launcher = env.get("T3_ACP_MCP_CALL")
    node = env.get("T3_ACP_MCP_NODE")
    if launcher and (os_name == "nt" or not node):
        # Windows shells strip quotes from JSON arguments, so T3 documents stdin.
        return [launcher, TOOL_NAME, "-"], arguments_json, {}
    if node:
        entrypoint = env.get("T3_ACP_MCP_ENTRYPOINT")  # unset for standalone builds
        argv = [node, *([entrypoint] if entrypoint else []), "acp-mcp-call", TOOL_NAME]
        return [*argv, arguments_json], None, {"ELECTRON_RUN_AS_NODE": "1"}
    raise PollError("transport_unavailable")


def call_tool(
    arguments: Mapping[str, Any],
    env: Mapping[str, str],
    os_name: str,
    rpc_timeout: float,
    run: Callable[..., Any] = subprocess.run,
) -> Any:
    """Call ``t3_thread_read`` once and return the decoded CallToolResult."""
    if env.get("T3_ACP_MCP_CALL") or env.get("T3_ACP_MCP_NODE"):
        # subprocess.run kills the child at rpc_timeout; the outer bound covers the rest.
        return _within(
            rpc_timeout + CLEANUP_SECONDS,
            lambda: acp_call_tool(arguments, env, os_name, rpc_timeout, run),
        )
    endpoint, token = env.get("T3_MCP_URL"), env.get("T3_MCP_BEARER_TOKEN")
    if endpoint and token:
        return http_call_tool(arguments, endpoint, token, rpc_timeout)
    raise PollError("transport_unavailable")


def acp_call_tool(
    arguments: Mapping[str, Any],
    env: Mapping[str, str],
    os_name: str,
    rpc_timeout: float,
    run: Callable[..., Any] = subprocess.run,
) -> Any:
    """Run one ``acp-mcp-call``."""
    # ensure_ascii keeps the payload intact through Windows console code pages.
    argv, stdin_text, extra_env = build_command(env, os_name, json.dumps(dict(arguments)))
    # Files instead of pipes: on Windows a blocked stdin write, or a grandchild of a
    # killed .cmd launcher holding stdout open, would outlive the timeout.
    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout:
        stdin.write((stdin_text or "").encode("ascii"))
        stdin.seek(0)
        try:
            completed = run(
                argv,
                stdin=stdin,
                stdout=stdout,
                stderr=subprocess.DEVNULL,
                env={**env, **extra_env},
                timeout=rpc_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise PollError("rpc_timeout") from None
        except (OSError, ValueError):
            raise PollError("launch_failed") from None
        if completed.returncode != 0:
            raise PollError("rpc_failed")
        stdout.seek(0)
        raw = stdout.read()
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise PollError("invalid_response") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib would resend the Authorization header to the redirect target.
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def loopback_url(endpoint: str) -> str:
    """Return the URL to send the bearer token to, only if it stays on this machine.

    Names (including ``localhost``) are refused because resolution decides where they
    lead; T3 Code builds the endpoint from an IP address.
    """
    try:
        parts = urllib.parse.urlsplit(endpoint)
        # "%" rejects IPv6 zone ids, which urllib would decode after this check.
        if parts.scheme not in ("http", "https") or "@" in parts.netloc or "%" in parts.netloc:
            raise ValueError
        address = ipaddress.ip_address(parts.hostname or "")
        if not address.is_loopback:
            raise ValueError
        host = f"[{address}]" if address.version == 6 else str(address)
        port = "" if parts.port is None else f":{parts.port}"
    except ValueError:
        raise PollError("endpoint_not_allowed") from None
    return f"{parts.scheme}://{host}{port}{parts.path}"


def http_call_tool(
    arguments: Mapping[str, Any],
    endpoint: str,
    token: str,
    rpc_timeout: float,
    clock: Callable[[], float] = time.monotonic,
) -> Any:
    """Call the tool over one short-lived MCP streamable HTTP session.

    Socket timeouts apply per operation, so the whole exchange also runs under one
    deadline in a worker thread.
    """
    url = loopback_url(endpoint)
    # An empty ProxyHandler keeps HTTP_PROXY from receiving the token.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    deadline = clock() + rpc_timeout
    headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": token if token.startswith("Bearer ") else f"Bearer {token}",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
    }

    def send(method: str, params: Mapping[str, Any], request_id: int | None) -> Any:
        remaining = deadline - clock()
        if remaining <= 0:
            raise PollError("rpc_timeout")
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": dict(params)}
        if request_id is not None:
            body["id"] = request_id
        request = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
        )
        with opener.open(request, timeout=remaining) as response:
            session = response.headers.get("Mcp-Session-Id")
            if session:
                headers["Mcp-Session-Id"] = session
            if request_id is None:
                return None
            if "text/event-stream" in response.headers.get("Content-Type", ""):
                # Stop at our reply: the server may keep the stream open.
                message = None
                for line in response:
                    if clock() > deadline:
                        raise PollError("rpc_timeout")
                    if line.startswith(b"data:") and line[5:].strip():
                        event = json.loads(line[5:])
                        if isinstance(event, dict) and event.get("id") == request_id:
                            message = event
                            break
            else:
                message = json.loads(response.read())
        if not isinstance(message, dict) or message.get("id") != request_id:
            raise PollError("invalid_response")
        if "error" in message:
            raise PollError("rpc_failed")
        return message.get("result")

    def exchange() -> Any:
        try:
            client = {"name": "t3-iris-watch-thread", "version": "1.0.0"}
            send(
                "initialize",
                {"protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": client},
                1,
            )
            send("notifications/initialized", {}, None)
            return send("tools/call", {"name": TOOL_NAME, "arguments": dict(arguments)}, 2)
        except urllib.error.HTTPError as error:
            error.close()
            raise PollError("rpc_failed") from None
        except TimeoutError:
            raise PollError("rpc_timeout") from None
        except (OSError, http.client.HTTPException):
            raise PollError("rpc_failed") from None
        except ValueError:
            raise PollError("invalid_response") from None

    def end_session() -> None:
        # Each poll opens its own session, so end it on the server.
        if "Mcp-Session-Id" in headers:
            _end_session(opener, url, headers)

    return _within(rpc_timeout, exchange, end_session)


def _within(
    seconds: float, work: Callable[[], Any], cleanup: Callable[[], None] | None = None
) -> Any:
    """Return work() or raise rpc_timeout. A slow cleanup never discards the result."""
    outcome: queue.SimpleQueue[tuple[Any, BaseException | None]] = queue.SimpleQueue()

    def target() -> None:
        try:
            outcome.put((work(), None))
        except BaseException as error:  # noqa: BLE001 - re-raised on the caller's thread
            outcome.put((None, error))
        if cleanup is not None:
            cleanup()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    try:
        result, error = outcome.get(timeout=seconds)
    except queue.Empty:
        raise PollError("rpc_timeout") from None
    thread.join(CLEANUP_SECONDS)
    if error is not None:
        raise error
    return result


def _end_session(
    opener: urllib.request.OpenerDirector, endpoint: str, headers: Mapping[str, str]
) -> None:
    request = urllib.request.Request(endpoint, headers=dict(headers), method="DELETE")
    try:
        opener.open(request, timeout=CLEANUP_SECONDS).close()
    except urllib.error.HTTPError as error:
        error.close()
    except (OSError, ValueError, http.client.HTTPException):
        pass  # best effort; the poll result already stands


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def parse_snapshot(result: object) -> dict[str, Any]:
    """Extract the watched thread fields from a CallToolResult."""
    if not isinstance(result, dict):
        raise PollError("invalid_response")
    if result.get("isError"):
        raise PollError("tool_error")
    payload = result.get("structuredContent")
    if payload is None:
        try:
            payload = json.loads(result["content"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError):
            raise PollError("invalid_response") from None
    thread = payload.get("thread") if isinstance(payload, dict) else None
    if not isinstance(thread, dict):
        raise PollError("invalid_response")
    status = thread.get("status")
    run_count = thread.get("runCount")
    pending = thread.get("pendingRequestCount")
    # activeRunId must be present: a missing key is not proof that nothing runs.
    if (
        not isinstance(status, str)
        or status not in KNOWN_STATUSES
        or not _is_count(run_count)
        or not _is_count(pending)
        or "activeRunId" not in thread
        or not isinstance(thread["activeRunId"], (str, type(None)))
    ):
        raise PollError("invalid_response")
    settled = thread.get("settled")
    return {
        "status": status,
        "runCount": run_count,
        "pendingRequestCount": pending,
        "activeRunId": thread["activeRunId"],
        "settled": settled if isinstance(settled, bool) else None,
    }


def classify(snapshot: Mapping[str, Any], baseline_run_count: int | None) -> str | None:
    """Return the event name for a snapshot, or None to keep waiting."""
    if snapshot["pendingRequestCount"] > 0:
        return "pending_request"
    if snapshot["activeRunId"] is not None or snapshot["status"] not in TERMINAL_STATUSES:
        return None
    if baseline_run_count is not None and snapshot["runCount"] < baseline_run_count:
        return None
    return "terminal"


def watch(
    poll: Callable[[float], dict[str, Any]],
    *,
    interval: float,
    timeout: float,
    max_errors: int,
    baseline_run_count: int | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[int, dict[str, Any]]:
    """Poll until something needs attention. Returns (exit code, event).

    The state is checked once more at the deadline, so the call can end
    MIN_RPC_SECONDS plus cleanup after ``timeout``.
    """
    deadline = clock() + timeout
    errors = 0
    public: dict[str, Any] = {}
    while True:
        rpc_timeout = min(MAX_RPC_SECONDS, max(MIN_RPC_SECONDS, deadline - clock()))
        try:
            snapshot = poll(rpc_timeout)
        except PollError as error:
            errors += 1
            # Configuration errors cannot heal while this process runs.
            if str(error) in FATAL_REASONS or errors >= max_errors:
                return EXIT_ERROR, {"event": "error", "reason": str(error), "errors": errors}
        else:
            errors = 0
            public = {name: snapshot[name] for name in OUTPUT_FIELDS}
            event = classify(snapshot, baseline_run_count)
            if event:
                return EXIT_OK, {"event": event, **public}
        remaining = deadline - clock()
        if remaining <= 0:
            return EXIT_TIMEOUT, {"event": "timeout", **public, "errors": errors}
        sleep(min(interval, remaining))


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        # argparse exits 2 by default, which here would read as "timeout".
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        print(_compact({"event": "error", "reason": "invalid_arguments"}))
        raise SystemExit(EXIT_ERROR)


def _number(minimum: float) -> Callable[[str], float]:
    def parse(text: str) -> float:
        value = float(text)
        if not math.isfinite(value) or value < minimum:
            raise argparse.ArgumentTypeError(f"must be a number >= {minimum:g}")
        return value

    return parse


def _integer(minimum: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        value = int(text)
        if value < minimum:
            raise argparse.ArgumentTypeError(f"must be an integer >= {minimum}")
        return value

    return parse


def _compact(event: Mapping[str, Any]) -> str:
    return json.dumps(event, separators=(",", ":"))


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="watch_thread.py",
        description="Wait for a T3 thread to need attention (0 LLM tokens).",
    )
    parser.add_argument("--thread-id", required=True)
    parser.add_argument("--environment-id", help="linked environment that owns the thread")
    parser.add_argument("--interval", type=_number(MIN_INTERVAL), default=DEFAULT_INTERVAL)
    parser.add_argument("--timeout", type=_number(0), default=DEFAULT_TIMEOUT)
    parser.add_argument(
        "--baseline-run-count",
        type=_integer(0),
        help="report terminal only once runCount reaches this value",
    )
    parser.add_argument("--max-errors", type=_integer(1), default=DEFAULT_MAX_ERRORS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    target = {"threadId": args.thread_id}
    if args.environment_id:
        target["environmentId"] = args.environment_id
    env = dict(os.environ)

    def poll(rpc_timeout: float) -> dict[str, Any]:
        return parse_snapshot(call_tool({**target, "limit": 1}, env, os.name, rpc_timeout))

    try:
        code, event = watch(
            poll,
            interval=args.interval,
            timeout=args.timeout,
            max_errors=args.max_errors,
            baseline_run_count=args.baseline_run_count,
        )
    except KeyboardInterrupt:
        code, event = EXIT_ERROR, {"event": "error", "reason": "interrupted"}
    except Exception:  # noqa: BLE001 - a traceback could echo environment-derived values
        code, event = EXIT_ERROR, {"event": "error", "reason": "internal_error"}
    print(_compact({"event": event.pop("event"), **target, **event}), flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
