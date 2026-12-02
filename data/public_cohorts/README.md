# MDT Lab 公开队列与数据集登记

`datasets.json` 是可直接提交给批量登记 API 的 UTF-8 JSON。每条记录对应一个来源版本。本次固定了 5 个可直接下载的队列和 1 个需通过 Synapse 获取临床文件的队列。两个 ACRIN 临床包属于同一数据集版本。

## 来源、文件大小与本项目纳入量

大小按发布文件的字节数计算。ZIP 取下载包大小，CSV/TSV 取原表大小。TCIA 影像库、TCGA 分子数据以及其他未下载的模态不计入本表。

| 来源及版本 | 登记的临床文件大小 | 源范围 | 项目病例 | 时间线事件 | 许可或获取条件 |
| --- | ---: | --- | ---: | ---: | --- |
| [ACRIN 6668 v2](https://doi.org/10.7937/tcia.2019.30ilqfcl) | 537,533 B（276,286 + 261,247） | 两包各 189、62 个登记号 | 235（176 + 59） | 2,912 | CC BY 3.0 |
| [NSCLC Radiogenomics v4](https://doi.org/10.7937/K9/TCIA.2017.7hs46erv) | 66,643 B | 211 行临床表 | 211 | 701 | CC BY 3.0 |
| [TCGA-LUAD PanCancer Atlas](https://www.cbioportal.org/study/summary?id=luad_tcga_pan_can_atlas_2018) | 158,342 B | 566 行患者表 | 495 | 1,276 | TCGA 开放层，引用 TCGA 与 cBioPortal |
| [NLST IDC 2021-05-27](https://doi.org/10.7937/TCIA.HMQ8-J677) | 2,288,533 B | 53,452 名参与者，癌症表含 2,150 条诊断 | 2,058 | 6,739 | CC BY 4.0 |
| [Synthea 样本 88f05356](https://github.com/synthetichealth/synthea-sample-data/tree/88f0535658d12b64c49ae52c9831b1104c0f48bd) | 8,986,435 B | 112 名合成患者 | 87 | 45,412 | 官方合成样本，可再利用，引用 Walonoski 等 |
| [GENIE BPC NSCLC 2.0-public](https://aacrprojectgenie.org/data/bpc-nsclc-v2-0-public/) | 27,046,983 B | 官方队列 1,846 人，8 张临床 CSV | 0 | 0 | Synapse 数据使用条款，当前仅登记来源 |

前五项共下载 12,037,486 B，纳入 3,086 个病例、57,040 个事件。Synthea 为通用流程对照。GENIE 的容量来自 Synapse 对临床目录报告的 `sumFileSizesBytes`，不含文档与 cBioPortal 副本。每个可下载文件的 URL、SHA-256、大小以及数据引用均列在版本清单中。[标准登记清单](datasets.json) · [GENIE 临床目录](https://www.synapse.org/Synapse:syn30358089)

工作台还支持手工上传 MSK-CHORD 格式的 ZIP；本次固定清单和纳入计数覆盖上表六项。MSK-CHORD 原研究发布方采用 CC BY-NC-ND 4.0，内置格式模板标为合成病例。[cBioPortal 官方研究记录](https://www.cbioportal.org/api/studies/msk_chord_2024)

## 复现

从仓库根目录运行。先按项目 README 安装依赖。默认预检使用本地缓存，缺少文件时从固定来源下载，读取前检查字节数和 SHA-256。指定 `--commit` 后写入当前配置的数据库。

```sh
.venv/bin/python scripts/load_public_cohorts.py --report outputs/cohorts-preview.json
.venv/bin/python scripts/load_public_cohorts.py --commit --report outputs/cohorts-import.json
# 单独预检第二个 ACRIN 包
.venv/bin/python scripts/load_public_cohorts.py --sources acrin2
# 将已获准的 GENIE 临床表导入同一个库
.venv/bin/python scripts/load_public_cohorts.py --sources genie_bpc --genie-dir /path/to/clinical_csv --commit
# 向正在运行的服务批量登记并逐条回读元数据
.venv/bin/python scripts/register_datasets.py --url http://127.0.0.1:8000
```

脚本支持 `--cache` 指定下载目录。默认 MongoDB 需要副本集，可通过 `MDT_STORAGE_BACKEND=sqlite` 选择 SQLite，`--output-dir` 指定其目录。整套加载按文件、按最多 50 个病例或约 2,000 个事件分批提交。若中断，可用相同清单重跑，导入器通过内容指纹复用已提交批次。报告中的 `inserted` 和 `existing` 表示本次写入和复用的病例数，预检时两者均为 0。源表计数和排除理由可在报告逐项核对。

## 登记格式与病例交换格式

| 对象 | 关键字段和约束 |
| --- | --- |
| `DatasetMetadata` | `dataset_id` 为 1–80 位小写字母、数字、短横线或下划线，以字母或数字开头。一个 ID 代表一个发行版本。`name`、`version`、`description`、`license` 和 `citation` 必填。公开与受控科研数据集还须提供来源页 `source_url`。|
| 五维分类 | `dataset_type` 区分临床队列、临床试验、筛查试验、合成病历、影像、基因组、多模态和参考集。`source_nature` 标注公开科研、受控科研、机构内部或合成来源。`modalities` 和 `formats` 为非空、无重复的枚举列表。`lifecycle` 可为 `draft`、`released`、`deprecated` 或 `archived`，表示数据版本生命周期。|
| `files` / `size_bytes` | 文件条目含文件名、格式、字节数和 64 位小写十六进制 SHA-256，可附下载地址。文件格式须在顶层 `formats` 内。登记了文件时，容量取各文件大小之和。仅登记目录时可提供官方汇总，未知容量用 `null`。 |
| `ResearchBundle` | 病例交换为 `{"cases": [...]}`。每个病例含 `case_id`、版本、患者基本资料、来源与许可、带日期事件和可选的未定位资料。HTTP 导入上限为 20 MiB，每次选取 1–50 个病例。 |
| `import_batches` | 每次实际导入保存文件名、SHA-256、映射版本和病例清单。数据集详情的批次接口按来源文件指纹或显式登记 ID 查找历史批次。 |

字段枚举、禁止额外字段、格式界限及示例以运行中的 JSON Schema 和清单为准。两个 Schema 分别位于 `/api/v2/datasets/records/schema` 和 `/api/v2/datasets/schema`。[接口契约](../../docs/API与事件契约.md)

## 病例映射口径

- ACRIN 的 16 个排除病例中，15 个存在随访表接收日早于评估日，1 个存在 PET 判读早于采集。保留历史样本使用的分窗和事件编号，按 1960-01-01 基准加原表天数回放。[字段映射](../acrin_6668/README.md)
- NSCLC Radiogenomics 按日期读取影像检查和随访。没有可验证报告日期的病理、基因和治疗字段进入 `unplaced_records`。
- TCGA 固定患者表中有 71 行缺少可用年龄。对于可纳入的 LUAD 行，以明确的初次病理诊断第 0 天作为基线，2000-01-01 仅用于相对回放。按 OS/DFS 月数换算的随访节点标为派生，保留原值与换算说明。
- NLST 按 `pid` 关联参与者表和确诊表，同一人可有多条诊断。筛查和确诊发生日相对随机入组日，回顾性分期及筛查结果留在未定位资料。此子集适合确诊者的轨迹回放，估计筛查阳性率等指标需要完整分母。
- Synthea 选取患者、诊断及可选事件表中的研究字段。25 人未满足病例契约，包括年龄、日期或单例事件上限等校验。仅使用合成数据检验流程。
- GENIE 接收患者表和索引癌症表，以及本地提供的检查、病理操作、随访、治疗和检测表。以首次索引诊断为第 0 天，按队列与患者号关联，治疗和检测还核对肿瘤序号。未收到已获准文件，适配器使用人工样例验证。[来源说明](https://aacrprojectgenie.org/data/bpc-nsclc-v2-0-public/)

模型运行通过 `freeze_context` 截取指定病例版本和事件，移除未定位资料。各来源使用自己的病例命名空间。这些记录提供流程研究输入，论文中的独立标注数量和正式配对评估分母须单独报告。
