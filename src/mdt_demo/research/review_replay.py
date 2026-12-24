"""Reproduce a development consensus and expose only aggregate statistics and file digests."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..api_schemas import APIError
from . import blind_csv


def _agreement_stats(result: dict) -> dict:
    return {key: result[key] for key in (
        "scenario_count", "disputed_count", "cohens_kappa", "raw_agreement", "specialist_mean_jaccard",
    )}


def load_published_review(
    *, tasks_path: Path, rater_csvs: list[Path], adjudication_csv: Path | None,
    consensus_path: Path, expected_report_sha256: str,
) -> tuple[bytes, dict]:
    """Match the entire G03 publication to an independently retained report digest."""
    if consensus_path.name != "adjudication.jsonl":
        raise ValueError("整批复核须指定归档目录中的 adjudication.jsonl。")
    try:
        files, result = blind_csv.read_verified_bundle(
            tasks_path, rater_csvs, consensus_path.parent, adjudication_csv=adjudication_csv,
        )
    except (APIError, OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        raise ValueError("盲标整批复核失败，请核对原件、初标顺序和归档产物。") from None
    if not result["gold_emitted"]:
        raise ValueError("盲标原件仍有未仲裁的争议，无法复核共识。")
    if result["agreement_report_sha256"] != expected_report_sha256.lower():
        raise ValueError("一致性报告与独立留存的摘要不符，请核对归档轮次。")
    report = json.loads(files["agreement_report.json"])
    return files["adjudication.jsonl"].encode(), {
        "tasks_sha256": report["tasks_sha256"],
        "rater_sha256": sorted(row["sha256"] for row in report["rater_files"]),
        "adjudication_csv_sha256": report["adjudication_csv_sha256"],
        "consensus_sha256": report["artifact_sha256"]["adjudication.jsonl"],
        "agreement_report_sha256": result["agreement_report_sha256"],
        **_agreement_stats(result),
    }


def _snapshot(source: Path, copy: Path) -> str:
    """Hash the same bytes that will be replayed, without reopening the original."""
    raw = source.read_bytes()
    copy.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def verify_review_inputs(
    *,
    tasks_path: Path,
    rater_csvs: list[Path],
    adjudication_csv: Path | None,
    consensus_bytes: bytes,
) -> dict:
    """Return only file digests and aggregate agreement for an exact, fully resolved replay."""
    with TemporaryDirectory(prefix="mdt-review-") as temporary:
        root = Path(temporary)
        tasks = root / "tasks.jsonl"
        raters = [root / f"rater_{index}.csv" for index in range(len(rater_csvs))]
        output = root / "replay"
        try:
            tasks_sha = _snapshot(tasks_path, tasks)
            rater_shas = [_snapshot(src, dest) for src, dest in zip(rater_csvs, raters, strict=True)]
            chair = chair_sha = None
            if adjudication_csv is not None:
                chair = root / "adjudication.csv"
                chair_sha = _snapshot(adjudication_csv, chair)
            result = blind_csv.build_blind_adjudication_bundle(tasks, raters, output, adjudication_csv=chair)
            reproduced = (output / "adjudication.jsonl").read_bytes() if result["gold_emitted"] else None
        except (APIError, OSError, ValueError, KeyError, TypeError, AttributeError):
            # The CSV validator's diagnostics can include names, case identifiers or file paths.
            raise ValueError("盲标原件复核失败，请核对任务、初标和仲裁表是否来自同一批次且填写完整。") from None
        if result["unresolved_dispute_count"] or not result["gold_emitted"]:
            raise ValueError("盲标原件仍有未仲裁的争议，无法复核共识。")
        if reproduced != consensus_bytes:
            raise ValueError("从盲标原件复算的共识与指定文件逐字节不一致。")

    return {
        "tasks_sha256": tasks_sha,
        "rater_sha256": sorted(rater_shas),
        "adjudication_csv_sha256": chair_sha,
        "consensus_sha256": hashlib.sha256(consensus_bytes).hexdigest(),
        **_agreement_stats(result),
    }
