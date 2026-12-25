"""Rebuild the five development calibration references from two workbench exports.

This command never opens the live panel, reads model results or selects new cases.
Only the organizer may handle the exported JSONL and the optional consensus.
"""

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

from mdt_demo.api_schemas import APIError
from mdt_demo.research.adjudication import AdjudicationInput, MultiRaterStore, MultiRaterSubmissionInput
from mdt_demo.research.blind_review import validate_reference
from mdt_demo.research.cohort_freeze import inside_frozen_cohort
from mdt_demo.research.experiments import _unique_json_keys, encoded, parse_annotations_text

if __package__:
    from . import prepare_acrin_calibration as calibration
else:
    import prepare_acrin_calibration as calibration


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _content(item):
    return {k: v for k, v in item.items() if k not in {"created_at", "updated_at"}}


def _rows(raw, tasks, *, verdict=False):
    """Require an exact calibration-only export, never silently skip extra cases."""
    for line in raw.decode("utf-8-sig").split("\n"):
        if not line.strip():
            continue
        item = json.loads(line, object_pairs_hook=_unique_json_keys)
        sid = item["scenario_id"]
        if sid not in tasks or item["input_sha256"] != tasks[sid]["input_sha256"]:
            raise ValueError("unexpected review scope")
        created, updated = (datetime.fromisoformat(item[k]) for k in ("created_at", "updated_at"))
        if created.tzinfo is None or updated.tzinfo is None or updated < created:
            raise ValueError("invalid export timestamps")
        if not verdict and item.pop("panel_format_version", None) != 2:
            raise ValueError("ambiguous legacy conflict assessments")
        content = _content(item)
        payload = dict(content)
        payload.pop("scenario_id")
        if verdict:
            payload.pop("resolved_from_annotators")
            payload.pop("source_disagreement_types")
            if not payload.get("submissions_sha256"):
                raise ValueError("unbound adjudication")
            body = AdjudicationInput.model_validate(payload)
        else:
            body = MultiRaterSubmissionInput.model_validate(payload)
        validate_reference(tasks[sid], content)
        yield sid, body, content


def _replay(tasks, submissions, verdicts):
    """Validate submitted bytes against the public API's normalized records, in isolation."""
    reviewers, resolved, seen, protocols = set(), set(), set(), set()
    with TemporaryDirectory(prefix="mdt-panel-replay-") as root:
        store = MultiRaterStore(Path(root) / "panel.json")
        for sid, body, content in _rows(submissions, tasks):
            key = sid, body.annotator_id
            if key in seen:
                raise ValueError("duplicate submission")
            reviewers.add(body.annotator_id)
            protocols.add(body.protocol_version)
            seen.add(key)
            if len(reviewers) > 2 or len(protocols) > 1:
                raise ValueError("not a fixed two-rater calibration")
            saved = store.upsert_submission(sid, body)
            if encoded(_content(saved)) != encoded(content):
                raise ValueError("noncanonical submission")
        for sid, body, content in _rows(verdicts, tasks, verdict=True):
            if sid in resolved or body.adjudicator_id in reviewers:
                raise ValueError("duplicate verdict or reviewer overlap")
            saved = store.upsert_adjudication(sid, body)
            if encoded(_content(saved)) != encoded(content):
                raise ValueError("verdict provenance does not match current submissions")
            resolved.add(sid)

        # Include agreement-only cutoffs as well as actual chair decisions. Reopen
        # the isolated store to check the persisted state, never use a single rater.
        reopened = MultiRaterStore(store.path)
        agreement = reopened.agreement_report()
        references = reopened.resolve_gold_references()
        if (reopened.map_adjudications().keys() != resolved
                or len(references) != agreement["multi_rated_scenarios"] - agreement["unadjudicated_disputes"]):
            raise ValueError("panel and consensus counts differ")
        missing = len(tasks) * 2 - len(seen)
        pending = agreement["unadjudicated_disputes"]
        status = "awaiting_reviews" if missing else "awaiting_adjudication" if pending else "replayed"
        consensus = None
        if status == "replayed":
            if references.keys() != tasks.keys():
                raise ValueError("incomplete consensus")
            text = "".join(encoded(_content(references[sid])) + "\n" for sid in sorted(tasks))
            loaded = parse_annotations_text(text, jsonl=True, include_review_metadata=True)
            for sid, ref in references.items():
                validate_reference(tasks[sid], loaded[sid])
                if any(loaded[sid].get(k) != ref.get(k) for k in loaded[sid]):
                    raise ValueError("scoring projection changed during export")
            consensus = text.encode()
    return {
        "format": "acrin-calibration-panel-v1", "status": status, "task_count": len(tasks),
        "submissions": len(seen), "missing_submissions": missing, "reviewer_count": len(reviewers),
        "paired": agreement["multi_rated_scenarios"], "disputed": agreement["disputed_count"],
        "unanimous": agreement["multi_rated_scenarios"] - agreement["disputed_count"],
        "adjudicated": len(resolved), "unresolved": pending, "resolved_references": len(references),
        "conflict_assessments": sum("expected_conflicts" in r for r in references.values()),
        "raw_agreement": agreement["decision_agreement"]["raw_agreement"],
        "cohens_kappa": agreement["decision_agreement"]["cohens_kappa"],
        "specialist_mean_jaccard": agreement["specialist_agreement"]["mean_jaccard"],
        "per_role": agreement["specialist_agreement"]["per_role"],
        "confusion_matrix": agreement["decision_agreement"]["confusion_matrix"],
        "annotations_sha256": _sha(submissions), "adjudications_sha256": _sha(verdicts),
        "consensus_sha256": _sha(consensus) if consensus is not None else None,
    }, consensus


