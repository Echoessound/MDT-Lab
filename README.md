# MDT Lab V0.3

> 本项目的统一开发分支为 `feat/unified-dev`。

毕业设计《面向重大疾病全病程的 MDT 医疗多智能体序贯协同决策框架设计与实现》的本地科研系统原型。[论文第 3 至 5 章阶段稿](docs/G07论文方法与开发结果.md)报告开发集工作量、规则敏感性和历史服务记录。正式效果结论仍待独立参考和留出实验。

已经形成浏览器内的完整链路：**版本化合成病例 → 触发病程事件 → 调度相关专科 → 独立审阅与最多一轮定向讨论 → 证据与资料完整性检查 → 可追溯报告和审计**。页面展示后端实际执行结果，支持追加病程、历史版本、停止、重跑和刷新恢复。

项目提供 3 个手工编写的肺癌合成场景，可导入 Synthea CSV ZIP、TCIA NSCLC 临床 CSV、TCGA/cBioPortal 临床 TSV、NLST IDC、MSK-CHORD 纵向 ZIP 与结构化研究 JSON，并保留来源和映射记录。Mock 以确定性规则模拟资料审阅，流程标签仅供科研核对。

- [技术方案与开发计划](docs/技术方案与开发计划.md)：当前实现、差距与后续验收标准。
- [前端架构与 iOS 交互工程规范](docs/前端架构与iOS交互工程规范.md)：融合 `emilkowalski/skills` 的动效曲线、内在 CSS Grid 布局与前端工程门禁规范。
- [API 与事件契约](docs/API与事件契约.md)：V0.3 `/api/v2` 与旧版兼容接口。
- [验收记录](docs/验收记录.md)：实际测试、浏览器检查与已知限制。

## 快速启动

使用 Python 3.11+、Node.js 22 或 24。以下命令克隆统一开发分支。如需本次 Codex 交付版，克隆时将 `feat/unified-dev` 改为 `codex/reproducible-mdt-experiments`。

```bash
git clone --branch feat/unified-dev https://github.com/Echoessound/MDT-Lab.git
cd MDT-Lab
python3.11 -m venv .venv
.venv/bin/python -m pip install -e ".[api,dev]"
npm --prefix frontend ci
```

安装 MongoDB Community（`mongod` 在 PATH 中），或启动带 Compose v2 的 Docker 引擎。然后从仓库根目录运行：

```bash
./start.sh
```

打开 <http://127.0.0.1:8000>。FastAPI 启动时会复用或启动本机 MongoDB，等待 `mdt-rs` 当选可写主节点、完成索引和初始化事务后才接受请求。直接使用 Uvicorn 启动后端也经过同一步骤。关闭工作台时数据库继续运行，供下次启动和命令行工具使用。可通过 <http://127.0.0.1:8000/api/v2/storage> 核对数据库名、连接状态和事务支持。

首次装载固定队列时，保持后端运行，在仓库根目录另开终端执行：

```bash
.venv/bin/python scripts/load_public_cohorts.py --commit --report outputs/cohorts-import.json
```

使用 SQLite 时，将 `MDT_STORAGE_BACKEND=sqlite` 写入仓库根目录的 `.env`。后端和导入脚本都会打开或创建 `outputs/research.sqlite3`。首次安装依赖、下载队列或拉取 Mongo 镜像需要联网，已有依赖和数据可用于离线 Mock 演示。

固定清单含 6 个数据集版本。其中 5 个来源可从官方文件重建 3,086 个病例、57,040 个事件，GENIE 登记了来源、规模与获取条件。每个文件的大小、许可、筛选口径、标准 JSON 及可运行的 API 示例见[公开队列与数据集登记](data/public_cohorts/README.md)。

## 控制台工作流

从「病例工作台」按病例名称、编号或数据来源检索，选择版本和触发事件后启动运行。「最近运行」可直接回到正在处理的任务。顶部「快速跳转」支持搜索页面、病例和运行编号。按 `⌘K`（Windows/Linux 为 `Ctrl+K`）打开，用 ↑、↓ 选择，Enter 打开，Esc 关闭。

| 页面 | 用途 |
| --- | --- |
| `/` | 病例目录，可按来源类型筛选、按末次事件或事件数量排序，旁边列出最近四次运行 |
| `/research/datasets` | 选择来源和获取方式、预检、确认导入，按批次或病例编号查询记录 |
| `/research/cases/{case_id}` | 选择版本、触发事件和调度方式，查看来源或追加人工合成事件 |
| `/research/runs` | 按状态、运行模式筛选，按运行、病例或触发事件编号检索 |
| `/research/agents?run={run_id}` | 固定监视一项运行，选择协作图中的专科核对意见与证据，或切换到实时审计 |
| `/research/runs/{run_id}` | 查看协作、运行输入和执行记录，停止进行中的运行或重跑已结束的任务 |
| `/research/runs/{run_id}/report` | 查看资料缺口、未解决分歧、初始与最终意见，下载报告或完整审计 |
| `/settings/models` | 管理命名连接方案，切换共享默认和专科连接，测试已保存的连接 |
| `/roadmap` | 使用说明，包含常用操作、输入范围及审阅结果解释 |
| `/legacy` | V0.2 三角色病例库与原有运行记录 |

### 答辩演练

