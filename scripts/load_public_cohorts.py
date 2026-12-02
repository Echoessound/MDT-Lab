"""Rebuild and optionally commit the public clinical cohorts to the configured study database."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from dotenv import load_dotenv

from build_acrin_6668_sample import build
from mdt_demo.research.cohort_tables import GENIE, read_genie
from mdt_demo.research.dataset_metadata import DatasetBatch
from mdt_demo.research.datasets import MAX_UPLOAD_BYTES, map_catalog_collection, prepare_import
from mdt_demo.research.persistence.config import StorageConfig, create_repository

ROOT = Path(__file__).resolve().parents[1]
RELEASES = DatasetBatch.model_validate_json((ROOT / "data/public_cohorts/datasets.json").read_bytes()).datasets
# CLI source keys are stable; lookup uses filenames so reordering the manifest is harmless.
ADAPTERS = {
    "acrin_6668_set1.zip": "acrin1", "acrin_6668_set2.zip": "acrin2",
    "tcia_nsclc_clinical.csv": "tcia_nsclc_csv", "tcga_luad_pan2018.tsv": "tcga_cbioportal_tsv",
    "nlst_idc_20210527.zip": "nlst_idc_zip", "synthea_public_112.zip": "synthea_csv",
}
SOURCES = {ADAPTERS[f.filename]: (dataset, f) for dataset in RELEASES for f in dataset.files}
GENIE_ID = "genie-bpc-nsclc-2"


def cached_source(folder, entry):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / entry.filename
    if path.exists():
        raw = path.read_bytes()
    else:
        with urlopen(str(entry.download_url), timeout=60) as response:
            raw = response.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) != entry.byte_size or hashlib.sha256(raw).hexdigest() != entry.sha256:
        raise ValueError(f"{path.name} 未通过官方版本 SHA-256 校验")
    if not path.exists():
        with NamedTemporaryFile(dir=folder, delete=False) as tmp:
            tmp.write(raw)
        os.replace(tmp.name, path)
    return raw


def batches(cases):
    page, event_count = [], 0
    for case in cases:
        size = len(case["timeline"])
        if page and (len(page) == 50 or event_count + size > 2000):
            yield page
            page, event_count = [], 0
        page.append(case)
        event_count += size
    if page:
        yield page


def write_collection(name, cases, info, excluded, tables, store):
    if not cases or len({c["case_id"] for c in cases}) != len(cases):
        raise ValueError(f"{name} 队列为空或病例号重复")
    cohort = {"cases": len(cases), "events": sum(len(c["timeline"]) for c in cases),
              "excluded": excluded, "source_rows": tables, "batches": 0, "inserted": 0, "existing": 0}
    for page in batches(cases):
        # The content hash binds both case documents and their provenance, independent of CLI flags.
        content = json.dumps(page, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        page_id = hashlib.sha256(content).hexdigest()
        summary = {**info, "batch_id": "release_" + page_id[:32], "batch_sha256": page_id,
                   "requested_limit": len(page), "case_count": len(page),
                   "event_count": sum(len(c["timeline"]) for c in page),
                   "unplaced_count": sum(len(c["unplaced_records"]) for c in page),
                   "table_counts": tables, "warnings": info.get("warnings", []),
                   "rejected_count": len(excluded), "rejected": excluded[:50],
                   "cases": [{"case_id": c["case_id"], "title": c["title"], "case_kind": c["case_kind"],
                              "event_count": len(c["timeline"]), "unplaced_count": len(c["unplaced_records"])} for c in page]}
        if store:
            result = store.import_cases(page, summary)
            inserted = 0 if result["already_imported"] else len(result["imported_case_ids"])
            cohort["inserted"] += inserted
            cohort["existing"] += len(page) - inserted
        cohort["batches"] += 1
    return cohort


def load_release(name, raw):
    if name in ("acrin1", "acrin2"):
        number = int(name[-1])
        # Retain the exact JSON fingerprints of the existing demo and frozen pilot.
        windows = (12, 30, 50, 50, 47) if number == 1 else (50, 12)
        cases, rejected, offset = [], [], 0
        for length in windows:
            bundle = build(raw, file_set=number, skip_subjects=offset, max_cases=length, excluded=rejected)
            if json.loads(bundle)["cases"]:
                cases.extend(prepare_import("research_json", bundle, length).cases)
            offset += length
        return cases, rejected, {"A0.csv": offset}, [], "acrin-6668-v1"
    prepared = map_catalog_collection(name, raw)
    s = prepared.summary
    return prepared.cases, s["rejected"], s["table_counts"], s["warnings"], s["mapping_version"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", action="store_true", help="写入当前配置的研究库，默认仅预检")
    parser.add_argument("--cache", type=Path, default=ROOT / "data/raw/external")
    parser.add_argument("--genie-dir", type=Path, help="通过 Synapse 获准下载的 NSCLC v2.0 临床 CSV 目录")
    parser.add_argument("--sources", nargs="+", choices=[*SOURCES, "genie_bpc"],
                        help="默认加载全部固定公开文件。仅导入 GENIE 时选 genie_bpc 并指定 --genie-dir。")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "outputs", help="SQLite 数据库所在目录")
    parser.add_argument("--report", type=Path, help="本次纳排记录和各来源计数的 JSON 文件")
    args = parser.parse_args()
    if args.sources and "genie_bpc" in args.sources and not args.genie_dir:
        parser.error("genie_bpc 需要 --genie-dir 指向已获准的临床 CSV 文件夹")
    load_dotenv(ROOT / ".env", override=False)
    store = create_repository(StorageConfig.from_env(), args.output_dir) if args.commit else None
    report = {}
    try:
        names = [key for key in dict.fromkeys(args.sources or SOURCES) if key in SOURCES]
        selected = {SOURCES[name][0].dataset_id for name in names}
        if args.genie_dir or args.sources is None:
            selected.add(GENIE_ID)
        if store:
            registration = store.datasets.register([d for d in RELEASES if d.dataset_id in selected])
            print("数据集登记", registration, flush=True)
        for name in names:
            dataset, entry = SOURCES[name]
            raw = cached_source(args.cache, entry)
            cases, excluded, tables, warnings, mapping = load_release(name, raw)
            info = {"dataset_id": dataset.dataset_id, "source": name, "source_name": dataset.name,
                    "artifact_name": entry.filename, "artifact_sha256": entry.sha256, "source_url": str(entry.download_url),
                    "byte_count": len(raw), "mapping_version": mapping, "warnings": warnings}
            report[name] = write_collection(name, cases, info, excluded, tables, store)
            print(name, {k: v for k, v in report[name].items() if isinstance(v, int)}, flush=True)
        if args.genie_dir:
            cases, excluded, hashes, tables = read_genie(args.genie_dir)
            source = cases[0]["provenance"][0] if cases else {}
            info = {**GENIE, "dataset_id": GENIE_ID, "source": "genie_bpc", "artifact_name": "GENIE BPC CSV manifest",
                    "artifact_sha256": source.get("artifact_sha256"), "source_files": hashes,
                    "byte_count": sum((args.genie_dir / n).stat().st_size for n in hashes)}
            report["genie_bpc"] = write_collection("genie_bpc", cases, info, excluded, tables, store)
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    main()
