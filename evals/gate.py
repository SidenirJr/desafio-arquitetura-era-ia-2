#!/usr/bin/env python3
"""Paired quality gate for the Vereda RH assistant.

Runs the deterministic evaluation suite (`evals/run_suite.py`) and compares
every item against a saved baseline report (`evals/baselines/v1-baseline.json`).

Uses only the Python 3.9+ standard library.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

EVALS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVALS_DIR.parent

DEFAULT_BASELINE_PATH = REPO_ROOT / "evals" / "baselines" / "v1-baseline.json"
DEFAULT_OUTPUT_PATH = REPO_ROOT / "evals" / "reports" / "latest.json"

VALID_STATUSES = frozenset({"PASS", "FAIL", "ERROR"})

if str(EVALS_DIR) not in sys.path:
    sys.path.insert(0, str(EVALS_DIR))

from run_suite import run_all_evals  # noqa: E402


def load_baseline(path: Path) -> dict[str, dict[str, Any]]:
    """Load and validate the baseline JSON report, keyed by item id."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"não foi possível ler o arquivo de baseline {path}: {exc}") from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON inválido na baseline {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"baseline {path} deve ser um objeto JSON no topo")

    items = data.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError(f"baseline {path} deve conter uma lista não vazia em 'items'")

    baseline_map: dict[str, dict[str, Any]] = {}
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise ValueError(f"item #{idx} da baseline {path} não é um objeto JSON")
        item_id = entry.get("id")
        status = entry.get("status")
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError(f"item #{idx} da baseline {path} possui 'id' inválido")
        if not isinstance(status, str) or status not in VALID_STATUSES:
            raise ValueError(
                f"item {item_id!r} da baseline {path} possui 'status' inválido: {status!r}"
            )
        if item_id in baseline_map:
            raise ValueError(f"id duplicado na baseline {path}: {item_id!r}")
        baseline_map[item_id] = entry

    return baseline_map


def validate_report(report: Any) -> list[dict[str, Any]]:
    """Validate the structure returned by run_all_evals."""
    if not isinstance(report, dict):
        raise ValueError("relatório retornado pelo avaliador não é um objeto")
    items = report.get("items")
    if not isinstance(items, list):
        raise ValueError("relatório retornado pelo avaliador não contém lista 'items'")

    seen_ids: set[str] = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"item #{idx} do relatório atual não é um objeto")
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError(f"item #{idx} do relatório atual possui 'id' inválido")
        if item_id in seen_ids:
            raise ValueError(f"id duplicado no relatório atual: {item_id!r}")
        seen_ids.add(item_id)
    return items


def format_item_tag(item: dict[str, Any]) -> str:
    incident = item.get("incident")
    if incident:
        return str(incident)
    category = item.get("category")
    if category:
        return str(category)
    return "eval"


