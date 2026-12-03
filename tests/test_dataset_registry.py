"""The same public registration, query and concurrency contract on both databases."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from mdt_demo.api import create_app
from mdt_demo.api_schemas import APIError
from mdt_demo.research.dataset_metadata import DatasetBatch, DatasetFilters, DatasetManifest, DatasetMetadata, DatasetPage, DatasetPatch
from mdt_demo.research.persistence.migration import migrate_sqlite, sqlite_snapshot
from mdt_demo.research.store import ResearchStore
from scripts.register_datasets import register_manifest
from test_mongo_store import mongo  # shared real replica-set fixture

EXAMPLES = Path(__file__).resolve().parents[1] / "data/public_cohorts/datasets.json"
RECORDS = "/api/v2/datasets/records"


def releases():
    return DatasetBatch.model_validate_json(EXAMPLES.read_bytes()).datasets


@pytest.fixture(params=["sqlite", "mongodb"])
def store(request, tmp_path):
    if request.param == "mongodb":
        yield request.getfixturevalue("mongo")
    else:
        repo = ResearchStore(tmp_path / "test.db")
        try:
            yield repo
        finally:
            repo.close()


@pytest.mark.parametrize("change", [
    {"source_url": None}, {"dataset_type": "multimodal"}, {"dataset_type": "synthetic_ehr"},
    {"formats": ["csv"]}, {"modalities": ["imaging", "imaging"]}, {"size_bytes": 0},
    {"size_bytes": "123"}, {"dataset_id": "stats"}, {"typo": True},
    {"source_url": "https://user:pass@example.org"},
])
def test_invalid_metadata(change):
    with pytest.raises(ValidationError):
        DatasetMetadata.model_validate({**releases()[0].model_dump(mode="json"), **change})


def test_queries_idempotence_and_conflicts(store):
    registry = store.datasets
    items = releases()
    assert registry.register(items)["inserted"] == [d.dataset_id for d in items]
    assert registry.register(items)["existing"] == [d.dataset_id for d in items]
    page = registry.page(DatasetPage(limit=2, offset=1, sort="dataset_id", order="desc"))
    assert page["total"] == len(items)
    assert [r["dataset_id"] for r in page["items"]] == sorted((d.dataset_id for d in items), reverse=True)[1:3]
    query = dict(dataset_type="clinical_cohort", source_nature="public_research", format="csv",
                 modality="clinical_table", lifecycle="released", q="radiOGENOMICS")
    assert registry.page(DatasetPage(**query))["total"] == 1
    stats = registry.stats(DatasetFilters(**query))
    assert stats["total"] == 1 and stats["counts"]["formats"] == {"csv": 1}
    assert stats["counts"]["modalities"] == {"clinical_table": 1}
    assert registry.stats(DatasetFilters(q=".*%_"))["total"] == 0

    original = items[0]
    with pytest.raises(APIError) as conflict:
        registry.register([original.model_copy(update={"dataset_id": "rolled-back"}),
                           original.model_copy(update={"name": "other"})])
    assert conflict.value.status_code == 409 and registry.page(DatasetPage(q="rolled-back"))["total"] == 0

    with pytest.raises(APIError) as invalid:
        registry.update(original.dataset_id, 1, DatasetPatch(formats=["tsv"]))
    assert invalid.value.status_code == 422
    assert registry.get(original.dataset_id)["revision"] == 1
    updated = registry.update(original.dataset_id, 1, DatasetPatch(lifecycle="deprecated"))
    assert updated["revision"] == 2
    assert registry.update(original.dataset_id, 2, DatasetPatch(lifecycle="deprecated")) == updated
    with pytest.raises(APIError) as stale:
        registry.delete(original.dataset_id, 1)
    assert stale.value.code == "DATASET_REVISION_CONFLICT"
    summary = {"batch_id": "previous", "artifact_sha256": original.files[0].sha256}
    store.import_cases([], summary)
    assert registry.batches(original.dataset_id, 0, 1)[0]["batch_id"] == "previous"
    registry.delete(original.dataset_id, 2)
    assert store.import_history()[0]["batch_id"] == "previous"
    with pytest.raises(APIError) as missing:
        registry.get(original.dataset_id)
    assert missing.value.status_code == 404


def test_writers_cannot_overwrite_same_revision(store):
    item = releases()[0]
    store.datasets.register([item])
    barrier = Barrier(2)

    def edit(name):
        barrier.wait()
        try:
            return store.datasets.update(item.dataset_id, 1, DatasetPatch(name=name))["revision"]
        except APIError as e:
            return e.code

    with ThreadPoolExecutor(2) as pool:
        assert set(pool.map(edit, ["first", "second"])) == {2, "DATASET_REVISION_CONFLICT"}


def test_registry_checks_bson_size_before_batch_commit(store, monkeypatch):
    monkeypatch.setattr("mdt_demo.research.persistence.mongo.MAX_DOCUMENT_BYTES", 512)
    with pytest.raises(APIError) as error:
        store.datasets.register(releases())
    assert error.value.status_code == 413
    assert store.datasets.stats(DatasetFilters())["total"] == 0


def test_registry_routes(tmp_path):
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        items = [d.model_dump(mode="json") for d in releases()]
        item = items[0]
        path = RECORDS + "/" + item["dataset_id"]
        assert client.get(RECORDS + "/schema").json()["additionalProperties"] is False
        assert "cases" in client.get("/api/v2/datasets/schema").json()["properties"]
        assert "sources" in client.get("/api/v2/datasets").json()["data"]
        assert client.post(RECORDS, json=item).status_code == 201
        assert client.post(RECORDS, json=item).status_code == 200
        assert client.post(RECORDS + "/bulk", json={"datasets": items}).status_code == 201
        assert client.get(path).json()["data"]["size_bytes"] == sum(f["byte_size"] for f in item["files"])
        assert client.get(RECORDS + "/stats?source_nature=controlled_research").json()["data"]["total"] == 1
        assert client.get(RECORDS, params={"q": "(", "offset": 0}).json()["data"]["items"] == []
        assert client.get(RECORDS, params={"q": "x\x00"}).status_code == 422
        assert client.get(RECORDS + "?sort=$where").status_code == 422
        assert client.get(RECORDS + "?limit=101").status_code == 422
        assert client.patch(path, json={"name": "new"}).status_code == 422
        assert client.patch(path + "?expected_revision=1", json={"formats": ["dicom"]}).status_code == 422
        assert client.patch(path + "?expected_revision=1", json={"name": "new"}).json()["data"]["revision"] == 2
        assert client.delete(path + "?expected_revision=1").status_code == 409
        assert client.delete(path + "?expected_revision=2").status_code == 204
        assert client.get(path).status_code == 404


def test_registry_migration_and_legacy_snapshot(tmp_path, mongo):
    path = tmp_path / "migration.db"
    repo = ResearchStore(path)
    items = releases()
    repo.datasets.register(items)
    row = repo.datasets.update(items[0].dataset_id, 1, DatasetPatch(description="migration example"))
    repo.close()
    assert migrate_sqlite(path, mongo)["would_insert"]["datasets"] == len(items)
    result = migrate_sqlite(path, mongo, dry_run=False)
    assert result["verified"] and mongo.datasets.get(items[0].dataset_id) == row
    assert migrate_sqlite(path, mongo, dry_run=False)["inserted"]["datasets"] == 0
    mongo.datasets.update(items[0].dataset_id, 2, DatasetPatch(description="changed"))
    with pytest.raises(APIError) as conflict:
        migrate_sqlite(path, mongo, dry_run=False)
    assert conflict.value.code == "MIGRATION_CONFLICT"
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE datasets")
    assert sqlite_snapshot(path)["datasets"] == []


def test_export_contains_every_release_in_id_order_without_storage_fields(store):
    original = releases()[0]
    items = [original.model_copy(update={"dataset_id": f"study-{i:03d}"}) for i in range(103)]
    assert store.datasets.export_metadata() == []
    for start in range(0, len(items), 50):
        store.datasets.register(list(reversed(items[start:start + 50])))
    store.datasets.update("study-000", 1, DatasetPatch(name="updated"))
    assert store.datasets.export_metadata() == [
        {**items[0].model_dump(mode="json"), "name": "updated"},
        *(item.model_dump(mode="json") for item in items[1:]),
    ]


def test_download_and_register_manifest_roundtrip(tmp_path):
    with TestClient(create_app(tmp_path / "source")) as source:
        response = source.get(RECORDS + "/export.json")
        assert response.json() == {"datasets": []}
        assert response.headers["content-disposition"] == 'attachment; filename="datasets.json"'
        register_manifest(source, DatasetManifest.model_validate_json(response.content))
        item = releases()[0]
        manifest = DatasetManifest(datasets=[item.model_copy(update={"dataset_id": f"id-{i:02d}"}) for i in range(55)])
        register_manifest(source, manifest)
        assert source.patch(RECORDS + "/id-00?expected_revision=1", json={"lifecycle": "archived"}).status_code == 200
        exported = source.get(RECORDS + "/export.json").content
        saved = DatasetManifest.model_validate_json(exported)
        assert len(saved.datasets) == 55 and saved.datasets[0].lifecycle == "archived"
    with TestClient(create_app(tmp_path / "destination")) as destination:
        register_manifest(destination, saved)
        register_manifest(destination, saved)
        assert destination.get(RECORDS + "/export.json").content == exported
        assert destination.get(RECORDS + "/id-00").json()["data"]["revision"] == 1


def test_migration_refuses_inconsistent_dataset_keys(tmp_path):
    path = tmp_path / "damaged.db"
    repo = ResearchStore(path)
    repo.datasets.register(releases()[:1])
    repo.close()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE datasets SET dataset_id='other'")
    with pytest.raises(APIError) as error:
        sqlite_snapshot(path)
    assert error.value.code == "MIGRATION_SOURCE_INVALID"
