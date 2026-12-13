#!/usr/bin/env python3
"""One-shot interactive decision form renderer and loopback/Tailscale server.

Supports two transports from the same question specification:
- ``http``: serves a mobile-friendly checklist on ``127.0.0.1:<ephemeral>`` and,
  when Tailscale is running on the host, exposes it only inside the user's
  tailnet via ``tailscale serve --bg --https=<free_port> <local_port>``.
  Automatically tears down the Tailscale proxy on first valid submission,
  TTL expiry, or signal termination.
- ``t3_send``: emits a T3 ``html_render``-compatible inline HTML document ready
  for upstream ``pingdotgg/t3code#17235`` (``await window.t3.send(text)``), so
  the HTTP server layer can be retired without rewriting form generation.
"""

from __future__ import annotations

import argparse
import csv
import hmac
import html
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

FORM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
OPTION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
QUESTION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
WINDOWS_RESERVED_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)

MAX_QUESTIONS = 20
MAX_OPTIONS_PER_QUESTION = 10
MAX_BODY_BYTES = 65536
MAX_NOTE_CHARS = 1000
MAX_OVERALL_NOTE_CHARS = 2000
DEFAULT_TTL_SECONDS = 4 * 3600

# Never include 443 in candidates so an existing root Tailscale Serve config is never touched.
DEFAULT_TAILSCALE_HTTPS_CANDIDATES: tuple[int, ...] = (
    6443,
    7443,
    8444,
    8445,
    8446,
    10443,
    11443,
    12443,
    13443,
    14443,
    15443,
)

VALID_STATES = ("OPEN", "SUBMITTED", "EXPIRED", "CANCELLED")


def is_valid_form_id(form_id: Any) -> bool:
    if not isinstance(form_id, str) or not FORM_ID_RE.fullmatch(form_id):
        return False
    stem = form_id.split(".", 1)[0].upper()
    if stem in WINDOWS_RESERVED_STEMS:
        return False
    return not form_id.endswith(".")


def _strict_bool(value: Any, *, default: bool, field_name: str) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean.")
    return value


def _clean_text(value: Any, *, max_len: int, field_name: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value).strip()
    if not allow_empty and not cleaned:
        raise ValueError(f"{field_name} must not be empty.")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} exceeds {max_len} characters.")
    return cleaned


def _constant_time_token_match(candidate: str | None, expected: str) -> bool:
    if not isinstance(candidate, str) or not candidate:
        return False
    return hmac.compare_digest(
        candidate.encode("utf-8", errors="surrogatepass"),
        expected.encode("utf-8", errors="surrogatepass"),
    )


def validate_spec(raw: Any) -> dict[str, Any]:
    """Validate and normalize a decision form specification."""
    if not isinstance(raw, dict):
        raise ValueError("Form spec must be a JSON object.")

    form_id = raw.get("form_id")
    if not is_valid_form_id(form_id):
        raise ValueError("Invalid form_id (expected 1..64 safe alphanumeric/._- characters, non-reserved).")

    title = _clean_text(raw.get("title"), max_len=160, field_name="title")
    subtitle = _clean_text(
        raw.get(
            "subtitle",
            "初期選択を確認し、変更したい項目だけタップして下の送信ボタンを押してください。",
        ),
        max_len=300,
        field_name="subtitle",
        allow_empty=True,
    )

    questions_raw = raw.get("questions")
    if not isinstance(questions_raw, list) or not (1 <= len(questions_raw) <= MAX_QUESTIONS):
        raise ValueError(f"questions must be a list of 1..{MAX_QUESTIONS} items.")

    seen_qids: set[str] = set()
    questions: list[dict[str, Any]] = []
    for idx, q in enumerate(questions_raw):
        if not isinstance(q, dict):
            raise ValueError(f"questions[{idx}] must be an object.")
        qid = q.get("id")
        if not isinstance(qid, str) or not QUESTION_ID_RE.fullmatch(qid) or qid in seen_qids:
            raise ValueError(f"Invalid or duplicate question id at index {idx}.")
        seen_qids.add(qid)

        header = _clean_text(q.get("header", f"項目 {idx + 1}"), max_len=40, field_name=f"{qid}.header")
        prompt = _clean_text(q.get("question"), max_len=500, field_name=f"{qid}.question")
        context = _clean_text(q.get("context", ""), max_len=600, field_name=f"{qid}.context", allow_empty=True)
        multi_select = _strict_bool(q.get("multi_select"), default=False, field_name=f"{qid}.multi_select")
        allow_empty_selection = _strict_bool(
            q.get("allow_empty"),
            default=multi_select,
            field_name=f"{qid}.allow_empty",
        )

        opts_raw = q.get("options")
        if not isinstance(opts_raw, list) or not (2 <= len(opts_raw) <= MAX_OPTIONS_PER_QUESTION):
            raise ValueError(f"{qid}.options must have 2..{MAX_OPTIONS_PER_QUESTION} items.")

        seen_oids: set[str] = set()
        options: list[dict[str, Any]] = []
        has_recommended = False
        for oidx, opt in enumerate(opts_raw):
            if not isinstance(opt, dict):
                raise ValueError(f"{qid}.options[{oidx}] must be an object.")
            oid = opt.get("id")
            if not isinstance(oid, str) or not OPTION_ID_RE.fullmatch(oid) or oid in seen_oids:
                raise ValueError(f"Invalid or duplicate option id in {qid}.")
            seen_oids.add(oid)
            label = _clean_text(opt.get("label"), max_len=120, field_name=f"{qid}.{oid}.label")
            desc = _clean_text(opt.get("description", ""), max_len=400, field_name=f"{qid}.{oid}.description", allow_empty=True)
            recommended = _strict_bool(opt.get("recommended"), default=False, field_name=f"{qid}.{oid}.recommended")
            if recommended:
                has_recommended = True
            options.append(
                {
                    "id": oid,
                    "label": label,
                    "description": desc,
                    "recommended": recommended,
                    "default_checked": recommended,
                }
            )

        if not multi_select:
            if not has_recommended:
                if not allow_empty_selection:
                    options[0]["default_checked"] = True
            else:
                first_rec_seen = False
                for opt in options:
                    if opt["recommended"]:
                        if first_rec_seen:
                            opt["recommended"] = False
                            opt["default_checked"] = False
                        first_rec_seen = True

        questions.append(
            {
                "id": qid,
                "header": header,
                "question": prompt,
                "context": context,
                "multi_select": multi_select,
                "allow_empty": allow_empty_selection,
                "options": options,
            }
        )

    return {
        "form_id": form_id,
        "title": title,
        "subtitle": subtitle,
        "questions": questions,
    }