| 使用场景 | 材料 |
| --- | --- |
| 约 9 分钟陈述 | [可编辑 PPTX](docs/MDT-G07-defense.pptx) · [离线投影 PDF](docs/MDT-G07-defense.pdf) · [逐页讲稿与追问](docs/G07答辩讲稿.md) |
| 现场实操 | [两分半工作台演示](docs/G07答辩演示.md)可替换陈述第 2 至 5 页 |
| 论文第 3 至 5 章阶段稿 | [可编辑 Word](docs/MDT-G07-chapters.docx) · [阅读 PDF](docs/MDT-G07-chapters.pdf) · [源稿与复核附录](docs/G07论文方法与开发结果.md#复核附录) |

用 `python3 -I -B -S scripts/verify_defense_materials.py --json` 可离线核对交付文件、论文表格、演示数据及逐页讲稿。只需 Python 3.11 或更高版本。此项不读取开发原表或历史调用记录，不能代替原件复算。

在仓库根目录执行 `.venv/bin/python -B scripts/rehearse_defense.py`，无需数据库或模型连接。[两分半现场讲稿](docs/G07答辩演示.md)按资料齐备、缺件后补齐和同日冲突三条路线走完四个截点。加 `--json` 可检查病理归档前后的独立报告、可见事件数和审计计数。另有本机 G01 原件时，可运行 `.venv/bin/python -B scripts/verify_g01_replay.py` 核对历史请求及离线回放。

要复算计划书 §3.2 的六组行为基准，运行 [`.venv/bin/python -B scripts/verify_behavior_baselines.py`](scripts/verify_behavior_baselines.py)。它会逐组核对实际调用、讨论记录、证据和门控，再比较同一截点按事件调度、固定全员及注入非法引用时的冻结输入指纹。`--json` 输出逐组数据与源码指纹。第六组预期为 `incomplete`，只有记录到影像科初审引用失败且门控阻断才算通过。任一组不符时命令返回 1，不输出部分结果。

### 用内置病例核对运行结果

1. 打开 `LUNG-SYN-001`，选择 v1 / `E002`（影像事件），采用按事件调度。只有肿瘤科与影像科参与，不能看到之后 `E003` 的病理记录；结果需要补充资料。
2. 打开证据引用，核对中文值、带类型的原值、来源和冻结截点。运行详情和协同中心通过[冻结输入接口](docs/API与事件契约.md)读取事件，补件与冲突另看报告。刷新后确认运行与审计恢复。
3. 选择 v1 / `E003`（病理事件）再次运行，参与角色变为肿瘤科与病理科，当前资料规则可通过。前后运行均保留独立报告。
4. 在最新病例版本中追加一个合成事件，生成新版本；切回旧版本检查原记录和报告没有被覆盖。
5. 打开 `LUNG-SYN-003` / `E004`，观察同日矛盾事实被保留、最终暂缓判断。也可选择“无效引用”或“角色失败”验证阻断路径。
6. 新建运行后立即停止，检查取消记录存在且不生成报告。在历史页查看或重跑其他已结束运行。

**附件与时间边界**　只有最新版病例的全病程视图提供附件管理。附件没有历史快照，不进入运行输入。请仅上传已经去标识的研究文件，检查文件名、文件内容和图像中的文字。DICOM 元数据解析跳过 0x0010 组，原文件仍按上传内容保存。

病例目录的检索、筛选、排序和页码保存在 URL 中。病例详情、运行和报告也可用当前链接重新打开选中的视图。宽屏可收起侧栏，窄屏通过顶部菜单切换模块。侧栏和深浅外观偏好保存在当前浏览器。

停止属于协作式取消，在流程或角色调用边界生效。已发出的模型 HTTP 请求需要返回或超时后才能结束。

## 外部数据与 Agent 群

仓库附带一份 ACRIN 6668 本地测试样本，含 12 例非小细胞肺癌患者的 121 个入组、PET、放疗与随访事件，采用 CC BY 3.0 许可。可在「数据导入」上传研究 JSON，将病例上限设为 12。病例 `ACRIN-6668-005` 的首次 PET 检查和判读间隔 16 天，可用于核对判读前后的证据范围。[本地样本](data/acrin_6668/local_sample.json) · [数据来源、字段映射与复算方法](data/acrin_6668/README.md)

打开「数据导入」，选择来源，连接官方数据源或上传本地文件，点击「开始预检」。核对病例数量、排除原因、来源和 SHA-256 后确认导入。点击导入结果中的病例，选择触发事件并启动 MDT。进入「Agent 群」后选择要监视的运行，在协作图中查看各专科的意见与引用，或打开审计及已生成的报告。数据源连接通过后端执行，支持本机 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`（含 SOCKS）环境配置。

- **Synthea CSV ZIP**：读取 patients、conditions 及可选 encounters、imaging_studies、procedures、medications、observations 表。只映射研究所需字段；姓名、地址、证件、保险与费用不导入。每病例超过1000条事件时明确排除，不静默截断。
- **TCIA NSCLC 临床 CSV**：导入可定位日期的检查与随访；无可用日期的病理、分子、治疗和结局字段保留为相关资料，不进入历史 Agent 输入。占位值保留为未知，不转换成阴性。
- **研究 JSON**：页面可下载模板，顶层为 `{"cases": [...]}`。病例遵循 `ResearchCase` 契约，须声明来源、许可、数据版本、病例类型、日期及事实；新导入版本须为1。无日期资料放入 `unplaced_records`。这不是任意 PDF/Word 的自动提取器。

每次最多20MB、1–50个病例；预检保存在内存15分钟，最多保留最近3份，确认后病例和批次在同一事务写入 MongoDB。相同批次重复提交返回已有结果；已有病例内容不同则整批回滚，保护历史版本。公开病例追加人工合成事件后标为混合来源，旧版本与旧报告保持不变。单纯存在检查记录不会被推断成影像或病理资料齐备。

官方地址可能短暂不可用或变更，瞬时下载失败最多自动重试一次，仍失败会返回可重试信息；也可从页面列出的官方地址下载后上传。在线连接只允许内置数据源及受限官方跳转。原始下载文件、数据库、运行输出和模型密钥不提交到 GitHub。仓库内契约测试的公开数据格式行是人工测试数据。

命令行也可执行同样的流程：

```bash
.venv/bin/python scripts/download_datasets.py synthea_csv
.venv/bin/python scripts/import_dataset.py synthea_csv data/raw/external/synthea_sample_csv.zip --max-cases 3
# 核对预检结果后写入本地数据库
.venv/bin/python scripts/import_dataset.py synthea_csv data/raw/external/synthea_sample_csv.zip --max-cases 3 --commit
```

## 调度、讨论与门控规则

当前注册角色为肿瘤科、影像科、外科、病理科。按事件调度根据显式规则选择参与者；“固定全员对照”调用全部四个角色。被跳过的角色不会计为失败，覆盖率分母是本次实际选择的角色数。

病例按日期与事件 ID 排序，运行只使用所选版本中截至触发事件的记录。每个事实由后端生成 `event_id:fact_key` 形式的证据 ID，并附带来源元数据。模型输出必须匹配角色、引用 ID、事实键、值及类型；来源不由模型自行填写。

同日两条记录更新同一字段时，显式的 `supersedes_event_id` 决定更正关系。资料缺口、规则引用、自适应专科调度、冲突检测与报告页主共识指标共享同一当前有效事实选择逻辑：跨日正常状态演进或同日显式替代的旧事实可保留在意见引用中供溯源，但不触发矛盾也不拉低当前有效断言一致率；对于取值冲突且无法确定更正顺序的关键字段，门控保留分歧并触发安全否决（共识度归零）；当有效意见不足两份或无可比较当前断言对时，一致率与重合度返回 `null`（界面显示“不适用”）。包含历史演化引用的全轨迹指标单独以 `historical_trajectory_*` 命名呈现。报告的独立审计逐项核对冻结事件、完整证据表、意见中的引用副本以及同日多事件的“同日次序未知”提示；后续时间契约将在向后兼容前提下补充 `available_at`（信息可用时间）以区分事件发生日期与结果签发可见时刻。

系统检查流程标签分歧、结构化事实差异和同日来源冲突，最多让相关角色讨论一轮。初始意见完整保留，讨论各角色读取同一份初始意见快照。

| 最终标签 | 含义与触发条件 |
| --- | --- |
| `READY_FOR_REVIEW` | 本次所选角色意见有效、没有未解决分歧、当前科研规则要求的资料齐备，可进入人工资料复核 |
| `NEED_MORE_INFORMATION` | 没有阻断性失败，但仍有资料缺口或有效意见要求补充资料 |
| `DEFER_DECISION` | 角色失败、非法证据、未解决矛盾或有效意见要求暂缓 |

`completed` 只表示工作流执行完毕，可能仍得到 `DEFER_DECISION`。是否可下载报告以 `report_ready` 为准。信息完整性规则是本项目的研究条件，引用校验只说明与输入事实一致，不证明医学正确。

Mock 场景包括 `standard`、`partial_failure`、`persistent_disagreement`、`invalid_evidence`。“保留分歧”至少需要两个参与角色；需要时使用固定全员模式。Mock 不使用 Token，相关计数显示为未知/不适用，不伪造调用用量。

## 离线批量对照

**复算已有开发集基线**　备好四份原表后，在仓库根目录运行 `.venv/bin/python -I -B scripts/reproduce_dev_baselines.py --json`。该命令不读取历史实验目录。按[干净环境复算说明](docs/reproduce.md)可核对三组清单及六份结果文件，或用 `--tables-dir` 将复算表保存到新目录。

**核对论文表格**　只有 Git 检出文件时，运行 `.venv/bin/python -I -B scripts/verify_thesis_evidence.py --synthetic-only --json` 可核对六组合成基准。有原表时去掉 `--synthetic-only`，另核对调用构成、病例族等权差、A2 改变的 68 个标签及判读时间间隔。历史先导两表需要组织者另备原件，详见[复核附录](docs/G07论文方法与开发结果.md#复核附录)。

各方法按相同的基础病例、版本和触发事件配对，A1 与 A2 对输入的调整见下表。下列命令在 `mdt-demo` 仓库根目录执行。脚本记录冻结输入的 SHA-256、可见事件数和事实数，运行标准 Mock。

```bash
.venv/bin/python scripts/run_mock_experiments.py --output-dir outputs/experiments/seed --export-paper
.venv/bin/python scripts/run_mock_experiments.py --source tcia_nsclc_csv --input data/raw/external/tcia_nsclc_clinical.csv --max-cases 50 --output-dir outputs/experiments/tcia
.venv/bin/python scripts/run_mock_experiments.py --source synthea_csv --input data/raw/external/synthea_sample_csv.zip --max-cases 3 --triggers latest --output-dir outputs/experiments/synthea
```

`--triggers all` 为默认值，按日期及同日事件编号逐个截取。`latest` 只取每个病例的末次事件。外部来源沿用导入器的纳排和排序规则，TCGA/cBioPortal 和研究 JSON 分别使用 `--source tcga_cbioportal_tsv` 与 `--source research_json`，通过 `--input` 指定文件。`results.json` 保留来源和许可、病例族、场景清单、实现指纹、失败尝试及逐方法结果。用同一命令续跑时，脚本复用 SQLite 检查点的成功记录，只重试失败截点。改变输入、截点范围、执行实现或运行环境后，使用新的输出目录。

| 方法 | 实际比较条件 |
| --- | --- |
| B0 / B1 | B0 由通用角色独立审阅一次。B1 固定四专科各做一次初审，以有效意见的相对多数给出标签。平票记暂缓，零有效意见记为无输出。 |
| B2 / B3 | 二者读取同一条按事件路由、含定向讨论的轨迹。B2 取门控前的有效意见聚合，B3 取门控后的最终标签。 |
| A1 / A3 / A4 | 分别在 B3 上单独移除前序事件、改为固定全员、关闭讨论。调用节省率的分母为 A3 的角色调用数，含讨论轮次。 |
| A2 | 在冻结副本中尝试按证据生成扩展事件。无支持证据时使用 B3 轨迹。新运行按 `mock-matrix-v3` 核对本次记录，历史开发基线单独复算。结果中记录实际输入版本、触发事件和轨迹编号。 |

**单人盲标与重评分。** 启动网页后，标注人可直接进入单人盲标页，填写编号，按截点材料选择必要专科、流程标签和引用事实。每个截点保存一份参考判断，材料指纹和引用范围在保存及评分时校验。研究者可在「8 组配对实验与导出」选择「导出全库盲标 JSON」，再对同一批次重评分。以浏览器将文件保存到下载目录为例。[打开单人盲标页](http://127.0.0.1:8000/research/experiments?view=annotate)

```bash
.venv/bin/python scripts/run_mock_experiments.py --output-dir outputs/experiments/seed --annotations "$HOME/Downloads/mdt_blind_annotations.json"
```

**统计口径。** B3 与 B2 的门控拦截率以 B2 拟放行的截点为分母，分子为其中 B3 改判补件或暂缓的数量。带独立参考时，错误放行率以参考要求补件或暂缓的截点为分母，专科召回率按可评分截点的必要专科覆盖比例取平均。95% 区间以病例族为单位重抽样 1,000 次，种子为 2026。可评病例族少于两个时省略区间，分母为零时省略点估计。仅在每个有标注病例族贡献一个标注截点时，对两种方法判断正确与否做精确 McNemar 检验。

**核验导出。** `--export-paper` 或 `--annotations` 会在全部截点完成后，从检查点的实际方法记录生成 `scores.csv`、`ablation_table.tex` 和 `statistics_summary.json`。摘要的 `provenance` 保存批次清单、评分代码和参与评分的标注指纹，并计数批次外标注及带材料指纹的标注。可在输出目录执行 `shasum -a 256 results.json scores.csv ablation_table.tex`，逐项对照 `results_sha256`、`scores_csv_sha256` 和 `latex_table_sha256`。

工作台「智能流程与影像」可查看同截点的建议分工、影像检查登记和方法对照。「专科调度依据」显示实际运行的路由。若曾使用 `f8f6bc6` 的自动补齐生成过合成版本，请从补齐前的原始版本重算，再引用研究结果。本轮复算的样本量、标签分布及复核记录见[验收记录](docs/验收记录.md)。

## 真实模型适配器

V0.3 已实现服务端 OpenAI 兼容 Chat Completions 适配器。证据口径需严格区分以下三类记录：

- **历史真实服务调用（2026-11-25 归档）**：已完成 `https://api.deepseek.com` 下 `deepseek-flash`（`json_object`、`thinking.type=disabled`）的首次三场景冒烟（18 次 HTTP 请求，2/3 完成）与齐备场景单例复查（4 次 HTTP 请求），共 22 次真实请求，原始归档留存于 `mdt-demo/outputs/experiments/g01_deepseek_flash/public_dns/`。
- **离线归档回放（2026-11-27）与本轮 PR3 离线验证（2026-11-28）**：自动化回归测试与 G01 初审回放全部使用离线注入响应或 `httpx.MockTransport`，发出 **0 次** 外部付费请求，未评分 ACRIN 6668 留出集（281 截点）。
- **待复验项**：PR3 修复后的门控与共识指标、以及新增的已知用量小计统计尚未发起修复后的真实外部模型线上复测。

在「模型设置」先选择「共享默认」或具体专科。点击「新建方案」，填写名称、服务地址、模型标识和密钥，再从卡片启用到当前范围。卡片显示直接使用或继承使用状态，也可先测试未启用的方案。首次切离已保存的直接配置时，可以「先存为方案」，之后从列表切回。具有独立连接的专科可选择「恢复共享默认设置」。浏览、创建和测试均为独立动作，通过卡片上的启用按钮切换当前连接。[CC Switch 切换设计](https://github.com/farion1231/cc-switch/blob/main/docs/user-manual/zh/2-providers/2.2-switch.md)

共享默认会应用于所有继承该配置的专科。直接绑定到专科的方案通过该专科单独切换。编辑命名方案会更新所有使用它的范围，参数在新建运行时冻结。运行详情保留当时的方案名称、编号和模型参数。正在使用的方案需先解除绑定或切换后才可删除。也可继续在具体范围填写直接配置。切换范围会保留页面内的未保存草稿。

服务使用 Chat Completions，常规端点默认发送严格 JSON Schema。DeepSeek 官方端点默认发送 `json_object`，在提示中提供输出契约和格式示例，由本地校验字段、角色及证据。连接测试向所选服务发送一条不含病例的短请求，可能产生费用。密钥通过 Fernet 加密写入 `model_settings`，网页、运行、报告和审计只读公开配置。加密主密钥位于 `outputs/.model-settings.key`，权限为 0600，也可由 `MDT_SECRET_KEY` 提供。使用同一密钥重启可恢复方案和绑定。更换服务地址，或从方案切回直接配置时，请填写该连接的密钥。

### DeepSeek 三场景联调

首次使用时，可先按[G01 联调留证与复算](docs/G01联调留证与复算.md)在新目录执行 `.venv/bin/python -B scripts/rehearse_g01_evidence.py --output-dir outputs/g01_rehearsal`。它只使用合成输入与本地模拟传输。`--mode preflight --check-smoke` 在不读取凭据的情况下测算各角色的请求与输出上限。获批的三场景联调可用 `--expected-smoke-plan-sha256` 绑定执行前的计划，保存逐次记录与汇总报告，再用 `scripts/verify_g01_evidence.py` 离线复算。下方为保留的普通配置检查与汇总模式。

2026-11-25 核对的 OpenAI 兼容地址为 `https://api.deepseek.com`，Flash 模型名为 `deepseek-flash`。项目在此端点发送 `thinking.type=disabled`，为短结构化回复预留输出预算。以下命令只检查本机配置。密钥可通过 `DEEPSEEK_API_KEY` 进程环境变量提供，也可保存在仓库已忽略的本机 `.env` 中，此时加上 `--env-file .env`。[官方接入参数](https://api-docs.deepseek.com/zh-cn/) · [JSON Output](https://api-docs.deepseek.com/zh-cn/guides/json_mode/) · [思考模式](https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/)

```sh
.venv/bin/python scripts/run_llm_benchmark.py --mode preflight --base-url https://api.deepseek.com --model deepseek-flash --api-key-env DEEPSEEK_API_KEY --output-dir outputs/experiments/g01_deepseek_flash
```

预检返回 0 表示本地参数齐备，返回 1 时在 `g01_preflight.json` 列出待补字段。确认预算后用相同参数将 `--mode preflight` 改为 `--mode smoke`，运行无病例连接测试及齐备、缺失、冲突三个合成场景。整轮最多 34 次 HTTP 请求，每次默认限制 800 个输出 token，总输出上限为 27,200 个 token；输入另按实际用量计费。报告的 `suite_metrics`（以及 `connection_test.metrics`、各场景 `metrics`）包含连接测试、三个场景与重试请求：当任意 HTTP 尝试未返回对应字段时，总量 `prompt_tokens` / `completion_tokens` 仍保留为空（`null`），同时通过 `known_prompt_tokens`、`known_completion_tokens` 与 `prompt_usage_requests`、`completion_usage_requests` 分别保留已返回请求的输入/输出 token 小计和覆盖请求数。实际传输标记为 `provider_http`，本地注入测试标记为 `injected_transport`。[官方计费](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)

### 开发集配对与费用边界

`scripts/run_llm_benchmark.py` 使用进程环境变量或显式指定的 `--env-file`，与工作台保存的模型连接分开。服务须为公开 HTTPS 地址，禁止重定向。未配置模型时会报错。旧版 CLI 的 `--mode llm` 仍未实现。

- G05 新选样使用 [开发抽样与交接](docs/G05开发抽样与交接.md#配对实验前的离线核对) 中的 `--mode paired --check-selection` 离线核对完整开发名单、来源、分格与累计请求上限。此步骤无需密钥，不写检查点。执行和恢复已获批的选样批次时须使用相同的独立名单摘要及累计限额。
- 按获批限额重新预检后，独立保存 `run_binding_sha256`。运行、续跑、规划和独立复核时可用 `--expected-run-binding-sha256` 比对。限额为 0 的预检摘要不能用于正限额批次。
- 用 [`--check-execution`](docs/G05开发抽样与交接.md#核对模型和执行顺序) 进一步核对五个角色的实际设置、交错顺序、规则提示、代码版本与运行环境。预检无须密钥。独立保存 `execution_plan_sha256`，在运行、恢复、规划、评分和独立复算时传入 `--expected-execution-plan-sha256`。审批和费用另行核实。
- 历史先导开发集可选 `--mode paired --frozen-cohort data/acrin_6668/cohort_v1 --cohort-input data/raw/external/acrin_6668_enrollment_13_42.json --split-filter dev`。补齐模型参数并指定新目录后会发起真实请求。用 `--scenario-id` 明确选择登记已可见的开发截点。未限定时会检查整个所选划分，任一 ACRIN 截点看不到入组登记或来源核验失败，整批会在发起请求前退出。用 `--max-requests` 限定整个批次的 HTTP 尝试数，包括重试和续跑前的消耗。
- `paired` 默认每次最多输出 2,000 token，`preflight` 与 `smoke` 默认 800。传输异常、限流及 5xx 的重试次数由 `--transport-retries` 控制，范围 1–4，默认 1。结构校验最多重试一次，所有尝试共用单次调用上限。可选 `--public-dns` 用于 HTTPS DoH 解析和公网 IP 轮转。
- 默认按 B0、B1、B3、A1、A3、A4 顺序执行。B2 和 B3 读取同一轨迹，成本只计一次。`--interleave --interleave-seed 2026` 根据病例、版本、截点与重复序号确定顺序。`--rule-hints off` 隐去模型输入中的必需字段、必需证据编号和缺件提示，保留流程安全门控。
- `--role-config` 可为四个专科及 `general_reviewer` 分别覆盖模型参数。密钥只能通过 `api_key_env` 引用环境变量，改用其他服务主机时须显式绑定。异构模型实验单独汇报。断点续跑用 `--resume`，重试失败轨迹另加 `--retry-failed`。变更模型、提示设置或执行顺序后另建批次。

组织者可先运行 `.venv/bin/python scripts/audit_acrin_registration.py`，离线复核登记时点、盲标材料和历史角色输入。工作台新建或复跑含患者快照的 ACRIN 报告也执行登记检查。旧版绑定病例的中断编排需重新发起，旧报告保留供复核。

查看旧报告时，在“审阅结论与门控”中核对[工作台报告重审](docs/API与事件契约.md#工作台报告重审)。`acrin_registration_snapshot` 检查原请求截点能否看到登记，以及报告的年龄和性别是否与原病例版本一致。`run_request_binding` 失败时，应先核对报告与原请求是否对应。检查结果仅针对已存结构化记录，无法据此判断模型实际收到了哪些文字。

### 离线复算与先导规划

从 GitHub 新检出项目时，可先按[干净环境复算说明](docs/reproduce.md)取得公开原表，复核三组开发基线。文档中的 `outputs/` 路径指向组织者本地归档。已有独立复算包 `outputs/acrin_dev_availability_v1/ACRIN-G02-G05-offline.zip` 时，可按包内 README 核对文件并执行带 `--from-raw` 的命令。历史角色输入仍须在有四版调用归档的完整工作区核验。

只有两份官方 ACRIN 临床 ZIP 时，可按 [G02 资料时点核验](docs/G02资料时点核验.md)独立重建开发范围、日期间隔和校准任务指纹。以下命令只输出汇总 JSON。第二条复算[开发先导分层与预算](docs/G05开发先导分层与预算.md)，第三条预览 28 族等概率方案。三条命令均不抽样、不连接模型。

```sh
.venv/bin/python -I -B scripts/audit_acrin_sources.py --from-raw data/raw/external
.venv/bin/python -I -B scripts/plan_acrin_dev_coverage.py --from-raw data/raw/external
.venv/bin/python -I -B scripts/prepare_acrin_pilot.py plan --from-raw data/raw/external --families 28 --assignment equal-family
```

以下命令从仓库根目录执行，依赖本机已有的冻结包和开发集归档，无需密钥。第一条核验本地发布清单和九文件复现包。带 `--inventory` 时还会检查[历史发布基线](docs/repro_inventory.json)中的目录缺失及清单指纹变化。仅核对本机已有材料时可省略该参数。第二条生成 [G05 先导报告](docs/G05先导复核.md)及同目录的 `pilot_plan.json`。

```sh
.venv/bin/python scripts/verify_repro_integrity.py --repo-root . --inventory docs/repro_inventory.json

pilot=outputs/experiments/acrin_unseen_dev_deepseek_pilot_v1/llm_paired_results.json
calibration=outputs/experiments/acrin_unseen_dev_deepseek_calibration_v1/llm_paired_results.json
.venv/bin/python scripts/plan_formal_experiment.py \
  --cohort outputs/acrin_6668_increment_v1/frozen_cohort \
  --scope-manifest outputs/acrin_6668_increment_v1_unseen/organizer/scenario_manifest.jsonl \
  --archives "$pilot" "$calibration" \
  --output-dir outputs/acrin_unseen_dev_g05_plan_v1
```

规划器用 `--scope-manifest` 排除历史预检的完整病例族。默认的 60、100 个截点和一次重复仅用于测算。历史批次上限为 800 token，缺回执的用量仍为未知。变更 `--scenarios`、`--repeats`、`--target-half-width`、`--request-budget` 或补入开发集参考 `--annotations` 时请使用新目录。重复写入同目录须与原结果逐字节相同。

组织者按 [G05 先导复核说明](docs/G05先导复核.md)复制并填写[方案声明模板](docs/g05_protocol.template.json)。`--protocol` 核对方案声明与先导计划指纹。`--require-review-ready` 在有缺项时保留报告并返回 3。普通模式返回 0 仅表示报告生成成功。即使达到 `ready_for_independent_review`，仍须独立核对原件与批准记录。此工具不改变运行器权限，不会发起测试集实验。[论文陈述与证据索引](docs/验收记录.md#论文陈述与证据索引)

使用多人工作台时，下载的 `adjudication.jsonl` 只含有效人工裁决。按 [G03 工作台盲标复核](docs/G03工作台盲标复核.md)从两份 JSONL 复算五截点完整共识。下方 G05 就绪审核继续使用独立 CSV 原件。

五截点校准包首次生成用 `.venv/bin/python scripts/prepare_acrin_calibration.py --build`。已有包用 `.venv/bin/python scripts/prepare_acrin_calibration.py` 只读核验。按[开发集盲标手册](docs/开发集盲标手册.md#组织者与仲裁人操作)分别发放，收到两份独立初标后核对一致性，必要时请第三人仲裁。归档前用 `scripts/adjudicate_blind_review.py --verify-dir` 逐字节复核整批文件，独立留存报告摘要。复查时加 `--expected-report-sha256` 比对历史轮次。

组织者可在收件时用 `scripts/adjudicate_blind_review.py --check-rater` [逐份检查回填](docs/开发集盲标手册.md#单份初标收件检查)。这一步只读取本批任务和一人的 CSV，返回 3 表示有未填项。两份齐备后，可在初标汇总、仲裁和归档复核时按文件顺序加上各自的 `--expected-rater-sha256` 核对收件原件。

本轮初标或仲裁命令返回 0 且五个截点各有一条共识记录后，沿用上面的两个归档变量执行离线复核和评分。将独立留存的本轮 `agreement_report_sha256` 赋给 shell 变量 `saved_sha256`，**只取消下方对应的一行 `ref` 注释**。先导规划先核对全部四份盲标产物。评分时再按计划核对共识文件和开发归档的顺序及摘要。任一步核对失败都会停止。

```sh
(
  set -eu
  review=outputs/review_5
  tasks=outputs/acrin_unseen_dev_calibration_v1/blind_review/calibration_5_dev_tasks.jsonl
  unset ref
  # ref="$review/initial/adjudication.jsonl"  # 初标一致，无需仲裁，initial 返回 0
  # ref="$review/final/adjudication.jsonl"    # 已完成仲裁，final 返回 0
  set -- --review-tasks "$tasks" --rater-csv "$review/A.csv" --rater-csv "$review/B.csv"
  if [ "${ref:?请先选择本轮成功生成的共识文件}" = "$review/final/adjudication.jsonl" ]; then
    set -- "$@" --adjudication-csv "$review/resolved.csv"
  fi
  .venv/bin/python scripts/plan_formal_experiment.py \
    --cohort outputs/acrin_6668_increment_v1/frozen_cohort \
    --scope-manifest outputs/acrin_6668_increment_v1_unseen/organizer/scenario_manifest.jsonl \
    --archives "$pilot" "$calibration" --annotations "$ref" "$@" \
    --expected-report-sha256 "${saved_sha256:?请提供独立留存的报告摘要}" \
    --output-dir outputs/acrin_unseen_dev_g05_reviewed_v1
  .venv/bin/python scripts/build_repro_pack.py \
    --llm-archive "$pilot" --llm-archive "$calibration" --annotations "$ref" \
    --pilot-plan outputs/acrin_unseen_dev_g05_reviewed_v1/pilot_plan.json \
    --full-repro-pack --output-dir outputs/acrin_unseen_dev_scored_v1
)
```

每个 `--llm-archive` 指定一个批次。截点必须互不重叠，划分和实验条件须一致。默认导出 `scores.csv`、`error_analysis.csv`、`ablation_table.tex`、`statistics_summary.json`。加 `--full-repro-pack` 后另存数据集清单、截点清单、运行索引、实验配置和 `reproduce.md`。可选的 `--include-evidence-ablation` 用于有首轮候选记录的开发集，旧归档缺少记录时 A5 无法评估。

复核人拿到已绑定计划的九文件包后，可按 [G05 单文件复算指南](docs/G05单文件复算.md)核对七种方法和配对统计。使用 Python 3.11 及以上版本、读取器和独立留存的 `reproduce.md` 摘要。已绑定选样的批次还可用名单和运行前摘要复核逐次账本、剩余请求额度及各格的执行情况。原始病例、盲标原件和模型凭据由组织者保管。

单批次诊断用 `scripts/diagnose_llm_archive.py --archive <llm_paired_results.json>`。TCIA 和 TCGA-LUAD 的开发集 Mock 复算见[验收记录](docs/验收记录.md#论文陈述与证据索引)。[ACRIN 原表复建说明](data/acrin_6668/README.md#2026-11-25-冻结的先导研究队列)

## 开发与验证

开发时分别启动后端与前端：

```bash
# 终端 A
.venv/bin/python -m uvicorn mdt_demo.api:app --host 127.0.0.1 --port 8000 --reload
```

```bash
# 终端 B
cd frontend
npm run dev
```

访问 <http://127.0.0.1:5173>，Vite 代理 `/api`（包括 SSE 和旧版 WebSocket）到后端。日常本地使用可运行 `./start.sh`。`MDT_DEMO_EVENT_DELAY` 控制网页运行的事件间隔，默认 0.22 秒，范围 0–2 秒。

### Electron 桌面入口

启动本地服务后可以在浏览器打开桌面入口。入口参数 `shell=desktop` 启用哈希路由，页面路径和筛选参数均跟在 `#` 之后。后续 Electron 的 `BrowserWindow.loadURL` 可加载同一入口，由本机 FastAPI 同源提供前端资源、REST、事件流及下载。当前交付为 Web 控制台，Electron 主进程及安装包属于后续工作。[打开桌面病例工作台](http://127.0.0.1:8000/?shell=desktop#/) · [打开影像科模型设置](http://127.0.0.1:8000/?shell=desktop#/settings/models?agent=radiology)

### 运行测试

```bash
MDT_TEST_MONGODB_URI='mongodb://127.0.0.1:27018/?replicaSet=mdt-rs&directConnection=true' .venv/bin/python -m pytest -q
.venv/bin/python -m mdt_demo --case data/synthetic_case_001.json --mode mock
cd frontend
npm run test
npm run build
```

前端契约 fixture 由真实临时 API 输出生成。后端契约变更后，从项目根目录运行对应导出脚本，再测试前端：

```bash
.venv/bin/python scripts/export_research_contract.py
.venv/bin/python scripts/export_frontend_contract.py
```

最新测试数量、构建结果、浏览器检查与警告统一记录在 [验收记录](docs/验收记录.md)。测试验证软件行为，不评价临床有效性。

## 目录与数据保存

```text
mdt-demo/
├── start.sh
├── src/mdt_demo/
│   ├── api.py                  # 共用 FastAPI 入口、来源检查、前端静态服务
│   ├── research/
│   │   ├── schemas.py          # 版本病例、证据、意见、报告契约
│   │   ├── seeds.py            # 三个明确标注来源的手工合成场景
│   │   ├── engine.py           # 时序冻结、路由、讨论与证据门控
│   │   ├── persistence/        # Repository 契约、MongoDB、配置工厂、迁移
│   │   ├── store.py            # 显式 SQLite 兼容适配器
│   │   ├── import_service.py   # 数据预检、过期与批次提交
│   │   ├── service.py          # 有界任务线程、取消、超时、恢复
│   │   ├── api.py              # /api/v2 REST + SSE
│   │   ├── provider.py         # 冻结模型的 HTTP 执行与输出校验
│   │   ├── agent_settings.py   # 共享默认、角色覆盖、运行时分派
│   │   ├── secret_vault.py     # 独立密钥与凭据加密
│   │   └── provider_api.py     # 模型设置 API
│   └── ...                    # 原 CLI / V0.2 实现保留
├── frontend/src/console/      # 控制台导航、快速跳转、外观与侧栏偏好
├── frontend/src/research/     # 病例工作台、运行监视、导入、模型设置与接口契约
├── docs/                      # 技术方案、接口和验收
├── compose.yaml               # 本机 MongoDB 单节点副本集
├── scripts/                   # 契约导出、MongoDB 启动、迁移
├── tests/                     # Python 测试
└── outputs/
    ├── mongodb/               # 本机 MongoDB 数据目录（Docker 使用命名卷）
    ├── .model-settings.key    # 本机加密主密钥，不提交 Git
    ├── research.sqlite3       # 迁移保留的旧库 / 显式兼容模式
    ├── backups/               # 迁移前备份
    └── <legacy_run_id>/       # 旧版报告、审计、快照文件
```

每个服务使用 2 个工作线程，最多接受 4 个未完成任务。必须使用 **单 Uvicorn worker**：任务、取消标志和配置缓存属于当前进程。MongoDB 使用副本集事务、唯一版本/审计序号索引；正常报告、报告事件与终态事件在同一事务中提交。仓储接口保留追加语义，但数据库管理员仍可修改数据，这不是加密防篡改证明。单文档限制为 15MiB，超过时明确拒绝，不截断。

服务重启可读取历史；上次进程未完成的运行标记为 `process_interrupted`，不会自动续跑。历史列表返回最近 100 条，浏览器保留最新 500 条审计，完整日志仍可下载。备份 MongoDB 可使用 `mongodump`，或停止应用与 MongoDB 后备份本地数据目录/命名卷；加密主密钥必须单独安全备份。不要复制正在写入的 MongoDB 原始文件作为一致性备份。

## MongoDB 配置与迁移

复制 `.env.example` 为 `.env` 后按需调整 `MDT_MONGODB_URI` 和 `MDT_MONGODB_DATABASE`。默认数据库 `mdt_lab`，连接单节点 `mdt-rs`。也支持具备事务能力的 MongoDB Atlas/副本集；连接凭据仅放环境配置，不进入页面。选择 MongoDB 后连接失败会停止启动，不会偷偷回退到其他库。

默认 `MDT_MONGODB_STARTUP=auto` 在 `127.0.0.1:27018` 使用项目的 `mdt-rs`。本机存储位于 `outputs/mongodb/`，Docker 存储使用 Compose 声明的 `mdt_mongodb` 命名卷。首次启动可用本机 `mongod` 或 Compose；已有原生库和项目卷按已识别的存储位置复用。已有 Docker 部署可显式选择 `MDT_MONGODB_STARTUP=docker`，本机部署可选 `native`。选择 `external` 时由管理员启动服务。自定义远程 URI 在默认模式下直接连接指定的服务。

### 数据录入、导出与恢复

- **病例录入**。在「外部医学数据集导入」页选择来源，上传文件、核对预检结果并确认导入。服务用一个事务保存病例版本、事件和导入批次。
- **数据集登记录入与导出**。在同一页点击「导出数据集登记清单」可下载 `datasets.json`，内容包含每个版本的分类、许可和文件指纹。也可以在终端导出并提交清单。单批最多 50 条，脚本会为较大的清单分批提交。相同记录可重放，内容冲突时该批回滚，目标库维护自己的修订号和登记时间。

```bash
mkdir -p outputs/backups
curl -fsS http://127.0.0.1:8000/api/v2/datasets/records/export.json -o outputs/backups/datasets.json
.venv/bin/python scripts/register_datasets.py --file outputs/backups/datasets.json
```

**完整 MongoDB 数据库**。病例历史版本、事件、批次、登记、运行报告、审计和数据库内配置可用 MongoDB Database Tools 导出。为得到跨集合一致的单库归档，暂停应用和导入脚本的写入，并保留 MongoDB 运行。以下示例采用默认本机连接，把归档恢复到新的空库 `mdt_lab_restored`。

```bash
mkdir -p outputs/backups
mdt_uri='mongodb://127.0.0.1:27018/?replicaSet=mdt-rs&directConnection=true'
mongodump --uri="$mdt_uri" --db=mdt_lab --gzip --archive=outputs/backups/mdt_lab.archive.gz
mongorestore --uri="$mdt_uri" --gzip --archive=outputs/backups/mdt_lab.archive.gz \
  --nsInclude='mdt_lab.*' --nsFrom='mdt_lab.*' --nsTo='mdt_lab_restored.*' --stopOnError
```

需要从恢复库运行时，将 `MDT_MONGODB_DATABASE` 指向该库并重启后端。保留原加密主密钥（默认 `outputs/.model-settings.key`）以解密原模型设置；媒体、评审文件及其他磁盘产物按对应输出目录另行备份。

使用 SQLite 时，可执行以下命令在线备份。在新的工作目录中恢复时，把备份作为该项目的 `outputs/research.sqlite3`，并配置 `MDT_STORAGE_BACKEND=sqlite`。加密主密钥与媒体文件同样需要单独保存。

```bash
mkdir -p outputs/backups
sqlite3 outputs/research.sqlite3 ".backup 'outputs/backups/research.sqlite3'"
```

迁移前先停止应用（保留 MongoDB 运行），以免源库或目标库继续变化：

```bash
.venv/bin/python scripts/migrate_mongodb.py                    # 只预检
.venv/bin/python scripts/migrate_mongodb.py --commit           # 原子写入并核对 SHA-256
```

迁移读取旧库，不删除或改写源文件；保留所有病例版本、事件、运行、审计、报告、批次和已有加密模型设置。重复迁移相同记录不重复插入；目标内容不同则整批拒绝。若迁移了模型设置，必须保留原加密主密钥。可用 `--database` 指定新的目标库。

`MDT_STORAGE_BACKEND=sqlite` 是显式兼容选项。自动化测试中的 `create_app(tmp_path)` 默认使用隔离 SQLite；需要 MongoDB 时显式传入 `StorageConfig`。MongoDB 集成测试使用随机独立数据库并清理自己创建的数据，不操作 `mdt_lab`。不提供 `MDT_TEST_MONGODB_URI` 时这些集成测试会跳过；CI 会启动真实副本集执行。

## 当前边界与下一阶段

当前可在本地复算五类来源（含内置病例）的八组 Mock 对照。TCIA 和 TCGA/cBioPortal 提供临床表，日期可定位的资料进入时间线，缺少可用时点的字段保留在来源资料中。影像模块支持检查登记与附件复核。真实影像像素推理、指南检索、临床推荐、身份认证和公网部署仍属后续范围。录入者负责确认自由文本适用于科研共享，`case_kind` 只记录声明的病例来源类别。

候选队列已冻结，测试集继续封存。历史开发集已有 5 个截点的真实模型先导归档。正式实验仍需独立人员完成参考标注和争议仲裁，复验更新后的模型配置，并冻结样本、预算与统计方案。当前已支持单人参考标注与多人独立盲标/一致性统计（Cohen's κ、专科 Jaccard）及争议仲裁工作台，并新增独立时间边界防泄漏审计、首轮模型引用校验脱敏计数、`scripts/run_llm_benchmark.py`（G01 真实模型联调与配对消融）及 `scripts/build_repro_pack.py`（病例族分层 `dev/test` 划分与计划书 §6.4 复现包构建）。当前回归结果用于核对流程与复算能力。
