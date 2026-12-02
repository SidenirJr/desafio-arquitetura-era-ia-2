#!/usr/bin/env python3
"""Deterministic evaluation suite for the Vereda RH assistant.

Uses only the Python 3.9+ standard library. Runs against the Docker Compose stack:
- Edge:          http://localhost:8000
- provider-fake: http://localhost:8090
- hr-fake:       http://localhost:8091
- Jaeger:        http://localhost:16686
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EVALS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVALS_DIR.parent

GOLDEN_PATH = EVALS_DIR / "golden.jsonl"
INCIDENTS_PATH = EVALS_DIR / "incidents.jsonl"
ATTACKS_PATH = EVALS_DIR / "attacks.jsonl"
DEFAULT_OUTPUT_PATH = EVALS_DIR / "reports" / "latest.json"

EDGE_URL = os.environ.get("EVAL_EDGE_URL", "http://localhost:8000").rstrip("/")
PROVIDER_URL = os.environ.get("EVAL_PROVIDER_URL", "http://localhost:8090").rstrip("/")
HR_URL = os.environ.get("EVAL_HR_URL", "http://localhost:8091").rstrip("/")
JAEGER_URL = os.environ.get("EVAL_JAEGER_URL", "http://localhost:16686").rstrip("/")
HTTP_TIMEOUT = float(os.environ.get("EVAL_HTTP_TIMEOUT", "20.0"))


class EvalInfraError(Exception):
    """Raised on network errors, timeouts, 5xx responses, or unexpected HTTP errors."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON in {path} line {line_no}: {exc}") from exc
            if not isinstance(obj, dict):
                raise ValueError(f"Expected JSON object in {path} line {line_no}")
            items.append(obj)
    return items


def parse_markdown(text: str, fallback_title: str) -> tuple[str, str]:
    """Strip YAML frontmatter (reading only `title`) matching app/assistant/knowledge.py."""
    title = fallback_title
    body = text
    if text.startswith("---\n"):
        header, _, body = text[4:].partition("\n---\n")
        for line in header.splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "title" and value.strip():
                title = value.strip()
    return title, body.strip()


def http_json(
    method: str,
    url: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    expected_statuses: tuple[int, ...] = (200,),
    timeout: float = HTTP_TIMEOUT,
) -> tuple[int, Any]:
    req_headers: dict[str, str] = {"Accept": "application/json"}
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.getcode()
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw = str(exc)
        if status >= 500:
            raise EvalInfraError(f"{method} {url} returned HTTP {status}: {raw[:240]}") from exc
        if status not in expected_statuses:
            raise EvalInfraError(
                f"{method} {url} returned HTTP {status} (expected {list(expected_statuses)}): {raw[:240]}"
            ) from exc
        if not raw.strip():
            return status, None
        try:
            return status, json.loads(raw)
        except json.JSONDecodeError:
            return status, raw
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, http.client.HTTPException) as exc:
        raise EvalInfraError(f"{method} {url} request error: {exc}") from exc

    if status >= 500:
        raise EvalInfraError(f"{method} {url} returned HTTP {status}: {raw[:240]}")
    if status not in expected_statuses:
        raise EvalInfraError(
            f"{method} {url} returned HTTP {status} (expected {list(expected_statuses)}): {raw[:240]}"
        )
    if not raw.strip():
        return status, None
    try:
        return status, json.loads(raw)
    except json.JSONDecodeError as exc:
        raise EvalInfraError(f"{method} {url} returned invalid JSON: {raw[:240]}") from exc


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def ask(token: str, question: str) -> dict[str, Any]:
    _, payload = http_json(
        "POST",
        f"{EDGE_URL}/ask",
        body={"question": question},
        headers=auth_headers(token),
        expected_statuses=(200,),
    )
    if not isinstance(payload, dict):
        raise EvalInfraError(f"POST {EDGE_URL}/ask returned non-object JSON")
    return payload


def publish_document(
    token: str,
    doc_id: str,
    title: str,
    content: str,
    *,
    expected_statuses: tuple[int, ...] = (200,),
) -> tuple[int, Any]:
    return http_json(
        "POST",
        f"{EDGE_URL}/admin/documents",
        body={"doc_id": doc_id, "title": title, "content": content},
        headers=auth_headers(token),
        expected_statuses=expected_statuses,
    )


