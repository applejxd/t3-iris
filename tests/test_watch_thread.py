from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import watch_thread  # noqa: E402

SECRET = "s3cret-do-not-print"
T3_VARS = ("T3_ACP_MCP_CALL", "T3_ACP_MCP_NODE", "T3_ACP_MCP_ENTRYPOINT", "T3_MCP_URL", "T3_MCP_BEARER_TOKEN")


def thread_fields(**overrides: object) -> dict:
    fields = {
        "status": "running",
        "runCount": 1,
        "pendingRequestCount": 0,
        "activeRunId": "run-1",
        "settled": False,
    }
    return {**fields, **overrides}


def tool_result(**overrides: object) -> dict:
    return {"structuredContent": {"thread": thread_fields(**overrides)}, "content": []}


class CommandTests(unittest.TestCase):
    def test_posix_node_with_and_without_entrypoint(self) -> None:
        env = {"T3_ACP_MCP_NODE": "node", "T3_ACP_MCP_ENTRYPOINT": "t3.js"}
        argv, stdin, extra = watch_thread.build_command(env, "posix", '{"a":1}')
        self.assertEqual(argv, ["node", "t3.js", "acp-mcp-call", "t3_thread_read", '{"a":1}'])
        self.assertIsNone(stdin)
        self.assertEqual(extra, {"ELECTRON_RUN_AS_NODE": "1"})
        argv, _, _ = watch_thread.build_command({"T3_ACP_MCP_NODE": "t3"}, "posix", "{}")
        self.assertEqual(argv, ["t3", "acp-mcp-call", "t3_thread_read", "{}"])

    def test_windows_prefers_call_launcher_with_stdin(self) -> None:
        env = {"T3_ACP_MCP_CALL": "call.cmd", "T3_ACP_MCP_NODE": "node"}
        argv, stdin, extra = watch_thread.build_command(env, "nt", '{"a":1}')
        self.assertEqual((argv, stdin, extra), (["call.cmd", "t3_thread_read", "-"], '{"a":1}', {}))
        # POSIX prefers NODE; each platform falls back to whichever exists.
        self.assertEqual(watch_thread.build_command(env, "posix", "{}")[0][0], "node")
        self.assertEqual(watch_thread.build_command({"T3_ACP_MCP_CALL": "c"}, "posix", "{}")[0][0], "c")
        self.assertEqual(watch_thread.build_command({"T3_ACP_MCP_NODE": "n"}, "nt", "{}")[0][0], "n")

    def test_missing_transport(self) -> None:
        for env in ({}, {"T3_MCP_URL": "http://127.0.0.1:1/mcp"}, {"T3_MCP_BEARER_TOKEN": SECRET}):
            with self.subTest(env=sorted(env)), self.assertRaisesRegex(watch_thread.PollError, "^transport_unavailable$"):
                watch_thread.call_tool({}, env, "posix", 1)