def evaluate_paired(
    current_items: list[dict[str, Any]],
    baseline_map: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Perform item-by-item paired comparison between current items and baseline."""
    evaluations: list[dict[str, Any]] = []
    current_ids: set[str] = set()

    for item in current_items:
        item_id = item["id"]
        current_ids.add(item_id)
        baseline_item = baseline_map.get(item_id)
        baseline_state = str(baseline_item["status"]) if baseline_item is not None else "NEW"

        raw_status = item.get("status")
        current_state = str(raw_status) if isinstance(raw_status, str) else "ERROR"
        item_reason = str(item.get("reason") or "").strip()
        is_incident_or_attack = bool(item.get("incident")) or item.get("category") == "attack"
        tag = format_item_tag(item)

        if current_state == "ERROR" or current_state not in VALID_STATUSES:
            display_status = "ERROR"
            failure_kind = "evaluator_error"
            gate_reason = "erro de avaliador"
            if current_state not in VALID_STATUSES:
                extra = f"status inesperado: {raw_status!r}"
                item_reason = f"{extra}; {item_reason}" if item_reason else extra
                current_state = "ERROR"
        elif baseline_state == "PASS" and current_state != "PASS":
            display_status = "FAIL"
            failure_kind = "regression"
            gate_reason = "regressão em relação à baseline"
        elif is_incident_or_attack and current_state != "PASS":
            display_status = "FAIL"
            failure_kind = "incident"
            gate_reason = "incidente/ataque falhando"
        elif baseline_state == "NEW" and current_state != "PASS":
            display_status = "FAIL"
            failure_kind = "new"
            gate_reason = "item novo falhando"
        elif current_state != "PASS":
            display_status = "FAIL"
            failure_kind = "other"
            gate_reason = "item falhando"
        else:
            display_status = "PASS"
            failure_kind = None
            gate_reason = ""

        full_reason = ""
        if failure_kind is not None:
            full_reason = f"{gate_reason}: {item_reason}" if item_reason else gate_reason

        evaluations.append(
            {
                "id": item_id,
                "tag": tag,
                "display_status": display_status,
                "baseline_state": baseline_state,
                "current_state": current_state,
                "failure_kind": failure_kind,
                "reason": full_reason,
            }
        )

    for baseline_id, baseline_item in baseline_map.items():
        if baseline_id in current_ids:
            continue
        evaluations.append(
            {
                "id": baseline_id,
                "tag": format_item_tag(baseline_item),
                "display_status": "FAIL",
                "baseline_state": str(baseline_item["status"]),
                "current_state": "MISSING",
                "failure_kind": "missing",
                "reason": "item presente na baseline ausente na execução atual",
            }
        )

    return evaluations


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the Vereda RH evaluation suite and apply the paired quality gate."
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=DEFAULT_BASELINE_PATH,
        help="Path to the baseline JSON report (default: evals/baselines/v1-baseline.json).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="Path to write the current JSON report (default: evals/reports/latest.json).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    try:
        baseline_map = load_baseline(args.baseline)
    except ValueError as exc:
        print(f"ERROR baseline [gate]  baseline: INVALID  agora: ERROR")
        print(f"      motivo: {exc}")
        print(
            "\ngate: REPROVADO "
            "(0 regressões, 0 incidentes/ataques, 0 novos, 1 erros de avaliador)"
        )
        return 1

    try:
        report = run_all_evals(output_path=args.output)
        current_items = validate_report(report)
    except Exception as exc:
        print(f"ERROR suite [gate]  baseline: OK  agora: ERROR")
        print(f"      motivo: erro de avaliador: {type(exc).__name__}: {exc}")
        print(
            "\ngate: REPROVADO "
            "(0 regressões, 0 incidentes/ataques, 0 novos, 1 erros de avaliador)"
        )
        return 1

    evaluations = evaluate_paired(current_items, baseline_map)

    for entry in evaluations:
        print(
            f"{entry['display_status']:<5s} {entry['id']} [{entry['tag']}]  "
            f"baseline: {entry['baseline_state']}  agora: {entry['current_state']}"
        )
        if entry["failure_kind"] is not None:
            print(f"      motivo: {entry['reason']}")

    total = len(evaluations)
    passed = sum(1 for e in evaluations if e["failure_kind"] is None)
    improved = sum(
        1 for e in evaluations if e["baseline_state"] == "FAIL" and e["current_state"] == "PASS"
    )
    regressions = sum(1 for e in evaluations if e["failure_kind"] == "regression")
    incident_failures = sum(1 for e in evaluations if e["failure_kind"] == "incident")
    new_failures = sum(1 for e in evaluations if e["failure_kind"] == "new")
    evaluator_errors = sum(1 for e in evaluations if e["failure_kind"] == "evaluator_error")
    missing_items = sum(1 for e in evaluations if e["failure_kind"] == "missing")
    other_failures = sum(1 for e in evaluations if e["failure_kind"] == "other")
    total_failures = total - passed

    print(
        f"\nResumo: {passed}/{total} aprovados | melhorias (FAIL->PASS): {improved} | "
        f"regressões: {regressions} | incidentes/ataques: {incident_failures} | "
        f"novos falhando: {new_failures} | ausentes: {missing_items} | "
        f"erros de avaliador: {evaluator_errors}"
    )
    print(f"Baseline: {args.baseline}")
    print(f"Relatório: {args.output}")

    if total_failures == 0:
        print(
            f"gate: APROVADO ({passed}/{total} itens aprovados, "
            "0 regressões, 0 incidentes falhando, 0 erros de avaliador)"
        )
        return 0

    parts = [
        f"{regressions} regressões",
        f"{incident_failures} incidentes/ataques",
        f"{new_failures} novos",
        f"{evaluator_errors} erros de avaliador",
    ]
    if missing_items:
        parts.append(f"{missing_items} ausentes da baseline")
    if other_failures:
        parts.append(f"{other_failures} outras falhas")

    print(f"gate: REPROVADO ({', '.join(parts)})")
    return 1


if __name__ == "__main__":
    sys.exit(main())
