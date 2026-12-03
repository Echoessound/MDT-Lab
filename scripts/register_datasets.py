"""Validate a dataset manifest, register it in batches, and read back the releases."""
import argparse
from pathlib import Path

import httpx

from mdt_demo.research.dataset_metadata import MAX_DATASET_BATCH, DatasetBatch, DatasetManifest

ROOT = Path(__file__).resolve().parents[1]


def register_manifest(client, manifest: DatasetManifest):
    for start in range(0, len(manifest.datasets), MAX_DATASET_BATCH):
        batch = DatasetBatch(datasets=manifest.datasets[start:start + MAX_DATASET_BATCH])
        response = client.post("/api/v2/datasets/records/bulk", json=batch.model_dump(mode="json"))
        response.raise_for_status()
        print(response.json()["data"])
        for item in batch.datasets:
            response = client.get(f"/api/v2/datasets/records/{item.dataset_id}")
            response.raise_for_status()
            record = response.json()["data"]
            expected = item.model_dump(mode="json")
            if any(record.get(key) != value for key, value in expected.items()):
                raise ValueError(f"回读的数据集 {item.dataset_id} 与登记清单内容不一致")
            print(record["dataset_id"], record["name"], "revision", record["revision"])
    print(f"已核对 {len(manifest.datasets)} 条数据集登记。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--file", type=Path, default=ROOT / "data/public_cohorts/datasets.json")
    args = parser.parse_args()
    manifest = DatasetManifest.model_validate_json(args.file.read_bytes())
    with httpx.Client(base_url=args.url.rstrip("/"), trust_env=False, timeout=30) as client:
        register_manifest(client, manifest)


if __name__ == "__main__":
    main()