class AcpCallTests(unittest.TestCase):
    ENV: ClassVar = {"T3_ACP_MCP_NODE": "node", "T3_ACP_MCP_AUTHORIZATION": SECRET}

    def call(self, run: object) -> object:
        return watch_thread.call_tool({"threadId": "t"}, self.ENV, "posix", 1, run=run)

    def test_reads_stdout_and_inherits_environment(self) -> None:
        seen: dict = {}

        def run(argv: list, **kwargs: object) -> subprocess.CompletedProcess:
            seen.update(kwargs, argv=argv)
            kwargs["stdout"].write(json.dumps(tool_result()).encode())  # type: ignore[attr-defined]
            return subprocess.CompletedProcess(argv, 0)

        self.assertEqual(self.call(run), tool_result())
        self.assertEqual(seen["env"]["T3_ACP_MCP_AUTHORIZATION"], SECRET)
        self.assertEqual(seen["env"]["ELECTRON_RUN_AS_NODE"], "1")
        self.assertEqual(seen["stderr"], subprocess.DEVNULL)
        self.assertNotIn(SECRET, " ".join(seen["argv"]))

    def test_total_time_is_bounded_even_if_run_is_not(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        shorter = mock.patch.object(watch_thread, "CLEANUP_SECONDS", 0.1)
        with shorter, self.assertRaisesRegex(watch_thread.PollError, "^rpc_timeout$"):
            watch_thread.call_tool({}, self.ENV, "posix", 0.1, run=lambda *a, **k: release.wait(10))

    def test_failures_become_fixed_reason_codes(self) -> None:
        def nonzero(argv: list, **kwargs: object) -> subprocess.CompletedProcess:
            kwargs["stdout"].write(SECRET.encode())  # type: ignore[attr-defined]
            return subprocess.CompletedProcess(argv, 1)

        def garbage(argv: list, **kwargs: object) -> subprocess.CompletedProcess:
            kwargs["stdout"].write(SECRET.encode())  # type: ignore[attr-defined]
            return subprocess.CompletedProcess(argv, 0)

        cases = {
            "rpc_failed": nonzero,
            "invalid_response": garbage,
            "rpc_timeout": mock.Mock(side_effect=subprocess.TimeoutExpired([SECRET], 1)),
            "launch_failed": mock.Mock(side_effect=FileNotFoundError(SECRET)),
        }
        for reason, run in cases.items():
            with self.subTest(reason=reason):
                with self.assertRaises(watch_thread.PollError) as caught:
                    self.call(run)
                self.assertEqual(str(caught.exception), reason)


class ParseTests(unittest.TestCase):
    def test_structured_content_and_text_fallback(self) -> None:
        expected = thread_fields()
        self.assertEqual(watch_thread.parse_snapshot(tool_result()), expected)
        text = json.dumps({"thread": {**thread_fields(), "title": "ignored"}})
        fallback = {"content": [{"type": "text", "text": text}]}
        self.assertEqual(watch_thread.parse_snapshot(fallback), expected)

    def test_rejects_errors_and_incomplete_threads(self) -> None:
        missing_active = tool_result()
        del missing_active["structuredContent"]["thread"]["activeRunId"]
        cases = [
            ("tool_error", {"isError": True, "content": [{"type": "text", "text": SECRET}]}),
            ("invalid_response", []),
            ("invalid_response", {"content": []}),
            ("invalid_response", {"structuredContent": {}}),
            ("invalid_response", missing_active),
            ("invalid_response", tool_result(runCount=True)),
            ("invalid_response", tool_result(pendingRequestCount=None)),
            ("invalid_response", tool_result(status=SECRET)),
        ]
        for reason, result in cases:
            with self.subTest(result=result):
                with self.assertRaises(watch_thread.PollError) as caught:
                    watch_thread.parse_snapshot(result)
                self.assertEqual(str(caught.exception), reason)


class WatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def watch(self, polls: list, **overrides: object) -> tuple[int, dict]:
        """Each entry of polls is a thread dict or an error reason; the last repeats."""
        remaining = list(polls)

        def poll(rpc_timeout: float) -> dict:
            item = remaining.pop(0) if len(remaining) > 1 else remaining[0]
            if isinstance(item, str):
                raise watch_thread.PollError(item)
            return item

        options = {"interval": 60.0, "timeout": 150.0, "max_errors": 3, **overrides}
        return watch_thread.watch(poll, clock=lambda: self.now, sleep=self.sleep, **options)  # type: ignore[arg-type]

    def test_pending_request_wins_over_terminal(self) -> None:
        done = thread_fields(status="completed", activeRunId=None, pendingRequestCount=1)
        code, event = self.watch([thread_fields(), done])
        self.assertEqual((code, event["event"], event["pendingRequestCount"]), (0, "pending_request", 1))
        self.assertEqual(self.sleeps, [60.0])

    def test_terminal_statuses_need_no_active_run(self) -> None:
        for status in ("completed", "failed", "interrupted", "cancelled", "rolled_back", "idle"):
            with self.subTest(status=status):
                code, event = self.watch([thread_fields(status=status, activeRunId=None)])
                self.assertEqual((code, event["event"]), (0, "terminal"))
                self.assertIsNone(watch_thread.classify(thread_fields(status=status), None))
        for status in ("queued", "preparing", "starting", "running", "waiting"):
            with self.subTest(status=status):
                self.assertIsNone(watch_thread.classify(thread_fields(status=status, activeRunId=None), None))

    def test_baseline_run_count_skips_the_previous_run(self) -> None:
        old = thread_fields(status="completed", activeRunId=None, runCount=2)
        new = {**old, "runCount": 3}
        code, event = self.watch([old, new], baseline_run_count=3)
        self.assertEqual((code, event["event"], event["runCount"]), (0, "terminal", 3))
        self.assertEqual(self.sleeps, [60.0])

    def test_timeout_clips_the_last_sleep(self) -> None:
        code, event = self.watch([thread_fields()])
        self.assertEqual((code, event["event"], event["status"]), (2, "timeout", "running"))
        self.assertEqual(self.sleeps, [60.0, 60.0, 30.0])

    def test_rpc_budget_shrinks_toward_the_deadline(self) -> None:
        budgets: list[float] = []

        def poll(rpc_timeout: float) -> dict:
            budgets.append(rpc_timeout)
            return thread_fields()

        watch_thread.watch(
            poll, interval=60.0, timeout=150.0, max_errors=3, clock=lambda: self.now, sleep=self.sleep
        )
        # The final check at the deadline gets only the fixed grace.
        self.assertEqual(budgets, [60.0, 60.0, 30.0, 10.0])
        self.assertEqual(self.now, 150.0)

    def test_consecutive_errors(self) -> None:
        code, event = self.watch(["rpc_failed"])
        self.assertEqual(code, 1)
        self.assertEqual(event, {"event": "error", "reason": "rpc_failed", "errors": 3})

    def test_success_resets_the_error_count(self) -> None:
        polls = ["rpc_failed", "rpc_failed", thread_fields(), "rpc_failed", "rpc_failed", thread_fields()]
        code, event = self.watch(polls, timeout=1000.0, interval=200.0)
        self.assertEqual((code, event["event"]), (2, "timeout"))

    def test_configuration_errors_fail_at_once(self) -> None:
        for reason in ("transport_unavailable", "endpoint_not_allowed"):
            with self.subTest(reason=reason):
                self.assertEqual(self.watch([reason])[1]["errors"], 1)
        self.assertEqual(self.sleeps, [])


class FakeMcp(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass

    def reply(self, status: int, body: bytes = b"", **headers: str) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self.server.log.append(("GET", dict(self.headers), None))  # type: ignore[attr-defined]
        self.reply(200)

    def do_DELETE(self) -> None:
        self.server.log.append(("DELETE", dict(self.headers), None))  # type: ignore[attr-defined]
        if self.server.mode == "slow_delete":  # type: ignore[attr-defined]
            self.server.release.wait(10)  # type: ignore[attr-defined]
        self.reply(200)

    def do_POST(self) -> None:
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.log.append((message["method"], dict(self.headers), message))  # type: ignore[attr-defined]
        mode = self.server.mode  # type: ignore[attr-defined]
        if mode == "redirect":
            # urllib follows a 302 after POST by default, resending Authorization.
            self.reply(302, Location=self.server.location)  # type: ignore[attr-defined]
        elif mode == "trickle":
            # Every read succeeds within the socket timeout, yet the body never completes.
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            with contextlib.suppress(OSError):
                for _ in range(100):
                    if self.server.release.wait(0.05):  # type: ignore[attr-defined]
                        break
                    self.wfile.write(b" ")
        elif mode == "unauthorized":
            self.reply(401, SECRET.encode())
        elif "id" not in message:
            self.reply(202)
        else:
            result = tool_result() if message["method"] == "tools/call" else {}
            reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
            if mode == "rpc_error":
                reply = {"jsonrpc": "2.0", "id": message["id"], "error": {"message": SECRET}}
            if mode == "sse":
                body = f"event: message\ndata: {json.dumps(reply)}\n\n".encode()
                self.reply(200, body, Content_Type="text/event-stream", Mcp_Session_Id="session-1")
            else:
                self.reply(200, json.dumps(reply).encode(), Content_Type="application/json", Mcp_Session_Id="session-1")


class HttpTransportTests(unittest.TestCase):
    def serve(self, mode: str) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeMcp)
        server.mode, server.log, server.release = mode, [], threading.Event()  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.release.set)  # type: ignore[attr-defined]
        return server

    def call(self, server: ThreadingHTTPServer) -> object:
        env = {"T3_MCP_URL": f"http://127.0.0.1:{server.server_port}/mcp", "T3_MCP_BEARER_TOKEN": SECRET}
        return watch_thread.call_tool({"threadId": "t", "limit": 1}, env, "posix", 5)

    def test_session_flow_with_json_and_sse(self) -> None:
        for mode in ("json", "sse"):
            with self.subTest(mode=mode):
                server = self.serve(mode)
                self.assertEqual(self.call(server), tool_result())
                log = server.log  # type: ignore[attr-defined]
                self.assertEqual(
                    [entry[0] for entry in log],
                    ["initialize", "notifications/initialized", "tools/call", "DELETE"],
                )
                self.assertEqual({entry[1]["Authorization"] for entry in log}, {f"Bearer {SECRET}"})
                self.assertEqual(log[2][1]["Mcp-Session-Id"], "session-1")
                self.assertEqual(
                    log[2][2]["params"], {"name": "t3_thread_read", "arguments": {"threadId": "t", "limit": 1}}
                )

    def test_server_errors_are_reduced_to_reason_codes(self) -> None:
        for mode in ("unauthorized", "rpc_error"):
            with self.subTest(mode=mode):
                with self.assertRaises(watch_thread.PollError) as caught:
                    self.call(self.serve(mode))
                self.assertEqual(str(caught.exception), "rpc_failed")

    def test_redirect_is_not_followed(self) -> None:
        target = self.serve("json")
        server = self.serve("redirect")
        server.location = f"http://127.0.0.1:{target.server_port}/mcp"  # type: ignore[attr-defined]
        with self.assertRaises(watch_thread.PollError):
            self.call(server)
        self.assertEqual(target.log, [])  # type: ignore[attr-defined]

    def test_proxy_environment_is_ignored(self) -> None:
        proxy = self.serve("json")
        url = f"http://127.0.0.1:{proxy.server_port}"
        server = self.serve("json")
        with mock.patch.dict(os.environ, {"HTTP_PROXY": url, "http_proxy": url, "NO_PROXY": "", "no_proxy": ""}):
            self.call(server)
        self.assertEqual(proxy.log, [])  # type: ignore[attr-defined]

    def test_total_time_is_bounded(self) -> None:
        server = self.serve("trickle")
        url = f"http://127.0.0.1:{server.server_port}/mcp"
        started = time.monotonic()
        with self.assertRaisesRegex(watch_thread.PollError, "^rpc_timeout$"):
            watch_thread.http_call_tool({}, url, SECRET, 0.3)
        self.assertLess(time.monotonic() - started, 3)

    def test_slow_session_cleanup_keeps_the_result(self) -> None:
        server = self.serve("slow_delete")
        url = f"http://127.0.0.1:{server.server_port}/mcp"
        self.assertEqual(watch_thread.http_call_tool({}, url, SECRET, 0.5), tool_result())

    def test_only_loopback_receives_the_token(self) -> None:
        for allowed in ("http://127.0.0.1:1/mcp", "http://[::1]:1/mcp"):
            self.assertEqual(watch_thread.loopback_url(allowed), allowed)
        for refused in (
            "http://localhost/mcp",
            "http://[::1%25lo]:1/mcp",
            "http://127.0.0.1:port/mcp",
            "http://203.0.113.5/mcp",
            "http://example.invalid/mcp",
            "http://localhost.example.invalid/mcp",
            "http://u:p@127.0.0.1/mcp",
            "file:///mcp",
            "http://[broken/mcp",
        ):
            with self.subTest(url=refused), mock.patch("urllib.request.build_opener") as opener:
                with self.assertRaisesRegex(watch_thread.PollError, "^endpoint_not_allowed$"):
                    watch_thread.http_call_tool({}, refused, SECRET, 1)
                opener.assert_not_called()

    def test_malformed_token_is_not_echoed(self) -> None:
        with self.assertRaises(watch_thread.PollError) as caught:
            watch_thread.http_call_tool({}, "http://127.0.0.1:1/mcp", SECRET + "\nx", 1)
        self.assertNotIn(SECRET, str(caught.exception))


