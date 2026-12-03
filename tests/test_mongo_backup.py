"""Round-trip the research database through the real MongoDB Database Tools."""
import hashlib
import json
import os
import shutil
import subprocess
from tempfile import NamedTemporaryFile
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from mdt_demo.api import create_app
from mdt_demo.research.persistence.config import StorageConfig
from mdt_demo.research.persistence.mongo import COLLECTIONS
from test_dataset_import import commit, preview
from test_mongo_store import mongo, new_event
from test_research_api import finish, start


@pytest.mark.skipif(not (shutil.which("mongodump") and shutil.which("mongorestore")),
                    reason="MongoDB Database Tools are needed to exercise the archive round trip")
def test_mongo_archive_restores_documents_indexes_and_api(mongo, tmp_path):
    uri = os.environ["MDT_TEST_MONGODB_URI"]
    source = mongo.database
    destination = mongo._client["mdt_restore_" + uuid4().hex]
    assert not destination.list_collection_names()
    case_url = "/api/v2/cases/CUSTOM-RESEARCH-001"
    records_url = "/api/v2/datasets/records"
    dataset_url = records_url + "/backup-example"
    try:
        config = StorageConfig(uri=uri, database=source.name)
        with TestClient(create_app(tmp_path, storage_config=config, event_delay=0)) as api:
            raw = api.get("/api/v2/datasets/template").content
            metadata = {
                "dataset_id": "backup-example", "name": "Synthetic archive example", "version": "1",
                "dataset_type": "synthetic_ehr", "source_nature": "synthetic",
                "modalities": ["clinical_table"], "formats": ["json"], "lifecycle": "released",
                "license": "Test fixture", "citation": "MDT Lab", "description": "Archive round trip",
                "files": [{"filename": "cases.json", "format": "json", "byte_size": len(raw),
                           "sha256": hashlib.sha256(raw).hexdigest()}],
            }
            assert api.post(records_url, json=metadata).status_code == 201
            batch = commit(api, preview(api, raw, "research_json")).json()["data"]
            assert batch["imported_case_ids"] == ["CUSTOM-RESEARCH-001"]
            v1 = api.get(case_url).json()["data"]
            response = api.post(case_url + "/events", json={"expected_version": 1, "event": new_event()})
            assert response.status_code == 201
            v2 = response.json()["data"]
            assert v2["version"] == 2
            run_id = start(api, case_id=v2["case_id"], case_version=2, trigger_event_id=v2["timeline"][-1]["event_id"])
            assert finish(api, run_id)["report_ready"]
            settings_url = "/api/v2/settings/agents/oncology"
            response = api.put(settings_url, json={"model": "backup-example", "api_key": "offline-test-fixture"})
            assert response.status_code == 200
            run_url = f"/api/v2/runs/{run_id}"
            read_paths = [dataset_url, dataset_url + "/batches", run_url, run_url + "/report", run_url + "/audit"]
            before = {path: api.get(path).json()["data"] for path in read_paths}
            assert before[dataset_url + "/batches"][0]["batch_id"] == batch["batch_id"]

        # Close the writer before the database-scoped dump. Keep the connection
        # URI out of argv and test failures, including for credentialed test URIs.
        archive = tmp_path / "research.archive.gz"
        with NamedTemporaryFile(mode="w", dir=tmp_path, suffix=".yaml") as options:
            json.dump({"uri": uri}, options)
            options.flush()
            shared = [f"--config={options.name}", f"--archive={archive}", "--gzip", "--quiet"]
            subprocess.run(["mongodump", *shared, f"--db={source.name}"], check=True, timeout=60)
            subprocess.run(["mongorestore", *shared, "--stopOnError", f"--nsInclude={source.name}.*",
                            f"--nsFrom={source.name}.*", f"--nsTo={destination.name}.*"], check=True, timeout=60)

        # Verify restored indexes before opening the backend, which also creates indexes.
        assert set(destination.list_collection_names()) == set(source.list_collection_names()) == set(COLLECTIONS)
        for name in COLLECTIONS:
            expected = list(source[name].find().sort("_id", 1))
            assert expected, name
            assert list(destination[name].find().sort("_id", 1)) == expected, name
            assert destination[name].index_information() == source[name].index_information(), name

        restored = StorageConfig(uri=uri, database=destination.name)
        with TestClient(create_app(tmp_path, storage_config=restored, event_delay=0)) as api:
            assert api.get("/api/v2/storage").json()["data"]["database"] == destination.name
            assert api.get(case_url, params={"version": 1}).json()["data"] == v1
            assert api.get(case_url).json()["data"] == v2
            assert api.get(settings_url).json()["data"]["has_api_key"]
            for path, expected_data in before.items():
                assert api.get(path).json()["data"] == expected_data, path
            replay = commit(api, preview(api, raw, "research_json")).json()["data"]
            assert replay["already_imported"] and replay["batch_id"] == batch["batch_id"]
    finally:
        mongo._client.drop_database(destination.name)
