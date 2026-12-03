"""Release-level metadata. Case interchange and import audit have separate contracts."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, create_model, model_validator

DatasetType = Literal["clinical_cohort", "clinical_trial", "screening_trial", "synthetic_ehr",
                      "imaging_collection", "genomic_collection", "multimodal", "reference"]
SourceNature = Literal["public_research", "controlled_research", "synthetic", "institutional"]
Modality = Literal["clinical_table", "imaging", "genomics", "pathology_slide", "clinical_text", "annotation"]
FileFormat = Literal["csv", "tsv", "zip", "json", "jsonl", "dicom", "nifti", "vcf", "pdf", "parquet"]
Lifecycle = Literal["draft", "released", "deprecated", "archived"]
DatasetId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,79}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Prose = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
DIMENSIONS = ("dataset_type", "source_nature", "modalities", "formats", "lifecycle")
ARRAY_DIMENSIONS = ("modalities", "formats")


class MetadataModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class DatasetFile(MetadataModel):
    filename: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,179}$")]
    format: FileFormat
    byte_size: int = Field(ge=0, le=2**63 - 1)
    sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    download_url: HttpUrl | None = None


class DatasetMetadata(MetadataModel):
    dataset_id: DatasetId
    name: Label
    version: Label
    dataset_type: DatasetType
    source_nature: SourceNature
    modalities: list[Modality] = Field(min_length=1, max_length=6)
    formats: list[FileFormat] = Field(min_length=1, max_length=10)
    lifecycle: Lifecycle
    source_url: HttpUrl | None = None
    license: Prose
    citation: Prose
    description: Prose
    tags: list[Label] = Field(default_factory=list, max_length=30)
    size_bytes: int | None = Field(default=None, ge=0, le=2**63 - 1)
    files: list[DatasetFile] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def consistent_release(self):
        if self.dataset_id in ("schema", "stats", "bulk"):
            raise ValueError("该数据集 ID 为接口保留路径")
        if self.files:
            size = sum(f.byte_size for f in self.files)
            if size > 2**63 - 1 or self.size_bytes not in (None, size):
                raise ValueError("数据集大小须等于登记文件的字节数之和且可存储为 64 位整数")
            self.size_bytes = size
        if self.source_nature in ("public_research", "controlled_research") and not self.source_url:
            raise ValueError("公开或受控科研来源须填写来源页面")
        if self.dataset_type == "synthetic_ehr" and self.source_nature != "synthetic":
            raise ValueError("合成病历须标明合成来源")
        if self.dataset_type == "multimodal" and len(set(self.modalities)) < 2:
            raise ValueError("多模态数据集至少需要两种模态")
        for values in (self.modalities, self.formats, self.tags, [f.filename for f in self.files]):
            if len(values) != len(set(values)):
                raise ValueError("模态、格式、标签与各文件名必须分别唯一")
        if any(f.format not in self.formats for f in self.files):
            raise ValueError("文件格式必须出现在数据集格式清单内")
        for url in [self.source_url, *(f.download_url for f in self.files)]:
            if url and (url.username or url.password):
                raise ValueError("来源或下载地址不能包含凭据")
        return self


# Preserve each field's JSON schema and constraints while allowing it to be omitted.
DatasetPatch = create_model(
    "DatasetPatch", __base__=MetadataModel,
    **{k: (f.rebuild_annotation(), None) for k, f in DatasetMetadata.model_fields.items() if k != "dataset_id"},
)


MAX_DATASET_BATCH = 50


class DatasetManifest(MetadataModel):
    """Portable release metadata, including an empty registry."""
    datasets: list[DatasetMetadata]


class DatasetBatch(DatasetManifest):
    datasets: list[DatasetMetadata] = Field(min_length=1, max_length=MAX_DATASET_BATCH)


class DatasetFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_type: DatasetType | None = None
    source_nature: SourceNature | None = None
    modality: Modality | None = None
    format: FileFormat | None = None
    lifecycle: Lifecycle | None = None
    q: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120, pattern=r"^[^\x00-\x1f\x7f]*$")] = ""

    def dimensions(self) -> dict:
        fields = {"dataset_type": self.dataset_type, "source_nature": self.source_nature,
                  "modalities": self.modality, "formats": self.format, "lifecycle": self.lifecycle}
        return {k: v for k, v in fields.items() if v is not None}


class DatasetPage(DatasetFilters):
    limit: int = Field(25, ge=1, le=100)
    offset: int = Field(0, ge=0, le=1_000_000)
    sort: Literal["dataset_id", "name", "updated_at"] = "dataset_id"
    order: Literal["asc", "desc"] = "asc"
