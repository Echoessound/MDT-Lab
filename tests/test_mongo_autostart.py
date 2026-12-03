"""Cold-start the API twice against a private on-disk mongod and check its data."""
import json
from pathlib import Path
import shutil
import socket
import time
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest
from pymongo import MongoClient
from pymongo.errors import AutoReconnect, ServerSelectionTimeoutError

from mdt_demo.api import create_app
from mdt_demo.research.persistence import local_mongodb
from mdt_demo.research.persistence.config import StorageConfig

API = "/api/v2"
RELEASES = Path(__file__).resolve().parents[1] / "data/public_cohorts/datasets.json"


def owned_pid(mongo, directory):
    options = mongo.admin.command("getCmdLineOpts")["parsed"]
    assert Path(options["storage"]["dbPath"]).resolve() == directory.resolve()
    return mongo.admin.command("serverStatus")["pid"]


def stop_test_server(mongo, directory, expected_pid):
    # Only issue shutdown to the process serving this test's private directory.
    assert owned_pid(mongo, directory) == expected_pid
    try:
        mongo.admin.command({"shutdown": 1, "force": True, "timeoutSecs": 0})
    except AutoReconnect:
        pass  # The shutdown command normally closes its own connection.
    lock = directory / "mongod.lock"
    deadline = time.monotonic() + 20
    while lock.exists() and lock.stat().st_size:
        if time.monotonic() >= deadline:
            pytest.fail("Temporary mongod did not finish its clean shutdown")
        time.sleep(.1)


@pytest.mark.skipif(shutil.which("mongod") is None, reason="Native MongoDB executable required for cold-start test")
def test_api_starts_reuses_and_reopens_local_mongodb(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    uri = f"mongodb://127.0.0.1:{port}/?replicaSet=mdt-rs&directConnection=true"
    config = StorageConfig(uri=uri, database="mdt_cold_start_test", startup="native")
    directory = tmp_path / "mongodb"
    record = json.loads(RELEASES.read_bytes())["datasets"][0]
    case_id = "AUTOSTART-CASE"
    with MongoClient(uri, serverSelectionTimeoutMS=2000, connectTimeoutMS=1000) as mongo:
        try:
            with TestClient(create_app(tmp_path, storage_config=config, event_delay=0)) as api:
                health = api.get(API + "/storage").json()["data"]
                assert health["backend"] == "mongodb" and health["database"] == config.database
                assert health["connected"] and health["transactions"]
                assert mongo.admin.command("hello")["isWritablePrimary"]
                first_pid = owned_pid(mongo, directory)
                assert api.post(API + "/datasets/records", json=record).status_code == 201
                bundle = api.get(API + "/datasets/template").json()
                bundle["cases"][0]["case_id"] = case_id
                preview = api.post(API + "/datasets/preview?source=research_json", json=bundle)
                assert preview.status_code == 200, preview.text
                imported = api.post(API + "/datasets/import/" + preview.json()["data"]["preview_id"])
                assert imported.status_code == 200, imported.text
                assert imported.json()["data"]["imported_case_ids"] == [case_id]
                batch_id = imported.json()["data"]["batch_id"]
                stored_case = api.get(API + "/cases/" + case_id).json()["data"]
                stored_record = api.get(API + "/datasets/records/" + record["dataset_id"]).json()["data"]

            # Restart only the application first. Then take both components offline.
            with TestClient(create_app(tmp_path, storage_config=config, event_delay=0)):
                assert owned_pid(mongo, directory) == first_pid
            stop_test_server(mongo, directory, first_pid)

            with TestClient(create_app(tmp_path, storage_config=config, event_delay=0)) as api:
                assert owned_pid(mongo, directory) != first_pid
                assert api.get(API + "/cases/" + case_id).json()["data"] == stored_case
                assert api.get(API + "/datasets/records/" + record["dataset_id"]).json()["data"] == stored_record
                batches = api.get(API + "/datasets").json()["data"]["batches"]
                assert [batch["batch_id"] for batch in batches] == [batch_id]
        finally:
            try:
                pid = owned_pid(mongo, directory)
            except ServerSelectionTimeoutError:
                pass  # No matching server is running, e.g. startup failed.
            else:
                stop_test_server(mongo, directory, pid)


@pytest.mark.parametrize("config", [
    StorageConfig(backend="sqlite"),
    StorageConfig(startup="external"),
    StorageConfig(uri="mongodb+srv://example.org/"),
    StorageConfig(uri="mongodb://%2Ftmp%2Fmongodb.sock/?replicaSet=mdt-rs"),
    StorageConfig(uri="mongodb://localhost:27017/?replicaSet=mdt-rs"),
    StorageConfig(uri="mongodb://user:example@localhost:27018/?replicaSet=mdt-rs"),
])
def test_external_targets_never_start_a_local_database(config, tmp_path, monkeypatch):
    monkeypatch.setattr(local_mongodb, "MongoClient", lambda *a, **kw: pytest.fail("Unexpected local probe"))
    assert local_mongodb.ensure_local_mongodb(config, tmp_path, tmp_path) is None


def test_an_unrelated_listener_is_not_reconfigured(tmp_path):
    client = Mock()
    client.admin.command.return_value = {"isWritablePrimary": True}  # standalone
    with pytest.raises(RuntimeError, match="mdt-rs"):
        local_mongodb._wait_primary(client, 27018, directory=tmp_path)
    client.admin.command.assert_called_once_with("hello")
