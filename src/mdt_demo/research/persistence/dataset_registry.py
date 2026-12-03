"""Transactional semantics shared by both release registries."""
from datetime import datetime, timezone
from typing import Protocol

from pydantic import ValidationError

from ...api_schemas import APIError
from ..dataset_metadata import MAX_DATASET_BATCH, DatasetFilters, DatasetMetadata, DatasetPage, DatasetPatch


class DatasetRepository(Protocol):
    def register(self, items: list[DatasetMetadata]) -> dict: ...
    def get(self, dataset_id: str) -> dict: ...
    def update(self, dataset_id: str, revision: int, patch: DatasetPatch) -> dict: ...
    def delete(self, dataset_id: str, revision: int) -> None: ...
    def page(self, query: DatasetPage) -> dict: ...
    def export_metadata(self) -> list[dict]: ...
    def stats(self, query: DatasetFilters) -> dict: ...
    def batches(self, dataset_id: str, offset: int, limit: int) -> list[dict]: ...


def search_text(metadata):
    return "\n".join([metadata[k] for k in ("dataset_id", "name", "version", "description")] + metadata["tags"]).casefold()


def storage_record(metadata, revision, created_at, updated_at):
    return {"_id": metadata["dataset_id"], "metadata": metadata, "revision": revision,
            "created_at": created_at, "updated_at": updated_at, "search_text": search_text(metadata)}


def public_record(record):
    metadata = DatasetMetadata.model_validate(record["metadata"]).model_dump(mode="json")
    return {**metadata, **{k: record[k] for k in ("revision", "created_at", "updated_at")}}


def required(record):
    if record is None:
        raise APIError(404, "DATASET_NOT_FOUND", "未找到该数据集版本。")
    return record


BATCH_FIELDS = ("batch_id", "artifact_name", "artifact_sha256", "case_count", "event_count", "created_at")


class DatasetRegistry:
    """Adapters supply snapshot transactions and record primitives for their database."""

    def register(self, items: list[DatasetMetadata]) -> dict:
        if not 1 <= len(items) <= MAX_DATASET_BATCH:
            raise APIError(422, "DATASET_BATCH_SIZE", "每批须包含 1–50 个数据集。")

        def write(tx):
            inserted, existing = [], []
            now = datetime.now(timezone.utc).isoformat()
            for item in items:
                metadata = item.model_dump(mode="json")
                record = self._find(item.dataset_id, tx)
                if record is None:
                    self._save(storage_record(metadata, 1, now, now), tx, create=True)
                    inserted.append(item.dataset_id)
                elif DatasetMetadata.model_validate(record["metadata"]).model_dump(mode="json") == metadata:
                    existing.append(item.dataset_id)
                else:
                    raise APIError(409, "DATASET_CONTENT_CONFLICT", "同一数据集 ID 的元数据不同，整批已回滚。")
            return {"inserted": inserted, "existing": existing}

        return self._transaction(write, write=True)

    def get(self, dataset_id):
        return self._transaction(lambda tx: public_record(required(self._find(dataset_id, tx))))

    def _current(self, dataset_id, revision, tx):
        record = required(self._find(dataset_id, tx))
        if record["revision"] != revision:
            raise APIError(409, "DATASET_REVISION_CONFLICT", "元数据版本已变化，请重新读取记录。")
        return record

    def update(self, dataset_id, revision, patch):
        def write(tx):
            current = self._current(dataset_id, revision, tx)
            merged = {**current["metadata"], **patch.model_dump(mode="json", exclude_unset=True)}
            try:
                validated = DatasetMetadata.model_validate(merged).model_dump(mode="json")
            except ValidationError as error:
                raise APIError(422, "INVALID_DATASET_METADATA", error.errors()[0]["msg"]) from None
            if validated == DatasetMetadata.model_validate(current["metadata"]).model_dump(mode="json"):
                return public_record(current)
            record = storage_record(validated, revision + 1, current["created_at"], datetime.now(timezone.utc).isoformat())
            self._save(record, tx, create=False)
            return public_record(record)
        return self._transaction(write, write=True)

    def delete(self, dataset_id, revision):
        def write(tx):
            self._current(dataset_id, revision, tx)
            self._delete(dataset_id, tx)
        self._transaction(write, write=True)
