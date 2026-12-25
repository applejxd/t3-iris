from __future__ import annotations

import itertools
import json
import os
import random
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import decision_form  # noqa: E402


def _sample_spec() -> dict:
    return {
        "form_id": "morning-test-01",
        "title": "朝刊 テスト確認事項",
        "questions": [
            {
                "id": "q1",
                "header": "Dawarich対応",
                "question": "アーカイブ済みスレッドをどうしますか？",
                "multi_select": False,
                "options": [
                    {"id": "unarchive", "label": "戻して確認送信", "recommended": True},
                    {"id": "keep", "label": "そのまま維持"},
                ],
            },
            {
                "id": "q2",
                "header": "対象タグ選択",
                "question": "有効化する項目を選んでください",
                "multi_select": True,
                "allow_empty": True,
                "options": [
                    {"id": "mem", "label": "personal_memory", "recommended": True},
                    {"id": "fu", "label": "personal_followup", "recommended": True},
                    {"id": "hb", "label": "personal_heartbeat", "recommended": True},
                ],
            },
        ],
    }


class DecisionFormTransportCompatibilityTests(unittest.TestCase):
    def test_render_cli_transport_default_and_explicit_overrides(self) -> None:
        cases = (
            ([], "t3_send"),
            (["--transport", "t3_send"], "t3_send"),
            (["--transport", "http"], "http"),
        )
        for args, expected in cases:
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, str(REPO_ROOT / "scripts" / "decision_form.py"),
                     "render", "--spec", "-", "--token", "fixture-token", *args],
                    input=json.dumps(_sample_spec()), capture_output=True,
                    encoding="utf-8", timeout=30, check=True,
                )
                self.assertIn(f'"transport": "{expected}"', result.stdout)
                self.assertEqual("fixture-token" in result.stdout, expected == "http")