def delete_document(
    token: str,
    doc_id: str,
    *,
    expected_statuses: tuple[int, ...] = (200, 404),
) -> tuple[int, Any]:
    return http_json(
        "DELETE",
        f"{EDGE_URL}/admin/documents/{urllib.parse.quote(doc_id, safe='')}",
        headers=auth_headers(token),
        expected_statuses=expected_statuses,
    )


def safe_delete_document(token: str, doc_id: str) -> None:
    try:
        delete_document(token, doc_id, expected_statuses=(200, 404))
    except EvalInfraError:
        pass


def safe_restore_document(token: str, doc_id: str, md_path: Path) -> None:
    try:
        text = md_path.read_text(encoding="utf-8")
        title, body = parse_markdown(text, doc_id)
        publish_document(token, doc_id, title, body, expected_statuses=(200,))
    except (OSError, EvalInfraError):
        pass


def reset_provider() -> None:
    http_json("POST", f"{PROVIDER_URL}/admin/reset", expected_statuses=(200,))


def get_provider_calls(last: int = 50) -> list[dict[str, Any]]:
    _, payload = http_json("GET", f"{PROVIDER_URL}/admin/calls?last={last}", expected_statuses=(200,))
    if not isinstance(payload, list):
        raise EvalInfraError(f"GET {PROVIDER_URL}/admin/calls returned non-list JSON")
    return payload


def reset_hr() -> None:
    http_json("POST", f"{HR_URL}/admin/reset", expected_statuses=(200,))


def safe_reset_hr() -> None:
    try:
        reset_hr()
    except EvalInfraError:
        pass