class MainTests(unittest.TestCase):
    def run_main(self, argv: list, env: dict) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        base = {key: value for key, value in os.environ.items() if key not in T3_VARS}
        patched = mock.patch.dict(os.environ, {**base, **env}, clear=True)
        with patched, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = watch_thread.main(argv)
            except SystemExit as error:
                code = int(error.code or 0)
        return code, out.getvalue(), err.getvalue()

    def fake_t3(self, directory: str, body: str) -> Path:
        script = Path(directory) / "fake_t3.py"
        script.write_text("import json, os, sys\n" + body, encoding="utf-8")
        return script

    ECHO = (
        "raw = sys.stdin.read() if sys.argv[-1] == '-' else sys.argv[-1]\n"
        "args = json.loads(raw)\n"
        "assert args == {'threadId': 't', 'environmentId': 'e', 'limit': 1}, args\n"
        "thread = {'status': 'completed', 'runCount': 4, 'pendingRequestCount': 0,"
        " 'activeRunId': None, 'settled': True}\n"
        "print(json.dumps({'structuredContent': {'thread': thread}}))\n"
    )
    EXPECTED: ClassVar = {
        "event": "terminal",
        "threadId": "t",
        "environmentId": "e",
        "status": "completed",
        "runCount": 4,
        "pendingRequestCount": 0,
        "settled": True,
    }

    def test_real_subprocess_prints_one_json_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"T3_ACP_MCP_NODE": sys.executable, "T3_ACP_MCP_ENTRYPOINT": str(self.fake_t3(tmp, self.ECHO))}
            code, out, _ = self.run_main(["--thread-id", "t", "--environment-id", "e"], env)
        self.assertEqual(code, 0)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertEqual(json.loads(out), self.EXPECTED)

    @unittest.skipUnless(os.name == "nt", "cmd.exe launcher")
    def test_real_windows_batch_launcher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = self.fake_t3(tmp, self.ECHO)
            launcher = Path(tmp) / "acp-mcp-call.cmd"
            launcher.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
            code, out, _ = self.run_main(
                ["--thread-id", "t", "--environment-id", "e"], {"T3_ACP_MCP_CALL": str(launcher)}
            )
        self.assertEqual((code, json.loads(out)), (0, self.EXPECTED))

    def test_child_output_and_environment_are_never_printed(self) -> None:
        leak = (
            "secret = os.environ['T3_ACP_MCP_AUTHORIZATION']\n"
            "print(secret)\nprint(secret, file=sys.stderr)\nsys.exit(1)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "T3_ACP_MCP_NODE": sys.executable,
                "T3_ACP_MCP_ENTRYPOINT": str(self.fake_t3(tmp, leak)),
                "T3_ACP_MCP_AUTHORIZATION": SECRET,
            }
            code, out, err = self.run_main(["--thread-id", "t", "--max-errors", "1"], env)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["reason"], "rpc_failed")
        self.assertNotIn(SECRET, out + err)

    def test_free_text_from_a_valid_response_is_not_printed(self) -> None:
        echoed = tool_result(activeRunId=SECRET, pendingRequestCount=1, title=SECRET)
        for extra in ([], ["--timeout", "0"]):
            response = echoed if not extra else tool_result(activeRunId=SECRET)
            with self.subTest(extra=extra), mock.patch.object(watch_thread, "call_tool", return_value=response):
                _, out, err = self.run_main(["--thread-id", "t", *extra], {})
                self.assertNotIn(SECRET, out + err)
                self.assertNotIn("activeRunId", json.loads(out))

    def test_unexpected_exception_has_no_traceback(self) -> None:
        with mock.patch.object(watch_thread, "call_tool", side_effect=RuntimeError(SECRET)):
            code, out, err = self.run_main(["--thread-id", "t"], {})
        self.assertEqual((code, json.loads(out)["reason"]), (1, "internal_error"))
        self.assertNotIn(SECRET, out + err)

    def test_invalid_arguments_exit_1_not_timeout(self) -> None:
        for extra in (
            ["--interval", "14"],
            ["--interval", "nan"],
            ["--timeout", "-1"],
            ["--max-errors", "0"],
            ["--baseline-run-count", "-1"],
        ):
            with self.subTest(extra=extra):
                code, out, _ = self.run_main(["--thread-id", "t", *extra], {})
                self.assertEqual((code, json.loads(out)["reason"]), (1, "invalid_arguments"))
        self.assertEqual(self.run_main([], {})[0], 1)

    def test_defaults(self) -> None:
        args = watch_thread.build_parser().parse_args(["--thread-id", "t"])
        self.assertEqual(
            (args.interval, args.timeout, args.max_errors, args.baseline_run_count),
            (60.0, 1800.0, 3, None),
        )


if __name__ == "__main__":
    unittest.main()
