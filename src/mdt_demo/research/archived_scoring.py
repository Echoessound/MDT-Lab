"""Offline scoring of recorded LLM matrices against a separate reference export."""

import hashlib
import json
from pathlib import Path

from pydantic import ValidationError

from . import blind_review, evaluation
from .cohort_freeze import inside_frozen_cohort, replay_frozen_split
from .cohort_split import scenario_manifest_lines
from .engine import freeze_context
from .experiments import SCENARIO_ID, digest, export_paper_artifacts, load_cases, parse_annotations_text
from .schemas import ResearchCase


def _unique_archive_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"归档 JSON 含有重复键 {key!r}。")
        result[key] = value
    return result


def _original_cases(dataset, matrices, frozen_cohort, inputs):
    """Reconstruct earlier batches, which did not embed their input snapshots."""
    source = dataset.get("source")
    if source == "frozen_cohort":
        if frozen_cohort is None:
            raise ValueError("这份旧归档需用 --frozen-cohort 和原始 --cohort-input 复核冻结材料。")
        cases, manifest, rows = replay_frozen_split(frozen_cohort, inputs, dataset.get("split_filter"))
        manifest_hash = hashlib.sha256((frozen_cohort / "dataset_manifest.json").read_bytes()).hexdigest()
        selected_hash = hashlib.sha256("".join(scenario_manifest_lines(rows)).encode()).hexdigest()
        if (manifest_hash != dataset.get("dataset_manifest_sha256")
                or manifest["scenario_manifest_sha256"] != dataset.get("scenario_manifest_sha256")
                or selected_hash != dataset.get("selected_scenario_manifest_sha256")
                or {row["scenario_id"] for row in rows} != matrices.keys()):
            raise ValueError("提供的冻结队列或截点清单与归档指纹不一致。")
        for row in rows:
            matrix = matrices[row["scenario_id"]]
            if any(matrix.get(key) != row[key] for key in ("case_family_id", "frozen_input_sha256")):
                raise ValueError("归档的病例族或输入指纹与冻结队列不一致。")
    else:
        if frozen_cohort is not None or len(inputs) != (0 if source == "seed" else 1):
            raise ValueError("重建旧归档时，seed 使用内置病例；单个外部来源需要原始 --cohort-input。")
        if source not in {"seed", "research_json", "tcia_nsclc_csv", "tcga_cbioportal_tsv", "synthea_csv"}:
            raise ValueError("旧批次的病例来源未知。")
        limit = dataset.get("requested_limit")
        if type(limit) is not int or limit < 1:
            raise ValueError("旧归档缺少有效的病例上限。")
        cases, summary = load_cases(source, inputs[0] if inputs else None, limit)
        if summary != dataset:
            raise ValueError("重建的病例来源、版本或文件指纹与归档不符。")
    return {(case.case_id, case.version): case for case in cases}