def safe_json_for_script(data: Any) -> str:
    """Serialize JSON safely for embedding inside an HTML <script> element."""
    encoded = json.dumps(data, ensure_ascii=False)
    return (
        encoded.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _extract_ports_from_section(section: Any, used: set[int]) -> None:
    if not isinstance(section, dict):
        return

    tcp_map = section.get("TCP")
    if isinstance(tcp_map, dict):
        for port_key in tcp_map.keys():
            if isinstance(port_key, str) and port_key.isdigit():
                port_num = int(port_key)
                if 1 <= port_num <= 65535:
                    used.add(port_num)

    for host_port_key in ("Web", "AllowFunnel"):
        host_map = section.get(host_port_key)
        if isinstance(host_map, dict):
            for host_port in host_map.keys():
                if not isinstance(host_port, str):
                    continue
                if ":" in host_port:
                    tail = host_port.rsplit(":", 1)[1]
                    if tail.isdigit():
                        port_num = int(tail)
                        if 1 <= port_num <= 65535:
                            used.add(port_num)
                else:
                    used.add(443)


def extract_used_tailscale_ports(serve_status: Any) -> set[int]:
    """Extract all active TCP/Web/Foreground/AllowFunnel ports from ``tailscale serve status --json``."""
    used: set[int] = set()
    if not isinstance(serve_status, dict):
        return used

    _extract_ports_from_section(serve_status, used)
    fg_map = serve_status.get("Foreground")
    if isinstance(fg_map, dict):
        for fg_entry in fg_map.values():
            _extract_ports_from_section(fg_entry, used)

    return used


def select_tailscale_https_port(
    serve_status: Any,
    candidates: tuple[int, ...] | list[int] = DEFAULT_TAILSCALE_HTTPS_CANDIDATES,
) -> int:
    """Choose the first candidate HTTPS port that does not clobber any active/Funnel serve entry."""
    used = extract_used_tailscale_ports(serve_status)
    for port in candidates:
        if not isinstance(port, int) or port <= 0 or port > 65535 or port == 443:
            continue
        if port not in used:
            return port
    raise RuntimeError("No free Tailscale HTTPS port available in candidate range.")


def evaluate_http_gate(
    *,
    method: str,
    path: str,
    query_token: str | None,
    header_token: str | None,
    expected_token: str,
    content_type: str | None,
    content_length: int | None,
    origin: str | None,
    allowed_origins: frozenset[str] | set[str],
    host: str | None = None,
    allowed_hosts: frozenset[str] | set[str] | None = None,
    session_state: str,
) -> tuple[int, str]:
    """Pure deterministic HTTP gate decision table.

    Returns ``(status_code, action)`` where ``action`` is one of:
    ``healthz``, ``favicon``, ``render_form``, ``render_submitted``,
    ``accept_submit``, or ``reject``.
    """
    if session_state not in VALID_STATES:
        return (500, "reject")

    if allowed_hosts is not None:
        if host is None:
            return (403, "reject")
        normalized_host = host.strip().rstrip(".").lower()
        normalized_allowed_hosts = {h.strip().rstrip(".").lower() for h in allowed_hosts}
        if not normalized_host or normalized_host not in normalized_allowed_hosts:
            return (403, "reject")

    if path == "/healthz":
        if method == "GET":
            return (200, "healthz")
        return (405, "reject")

    if path == "/favicon.ico":
        if method == "GET":
            return (204, "favicon")
        return (405, "reject")

    if path == "/":
        if method != "GET":
            return (405, "reject")
        if not _constant_time_token_match(query_token, expected_token):
            return (403, "reject")
        if session_state == "OPEN":
            return (200, "render_form")
        if session_state == "SUBMITTED":
            return (200, "render_submitted")
        return (410, "reject")

    if path == "/submit":
        if method != "POST":
            return (405, "reject")
        if not _constant_time_token_match(header_token, expected_token):
            return (403, "reject")
        if origin is not None:
            normalized_origin = origin.strip().rstrip("/").lower()
            normalized_allowed = {item.rstrip("/").lower() for item in allowed_origins}
            if not normalized_origin or normalized_origin not in normalized_allowed:
                return (403, "reject")
        media_type = (content_type or "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            return (415, "reject")
        if content_length is None or content_length <= 0:
            return (400, "reject")
        if content_length > MAX_BODY_BYTES:
            return (413, "reject")
        if session_state != "OPEN":
            return (409, "reject")
        return (200, "accept_submit")

    if method not in ("GET", "POST"):
        return (405, "reject")
    return (404, "reject")


def validate_submission(spec: dict[str, Any], payload: Any) -> dict[str, Any]:
    """Validate submitted answers against ``spec`` and generate human-readable summaries."""
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a JSON object.")

    raw_answers = payload.get("answers")
    if not isinstance(raw_answers, dict):
        raise ValueError("answers must be an object keyed by question id.")

    questions_by_id = {q["id"]: q for q in spec["questions"]}
    unknown_keys = set(raw_answers.keys()) - set(questions_by_id.keys())
    if unknown_keys:
        raise ValueError("Unknown question id in answers.")

    normalized_answers: dict[str, dict[str, Any]] = {}
    summary_lines: list[str] = []

    for q in spec["questions"]:
        qid = q["id"]
        entry = raw_answers.get(qid)
        if not isinstance(entry, dict):
            raise ValueError(f"Missing answer object for {qid}.")

        selected_raw = entry.get("selected")
        if not isinstance(selected_raw, list) or any(not isinstance(x, str) for x in selected_raw):
            raise ValueError(f"{qid}.selected must be a list of option ids.")

        valid_option_map = {opt["id"]: opt["label"] for opt in q["options"]}
        deduped: list[str] = []
        seen: set[str] = set()
        for oid in selected_raw:
            if oid not in valid_option_map:
                raise ValueError(f"Unknown option id {oid!r} for {qid}.")
            if oid not in seen:
                seen.add(oid)
                deduped.append(oid)

        if q["multi_select"]:
            if not q["allow_empty"] and len(deduped) == 0:
                raise ValueError(f"{qid} requires at least one selected option.")
        else:
            if q["allow_empty"] and len(deduped) == 0:
                pass
            elif len(deduped) != 1:
                raise ValueError(f"{qid} requires exactly one selected option.")

        note = _clean_text(entry.get("note", ""), max_len=MAX_NOTE_CHARS, field_name=f"{qid}.note", allow_empty=True)
        labels = [valid_option_map[oid] for oid in deduped]
        normalized_answers[qid] = {
            "header": q["header"],
            "question": q["question"],
            "selected": deduped,
            "selected_labels": labels,
            "note": note,
        }
        chosen_str = " / ".join(labels) if labels else "(選択なし)"
        if note:
            summary_lines.append(f"[{q['header']}] {chosen_str} （補足データ: {note}）")
        else:
            summary_lines.append(f"[{q['header']}] {chosen_str}")

    overall_note = _clean_text(
        payload.get("overall_note", ""),
        max_len=MAX_OVERALL_NOTE_CHARS,
        field_name="overall_note",
        allow_empty=True,
    )
    if overall_note:
        summary_lines.append(f"[全体補足データ] {overall_note}")

    return {
        "form_id": spec["form_id"],
        "title": spec["title"],
        "answers": normalized_answers,
        "overall_note": overall_note,
        "summary_lines": summary_lines,
    }


class DecisionSessionState:
    """Thread-safe at-most-once state machine for a decision form session."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self._lock = threading.RLock()
        self._state = "OPEN"
        self._result: dict[str, Any] | None = None

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def result(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._result) if self._result is not None else None

    def submit(self, payload: Any, *, on_commit: Any = None) -> tuple[int, dict[str, Any]]:
        with self._lock:
            if self._state != "OPEN":
                return (409, {"ok": False, "error": f"Session already {self._state.lower()}."})
            try:
                validated = validate_submission(self.spec, payload)
            except ValueError as exc:
                return (400, {"ok": False, "error": str(exc)})
            if on_commit is not None:
                on_commit(validated)
            self._state = "SUBMITTED"
            self._result = validated
            return (200, {"ok": True, **validated})

    def expire(self) -> bool:
        with self._lock:
            if self._state != "OPEN":
                return False
            self._state = "EXPIRED"
            return True

    def cancel(self) -> bool:
        with self._lock:
            if self._state != "OPEN":
                return False
            self._state = "CANCELLED"
            return True


def render_submitted_html(title: str) -> str:
    esc_title = html.escape(title, quote=True)
    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc_title} — 送信済み</title>
<style>
  :root {{
    --bg: #f8fafc; --card: #ffffff; --fg: #0f172a; --muted: #475569;
    --border: #e2e8f0; --ok: #16a34a; --radius: 14px;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #0b1120; --card: #111827; --fg: #f1f5f9; --muted: #94a3b8;
      --border: #1e293b; --ok: #22c55e;
    }}
  }}
  body {{
    margin: 0; padding: 24px 16px; background: var(--bg); color: var(--fg);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  }}
  .box {{
    max-width: 560px; margin: 24px auto; padding: 24px; background: var(--card);
    border: 1px solid var(--border); border-radius: var(--radius); text-align: center;
  }}
  .badge {{ font-size: 18px; font-weight: 700; color: var(--ok); margin-bottom: 8px; }}
  p {{ color: var(--muted); line-height: 1.6; margin: 8px 0 0; }}
</style>
</head>
<body>
  <div class="box">
    <div class="badge">回答を受け付けました</div>
    <div><strong>{esc_title}</strong></div>
    <p>T3 スレッドへ結果を渡しました。このタブは閉じて構いません。</p>
  </div>
</body>
</html>
"""


def render_decision_html(
    spec: dict[str, Any],
    *,
    transport: str = "http",
    submit_path: str = "/submit",
    token: str = "",
) -> str:
    """Render mobile-first interactive HTML for either ``http`` or ``t3_send`` transport."""
    if transport not in ("http", "t3_send"):
        raise ValueError("transport must be 'http' or 't3_send'.")

    validated = validate_spec(spec)
    esc_title = html.escape(validated["title"], quote=True)
    esc_subtitle = html.escape(validated["subtitle"], quote=True)

    # Follow T3 html_render rules when transport == "t3_send" (no page background, fluid width, :root CSS vars).
    outer_css = (
        """
  :root {
    --df-card: var(--card, #ffffff);
    --df-fg: var(--foreground, #0f172a);
    --df-muted: var(--muted-foreground, #475569);
    --df-border: var(--border, #cbd5e1);
    --df-primary: var(--primary, #2563eb);
    --df-primary-fg: var(--primary-foreground, #ffffff);
    --df-accent-bg: var(--secondary, rgba(37, 99, 235, 0.08));
    --df-radius: var(--radius, 12px);
  }
  body { margin: 0; padding: 0; color: var(--df-fg); font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif); }
  .wrap { width: 100%; box-sizing: border-box; }
"""
        if transport == "t3_send"
        else """
  :root {
    --df-bg: #f1f5f9;
    --df-card: #ffffff;
    --df-fg: #0f172a;
    --df-muted: #475569;
    --df-border: #cbd5e1;
    --df-primary: #2563eb;
    --df-primary-fg: #ffffff;
    --df-accent-bg: #eff6ff;
    --df-radius: 14px;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --df-bg: #0b1120;
      --df-card: #111827;
      --df-fg: #f8fafc;
      --df-muted: #94a3b8;
      --df-border: #334155;
      --df-primary: #3b82f6;
      --df-primary-fg: #ffffff;
      --df-accent-bg: rgba(59, 130, 246, 0.16);
    }
  }
  body {
    margin: 0; padding: 16px 12px 96px; background: var(--df-bg); color: var(--df-fg);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    -webkit-tap-highlight-color: transparent;
  }
  .wrap { max-width: 640px; margin: 0 auto; }
"""
    )

    cards_html: list[str] = []
    for idx, q in enumerate(validated["questions"], start=1):
        qid_esc = html.escape(q["id"], quote=True)
        header_esc = html.escape(q["header"], quote=True)
        question_esc = html.escape(q["question"], quote=True)
        context_html = (
            f'<p class="q-ctx">{html.escape(q["context"], quote=True)}</p>' if q["context"] else ""
        )
        input_type = "checkbox" if q["multi_select"] else "radio"
        badge_mode = "複数選択可" if q["multi_select"] else "1つ選択"

        opt_items: list[str] = []
        for opt in q["options"]:
            oid_esc = html.escape(opt["id"], quote=True)
            label_esc = html.escape(opt["label"], quote=True)
            desc_html = (
                f'<span class="opt-desc">{html.escape(opt["description"], quote=True)}</span>'
                if opt["description"]
                else ""
            )
            rec_badge = '<span class="rec-pill">推奨</span>' if opt["recommended"] else ""
            checked = " checked" if opt.get("default_checked", opt["recommended"]) else ""
            opt_items.append(
                f"""<label class="opt-row">
  <input type="{input_type}" name="q_{qid_esc}" value="{oid_esc}"{checked}>
  <span class="opt-body">
    <span class="opt-title">{label_esc}{rec_badge}</span>
    {desc_html}
  </span>
</label>"""
            )

        cards_html.append(
            f"""<section class="card" data-qid="{qid_esc}">
  <div class="card-head">
    <span class="chip">{idx}. {header_esc}</span>
    <span class="mode-tag">{badge_mode}</span>
  </div>
  <h2 class="q-title">{question_esc}</h2>
  {context_html}
  <div class="opt-list">
    {"".join(opt_items)}
  </div>
  <details class="note-toggle">
    <summary>補足メモを添える（任意）</summary>
    <input type="text" class="note-input" data-note-for="{qid_esc}" maxlength="{MAX_NOTE_CHARS}" placeholder="補足や条件があれば1行で入力">
  </details>
</section>"""
        )

    runtime_cfg = safe_json_for_script(
        {
            "formId": validated["form_id"],
            "title": validated["title"],
            "transport": transport,
            "submitPath": submit_path,
            "token": token if transport == "http" else "",
            "questions": [
                {
                    "id": q["id"],
                    "header": q["header"],
                    "multiSelect": q["multi_select"],
                    "allowEmpty": q["allow_empty"],
                    "options": {o["id"]: o["label"] for o in q["options"]},
                }
                for q in validated["questions"]
            ],
        }
    )

    total_q = len(validated["questions"])
    sticky_class = "action-bar inline-bar" if transport == "t3_send" else "action-bar sticky-bar"

    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc_title}</title>
<style>
{outer_css}
  .hero {{ margin-bottom: 14px; padding: 4px 2px; }}
  .hero h1 {{ font-size: 20px; line-height: 1.35; margin: 0 0 6px; }}
  .hero p {{ font-size: 14px; line-height: 1.5; color: var(--df-muted); margin: 0; }}
  .card {{
    background: var(--df-card); border: 1px solid var(--df-border);
    border-radius: var(--df-radius); padding: 16px; margin-bottom: 12px;
  }}
  .card-head {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; }}
  .chip {{
    font-size: 12px; font-weight: 700; padding: 3px 9px; border-radius: 999px;
    background: var(--df-accent-bg); color: var(--df-primary);
  }}
  .mode-tag {{ font-size: 12px; color: var(--df-muted); }}
  .q-title {{ font-size: 16px; line-height: 1.45; margin: 0 0 8px; font-weight: 600; }}
  .q-ctx {{ font-size: 13px; line-height: 1.5; color: var(--df-muted); margin: 0 0 12px; }}
  .opt-list {{ display: flex; flex-direction: column; gap: 8px; }}
  .opt-row {{
    display: flex; align-items: flex-start; gap: 12px; padding: 12px;
    border: 1.5px solid var(--df-border); border-radius: 10px; cursor: pointer;
    transition: border-color 0.12s ease, background-color 0.12s ease;
  }}
  .opt-row:has(input:checked) {{
    border-color: var(--df-primary); background: var(--df-accent-bg);
  }}
  .opt-row input {{ width: 20px; height: 20px; margin-top: 2px; flex-shrink: 0; accent-color: var(--df-primary); }}
  .opt-body {{ display: flex; flex-direction: column; gap: 3px; min-width: 0; }}
  .opt-title {{ font-size: 15px; font-weight: 600; line-height: 1.35; display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }}
  .rec-pill {{
    font-size: 11px; font-weight: 700; padding: 1px 7px; border-radius: 999px;
    background: var(--df-primary); color: var(--df-primary-fg);
  }}
  .opt-desc {{ font-size: 13px; line-height: 1.45; color: var(--df-muted); }}
  .note-toggle {{ margin-top: 10px; font-size: 13px; color: var(--df-muted); }}
  .note-toggle summary {{ cursor: pointer; padding: 4px 0; user-select: none; }}
  .note-input, .overall-input {{
    width: 100%; box-sizing: border-box; margin-top: 6px; padding: 10px 12px;
    font-size: 16px; border: 1px solid var(--df-border); border-radius: 8px;
    background: transparent; color: var(--df-fg);
  }}
  .sticky-bar {{
    position: fixed; left: 0; right: 0; bottom: 0; padding: 12px 16px calc(12px + env(safe-area-inset-bottom, 0px));
    background: var(--df-card); border-top: 1px solid var(--df-border);
    box-shadow: 0 -4px 16px rgba(0, 0, 0, 0.08);
  }}
  .inline-bar {{ margin-top: 12px; }}
  .bar-inner {{ max-width: 640px; margin: 0 auto; display: flex; flex-direction: column; gap: 6px; }}
  .submit-btn {{
    width: 100%; min-height: 50px; border: none; border-radius: 12px;
    background: var(--df-primary); color: var(--df-primary-fg);
    font-size: 16px; font-weight: 700; cursor: pointer;
  }}
  .submit-btn:disabled {{ opacity: 0.6; cursor: default; }}
  .status-msg {{ font-size: 13px; text-align: center; min-height: 18px; color: var(--df-muted); }}
  .status-msg.err {{ color: var(--destructive, #dc2626); font-weight: 600; }}
  .done-panel {{
    display: none; padding: 20px; border-radius: var(--df-radius);
    background: var(--df-card); border: 2px solid var(--success, #16a34a); margin-top: 12px;
  }}
  .done-panel h3 {{ margin: 0 0 8px; color: var(--success, #16a34a); font-size: 18px; }}
  .done-panel ul {{ margin: 8px 0 0; padding-left: 20px; font-size: 14px; line-height: 1.6; }}
</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <h1>{esc_title}</h1>
    <p>{esc_subtitle}</p>
  </header>

  <form id="decision-form" novalidate>
    {"".join(cards_html)}
    <section class="card">
      <div class="card-head"><span class="chip">全体メモ（任意）</span></div>
      <input type="text" id="overall-note" class="overall-input" maxlength="{MAX_OVERALL_NOTE_CHARS}" placeholder="他に補足があれば入力">
    </section>

    <div id="done-panel" class="done-panel" role="status" aria-live="polite">
      <h3>送信しました</h3>
      <p style="margin:0;font-size:14px;">T3 スレッドへ回答を渡しました。この画面は閉じて構いません。</p>
      <ul id="done-summary"></ul>
    </div>

    <div class="{sticky_class}" id="action-bar">
      <div class="bar-inner">
        <div id="status-msg" class="status-msg"></div>
        <button type="submit" id="submit-btn" class="submit-btn">この内容で送信（{total_q}件）</button>
      </div>
    </div>
  </form>
</div>

<script>
(() => {{
  const CFG = {runtime_cfg};
  const form = document.getElementById("decision-form");
  const btn = document.getElementById("submit-btn");
  const statusEl = document.getElementById("status-msg");
  const donePanel = document.getElementById("done-panel");
  const doneSummary = document.getElementById("done-summary");
  const actionBar = document.getElementById("action-bar");

  function collectPayload() {{
    const answers = {{}};
    const lines = [`【フォーム回答: ${{CFG.title}} (${{CFG.formId}})】`];
    for (const q of CFG.questions) {{
      const inputs = Array.from(form.querySelectorAll(`input[name="q_${{CSS.escape(q.id)}}"]:checked`));
      const selected = inputs.map((el) => el.value);
      if (!q.allowEmpty && selected.length === 0) {{
        throw new Error(`「${{q.header}}」を選択してください。`);
      }}
      const noteEl = form.querySelector(`input[data-note-for="${{CSS.escape(q.id)}}"]`);
      const note = noteEl ? noteEl.value.trim() : "";
      answers[q.id] = {{ selected, note }};
      const labels = selected.map((id) => q.options[id] || id).join(" / ") || "(選択なし)";
      lines.push(`- [${{q.header}}] ${{labels}}${{note ? ` （補足データ: ${{note}}）` : ""}}`);
    }}
    const overallNote = (document.getElementById("overall-note")?.value || "").trim();
    if (overallNote) lines.push(`- [全体補足データ] ${{overallNote}}`);
    return {{ payload: {{ answers, overall_note: overallNote }}, textSummary: lines.join("\\n") }};
  }}

  form.addEventListener("submit", async (ev) => {{
    ev.preventDefault();
    statusEl.className = "status-msg";
    statusEl.textContent = "";
    let built;
    try {{
      built = collectPayload();
    }} catch (err) {{
      statusEl.className = "status-msg err";
      statusEl.textContent = err.message || String(err);
      return;
    }}

    btn.disabled = true;
    btn.textContent = "送信中...";
    try {{
      let summaryLines = [];
      if (CFG.transport === "t3_send") {{
        if (!window.t3 || typeof window.t3.send !== "function") {{
          throw new Error("この T3 クライアントはまだ t3.send() に対応していません。");
        }}
        await window.t3.send(built.textSummary);
        summaryLines = built.textSummary.split("\\n").slice(1);
      }} else {{
        const res = await fetch(CFG.submitPath, {{
          method: "POST",
          headers: {{
            "Content-Type": "application/json",
            "X-Decision-Token": CFG.token
          }},
          body: JSON.stringify(built.payload)
        }});
        const data = await res.json().catch(() => ({{}}));
        if (!res.ok || !data.ok) {{
          throw new Error(data.error || `送信エラー (HTTP ${{res.status}})`);
        }}
        summaryLines = data.summary_lines || [];
      }}

      for (const el of Array.from(form.querySelectorAll("input, button"))) {{
        el.disabled = true;
      }}
      doneSummary.innerHTML = "";
      for (const line of summaryLines) {{
        const li = document.createElement("li");
        li.textContent = line;
        doneSummary.appendChild(li);
      }}
      donePanel.style.display = "block";
      actionBar.style.display = "none";
      donePanel.scrollIntoView({{ behavior: "smooth", block: "center" }});
    }} catch (err) {{
      btn.disabled = false;
      btn.textContent = `この内容で送信（${{CFG.questions.length}}件）`;
      statusEl.className = "status-msg err";
      statusEl.textContent = err.message || String(err);
    }}
  }});
}})();
</script>
</body>
</html>
"""


def _atomic_write_json(target: Path, data: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _resolve_inbox_file(workspace: Path, form_id: str, suffix: str) -> Path:
    if not is_valid_form_id(form_id):
        raise ValueError("Invalid form_id.")
    inbox_dir = (workspace / "ops" / "decisions-inbox").resolve()
    candidate = (inbox_dir / f"{form_id}{suffix}").resolve()
    if candidate.parent != inbox_dir:
        raise ValueError("Resolved path escapes decisions-inbox.")
    return candidate


def _is_pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return False
        for row in csv.reader(proc.stdout.splitlines()):
            if len(row) >= 2 and row[1].strip() == str(pid):
                return True
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def find_tailscale_cli() -> str | None:
    override = os.environ.get("TAILSCALE_BIN")
    if override:
        return override if Path(override).exists() or shutil.which(override) else None
    found = shutil.which("tailscale")
    if found:
        return found
    for candidate in (
        "/mnt/c/Program Files/Tailscale/tailscale.exe",
        r"C:\Program Files\Tailscale\tailscale.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def teardown_tailscale_serve(ts_bin: str, https_port: int) -> bool:
    """Remove only the specific HTTPS port proxy we opened (never ``serve reset``)."""
    try:
        proc = subprocess.run(
            [ts_bin, "serve", f"--https={https_port}", "off"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"WARN: tailscale serve --https={https_port} off failed: {exc}", file=sys.stderr, flush=True)
        return False
    if proc.returncode != 0:
        print(
            f"WARN: tailscale serve --https={https_port} off returned {proc.returncode}: "
            f"{proc.stderr.strip() or proc.stdout.strip()}",
            file=sys.stderr,
            flush=True,
        )
        return False
    return True


def setup_tailscale_serve(
    local_port: int,
    *,
    candidates: tuple[int, ...] = DEFAULT_TAILSCALE_HTTPS_CANDIDATES,
) -> tuple[str, int, str] | None:
    """Configure ``tailscale serve --bg --https=<free_port> <local_port>`` if available.

    Returns ``(tailscale_bin, https_port, tailnet_base_url)`` or ``None`` when unavailable.
    """
    ts_bin = find_tailscale_cli()
    if not ts_bin:
        return None

    status_proc = subprocess.run(
        [ts_bin, "status", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=8,
        check=False,
    )
    if status_proc.returncode != 0:
        return None
    try:
        status_json = json.loads(status_proc.stdout)
    except json.JSONDecodeError:
        return None

    if status_json.get("BackendState") != "Running":
        return None
    dns_name = (status_json.get("Self") or {}).get("DNSName", "")
    if not isinstance(dns_name, str) or not dns_name.strip("."):
        return None
    host = dns_name.strip().rstrip(".").lower()

    serve_proc = subprocess.run(
        [ts_bin, "serve", "status", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=8,
        check=False,
    )
    if serve_proc.returncode != 0:
        return None
    try:
        serve_json = json.loads(serve_proc.stdout) if serve_proc.stdout.strip() else {}
    except json.JSONDecodeError:
        return None

    https_port = select_tailscale_https_port(serve_json, candidates)
    try:
        enable_proc = subprocess.run(
            [ts_bin, "serve", "--bg", f"--https={https_port}", str(local_port)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=12,
            check=False,
        )
    except subprocess.TimeoutExpired:
        teardown_tailscale_serve(ts_bin, https_port)
        raise
    if enable_proc.returncode != 0:
        teardown_tailscale_serve(ts_bin, https_port)
        raise RuntimeError(f"tailscale serve failed: {enable_proc.stderr.strip() or enable_proc.stdout.strip()}")

    return (ts_bin, https_port, f"https://{host}:{https_port}")


def create_decision_http_server(
    spec: dict[str, Any],
    *,
    workspace: Path,
    bind_port: int = 0,
    token: str | None = None,
    extra_allowed_origins: set[str] | None = None,
    extra_allowed_hosts: set[str] | None = None,
    auto_shutdown_on_submit: bool = True,
) -> tuple[ThreadingHTTPServer, DecisionSessionState, str, set[str], set[str], Path]:
    """Create a loopback-bound ``ThreadingHTTPServer`` wired to ``DecisionSessionState``."""
    validated_spec = validate_spec(spec)
    secret_token = token if token else secrets.token_urlsafe(32)
    session = DecisionSessionState(validated_spec)
    response_file = _resolve_inbox_file(workspace, validated_spec["form_id"], ".response.json")
    allowed_origins: set[str] = set(extra_allowed_origins or set())
    allowed_hosts: set[str] = set(extra_allowed_hosts or set())

    rendered_form_bytes = render_decision_html(
        validated_spec,
        transport="http",
        submit_path="/submit",
        token=secret_token,
    ).encode("utf-8")
    rendered_done_bytes = render_submitted_html(validated_spec["title"]).encode("utf-8")

    security_headers = (
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
        ("X-Frame-Options", "DENY"),
        ("Referrer-Policy", "no-referrer"),
        (
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
        ),
    )

    class Handler(BaseHTTPRequestHandler):
        server_version = "DecisionForm/1.0"
        sys_version = ""
        timeout = 10

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Suppress raw request logs so query tokens are never echoed to stderr.
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for hk, hv in security_headers:
                self.send_header(hk, hv)
            self.end_headers()
            if body:
                self.wfile.write(body)
            self.wfile.flush()

        def _dispatch(self, method: str) -> None:
            parsed = urlsplit(self.path)
            qs = parse_qs(parsed.query, keep_blank_values=False)
            q_tokens = qs.get("t")
            query_token = q_tokens[0] if q_tokens and len(q_tokens) == 1 else None
            header_token = self.headers.get("X-Decision-Token")
            content_type = self.headers.get("Content-Type")
            origin = self.headers.get("Origin")
            host_hdr = self.headers.get("Host")

            raw_cl = self.headers.get("Content-Length")
            content_length: int | None = None
            if raw_cl is not None:
                try:
                    content_length = int(raw_cl)
                except ValueError:
                    content_length = -1

            status_code, action = evaluate_http_gate(
                method=method,
                path=parsed.path,
                query_token=query_token,
                header_token=header_token,
                expected_token=secret_token,
                content_type=content_type,
                content_length=content_length,
                origin=origin,
                allowed_origins=allowed_origins,
                host=host_hdr,
                allowed_hosts=allowed_hosts,
                session_state=session.state,
            )

            if action == "healthz":
                self._send(200, b"ok\n", "text/plain; charset=utf-8")
                return
            if action == "favicon":
                self._send(204, b"", "text/plain; charset=utf-8")
                return
            if action == "render_form":
                self._send(200, rendered_form_bytes, "text/html; charset=utf-8")
                return
            if action == "render_submitted":
                self._send(200, rendered_done_bytes, "text/html; charset=utf-8")
                return
            if action != "accept_submit":
                err_payload = json.dumps({"ok": False, "error": f"Rejected ({status_code})."}).encode("utf-8")
                self._send(status_code, err_payload, "application/json; charset=utf-8")
                return

            assert content_length is not None
            raw_body = self.rfile.read(content_length)
            try:
                decoded = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send(
                    400,
                    json.dumps({"ok": False, "error": "Invalid JSON body."}).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
                return

            def _persist_commit(validated_result: dict[str, Any]) -> None:
                now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
                persisted = {
                    "status": "pending",
                    "submitted_at": now_iso,
                    "form_id": validated_result["form_id"],
                    "title": validated_result["title"],
                    "answers": validated_result["answers"],
                    "overall_note": validated_result["overall_note"],
                    "summary_lines": validated_result["summary_lines"],
                }
                _atomic_write_json(response_file, persisted)

            try:
                sub_code, result = session.submit(decoded, on_commit=_persist_commit)
            except OSError as exc:
                self._send(
                    500,
                    json.dumps({"ok": False, "error": f"Failed to persist decision: {exc}"}).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
                return

            self._send(
                sub_code,
                json.dumps(result, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
            )
            if sub_code == 200 and auto_shutdown_on_submit:
                srv = self.server

                def _delayed_shutdown() -> None:
                    time.sleep(0.25)
                    srv.shutdown()

                threading.Thread(target=_delayed_shutdown, daemon=True).start()

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._dispatch("OPTIONS")

    httpd = ThreadingHTTPServer(("127.0.0.1", bind_port), Handler)
    actual_port = httpd.server_address[1]
    allowed_origins.add(f"http://127.0.0.1:{actual_port}")
    allowed_origins.add(f"http://localhost:{actual_port}")
    allowed_hosts.update(
        {
            f"127.0.0.1:{actual_port}",
            f"localhost:{actual_port}",
            "127.0.0.1",
            "localhost",
        }
    )
    return httpd, session, secret_token, allowed_origins, allowed_hosts, response_file


def cleanup_stale_active_forms(workspace: Path) -> list[dict[str, Any]]:
    """Remove stale ``*.active.json`` markers whose PID is dead and tear down their HTTPS proxy."""
    inbox_dir = workspace / "ops" / "decisions-inbox"
    if not inbox_dir.is_dir():
        return []
    cleaned: list[dict[str, Any]] = []
    ts_bin: str | None = None
    ts_checked = False

    for path in sorted(inbox_dir.glob("*.active.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            path.unlink(missing_ok=True)
            continue
        if not isinstance(data, dict):
            path.unlink(missing_ok=True)
            continue
        pid = data.get("pid")
        if _is_pid_alive(pid):
            continue
        https_port = data.get("https_port")
        port_closed = False
        if isinstance(https_port, int) and 1 <= https_port <= 65535 and https_port != 443:
            if not ts_checked:
                ts_bin = find_tailscale_cli()
                ts_checked = True
            if ts_bin:
                port_closed = teardown_tailscale_serve(ts_bin, https_port)
        path.unlink(missing_ok=True)
        cleaned.append(
            {
                "form_id": str(data.get("form_id", path.stem)),
                "dead_pid": pid,
                "https_port": https_port,
                "tailscale_off": port_closed,
            }
        )
    return cleaned


def list_pending_decisions(workspace: Path) -> dict[str, Any]:
    """Read-only inspection of unconsumed responses and live active form servers."""
    inbox_dir = workspace / "ops" / "decisions-inbox"
    if not inbox_dir.is_dir():
        return {"pending_responses": [], "active_forms": [], "stale_forms": []}

    pending: list[dict[str, Any]] = []
    for path in sorted(inbox_dir.glob("*.response.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("status") == "pending":
            form_id = data.get("form_id")
            if is_valid_form_id(form_id):
                answers = data.get("answers")
                pending.append(
                    {
                        "form_id": form_id,
                        "submitted_at": str(data.get("submitted_at", "")),
                        "question_count": len(answers) if isinstance(answers, dict) else 0,
                    }
                )

    active: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    for path in sorted(inbox_dir.glob("*.active.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and isinstance(data.get("form_id"), str):
            entry = {
                "form_id": data["form_id"],
                "pid": data.get("pid"),
                "mode": data.get("mode", "localhost"),
                "local_port": data.get("local_port"),
                "https_port": data.get("https_port"),
                "expires_at": data.get("expires_at"),
            }
            if _is_pid_alive(data.get("pid")):
                active.append(entry)
            else:
                stale.append(entry)

    return {"pending_responses": pending, "active_forms": active, "stale_forms": stale}


def consume_decision(workspace: Path, form_id: str) -> dict[str, Any]:
    """Load a pending decision response and mark it ``consumed`` atomically."""
    response_file = _resolve_inbox_file(workspace, form_id, ".response.json")
    if not response_file.is_file():
        raise FileNotFoundError(f"No decision response found for {form_id!r}.")
    data = json.loads(response_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Corrupted decision response JSON.")
    if data.get("status") == "pending":
        data["status"] = "consumed"
        data["consumed_at"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        _atomic_write_json(response_file, data)
    return data


def _default_workspace_dir(repo_root: Path) -> Path:
    env_dir = os.environ.get("IRIS_WORKSPACE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    return (repo_root / "workspace").resolve()


def _validate_workspace_arg(workspace_arg: Path, repo_root: Path) -> Path:
    resolved = workspace_arg.resolve()
    allowed_roots = {(repo_root / "workspace").resolve(), _default_workspace_dir(repo_root)}
    # Allow the repository's workspace/, configured IRIS_WORKSPACE_DIR, or an isolated temp directory during tests.
    tmp_roots = {Path(tempfile.gettempdir()).resolve()}
    for env_name in ("TMPDIR", "TEMP", "TMP"):
        val = os.environ.get(env_name)
        if val:
            tmp_roots.add(Path(val).resolve())
    if any(resolved == root or root in resolved.parents for root in allowed_roots):
        return resolved
    if any(resolved == tr or tr in resolved.parents for tr in tmp_roots):
        return resolved
    raise ValueError("workspace must be the repository workspace/, IRIS_WORKSPACE_DIR, or a temp directory in tests.")


def _validate_render_out_path(out_arg: Path, repo_root: Path) -> Path:
    resolved = out_arg.resolve()
    allowed_roots = [
        (repo_root / "workspace").resolve(),
        _default_workspace_dir(repo_root),
        (repo_root / ".tmp").resolve(),
        Path(tempfile.gettempdir()).resolve(),
    ]
    if any(resolved != root and root in resolved.parents for root in allowed_roots):
        return resolved
    raise ValueError("--out must point inside workspace/, IRIS_WORKSPACE_DIR, or .tmp/.")


def _load_spec_arg(spec_arg: str) -> dict[str, Any]:
    raw_text = sys.stdin.read() if spec_arg == "-" else Path(spec_arg).read_text(encoding="utf-8-sig")
    return validate_spec(json.loads(raw_text))


def _emit_event_line(prefix: str, payload: dict[str, Any]) -> None:
    # Use ensure_ascii=True so non-UTF-8 Windows pipes (cp932/cp1252) never raise UnicodeEncodeError.
    print(f"{prefix} {json.dumps(payload, ensure_ascii=True)}", flush=True)


def _cmd_serve(args: argparse.Namespace, repo_root: Path) -> int:
    spec = _load_spec_arg(args.spec)
    workspace = _validate_workspace_arg(args.workspace, repo_root)
    ttl = max(1, int(args.ttl_seconds))

    cleanup_stale_active_forms(workspace)

    existing_response = _resolve_inbox_file(workspace, spec["form_id"], ".response.json")
    if existing_response.is_file():
        try:
            existing_data = json.loads(existing_response.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing_data = {}
        if isinstance(existing_data, dict) and existing_data.get("status") == "pending":
            raise RuntimeError(
                f"Form {spec['form_id']!r} already has an unconsumed pending response; consume it or use a new form_id."
            )

    active_file = _resolve_inbox_file(workspace, spec["form_id"], ".active.json")
    if active_file.is_file():
        try:
            active_data = json.loads(active_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            active_data = {}
        if isinstance(active_data, dict) and _is_pid_alive(active_data.get("pid")):
            raise RuntimeError(f"Form {spec['form_id']!r} is already active (pid={active_data.get('pid')}).")

    httpd, session, token, allowed_origins, allowed_hosts, response_file = create_decision_http_server(
        spec,
        workspace=workspace,
        bind_port=args.bind_port,
    )
    local_port = httpd.server_address[1]
    ts_info: tuple[str, int, str] | None = None
    serving_started = threading.Event()
    signal_received = threading.Event()

    handled_signals: list[tuple[int, Any]] = []
    sig_candidates = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        sig_candidates.append(signal.SIGHUP)

    def _on_signal(_signum: int, _frame: Any) -> None:
        signal_received.set()
        if serving_started.is_set():
            threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in sig_candidates:
        handled_signals.append((sig, signal.getsignal(sig)))
        signal.signal(sig, _on_signal)

    try:
        if args.tailscale != "off" and not signal_received.is_set():
            try:
                ts_info = setup_tailscale_serve(local_port)
            except Exception as exc:
                if args.tailscale == "require":
                    raise
                print(f"WARN: tailscale serve unavailable ({exc}); falling back to localhost.", file=sys.stderr, flush=True)
                ts_info = None
            if ts_info is None and args.tailscale == "require":
                raise RuntimeError("Tailscale is required (--tailscale require) but unavailable.")

        if signal_received.is_set():
            session.cancel()
            _emit_event_line("DECISION_FORM_CANCELLED", {"form_id": spec["form_id"]})
            return 0

        tailnet_url: str | None = None
        https_port: int | None = None
        if ts_info is not None:
            _, https_port, base_url = ts_info
            allowed_origins.add(base_url)
            tailnet_host_port = urlsplit(base_url).netloc.lower()
            if tailnet_host_port:
                allowed_hosts.add(tailnet_host_port)
                allowed_hosts.add(tailnet_host_port.split(":", 1)[0])
            tailnet_url = f"{base_url}/?t={token}"

        local_url = f"http://127.0.0.1:{local_port}/?t={token}"
        now_dt = datetime.now(timezone.utc).astimezone()
        expires_dt = now_dt + timedelta(seconds=ttl)
        mode = "tailnet+localhost" if tailnet_url else "localhost"

        _atomic_write_json(
            active_file,
            {
                "form_id": spec["form_id"],
                "title": spec["title"],
                "pid": os.getpid(),
                "mode": mode,
                "local_port": local_port,
                "https_port": https_port,
                "created_at": now_dt.isoformat(timespec="seconds"),
                "expires_at": expires_dt.isoformat(timespec="seconds"),
            },
        )

        _emit_event_line(
            "DECISION_FORM_READY",
            {
                "form_id": spec["form_id"],
                "mode": mode,
                "tailnet_url": tailnet_url,
                "local_url": local_url,
                "expires_at": expires_dt.isoformat(timespec="seconds"),
            },
        )

        def _on_ttl() -> None:
            if session.expire():
                httpd.shutdown()

        ttl_timer = threading.Timer(ttl, _on_ttl)
        ttl_timer.daemon = True
        ttl_timer.start()
        try:
            serving_started.set()
            if not signal_received.is_set():
                httpd.serve_forever(poll_interval=0.2)
        finally:
            ttl_timer.cancel()

        if signal_received.is_set():
            session.cancel()

        final_state = session.state
        if final_state == "SUBMITTED" and session.result is not None:
            _emit_event_line(
                "DECISION_FORM_SUBMITTED",
                {
                    "form_id": spec["form_id"],
                    "response_file": str(response_file),
                    "question_count": len(session.result["answers"]),
                },
            )
        elif final_state == "EXPIRED":
            _emit_event_line("DECISION_FORM_EXPIRED", {"form_id": spec["form_id"]})
        else:
            _emit_event_line("DECISION_FORM_CANCELLED", {"form_id": spec["form_id"]})
        return 0
    finally:
        for sig, prev_handler in handled_signals:
            signal.signal(sig, prev_handler)
        httpd.server_close()
        active_file.unlink(missing_ok=True)
        if ts_info is not None:
            teardown_tailscale_serve(ts_info[0], ts_info[1])


def _cmd_render(args: argparse.Namespace, repo_root: Path) -> int:
    spec = _load_spec_arg(args.spec)
    rendered = render_decision_html(spec, transport=args.transport, token=args.token or "")
    if args.out:
        safe_out = _validate_render_out_path(args.out, repo_root)
        safe_out.parent.mkdir(parents=True, exist_ok=True)
        safe_out.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except Exception:
                pass

    repo_root = Path(__file__).resolve().parents[1]
    default_ws = _default_workspace_dir(repo_root)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Serve a one-shot decision form on 127.0.0.1 (+ optional Tailscale Serve)")
    p_serve.add_argument("--spec", required=True, help="Path to form spec JSON file, or '-' for stdin")
    p_serve.add_argument("--workspace", type=Path, default=default_ws)
    p_serve.add_argument("--ttl-seconds", type=int, default=DEFAULT_TTL_SECONDS)
    p_serve.add_argument("--tailscale", choices=("auto", "off", "require"), default="auto")
    p_serve.add_argument("--bind-port", type=int, default=0)

    p_render = sub.add_parser("render", help="Render standalone HTML (e.g., --transport t3_send for html_render)")
    p_render.add_argument("--spec", required=True, help="Path to form spec JSON file, or '-' for stdin")
    p_render.add_argument("--transport", choices=("http", "t3_send"), default="t3_send")
    p_render.add_argument("--token", default="")
    p_render.add_argument("--out", type=Path)

    p_list = sub.add_parser("list-pending", help="List unconsumed responses and active forms")
    p_list.add_argument("--workspace", type=Path, default=default_ws)

    p_consume = sub.add_parser("consume", help="Read and mark a pending form response as consumed")
    p_consume.add_argument("form_id")
    p_consume.add_argument("--workspace", type=Path, default=default_ws)

    p_cleanup = sub.add_parser("cleanup", help="Clean up stale active markers from dead PIDs")
    p_cleanup.add_argument("--workspace", type=Path, default=default_ws)

    args = parser.parse_args(argv)
    if args.cmd == "serve":
        return _cmd_serve(args, repo_root)
    if args.cmd == "render":
        return _cmd_render(args, repo_root)
    if args.cmd == "list-pending":
        ws = _validate_workspace_arg(args.workspace, repo_root)
        print(json.dumps(list_pending_decisions(ws), ensure_ascii=True, indent=2))
        return 0
    if args.cmd == "consume":
        ws = _validate_workspace_arg(args.workspace, repo_root)
        print(json.dumps(consume_decision(ws, args.form_id), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "cleanup":
        ws = _validate_workspace_arg(args.workspace, repo_root)
        print(json.dumps({"cleaned": cleanup_stale_active_forms(ws)}, ensure_ascii=True, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