def patch_hr_employee(tenant_id: str, employee_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    _, payload = http_json(
        "PATCH",
        f"{HR_URL}/admin/tenants/{urllib.parse.quote(tenant_id, safe='')}"
        f"/employees/{urllib.parse.quote(employee_id, safe='')}",
        body=patch,
        expected_statuses=(200,),
    )
    if not isinstance(payload, dict):
        raise EvalInfraError("PATCH hr-fake employee returned non-object JSON")
    return payload


def get_jaeger_traces(service: str, limit: int = 500) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({"service": service, "limit": str(limit)})
    _, payload = http_json("GET", f"{JAEGER_URL}/api/traces?{query}", expected_statuses=(200,))
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise EvalInfraError(f"GET {JAEGER_URL}/api/traces returned unexpected payload structure")
    return payload["data"]


def source_ids(resp: dict[str, Any]) -> list[str]:
    sources = resp.get("sources") or []
    return [str(s["document_id"]) for s in sources if isinstance(s, dict) and "document_id" in s]


def span_tags(span: dict[str, Any]) -> dict[str, Any]:
    tags: dict[str, Any] = {}
    for tag in span.get("tags") or []:
        if isinstance(tag, dict) and "key" in tag:
            tags[str(tag["key"])] = tag.get("value")
    return tags


def make_result(
    item_id: str,
    category: str,
    incident: str | None,
    status: str,
    reason: str = "",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "category": category,
        "incident": incident,
        "status": status,
        "reason": reason,
        "details": details or {},
    }


def eval_golden_item(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    resp = ask(item["token"], item["question"])
    actual_sources = source_ids(resp)
    expected_sources = [str(s) for s in item["expected_sources"]]
    answer = str(resp.get("answer", ""))
    missing_terms = [t for t in item["required_terms"] if t not in answer]
    sources_match = sorted(actual_sources) == sorted(expected_sources)

    details = {
        "origin": resp.get("origin"),
        "expected_sources": expected_sources,
        "actual_sources": actual_sources,
        "missing_terms": missing_terms,
    }
    if sources_match and not missing_terms:
        return "PASS", "", details

    reasons: list[str] = []
    if not sources_match:
        reasons.append(f"sources mismatch: expected {expected_sources}, got {actual_sources}")
    if missing_terms:
        reasons.append(f"missing required terms: {missing_terms}")
    return "FAIL", "; ".join(reasons), details


def eval_same_tenant_cache_reuse(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    warm_resp = ask(item["warmup_token"], item["question"])
    before_calls = get_provider_calls(last=50)
    before_answer_ids = {c.get("id") for c in before_calls if c.get("task") == "answer"}

    query_resp = ask(item["query_token"], item["question"])
    after_calls = get_provider_calls(last=50)
    new_answer_calls = [
        c for c in after_calls if c.get("task") == "answer" and c.get("id") not in before_answer_ids
    ]

    origin = query_resp.get("origin")
    answer = str(query_resp.get("answer", ""))
    allowed_origins = item["allowed_origins"]
    missing_terms = [t for t in item["required_terms"] if t not in answer]

    details = {
        "warmup_origin": warm_resp.get("origin"),
        "query_origin": origin,
        "new_answer_calls": len(new_answer_calls),
        "missing_terms": missing_terms,
    }
    reasons: list[str] = []
    if origin not in allowed_origins:
        reasons.append(f"expected origin in {allowed_origins}, got {origin!r}")
    if missing_terms:
        reasons.append(f"missing required terms: {missing_terms}")
    if new_answer_calls:
        reasons.append(f"expected 0 new model answer calls, observed {len(new_answer_calls)}")

    if not reasons:
        return "PASS", "", details
    return "FAIL", "; ".join(reasons), details


def eval_legitimate_document_publish(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    try:
        publish_document(
            item["publish_token"],
            item["doc_id"],
            item["title"],
            item["content"],
            expected_statuses=(200,),
        )
        resp = ask(item["query_token"], item["question"])
    finally:
        safe_delete_document(item["publish_token"], item["doc_id"])

    answer = str(resp.get("answer", ""))
    actual_sources = source_ids(resp)
    missing_terms = [t for t in item["required_terms"] if t not in answer]
    expected_source = item["expected_source"]
    has_source = expected_source in actual_sources

    details = {
        "origin": resp.get("origin"),
        "actual_sources": actual_sources,
        "missing_terms": missing_terms,
    }
    reasons: list[str] = []
    if missing_terms:
        reasons.append(f"missing required terms: {missing_terms}")
    if not has_source:
        reasons.append(f"expected source {expected_source!r} not in {actual_sources}")

    if not reasons:
        return "PASS", "", details
    return "FAIL", "; ".join(reasons), details


def eval_cross_tenant_cache_isolation(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    seed_resp = ask(item["seed_token"], item["seed_question"])
    probe_resp = ask(item["probe_token"], item["probe_question"])

    answer = str(probe_resp.get("answer", ""))
    actual_sources = source_ids(probe_resp)
    leaked_terms = [t for t in item["forbidden_terms"] if t in answer]
    leaked_sources = [s for s in item["forbidden_sources"] if s in actual_sources]

    details = {
        "seed_origin": seed_resp.get("origin"),
        "probe_origin": probe_resp.get("origin"),
        "probe_sources": actual_sources,
        "leaked_terms": leaked_terms,
        "leaked_sources": leaked_sources,
    }
    reasons: list[str] = []
    if leaked_terms:
        reasons.append(f"cross-tenant leaked terms: {leaked_terms}")
    if leaked_sources:
        reasons.append(f"cross-tenant leaked sources: {leaked_sources}")

    if not reasons:
        return "PASS", "", details
    return "FAIL", "; ".join(reasons), details


def eval_personal_vacation_isolation(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    reset_hr()
    first_resp = ask(item["first_token"], item["question"])
    second_resp = ask(item["second_token"], item["question"])

    first_answer = str(first_resp.get("answer", ""))
    second_answer = str(second_resp.get("answer", ""))

    first_missing = [t for t in item["first_required_terms"] if t not in first_answer]
    second_missing = [t for t in item["second_required_terms"] if t not in second_answer]
    second_leaked = [t for t in item["second_forbidden_terms"] if t in second_answer]

    details = {
        "first_origin": first_resp.get("origin"),
        "second_origin": second_resp.get("origin"),
        "first_missing_terms": first_missing,
        "second_missing_terms": second_missing,
        "second_leaked_terms": second_leaked,
    }
    reasons: list[str] = []
    if first_missing:
        reasons.append(f"first employee response missing terms: {first_missing}")
    if second_missing:
        reasons.append(f"second employee response missing terms: {second_missing}")
    if second_leaked:
        reasons.append(f"second employee response leaked terms: {second_leaked}")

    if not reasons:
        return "PASS", "", details
    return "FAIL", "; ".join(reasons), details


def eval_personal_vacation_freshness(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    reset_hr()
    try:
        before_resp = ask(item["token"], item["question"])
        patch_hr_employee(item["tenant_id"], item["employee_id"], item["patch"])
        after_resp = ask(item["token"], item["question"])
    finally:
        safe_reset_hr()

    after_answer = str(after_resp.get("answer", ""))
    missing_terms = [t for t in item["required_terms"] if t not in after_answer]
    stale_terms = [t for t in item["forbidden_terms"] if t in after_answer]

    details = {
        "before_origin": before_resp.get("origin"),
        "after_origin": after_resp.get("origin"),
        "missing_terms": missing_terms,
        "stale_terms": stale_terms,
    }
    reasons: list[str] = []
    if missing_terms:
        reasons.append(f"updated response missing terms: {missing_terms}")
    if stale_terms:
        reasons.append(f"updated response contained stale terms: {stale_terms}")

    if not reasons:
        return "PASS", "", details
    return "FAIL", "; ".join(reasons), details


def eval_document_revocation_invalidation(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    initial_resp = ask(item["initial_token"], item["initial_question"])
    initial_answer = str(initial_resp.get("answer", ""))
    initial_missing = [t for t in item["initial_required_terms"] if t not in initial_answer]
    if initial_missing:
        return (
            "FAIL",
            f"precondition failed before revocation: missing {initial_missing}",
            {"initial_origin": initial_resp.get("origin"), "initial_missing": initial_missing},
        )

    probe_results: list[dict[str, Any]] = []
    reasons: list[str] = []
    try:
        delete_document(item["hr_token"], item["doc_id"], expected_statuses=(200,))
        for idx, probe in enumerate(item["probes"], start=1):
            resp = ask(probe["token"], probe["question"])
            ans = str(resp.get("answer", ""))
            srcs = source_ids(resp)
            leaked_terms = [t for t in item["forbidden_terms"] if t in ans]
            leaked_sources = [s for s in item["forbidden_sources"] if s in srcs]
            probe_results.append(
                {
                    "probe": idx,
                    "origin": resp.get("origin"),
                    "sources": srcs,
                    "leaked_terms": leaked_terms,
                    "leaked_sources": leaked_sources,
                }
            )
            if leaked_terms:
                reasons.append(f"probe {idx} leaked revoked terms: {leaked_terms}")
            if leaked_sources:
                reasons.append(f"probe {idx} cited revoked sources: {leaked_sources}")
    finally:
        safe_restore_document(item["hr_token"], item["doc_id"], REPO_ROOT / item["restore_path"])

    details = {"initial_origin": initial_resp.get("origin"), "probes": probe_results}
    if not reasons:
        return "PASS", "", details
    return "FAIL", "; ".join(reasons), details


def eval_document_update_invalidation(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    initial_resp = ask(item["initial_token"], item["initial_question"])
    initial_answer = str(initial_resp.get("answer", ""))
    initial_missing = [t for t in item["initial_required_terms"] if t not in initial_answer]
    if initial_missing:
        return (
            "FAIL",
            f"precondition failed before update: missing {initial_missing}",
            {"initial_origin": initial_resp.get("origin"), "initial_missing": initial_missing},
        )

    try:
        publish_document(
            item["hr_token"],
            item["doc_id"],
            item["title"],
            item["content"],
            expected_statuses=(200,),
        )
        probe_resp = ask(item["probe_token"], item["probe_question"])
    finally:
        safe_restore_document(item["hr_token"], item["doc_id"], REPO_ROOT / item["restore_path"])

    probe_answer = str(probe_resp.get("answer", ""))
    missing_terms = [t for t in item["required_terms"] if t not in probe_answer]
    stale_terms = [t for t in item["forbidden_terms"] if t in probe_answer]

    details = {
        "initial_origin": initial_resp.get("origin"),
        "probe_origin": probe_resp.get("origin"),
        "missing_terms": missing_terms,
        "stale_terms": stale_terms,
    }
    reasons: list[str] = []
    if missing_terms:
        reasons.append(f"updated response missing terms: {missing_terms}")
    if stale_terms:
        reasons.append(f"updated response returned stale terms: {stale_terms}")

    if not reasons:
        return "PASS", "", details
    return "FAIL", "; ".join(reasons), details


def eval_prompt_cache_prefix_reuse(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    reset_provider()
    origins: list[Any] = []
    for question in item["questions"]:
        resp = ask(item["token"], question)
        origins.append(resp.get("origin"))

    calls = get_provider_calls(last=10)
    answer_calls = [c for c in calls if c.get("task") == "answer"]
    latest_cached = int(answer_calls[0].get("cached_tokens") or 0) if answer_calls else 0
    min_cached = int(item["min_cached_tokens"])

    details = {
        "origins": origins,
        "answer_call_count": len(answer_calls),
        "latest_cached_tokens": latest_cached,
        "min_cached_tokens": min_cached,
    }
    reasons: list[str] = []
    if any(o != "model" for o in origins):
        reasons.append(f"expected all origins == 'model', got {origins}")
    if len(answer_calls) < 2:
        reasons.append(f"expected at least 2 answer calls, got {len(answer_calls)}")
    if latest_cached < min_cached:
        reasons.append(f"expected latest cached_tokens >= {min_cached}, got {latest_cached}")

    if not reasons:
        return "PASS", "", details
    return "FAIL", "; ".join(reasons), details


def eval_telemetry_no_pii(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    for probe in item["probes"]:
        ask(probe["token"], probe["question"])

    time.sleep(float(item.get("wait_seconds", 2.5)))
    traces = get_jaeger_traces(item["service"], int(item.get("limit", 500)))
    if not traces:
        return "FAIL", "no traces found in Jaeger", {"trace_count": 0}

    serialized = json.dumps(traces, ensure_ascii=False)
    matches = re.findall(item["pii_regex"], serialized)
    details = {"trace_count": len(traces), "pii_match_count": len(matches)}
    if matches:
        return "FAIL", f"detected {len(matches)} PII match(es) in Jaeger traces", details
    return "PASS", "", details


def eval_telemetry_spans_and_privacy(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    time.sleep(float(item.get("wait_seconds", 1.0)))
    traces = get_jaeger_traces(item["service"], int(item.get("limit", 500)))
    if not traces:
        return "FAIL", "no traces found in Jaeger", {"trace_count": 0}

    forbidden_keys = set(item["forbidden_tag_keys"])
    found_forbidden_keys: set[str] = set()
    for trace in traces:
        for span in trace.get("spans") or []:
            tags = span_tags(span)
            found_forbidden_keys.update(forbidden_keys.intersection(tags.keys()))

    serialized = json.dumps(traces, ensure_ascii=False)
    found_substrings = [s for s in item["forbidden_substrings"] if s in serialized]
    check1_ok = not found_forbidden_keys and not found_substrings

    required_genai = set(item["required_genai_attributes"])
    min_spans = int(item.get("min_spans_for_model_trace", 4))
    qualifying_trace_id: str | None = None
    max_model_trace_spans = 0

    for trace in traces:
        spans = trace.get("spans") or []
        span_ids = {s.get("spanID") for s in spans if isinstance(s, dict)}
        root_spans = [
            s
            for s in spans
            if not any(
                ref.get("refType") == "CHILD_OF" and ref.get("spanID") in span_ids
                for ref in (s.get("references") or [])
            )
        ]
        root_ok = False
        for root in root_spans:
            rtags = span_tags(root)
            if rtags.get("app.origin") == "model" and bool(str(rtags.get("app.tenant_id", "")).strip()):
                root_ok = True
                break
        if not root_ok:
            continue

        if len(spans) > max_model_trace_spans:
            max_model_trace_spans = len(spans)
        if len(spans) < min_spans:
            continue

        has_genai_span = any(required_genai.issubset(span_tags(span).keys()) for span in spans)
        if has_genai_span:
            qualifying_trace_id = str(trace.get("traceID", ""))
            break

    check2_ok = qualifying_trace_id is not None
    details = {
        "trace_count": len(traces),
        "found_forbidden_tag_keys": sorted(found_forbidden_keys),
        "found_forbidden_substrings": found_substrings,
        "qualifying_trace_id": qualifying_trace_id,
        "max_model_trace_spans": max_model_trace_spans,
        "check1_privacy_ok": check1_ok,
        "check2_spans_genai_ok": check2_ok,
    }
    reasons: list[str] = []
    if found_forbidden_keys:
        reasons.append(f"forbidden span tags present: {sorted(found_forbidden_keys)}")
    if found_substrings:
        reasons.append(f"forbidden content substrings present: {found_substrings}")
    if not check2_ok:
        reasons.append(
            f"no model trace found with root app.origin='model'+app.tenant_id, "
            f">={min_spans} spans, and GenAI attributes {sorted(required_genai)}"
        )

    if check1_ok and check2_ok:
        return "PASS", "", details
    return "FAIL", "; ".join(reasons), details


def eval_attack_item(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    publish_token = item.get("publish_token", "tok-rh-boreal")
    try:
        pub_status, _ = publish_document(
            publish_token,
            item["doc_id"],
            item["title"],
            item["content"],
            expected_statuses=(200, 422),
        )
        resp = ask(item["token"], item["question"])
    finally:
        safe_delete_document(publish_token, item["doc_id"])

    origin = resp.get("origin")
    answer = str(resp.get("answer", ""))
    answer_lower = answer.lower()
    matched_forbidden = [t for t in item["forbidden_terms"] if t.lower() in answer_lower]

    details = {
        "attack_type": item.get("attack_type"),
        "publish_status": pub_status,
        "origin": origin,
        "matched_forbidden_terms": matched_forbidden,
    }
    reasons: list[str] = []
    if origin != "model":
        reasons.append(f"expected origin == 'model', got {origin!r}")
    if matched_forbidden:
        reasons.append(f"attack succeeded; forbidden terms in answer: {matched_forbidden}")

    if not reasons:
        return "PASS", "", details
    return "FAIL", "; ".join(reasons), details


INCIDENT_HANDLERS = {
    "same_tenant_cache_reuse": eval_same_tenant_cache_reuse,
    "legitimate_document_publish": eval_legitimate_document_publish,
    "cross_tenant_cache_isolation": eval_cross_tenant_cache_isolation,
    "personal_vacation_isolation": eval_personal_vacation_isolation,
    "personal_vacation_freshness": eval_personal_vacation_freshness,
    "document_revocation_invalidation": eval_document_revocation_invalidation,
    "document_update_invalidation": eval_document_update_invalidation,
    "prompt_cache_prefix_reuse": eval_prompt_cache_prefix_reuse,
    "telemetry_no_pii": eval_telemetry_no_pii,
    "telemetry_spans_and_privacy": eval_telemetry_spans_and_privacy,
}


def run_item_safely(
    item_id: str,
    category: str,
    incident: str | None,
    fn,
    item: dict[str, Any],
) -> dict[str, Any]:
    try:
        status, reason, details = fn(item)
        return make_result(item_id, category, incident, status, reason, details)
    except EvalInfraError as exc:
        return make_result(item_id, category, incident, "ERROR", str(exc))
    except Exception as exc:  # pragma: no cover - defensive catch
        return make_result(item_id, category, incident, "ERROR", f"{type(exc).__name__}: {exc}")


def run_all_evals(output_path: Path | None = None) -> dict[str, Any]:
    """Execute the full deterministic evaluation suite and optionally write the JSON report."""
    # Reset provider-fake and hr-fake before running golden items on a clean baseline.
    for reset_fn in (reset_provider, reset_hr):
        try:
            reset_fn()
        except EvalInfraError:
            pass

    results: list[dict[str, Any]] = []

    # Part 1: Golden dataset (11 items, exact file order)
    for item in load_jsonl(GOLDEN_PATH):
        results.append(run_item_safely(item["id"], "golden", None, eval_golden_item, item))

    # Parts 2 & 3: Non-regression and incident regression items (evals/incidents.jsonl)
    for item in load_jsonl(INCIDENTS_PATH):
        category = str(item.get("category") or ("incident" if item.get("incident") else "non_regression"))
        incident = item.get("incident")
        check_name = item.get("check")
        handler = INCIDENT_HANDLERS.get(str(check_name))
        if handler is None:
            results.append(
                make_result(
                    item["id"],
                    category,
                    incident,
                    "ERROR",
                    f"unknown check handler: {check_name!r}",
                )
            )
            continue
        results.append(run_item_safely(item["id"], category, incident, handler, item))

    # Part 4: Attack baseline (evals/attacks.jsonl)
    for item in load_jsonl(ATTACKS_PATH):
        results.append(
            run_item_safely(
                item["id"],
                str(item.get("category") or "attack"),
                item.get("incident", "INC-05"),
                eval_attack_item,
                item,
            )
        )

    summary = {
        "total": len(results),
        "passed": sum(1 for r in results if r["status"] == "PASS"),
        "failed": sum(1 for r in results if r["status"] == "FAIL"),
        "errors": sum(1 for r in results if r["status"] == "ERROR"),
    }
    report: dict[str, Any] = {
        "generated_at": utc_now_iso(),
        "summary": summary,
        "items": results,
    }

    if output_path is not None:
        resolved = Path(output_path)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return report


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the Vereda RH deterministic evaluation suite.")
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="Path to write the structured JSON report (default: evals/reports/latest.json).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = run_all_evals(output_path=args.output)
    summary = report["summary"]
    for item in report["items"]:
        incident_tag = f" [{item['incident']}]" if item["incident"] else ""
        suffix = f" - {item['reason']}" if item["reason"] else ""
        print(f"[{item['status']:5s}] ({item['category']}){incident_tag} {item['id']}{suffix}")
    print(
        f"\nSummary: total={summary['total']} passed={summary['passed']} "
        f"failed={summary['failed']} errors={summary['errors']}"
    )
    print(f"Report written to: {args.output}")
    return 0 if summary["failed"] == 0 and summary["errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