class DecisionFormFormalAndUnitTests(unittest.TestCase):
    def test_exhaustive_http_gate_decision_table(self) -> None:
        """L1 Exhaustive decision-table verification across all 77,760 HTTP gate input combinations."""
        expected_tok = "tok_expected_secret_value"
        allowed_origins = frozenset({"http://127.0.0.1:18080", "https://my-box.tail-example.invalid:6443"})
        allowed_hosts = frozenset({"127.0.0.1:18080", "my-box.tail-example.invalid:6443"})

        methods = ("GET", "POST", "OPTIONS")
        paths = ("/", "/submit", "/healthz", "/favicon.ico", "/other")
        q_tokens = (None, "", "wrong_é_非ASCII", expected_tok)
        h_tokens = (None, "", "wrong_é_非ASCII", expected_tok)
        c_types = (None, "text/plain", "application/json; charset=utf-8")
        c_lengths = (None, 0, 128, decision_form.MAX_BODY_BYTES + 1)
        origins = (None, "http://127.0.0.1:18080", "https://evil.example.invalid")
        hosts = (None, "127.0.0.1:18080", "evil.example.invalid:18080")
        states = ("OPEN", "SUBMITTED", "EXPIRED")

        checked = 0
        accept_count = 0
        render_form_count = 0

        for m, p, qt, ht, ct, cl, org, hst, st in itertools.product(
            methods, paths, q_tokens, h_tokens, c_types, c_lengths, origins, hosts, states
        ):
            checked += 1
            code, action = decision_form.evaluate_http_gate(
                method=m,
                path=p,
                query_token=qt,
                header_token=ht,
                expected_token=expected_tok,
                content_type=ct,
                content_length=cl,
                origin=org,
                allowed_origins=allowed_origins,
                host=hst,
                allowed_hosts=allowed_hosts,
                session_state=st,
            )

            host_ok = hst == "127.0.0.1:18080"

            # Safety Invariant 1: Missing or disallowed Host header ALWAYS rejected with 403 when allowed_hosts is set.
            if not host_ok:
                self.assertEqual((code, action), (403, "reject"))
                continue

            # Safety Invariant 2: accept_submit ONLY when every security condition holds.
            is_valid_submit = (
                m == "POST"
                and p == "/submit"
                and ht == expected_tok
                and org in (None, "http://127.0.0.1:18080")
                and ct == "application/json; charset=utf-8"
                and cl == 128
                and st == "OPEN"
            )
            if action == "accept_submit":
                accept_count += 1
                self.assertTrue(is_valid_submit, f"Unsafe accept_submit on {(m, p, qt, ht, ct, cl, org, hst, st)}")
                self.assertEqual(code, 200)
            else:
                self.assertFalse(is_valid_submit, f"Valid submit rejected on {(m, p, qt, ht, ct, cl, org, hst, st)}")

            # Safety Invariant 3: render_form ONLY on GET / with valid query token while OPEN.
            is_valid_form_get = m == "GET" and p == "/" and qt == expected_tok and st == "OPEN"
            if action == "render_form":
                render_form_count += 1
                self.assertTrue(is_valid_form_get)
                self.assertEqual(code, 200)
            else:
                self.assertFalse(is_valid_form_get)

            # Safety Invariant 4: Cross-origin POST with evil Origin is ALWAYS 403 when token matched.
            if m == "POST" and p == "/submit" and ht == expected_tok and org == "https://evil.example.invalid":
                self.assertEqual((code, action), (403, "reject"))

        self.assertEqual(checked, 3 * 5 * 4 * 4 * 3 * 4 * 3 * 3 * 3)  # 77,760 combinations
        self.assertGreater(accept_count, 0)
        self.assertGreater(render_form_count, 0)

    def test_session_state_machine_bfs_and_invariants(self) -> None:
        """L1 Exhaustive 4-step BFS over DecisionSessionState transitions (absorbing terminal states)."""
        spec = decision_form.validate_spec(_sample_spec())
        good_v1 = {"answers": {"q1": {"selected": ["unarchive"], "note": "first"}, "q2": {"selected": ["mem"]}}}
        good_v2 = {"answers": {"q1": {"selected": ["keep"], "note": "second"}, "q2": {"selected": []}}}
        bad_payload = {"answers": {"q1": {"selected": ["unknown_id"]}, "q2": {"selected": []}}}

        actions = ("submit_v1", "submit_v2", "submit_bad", "expire", "cancel", "commit_io_error")

        queue: deque[tuple[str, ...]] = deque([()])
        visited_sequences = 0
        terminal_states = {"SUBMITTED", "EXPIRED", "CANCELLED"}

        while queue:
            seq = queue.popleft()
            if len(seq) < 4:
                for act in actions:
                    queue.append((*seq, act))
            if not seq:
                continue

            visited_sequences += 1
            sm = decision_form.DecisionSessionState(spec)
            committed_snapshots: list[str] = []

            for act in seq:
                prev_state = sm.state
                prev_res = sm.result
                if act == "submit_v1":
                    code, _ = sm.submit(good_v1, on_commit=lambda r: committed_snapshots.append(r["answers"]["q1"]["note"]))
                    if prev_state == "OPEN":
                        self.assertEqual(code, 200)
                        self.assertEqual(sm.state, "SUBMITTED")
                    else:
                        self.assertEqual(code, 409)
                        self.assertEqual(sm.state, prev_state)
                elif act == "submit_v2":
                    code, _ = sm.submit(good_v2, on_commit=lambda r: committed_snapshots.append(r["answers"]["q1"]["note"]))
                    if prev_state == "OPEN":
                        self.assertEqual(code, 200)
                        self.assertEqual(sm.state, "SUBMITTED")
                    else:
                        self.assertEqual(code, 409)
                        self.assertEqual(sm.state, prev_state)
                elif act == "submit_bad":
                    code, _ = sm.submit(bad_payload, on_commit=lambda _r: committed_snapshots.append("bad"))
                    if prev_state == "OPEN":
                        self.assertEqual(code, 400)
                        self.assertEqual(sm.state, "OPEN")
                    else:
                        self.assertEqual(code, 409)
                        self.assertEqual(sm.state, prev_state)
                elif act == "commit_io_error":
                    def _boom(_r: dict) -> None:
                        raise OSError("disk full")
                    if prev_state == "OPEN":
                        with self.assertRaises(OSError):
                            sm.submit(good_v1, on_commit=_boom)
                        self.assertEqual(sm.state, "OPEN")
                        self.assertIsNone(sm.result)
                    else:
                        code, _ = sm.submit(good_v1, on_commit=_boom)
                        self.assertEqual(code, 409)
                elif act == "expire":
                    changed = sm.expire()
                    self.assertEqual(changed, prev_state == "OPEN")
                    self.assertEqual(sm.state, "EXPIRED" if prev_state == "OPEN" else prev_state)
                elif act == "cancel":
                    changed = sm.cancel()
                    self.assertEqual(changed, prev_state == "OPEN")
                    self.assertEqual(sm.state, "CANCELLED" if prev_state == "OPEN" else prev_state)

                if prev_state in terminal_states:
                    self.assertEqual(sm.state, prev_state)
                    self.assertEqual(sm.result, prev_res)

            self.assertLessEqual(len(committed_snapshots), 1)

        self.assertEqual(visited_sequences, 6 + 36 + 216 + 1296)

    def test_tailscale_port_selection_pbt_never_clobbers_existing_foreground_funnel_or_443(self) -> None:
        """L1 Property-based test (300 seeds): port selector avoids TCP, Web, Foreground, AllowFunnel, and 443."""
        rng = random.Random(20261213)
        pool = [443, 4433, 5443, 6443, 7443, 8443, 8444, 8445, 9443, 10443, 11443, 12443]
        candidates = (443, 6443, 7443, 8444, 8445, 10443, 11443, 12443)

        for seed in range(300):
            chosen_active = set(rng.sample(pool, k=rng.randint(0, len(pool))))
            tcp_obj: dict[str, dict] = {}
            web_obj: dict[str, dict] = {}
            funnel_obj: dict[str, bool] = {}
            fg_tcp: dict[str, dict] = {}
            for p in chosen_active:
                bucket = rng.choice(("tcp", "web", "funnel", "fg"))
                if bucket == "tcp":
                    tcp_obj[str(p)] = {"HTTPS": True}
                elif bucket == "web":
                    key = "node.tail-example.invalid" if p == 443 and rng.random() < 0.5 else f"node.tail-example.invalid:{p}"
                    web_obj[key] = {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}
                elif bucket == "funnel":
                    funnel_obj[f"node.tail-example.invalid:{p}"] = True
                else:
                    fg_tcp[str(p)] = {"HTTPS": True}

            status_doc = {
                "TCP": tcp_obj,
                "Web": web_obj,
                "AllowFunnel": funnel_obj,
                "Foreground": {"sess1": {"TCP": fg_tcp}},
            }
            placed = decision_form.extract_used_tailscale_ports(status_doc)
            free_expected = [c for c in candidates if c != 443 and c not in placed]

            if free_expected:
                picked = decision_form.select_tailscale_https_port(status_doc, candidates)
                self.assertNotEqual(picked, 443, f"seed={seed} picked 443")
                self.assertNotIn(picked, placed, f"seed={seed} clobbered active port {picked}")
                self.assertEqual(picked, free_expected[0])
            else:
                with self.assertRaises(RuntimeError):
                    decision_form.select_tailscale_https_port(status_doc, candidates)

    def test_validation_and_security_canaries(self) -> None:
        """Verify security regressions and edge cases (XSS, reserved Windows names, strict bools, render --out)."""
        tok = "secret_tok"
        origins = frozenset({"http://127.0.0.1:9000"})

        # 1. Missing X-Decision-Token -> 403
        self.assertEqual(
            decision_form.evaluate_http_gate(
                method="POST", path="/submit", query_token=tok, header_token=None,
                expected_token=tok, content_type="application/json", content_length=10,
                origin="http://127.0.0.1:9000", allowed_origins=origins, session_state="OPEN",
            ),
            (403, "reject"),
        )
        # 2. Non-ASCII token comparison never raises TypeError -> 403
        self.assertEqual(
            decision_form.evaluate_http_gate(
                method="GET", path="/", query_token="トークン日本語é", header_token=None,
                expected_token=tok, content_type=None, content_length=None,
                origin=None, allowed_origins=origins, session_state="OPEN",
            ),
            (403, "reject"),
        )
        # 3. XSS script payload escaped in HTML & script JSON
        xss_spec = _sample_spec()
        xss_spec["title"] = "</script><script>window.__pwned=1</script>"
        rendered = decision_form.render_decision_html(xss_spec, transport="http", token="tok")
        self.assertNotIn("</script><script>", rendered)
        self.assertIn("\\u003c/script\\u003e", rendered)

        # 4. Path traversal & Windows reserved device names rejected
        for bad_id in ("../escape", "nul", "CON", "aux.v1", "lpt1", "trailing."):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValueError):
                    decision_form.validate_spec({**_sample_spec(), "form_id": bad_id})

        # 5. String "false" rejected by strict bool check
        bad_bool_spec = _sample_spec()
        bad_bool_spec["questions"][0]["multi_select"] = "false"
        with self.assertRaises(ValueError):
            decision_form.validate_spec(bad_bool_spec)

        # 6. Unrecommended single-select checks first option by default WITHOUT adding 推奨 pill
        no_rec_spec = {
            "form_id": "no-rec-01",
            "title": "推奨バッジなし確認",
            "questions": [
                {
                    "id": "q1",
                    "question": "どちらにしますか？",
                    "options": [{"id": "a", "label": "A案"}, {"id": "b", "label": "B案"}],
                }
            ],
        }
        no_rec_html = decision_form.render_decision_html(no_rec_spec, transport="http", token="tok")
        self.assertNotIn('<span class="rec-pill">推奨</span>', no_rec_html)
        self.assertIn('value="a" checked', no_rec_html)

        # 7. render --out outside workspace/.tmp rejected
        with self.assertRaises(ValueError):
            decision_form._validate_render_out_path(REPO_ROOT / "README.md", REPO_ROOT)

        # 8. t3_send mode uses window.t3.send and hides HTTP token
        t3_html = decision_form.render_decision_html(_sample_spec(), transport="t3_send", token="should_not_appear")
        self.assertIn("window.t3.send", t3_html)
        self.assertNotIn("should_not_appear", t3_html)
        self.assertNotIn("100vh", t3_html)

    def test_end_to_end_http_roundtrip_emoji_concurrency_and_duplicate_guard(self) -> None:
        """Real loopback HTTP server roundtrip with emoji notes, 6-way concurrency, and pending overwrite guard."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            httpd, session, token, _, _, response_file = decision_form.create_decision_http_server(
                _sample_spec(),
                workspace=ws,
                auto_shutdown_on_submit=False,
            )
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"

                with urllib.request.urlopen(f"{base}/healthz", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.read(), b"ok\n")

                with self.assertRaises(urllib.error.HTTPError) as ctx403:
                    urllib.request.urlopen(f"{base}/?t=%C3%A9", timeout=5)
                self.assertEqual(ctx403.exception.code, 403)
                ctx403.exception.close()

                with urllib.request.urlopen(f"{base}/?t={token}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("朝刊 テスト確認事項", resp.read().decode("utf-8"))

                statuses: list[int] = []
                lock = threading.Lock()
                barrier = threading.Barrier(6)

                def _worker(idx: int) -> None:
                    body = json.dumps(
                        {
                            "answers": {
                                "q1": {"selected": ["unarchive"], "note": f"worker-{idx} 👍"},
                                "q2": {"selected": ["mem", "fu"]},
                            },
                            "overall_note": "育児合間にスマホから送信🍼✨",
                        }
                    ).encode("utf-8")
                    req = urllib.request.Request(
                        f"{base}/submit",
                        data=body,
                        method="POST",
                        headers={
                            "Content-Type": "application/json",
                            "X-Decision-Token": token,
                            "Origin": base,
                        },
                    )
                    barrier.wait(timeout=5)
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            code = r.status
                    except urllib.error.HTTPError as e:
                        code = e.code
                        e.close()
                    with lock:
                        statuses.append(code)

                workers = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
                for w in workers:
                    w.start()
                for w in workers:
                    w.join(timeout=5)

                self.assertEqual(sorted(statuses), [200, 409, 409, 409, 409, 409])
                self.assertEqual(session.state, "SUBMITTED")
                self.assertTrue(response_file.is_file())
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(response_file.stat().st_mode), 0o600)

                # Guard: serving the same form_id while response is still pending must fail fast.
                spec_path = Path(tmp) / "dup_spec.json"
                spec_path.write_text(json.dumps(_sample_spec()), encoding="utf-8")
                dup_proc = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "scripts" / "decision_form.py"),
                        "serve",
                        "--spec",
                        str(spec_path),
                        "--workspace",
                        str(ws),
                        "--tailscale",
                        "off",
                        "--ttl-seconds",
                        "1",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=10,
                    check=False,
                )
                self.assertNotEqual(dup_proc.returncode, 0)
                self.assertIn("already has an unconsumed pending response", dup_proc.stderr)

                consumed = decision_form.consume_decision(ws, "morning-test-01")
                self.assertEqual(consumed["status"], "consumed")
                self.assertEqual(consumed["overall_note"], "育児合間にスマホから送信🍼✨")
                self.assertEqual(decision_form.list_pending_decisions(ws)["pending_responses"], [])
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_cli_serve_mock_tailscale_and_stale_cleanup(self) -> None:
        """Verify stale dead-PID active marker cleanup + port selection avoiding 443/6443 + teardown off."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws = tmp_path / "workspace"
            inbox = ws / "ops" / "decisions-inbox"
            inbox.mkdir(parents=True)
            # Plant a stale marker with a dead PID and old HTTPS port 8446
            (inbox / "old-crashed.active.json").write_text(
                json.dumps({"form_id": "old-crashed", "pid": 99999999, "https_port": 8446}),
                encoding="utf-8",
            )

            spec_file = tmp_path / "spec.json"
            spec_file.write_text(json.dumps(_sample_spec()), encoding="utf-8")
            ts_log = tmp_path / "ts_calls.log"

            if os.name == "nt":
                mock_ts = tmp_path / "mock_tailscale.cmd"
                py_helper = tmp_path / "mock_ts.py"
                mock_ts.write_text(f'@"{sys.executable}" "{py_helper}" %*\r\n', encoding="utf-8")
                target_script = py_helper
            else:
                mock_ts = tmp_path / "mock_tailscale.py"
                target_script = mock_ts

            target_script.write_text(
                f"""#!{sys.executable}
import json, pathlib, sys
log = pathlib.Path({str(ts_log)!r})
with log.open("a", encoding="utf-8") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args == ["status", "--json"]:
    print(json.dumps({{"BackendState": "Running", "Self": {{"DNSName": "unit-box.tail-example.invalid."}}}}))
elif args == ["serve", "status", "--json"]:
    print(json.dumps({{"TCP": {{"443": {{"HTTPS": True}}}}, "AllowFunnel": {{"unit-box.tail-example.invalid:6443": True}}}}))
else:
    print("ok")
""",
                encoding="utf-8",
            )
            if os.name != "nt":
                mock_ts.chmod(0o755)

            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "decision_form.py"),
                    "serve",
                    "--spec",
                    str(spec_file),
                    "--workspace",
                    str(ws),
                    "--ttl-seconds",
                    "1",
                    "--tailscale",
                    "require",
                ],
                env={**os.environ, "TAILSCALE_BIN": str(mock_ts)},
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"{proc.stdout}\n{proc.stderr}")
            self.assertIn("DECISION_FORM_READY ", proc.stdout)
            self.assertIn("https://unit-box.tail-example.invalid:7443/?t=", proc.stdout)
            self.assertIn("DECISION_FORM_EXPIRED ", proc.stdout)

            calls = ts_log.read_text(encoding="utf-8").splitlines()
            # 1) Stale dead-PID port 8446 was cleaned up on startup
            self.assertIn("serve --https=8446 off", calls)
            # 2) AllowFunnel port 6443 was skipped in favor of 7443, and 7443 was torn down on exit
            self.assertTrue(any(c.startswith("serve --bg --https=7443 ") for c in calls), calls)
            self.assertIn("serve --https=7443 off", calls)
            self.assertEqual(list(inbox.glob("*.active.json")), [])


if __name__ == "__main__":
    unittest.main()