def _publish(path, raw):
    # Link a finished, owner-only file under a NEW name. Never overwrite original
    # exports, a prior consensus, or a symlink. Keep outputs outside frozen data.
    if (path.suffix.lower() != ".jsonl" or inside_frozen_cohort(path.parent)
            or any(path.parent.resolve().is_relative_to(root.resolve())
                   for root in (calibration.RELEASE, calibration.DESTINATION))):
        raise ValueError("unsafe consensus destination")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent) as stage:
        stage.write(raw)
        stage.flush()
        os.link(stage.name, path)


def _verify_consensus(path, consensus):
    """A pending round must have no published file, even a dangling link."""
    if path.suffix.lower() != ".jsonl":
        raise ValueError("invalid consensus suffix")
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        if consensus is None:
            return
        raise
    if consensus is None or not stat.S_ISREG(mode) or path.read_bytes() != consensus:
        raise ValueError("unexpected or mismatched consensus")


def main():
    parser = argparse.ArgumentParser(description="离线复核工作台导出的五个开发校准截点，仅打印汇总。")
    parser.add_argument("--annotations", type=Path, required=True, help="工作台初标导出 JSONL")
    parser.add_argument("--adjudications", type=Path, required=True, help="人工裁决导出 JSONL，无裁决时为空文件")
    parser.add_argument("--expected-report-sha256", help="核对独立保留的工作台汇总摘要，包括原件和任务指纹")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify-consensus", type=Path, help="只读比对已有共识，未完成时要求该文件不存在")
    mode.add_argument("--consensus-out", type=Path, help="全部完成时另存完整参考，须为新文件")
    args = parser.parse_args()
    try:
        tasks, raw = calibration._verified_tasks()
        if args.annotations.samefile(args.adjudications):
            raise ValueError("same source")
        result, consensus = _replay(tasks, args.annotations.read_bytes(), args.adjudications.read_bytes())
        result["tasks_sha256"] = _sha(raw)
        # Bind the exact stdout bytes, including the final LF, before any publication.
        report = (json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
        if args.expected_report_sha256 is not None and args.expected_report_sha256.lower() != _sha(report):
            raise ValueError("report changed")
        if args.verify_consensus is not None:
            _verify_consensus(args.verify_consensus, consensus)
        elif consensus is not None and args.consensus_out:
            _publish(args.consensus_out, consensus)
    except (APIError, OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RuntimeError):
        print("复核失败。请核对校准范围、两份原件、初标绑定、仲裁人、汇总摘要和共识文件。", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(report)
    return 0 if consensus is not None else 3


if __name__ == "__main__":
    sys.exit(main())
