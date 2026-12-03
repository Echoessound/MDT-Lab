"""Release metadata REST API mounted alongside the case-file import catalog."""
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from .dataset_metadata import DatasetBatch, DatasetFilters, DatasetId, DatasetManifest, DatasetMetadata, DatasetPage, DatasetPatch

router = APIRouter(prefix="/api/v2/datasets/records", tags=["数据集登记"])
Revision = Annotated[int, Query(ge=1)]


def registry(request: Request):
    return request.app.state.research.store.datasets


@router.get("/schema")
def schema():
    return DatasetMetadata.model_json_schema()


@router.post("")
def register(item: DatasetMetadata, request: Request, response: Response):
    result = registry(request).register([item])
    response.status_code = 201 if result["inserted"] else 200
    return {"data": result}


@router.post("/bulk")
def bulk(batch: DatasetBatch, request: Request, response: Response):
    result = registry(request).register(batch.datasets)
    response.status_code = 201 if result["inserted"] else 200
    return {"data": result}


@router.get("")
def page(request: Request, query: Annotated[DatasetPage, Query()]):
    return {"data": registry(request).page(query)}


@router.get("/stats")
def stats(request: Request, query: Annotated[DatasetFilters, Query()]):
    return {"data": registry(request).stats(query)}


@router.get("/export.json", response_model=DatasetManifest)
def export_metadata(request: Request, response: Response):
    response.headers["Content-Disposition"] = 'attachment; filename="datasets.json"'
    return {"datasets": registry(request).export_metadata()}


@router.get("/{dataset_id}")
def detail(dataset_id: DatasetId, request: Request):
    return {"data": registry(request).get(dataset_id)}


@router.patch("/{dataset_id}")
def update(dataset_id: DatasetId, patch: DatasetPatch, expected_revision: Revision, request: Request):
    return {"data": registry(request).update(dataset_id, expected_revision, patch)}


@router.delete("/{dataset_id}", status_code=204)
def delete(dataset_id: DatasetId, expected_revision: Revision, request: Request):
    registry(request).delete(dataset_id, expected_revision)
    return Response(status_code=204)


@router.get("/{dataset_id}/batches")
def batches(dataset_id: DatasetId, request: Request, offset: int = Query(0, ge=0, le=1_000_000),
            limit: int = Query(25, ge=1, le=100)):
    return {"data": registry(request).batches(dataset_id, offset, limit)}