def score_llm_archive(archive_path: Path, annotations_path: Path, output_dir: Path, *,
                      frozen_cohort: Path | None = None, cohort_inputs: list[Path] | None = None) -> dict:
    """Validate cutoffs and references before emitting the four deterministic paper artifacts."""
    archive_bytes = archive_path.read_bytes()
    archive = json.loads(archive_bytes, object_pairs_hook=_unique_archive_keys)
    if not isinstance(archive, dict) or archive.get("protocol_version") not in {
        "llm-paired-batch-v1", "llm-paired-batch-v2",
    }:
        raise ValueError("请提供配对批次归档 llm_paired_results.json。")
    matrices = archive.get("matrices")
    dataset = archive.get("dataset")
    if (not isinstance(matrices, dict) or not matrices or not all(isinstance(m, dict) for m in matrices.values())
            or archive.get("scenario_count") != len(matrices) or not isinstance(dataset, dict)
            or dataset.get("selected_scenario_count", len(matrices)) != len(matrices)):
        raise ValueError("归档的计划截点数、结果矩阵或队列记录不完整。")
    if archive.get("batch_status", "completed") not in {"completed", "completed_with_failures"}:
        raise ValueError("归档尚有未到达终态的计划轨迹，请先恢复批次。")

    embedded = all("frozen_case" in m for m in matrices.values())
    if embedded:
        if frozen_cohort or cohort_inputs:
            raise ValueError("该归档已保存每个截点的冻结病例，无需另外传入来源文件。")
        cases = {}
    else:
        if archive["protocol_version"] != "llm-paired-batch-v1" or any("frozen_case" in m for m in matrices.values()):
            raise ValueError("归档缺失部分或全部计划截点的冻结材料。")
        cases = _original_cases(dataset, matrices, frozen_cohort, cohort_inputs or [])

    family_map = {}
    execution_source = archive.get("execution_source", "unknown")
    if execution_source not in {"provider_http", "injected_transport", "unknown"}:
        raise ValueError("归档的模型执行来源未知。")
    for sid, matrix in matrices.items():
        match = SCENARIO_ID.fullmatch(sid)
        if not match:
            raise ValueError(f"归档场景编号无效：{sid}。")
        case_id, version, trigger = match.groups()
        revision = (case_id, int(version))
        if (matrix.get("case_id"), matrix.get("case_version"), matrix.get("trigger_event_id")) != (*revision, trigger):
            raise ValueError(f"{sid} 的矩阵身份与归档索引不一致。")
        if (matrix.get("execution_mode") != "llm" or archive.get("execution_mode", "llm") != "llm"
                or matrix.get("execution_source", execution_source) != execution_source):
            raise ValueError(f"{sid} 的执行来源与归档不一致。")
        matrix["execution_source"] = execution_source
        if embedded:
            try:
                frozen = ResearchCase.model_validate(matrix["frozen_case"])
            except ValidationError:
                raise ValueError(f"{sid} 的冻结病例格式无效。") from None
            if (frozen.case_id, frozen.version, frozen.timeline[-1].event_id) != (*revision, trigger):
                raise ValueError(f"{sid} 的冻结病例身份或截点不符。")
            if digest(frozen.model_dump(mode="json")) != matrix.get("frozen_input_sha256"):
                raise ValueError(f"{sid} 的冻结输入指纹不符。")
            if revision not in cases or len(cases[revision].timeline) < len(frozen.timeline):
                cases[revision] = frozen
        family = matrix.get("case_family_id", case_id)
        if not isinstance(family, str) or not family or family_map.setdefault(case_id, family) != family:
            raise ValueError(f"{sid} 的病例族定义不一致。")

    for sid, matrix in matrices.items():
        case = cases.get((matrix["case_id"], matrix["case_version"]))
        trigger = matrix["trigger_event_id"]
        if case is None or not any(e.event_id == trigger for e in case.timeline):
            raise ValueError(f"材料中缺少归档截点 {sid}。")
        frozen = freeze_context(case, trigger)
        if (matrix.get("visible_events") != len(frozen.timeline)
                or ("frozen_input_sha256" in matrix and
                    matrix["frozen_input_sha256"] != digest(frozen.model_dump(mode="json")))):
            raise ValueError(f"{sid} 的冻结输入与同一病例版本的可见材料不一致。")

    # Older workbench exports can include annotations for the entire library.
    reference_bytes = annotations_path.read_bytes()
    annotations = parse_annotations_text(reference_bytes.decode("utf-8"), jsonl=annotations_path.suffix.lower() == ".jsonl")
    selected = {sid: item for sid, item in annotations.items() if sid in matrices}
    if not selected:
        raise ValueError("独立标注文件中没有与本批次匹配的截点。")
    scores = evaluation.evaluate_library(
        list(cases.values()), annotations=selected, matrices=matrices, case_family_map=family_map,
        trigger_scope="archived",
    )
    source_fields = ("protocol_version", "batch_status", "plan_sha256", "code_commit", "implementation_sha256",
                     "model", "provider", "base_url", "response_format_mode", "thinking_mode", "prompt_version",
                     "max_output_tokens_per_request", "temperature", "dataset", "suite_metrics")
    provenance = {
        "archive": {key: archive[key] for key in source_fields if key in archive},
        "execution_source": execution_source,
        "results_sha256": hashlib.sha256(archive_bytes).hexdigest(),
        "annotations_sha256": hashlib.sha256(reference_bytes).hexdigest(),
        "scored_annotations_sha256": digest(selected),
        "annotations_outside_scope": len(annotations) - len(selected),
        "annotations_with_input_sha256": sum(item["input_sha256"] is not None for item in selected.values()),
        "evaluator_sha256": hashlib.sha256(Path(evaluation.__file__).read_bytes()).hexdigest(),
        "reference_validation_sha256": hashlib.sha256(Path(blind_review.__file__).read_bytes()).hexdigest(),
        "archive_reader_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    targets = ("scores.csv", "error_analysis.csv", "ablation_table.tex", "statistics_summary.json")
    if inside_frozen_cohort(output_dir) or {archive_path.resolve(), annotations_path.resolve()}.intersection(
        (output_dir / name).resolve() for name in targets
    ):
        raise ValueError("评分输出目录与冻结队列或输入文件冲突。")
    output_dir.mkdir(parents=True, exist_ok=True)
    paper_files = export_paper_artifacts(output_dir, scores, provenance)
    return {
        "output_dir": str(output_dir), "scenario_count": scores["scenario_count"],
        "family_count": scores["family_count"], "annotated_scenario_count": len(selected),
        "execution_source": execution_source, "artifacts": [Path(p).name for p in paper_files.values()],
    }
