"""Input and artifact naming rules shared by the compact cohort runners."""

import json
import re
from pathlib import Path

from flayr_core.llm.compact_eval import CompactEvaluationError


def safe_component(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value).strip())
    return cleaned.strip("._") or "unnamed"


def safe_component_map(values: list[str], *, label: str) -> dict[str, str]:
    """Reject sanitized-name collisions before artifacts can overwrite each other."""
    safe_to_value: dict[str, str] = {}
    value_to_safe: dict[str, str] = {}
    for value in values:
        if value in value_to_safe:
            raise CompactEvaluationError(f"{label} contains duplicate value: {value!r}")
        safe = safe_component(value)
        previous = safe_to_value.get(safe)
        if previous is not None and previous != value:
            raise CompactEvaluationError(
                f"{label} values {previous!r} and {value!r} share output component {safe!r}"
            )
        safe_to_value[safe] = value
        value_to_safe[value] = safe
    return value_to_safe


def read_manifest(path: Path) -> list[dict[str, str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CompactEvaluationError(f"invalid cohort manifest: {path}: {exc}") from exc
    rows = data.get("samples") if isinstance(data, dict) else data
    if not isinstance(rows, list) or not rows:
        raise CompactEvaluationError("cohort manifest must contain a non-empty samples list")
    manifest_root = path.parent.resolve()
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise CompactEvaluationError(f"cohort manifest sample {index} must be an object")
        sample_id = str(row.get("sample_id") or "").strip()
        raw_run_dir = str(row.get("run_dir") or "").strip()
        if not sample_id or not raw_run_dir:
            raise CompactEvaluationError(f"cohort manifest sample {index} needs sample_id and run_dir")
        if sample_id in seen:
            raise CompactEvaluationError(f"cohort manifest contains duplicate sample_id: {sample_id}")
        seen.add(sample_id)
        run_dir = Path(raw_run_dir).expanduser()
        if not run_dir.is_absolute():
            run_dir = manifest_root / run_dir
        result.append({"sample_id": sample_id, "run_dir": str(run_dir.resolve())})
    return result
