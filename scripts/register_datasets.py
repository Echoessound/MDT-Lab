"""Submit a standard metadata batch through the API and read back each release."""
import argparse
from pathlib import Path

import httpx

from mdt_demo.research.dataset_metadata import DatasetBatch

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--file", type=Path, default=ROOT / "data/public_cohorts/datasets.json")
    args = parser.parse_args()
    batch = DatasetBatch.model_validate_json(args.file.read_bytes())
    with httpx.Client(base_url=args.url.rstrip("/") + "/api/v2/datasets/records/", trust_env=False, timeout=30) as client:
        response = client.post("bulk", json=batch.model_dump(mode="json"))
        response.raise_for_status()
        print(response.json()["data"])
        for item in batch.datasets:
            response = client.get(item.dataset_id)
            response.raise_for_status()
            record = response.json()["data"]
            print(record["dataset_id"], record["name"], "revision", record["revision"])


if __name__ == "__main__":
    main()
