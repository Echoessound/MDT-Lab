# API 与事件契约 V0.3

本地地址 `http://127.0.0.1:8000`，交互文档 `/docs`。研究工作台使用 `/api/v2` 和 SSE；V0.2 的 `/api/v1`、WebSocket 与 CLI 保留兼容。Vite 开发端口 5173 代理 `/api` 到后端。

当前单进程、单 Uvicorn worker 运行；研究服务使用两个工作线程，最多四个未完成任务。数据包含明确标注来源的合成与公开研究病例。

## V0.3 REST

下表路径均省略 `/api/v2`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 版本、实际存储后端/SSE 状态、演示节奏 |
| GET | `/storage` | 实际数据库后端、名称、连接与事务状态，不返回 URI/凭据 |
| GET | `/settings/agents` | 四角色的有效配置、继承来源与已配置状态 |
| GET / PUT / DELETE | `/settings/agents/{agent_id}` | 查看/覆盖/恢复默认，支持四个注册角色 |
| POST | `/settings/agents/{agent_id}/test` | 测试该角色的有效已保存配置 |
| GET | `/cases` | 各病例最新版本 |
| GET | `/cases/{case_id}?version=1` | 指定版本完整病例；省略 version 返回最新 |
| POST | `/cases/{case_id}/events` | 追加合成事件并返回新版本，201 |
| GET | `/cases/{case_id}/routing?trigger_event_id=E002&version=1&routing_mode=event` | 所选事件与版本的路由预览 |
| GET | `/cases/{case_id}/workflow-plan` | 依据可见证据生成审阅计划、建议分工及可追溯补齐建议。实际执行的角色由 routing 接口给出。 |
| GET | `/cases/{case_id}/longitudinal-dynamics` | 计算病例全时间轴截点的事件路由、风险自适应路由与固定全员轨迹对照及状态转移次数。 |
| GET | `/cases/{case_id}/imaging` | 截点内的影像登记、来源列、证据编号及记录矛盾。仅有事件元数据时，像素质控状态为 `not_assessed`，DICOM、组学、分割与评分为 `null`。 |
| GET | `/cases/{case_id}/ablation` | 执行 `mock-matrix-v3` 标准规则对照，返回 `canonical_rule_version`、B0–B3 与 A1–A4 的方法条件、实际调用和标签。 |
| POST | `/cases/{case_id}/auto-enrich` | 按 `expected_version` 和可选 `trigger_event_id` 生成有证据依据的合成扩展版本，成功返回 201。 |
| POST | `/runs` | 创建运行并立即返回快照，202 |
| GET | `/runs` | 最近 100 条运行快照 |
| GET | `/runs/{run_id}` | 权威状态、角色、进度、门控与最后序号 |
| GET | `/runs/{run_id}/input` | 仅返回经原请求、原版本与保存输入核验的冻结病例。运行中和取消后均可读取。 |
| POST | `/runs/{run_id}/cancel` | 请求边界取消；结束或报告已保存时为 409 |
| POST | `/runs/{run_id}/rerun` | 重用病例版本、触发事件和运行选项，新 ID 与 `source_run_id`，202 |
| GET | `/runs/{run_id}/report` | 已保存报告；尚无报告为 409 |
| GET | `/runs/{run_id}/consensus-metrics` | 基于报告与 `case_snapshot` 计算决策熵减、当前有效事实一致率、门控共识度及单独命名的全轨迹历史引用对照指标 |
| GET | `/runs/{run_id}/report/download` | JSON 附件 |
| GET | `/runs/{run_id}/audit?after_seq=0&limit=500` | 排他游标增量审计；limit 1–500 |
| GET | `/runs/{run_id}/audit/download` | JSONL 附件，截到请求时快照的已提交末尾 |
| GET | `/runs/{run_id}/events?after_seq=0` | SSE 重放与实时事件 |
| GET / PUT / DELETE | `/settings/llm` | 查看、保存、清除持久共享默认模型设置 |
| POST | `/settings/llm/test` | 使用已保存配置发短请求验证连接，不含病例 |
| GET / POST | `/settings/llm/profiles` | 列出和新建命名连接方案 |
| POST | `/settings/llm/profiles/from-scope` | 从当前范围的有效配置生成独立方案 |
| PUT / DELETE | `/settings/llm/profiles/{profile_id}` | 编辑和删除命名方案 |
| POST | `/settings/llm/profiles/{profile_id}/activate` | 启用到共享默认或指定专科 |
| POST | `/settings/llm/profiles/{profile_id}/test` | 测试指定方案，包括尚未启用的方案 |

新建及编辑接收 `name` 和原模型配置的平铺字段。归档接收 `{scope, name}`，启用接收 `{scope}`。`scope` 可取 `default` 或四个注册专科。列表和保存响应包含 `profile_id`、`name` 和公开连接参数。启用返回所选范围的有效状态。有效状态和运行模型快照在采用方案时附有 `profile_id` 与 `profile_name`。旧范围的直配和历史快照仍可读取。

直接保存共享默认或专科配置会改用该范围自己的连接。归档在服务端复制保存当前参数及密钥，调用者无需重发密钥。在用方案返回 `409 LLM_PROFILE_IN_USE`，重名返回 `409 LLM_PROFILE_NAME_CONFLICT`。更新同一方案且服务地址相同可留空密钥。采用方案的范围转为直接配置时需提供密钥。

普通成功响应为 `{ "data": ... }`，审计分页的 data 为 `{ "events": [], "next_seq": 0 }`。错误至少包含 `{ "error": { "code": "...", "message": "..." } }`，部分共用错误处理还返回 `details`、`retryable`、`request_id`。文件下载与 SSE 不使用 data 外层。客户端应允许附加字段，且不能依赖模型错误返回原始异常或响应正文。

### 截点分析与补齐

工作流计划、影像登记和方法对照均接受 `version` 和 `trigger_event_id`。省略时使用最新版本或该版本末次事件，显式指定不存在的事件返回 404。工作流计划的 `completeness.canonical_rule_version` 为 `canonical-mdt-rules-v3`。`strict_missing` 列出当前必需资料中没有明确真值的字段，`semantic_inferred` 只列其中有依据的建议，`post_inference_missing` 列出假定采纳后仍缺的资料。

每条建议的 `source_event_id`、`source_evidence_id` 和 `rule_id` 分别标识来源事件、主证据和映射规则。`supporting_evidence_ids` 包括主证据及其所需的其他字段。例如引用 PET 定量记录时还要核对同条记录的完成标记。`source_age_days` 为触发日减去来源日的天数，不代表临床有效期。仅登记新扫描、随访缺少本次明确评估、来源已撤回或只有无日期汇总时，相应缺件保留。明确否定进展可以证明已完成随访评估，不能据此确认进展。各字段的条件见[统一规则](../src/mdt_demo/research/canonical_rules.py)。

只有 `can_auto_enrich` 为真时才可写入。无可安全追加的事实返回 422 `NO_SUPPORTED_ENRICHMENT`，版本落后返回 409 `CASE_VERSION_CONFLICT`。合成事件的 `source_fields` 保存每项主证据，`time_note` 记录规则、相关证据及时间间隔。新运行按截点重新验证已保存的派生标记。失去依据的标记退出当前有效事实，历史版本、证据及原报告保留。A2 无法追加时沿用 B3 的输入和缺件。`mock-matrix-v2` 仅用于[历史开发基线复算](reproduce.md)，两版矩阵分开评分。

绑定病例的自定义编排使用同一冻结截点。模拟审阅节点遇到同日来源冲突时暂缓，部分补齐后仍有缺件时继续要求补件。`{{evidence_registry}}` 优先保留审阅依据，再用近期证据补至 60 条，发生省略时注明原数与展示数。旧快照若缺少当前截点或规则版本，`POST /orchestration/runs/{run_id}/resume` 与 `POST /orchestration/runs/{run_id}/nodes/{node_key}/approve` 返回 409 `LEGACY_CASE_CONTEXT`。历史记录保留，需绑定原病例版本和触发事件重新运行。纯文本编排不受这一限制。

### 创建运行

```json
{
  "case_id": "LUNG-SYN-001",
  "case_version": 1,
  "trigger_event_id": "E002",
  "mode": "mock",
  "mock_scenario": "standard",
  "routing_mode": "event"
}
```

- `mode`：`mock` 或 `llm`。LLM 尚未配置时返回 409，不降级到 Mock。
- `mock_scenario`：`standard`、`partial_failure`、`persistent_disagreement`、`invalid_evidence`。LLM 使用 `standard`；异常场景不能用于真实模型运行。
- `routing_mode`：`event` 按触发类型调度，`fixed` 固定四角色，`adaptive` 按纵向风险效用自适应调度。
- 版本和触发事件必须存在；未知字段或非法值返回 422。达到任务上限返回 429。
- `persistent_disagreement` 需要至少两名角色；只调度一名角色时运行以 `scenario_requires_multiple_agents` 失败。
- 重跑固定原病例和运行选项，但 LLM 配置取重跑启动时的当前设置。运行和报告的 `model_configuration` 保留各角色非敏感参数快照；重跑不会恢复历史密钥或参数。

### 追加病程事件

```json
{
  "expected_version": 1,
  "event": {
    "occurred_at": "2026-02-11",
    "event_type": "pathology",
    "title": "补充病理资料（合成）",
    "facts": {
      "pathology_confirmed": true,
      "pathology_record": "本地人工合成补充记录"
    }
  }
}
```

日期严格使用 `YYYY-MM-DD`；事实为非空对象，值只能为字符串、有限数字、布尔或 `null`。事件类型：`diagnosis`、`imaging`、`pathology`、`molecular_test`、`procedure`、`treatment`、`medication`、`toxicity`、`follow_up`、`progression`、`recurrence`、`observation`。

`expected_version` 过期返回 409 `CASE_VERSION_CONFLICT`。服务器生成事件 ID、来源标记和新版本，不接受客户端覆写来源。新事件不覆盖旧事件或报告；旧版本仍可查询。

### 模型配置

PUT 请求字段为 `provider`、`base_url`、`model`、`api_key`、`timeout_seconds`、`temperature`、`max_output_tokens`。Provider 当前仅允许 `openai-compatible`；默认地址 `https://api.openai.com/v1`，模型标识由使用者填写，不提供默认模型。

参数范围：超时 1–60 秒，temperature 0–2，最大输出 Token 128–8192。首次配置或更换地址必须提供密钥；同地址留空可保留该配置已有密钥；新增独立配置不复制默认或其他角色的密钥。GET 和 PUT 返回 `configured`、`has_api_key` 与非敏感参数，永不返回密钥。

模型服务需支持 Chat Completions 的严格 JSON Schema（或 DeepSeek 兼容端点所用的 `json_object` 模式）、`temperature` 和 `max_tokens`。仅接受公开 HTTPS 目的地，不跟随重定向。输出须通过角色、结构和引用校验。连接测试可能产生实际费用。自动化回归使用离线 `MockTransport`，另于 2026-11-25 归档了两次 `deepseek-flash` 小样本线上观测（共 22 次 HTTP 请求）。PR3 修复后的门控与共识指标仍待真实服务复测。

工作台和实验命令默认每次调用最多重试一次。实验命令支持 `--transport-retries 1..4`，选样绑定的 G05 v1 仍限定为 1。报告的 `model_info.attempts` 是该次有效意见的实际 HTTP 尝试数，含首次请求，须为 1 至 5 的整数。传输、结构纠错等尝试共用同一上限，结构校验最多重试一次。任一尝试缺少某项用量时，该意见对应的 token 总数为 `null`。累计统计另列已知小计。

配置经加密持久保存，重启恢复；每个已接受运行冻结启动时配置。`configuration_source` 为 `agent` / `default` / `unconfigured`，`overridden` 表示是否独立覆盖。DELETE 角色配置恢复继承；DELETE 默认配置保留独立覆盖。只要本次选中角色有缺失，创建 LLM 运行即返回 409，尚未创建运行记录。清除设置不改变正在执行的运行。

运行与报告新增 `model_configuration` 数组：`agent_id, configuration_source, provider, base_url, model, timeout_seconds, temperature, max_output_tokens`；Mock 为 `[]`，旧记录可能无此字段。密钥不进入此数组。

`GET /storage` 返回 `{backend:"mongodb",database:"mdt_lab",connected:true,status:"connected",transactions:true,schema_version:1}`。默认本机启动流程等待 `mdt-rs` 出现可写主节点。若端口已有其他类型的 MongoDB 实例，启动会报告原因并终止。外部连接由仓储校验事务能力，缺少副本集或 mongos 时报告 `MONGODB_TRANSACTIONS_REQUIRED`。服务运行中数据库连接故障返回 503。

## 数据和输出契约

| 类型 | 关键字段与语义 |
| --- | --- |
| ResearchCase | `case_id, version, case_kind, patient, timeline, provenance`；synthetic / public_research / mixed |
| ClinicalEvent | `event_id, occurred_at, event_type, facts, source, source_record_id, synthetic_extension, confidence, introduced_in_version` |
| Routing | `strategy_version, trigger_event_id, selected_agents, skipped_agents, reasons` |
| EvidenceRef | `evidence_id, event_id, fact_key, value, source_name, source_record_id, dataset_version, synthetic, quote_or_fact`；后端生成 |
| Opinion | `agent_id, decision, summary, evidence_ids, claims, missing_information, confidence, opinion_id, evidence_refs, model_info` |
| Safety | `decision, status, checks, missing_information, warnings`；状态 passed / needs_information / blocked |
| Metrics | `agent_calls, llm_calls, tool_calls, retry_count, prompt_tokens, completion_tokens, elapsed_ms`；未知用量为 null |
| Report | 冻结病例、路由、证据注册表、初始/最终意见、讨论记录、初始/未解决分歧、门控、指标与最终标签 |

证据 ID 格式为 `event_id:fact_key`。断言 `claims` 必须引用已注册 ID，事实键、值和类型必须匹配；不能把字符串 `"true"` 或数字 `1` 当作布尔 `true`。证据来自冻结上下文，未来事件不允许被引用。

运行详情、协同中心和协作图通过 `GET /api/v2/runs/{run_id}/input` 获取运行输入。服务端核对保存请求与运行状态，读取原病例版本并检查登记可见性，调用 `freeze_context` 后独立复查事件范围。返回的 `data` 是截至触发事件的病例，`unplaced_records` 为空。旧库若保存完整病例，只有与原版本相符时才可返回重建的前缀。读取不会修改原库。运行或原版本不存在返回 404，绑定、时序或保存内容核对失败返回 409 `RUN_INPUT_UNVERIFIED`。页面不回退到完整病例。历史报告仍按原件读取，独立时序审计另查 `/runs/{run_id}/temporal-audit`。

附件按病例与事件挂载，缺少版本快照，只有最新版本的全病程视图提供附件管理。请预先去除文件名、文件内容及图像中可识别个人的信息。DICOM 元数据解析跳过 0x0010 组，原文件按上传字节保存，下载时保持原样。

最终标签仍为 `READY_FOR_REVIEW`、`NEED_MORE_INFORMATION`、`DEFER_DECISION`，只表示资料审阅流程。角色置信等级不是经过校准的医学可靠性概率。

## 运行状态、事务与事件

快照状态主路径为 `queued → running → completed / incomplete / failed`；取消为 `cancel_requested → cancelled`。门控阻断不必导致工作流 failed：工作流完整执行但保留分歧时可以是 completed，报告结论仍为 DEFER。

`report_ready` 表示报告已经提交且可读取。存在部分/全部角色失败的完整流程仍可生成诊断性研究报告；取消、未进入报告保存的超时或进程中断没有报告。正常保存时，报告、`report.generated` 与终态 `run.completed` 在同一仓储事务（默认 MongoDB）中提交；终态事件 payload 的 `status` 才是最终运行状态，可能为 completed、incomplete 或 failed。

主要阶段为 `INITIALIZING`、`ROUTING`、`AGENTS_RUNNING`、`CONFLICT_CHECK`、`DISCUSSION`、`SAFETY_CHECK`、`REPORTING`。快照包含 `completed_nodes`、`running_nodes`、`pending_nodes`，前端据此绘制真实节点进度。

每条审计的公共结构：

```json
{
  "event_id": "evt_000001",
  "run_id": "run_...",
  "seq": 1,
  "timestamp": "2026-11-07T00:00:00+00:00",
  "type": "run.created",
  "stage": "QUEUED",
  "agent_id": null,
  "payload": { "case_version": 1 }
}
```

以上为结构示意，时间和 ID 由实际运行生成。`seq` 与 `event_id` 只在单次运行内唯一，跨运行关联必须同时使用 `run_id`。

主要类型：`run.created`、`run.started`、`workflow.stage_changed`、`workflow.progress`、`routing.completed`、`tool.completed`、`agent.started`、`agent.completed`、`agent.failed`、`conflict.detected`、`discussion.started`、`discussion.completed`、`safety.completed`、`report.generated`、`run.completed`、`run.failed`、`run.cancel_requested`、`run.cancelled`。

事件保存结构化意见、引用、可审查摘要和状态，不包含模型隐藏推理过程。

### SSE 与恢复

`GET /api/v2/runs/{run_id}/events?after_seq=N` 重放 `seq > N` 的已提交事件，再持续等待新事件。若请求头含 `Last-Event-ID`，取它与 after_seq 的较大值作为起点；非法或负值返回 422。

```text
id: 1
data: {"event_id":"evt_000001","run_id":"run_...","seq":1,...}

```

服务不设置自定义 `event:` 名称，浏览器使用 `EventSource.onmessage`。连接和空闲心跳采用注释行（`: connected` / `: keep-alive`），不占 seq；约 10 秒无事件发送心跳。运行终态且事件已追平时关闭连接。

前端以 REST 初始化和补拉，只推进连续事件游标，乱序或缺口进入缓冲。快照按 `last_seq` 单调合并；活动运行约 900ms 轮询快照作为补充。SSE 断线退避重连，上限 5 秒间隔，约 30 秒仍未恢复则显示手动重连。界面保留最近 500 条审计，下载保留完整已提交日志。

## 来源检查与持久化边界

允许的浏览器来源为本机 8000/5173，`testserver` 供测试。跨来源 POST、PUT、DELETE 等写操作被拒绝；Host 也限制为本机。此机制不是身份认证，不能把当前服务直接当作公网多用户服务。

默认 MongoDB 连接与数据库通过 `MDT_MONGODB_URI`、`MDT_MONGODB_DATABASE` 配置；显式 SQLite 兼容模式路径为 `outputs/research.sqlite3`。重启恢复历史，未完成任务追加 `process_interrupted` 失败记录，不自动重启模型请求。服务的线程、取消标志和模型配置不跨进程共享。

## V0.2 / CLI 兼容接口

旧页面 `/legacy`、`/cases/{case_id}`、`/runs`、`/runs/{run_id}` 和报告路由仍使用 `/api/v1`。

| 接口 | 保留行为 |
| --- | --- |
| GET `/api/v1/health`、`/cases`、`/cases/{case_id}` | 旧合成病例 SYN-001 与三角色流程 |
| GET `/api/v1/llm/status` | 旧版仍返回 enabled=false |
| POST `/api/v1/runs` | `{case_id:"SYN-001",mode:"mock",options:{scenario:"standard",max_discussion_rounds:1}}` |
| GET `/api/v1/runs`、`/runs/{run_id}` | 旧运行列表与快照 |
| POST `/api/v1/runs/{run_id}/cancel`、`/rerun` | 取消与独立新 ID 重跑 |
| GET `/api/v1/runs/{run_id}/audit`、`/audit/download`、`/report`、`/report/download` | 原增量审计与文件报告 |
| WebSocket `/api/v1/runs/{run_id}/events?after_seq=N` | 原 schema_version="1" 事件封装、重放与心跳 |

旧版 Mock 场景为 `standard`、`aligned`、`partial_failure`、`persistent_disagreement`；不能与 V0.3 场景字段混用。旧版普通响应额外带 request_id 和 timestamp，输出仍保存到 `outputs/<run_id>/`。CLI 模式、退出码与输出结构保留，`--mode llm` 仍明确失败；V0.3 模型设置不会自动启用旧版 LLM。

## 契约源码与验证

- V0.3：`src/mdt_demo/research/schemas.py`、`api.py`、`provider.py` 与 `frontend/src/research/schemas.ts`。
- V0.2：`src/mdt_demo/api_schemas.py`、`schemas.py` 与 `frontend/src/schemas.ts`。
- Fixture：`scripts/export_research_contract.py` / `scripts/export_frontend_contract.py` 调用真实临时 API 导出，测试不连接付费模型。

变更契约后重新导出对应 fixture，并运行 Python 测试、前端测试及生产构建。实际验收结果见 [验收记录](验收记录.md)。


## 外部数据导入与 Agent 群

- `GET /api/v2/datasets`：数据源目录、最大文件体积、最近50个已提交批次。
- `POST /api/v2/datasets/connect?source=synthea_csv&max_cases=10`：从内置官方地址下载并返回预检；不直接落库。
- `POST /api/v2/datasets/preview?source=...&max_cases=10`：以 `application/octet-stream` 原始请求体上传 ZIP/CSV/TSV/JSON，返回预检。
- `POST /api/v2/datasets/import/{preview_id}`：原子写入并返回批次，支持重复提交。
- `GET /api/v2/datasets/template`：下载研究 JSON 模板，须按来源和许可填写。

`source` 支持 `synthea_csv`、`tcia_nsclc_csv`、`nlst_idc_zip`、`tcga_cbioportal_tsv`、`msk_chord_zip` 和 `research_json`。前三者支持内置地址连接，后三者在网页上使用本地上传。`GET /api/v2/datasets/capabilities` 返回各类资料的处理与时序规则。`GET /api/v2/datasets/schema` 返回研究病例包的 JSON Schema。`template?source=tcga_cbioportal_tsv` 和 `template?source=msk_chord_zip` 分别提供 TSV 与 ZIP 模板。预检含 `preview_id`、`expires_at`、`batch_id`、`artifact_sha256`、`mapping_version`、病例/事件/未定位资料计数、排除项及告警。预检15分钟过期或服务重启后失效。成功批次另含 `created_at`、`imported_case_ids`、`skipped_case_ids`、`already_imported`。

病例 `case_kind` 扩展为 `synthetic | public_research | mixed`，`provenance` 保留文件指纹、映射版本与引用；事件保留 `source_record_locator`、`source_fields`、`original_timestamp`。`unplaced_records` 保存无可验证时间的相关资料，冻结运行时清空，不能进入模型上下文。证据引用携带 `artifact_sha256`、`source_record_locator`、`source_field`，前端不丢弃这些字段。

Agent 群页复用真实 `/cases`、`/runs`、`/audit` 和 `/events`，展示特定运行的版本、截止事件、参与角色、意见、审计与报告链接，不生成前端伪状态。

常见错误：`DATASET_SIZE_LIMIT` (413)，格式/契约错误 (422)，`IMPORT_PREVIEW_EXPIRED` / `IMPORT_CASE_CONFLICT` (409)，官方下载失败或不允许的跳转 (502)。失败批次不会部分写入。

## 数据集登记

以下路径以 `/api/v2/datasets/records` 为前缀。列表、统计、登记结果及详情均在响应的 `data` 字段中。Schema 直接返回 JSON Schema。

| 方法与相对路径 | 请求和结果 |
| --- | --- |
| `GET /schema` | 获取严格 Pydantic v2 元数据契约，含类型、来源、模态、文件格式、生命周期及文件大小约束。 |
| `POST` 根路径 | 请求体为一个数据集版本。首次写入返回 201，相同内容重放返回 200；响应列出 `inserted`、`existing` ID。 |
| `GET /export.json` | 下载按数据集 ID 排序的完整登记清单 `{"datasets":[...]}`，空库返回空数组。包含来源、分类和文件指纹。可用 `scripts/register_datasets.py --file datasets.json` 回录。 |
| `POST /bulk` | 提交 `{"datasets": [...]}`，每批 1–50 条。同 ID 异内容返回 409，整批回滚。 |
| `GET` 根路径 | 按 `dataset_type`、`source_nature`、`modality`、`format`、`lifecycle` 组合筛选。`q` 在 ID、名称、发行版本、描述与标签按字面子串搜索，忽略大小写，最多 120 字符。`offset` 从 0 开始，`limit` 默认为 25、上限 100。`sort` 可选 `dataset_id/name/updated_at`，`order` 为 `asc/desc`，同值按 ID 排序。返回 `items/total/offset/limit`。 |
| `GET /stats` | 接受相同筛选，返回命中记录数和五维分类计数。多值字段每个取值各计一次。 |
| `GET /{dataset_id}` | 查询该版本元数据、`revision`、创建与更新时间。缺失返回 404。 |
| `PATCH /{dataset_id}?expected_revision=1` | 提交变更字段，服务端合并后重新校验；内容有变更才递增修订号。版本过期返回 409，校验失败返回 422。 |
| `DELETE /{dataset_id}?expected_revision=1` | 成功返回 204。删除范围为该条登记元数据；病例、既有报告及导入流水各自独立保存。 |
| `GET /{dataset_id}/batches` | 返回关联批次摘要，支持 `offset/limit`。包括按已登记文件指纹找到的历史导入。 |

示例查询为 `GET /api/v2/datasets/records?source_nature=public_research&format=csv&limit=5`。开箱可运行的录入脚本、各文件字节数、来源与许可见[公开队列](../data/public_cohorts/README.md)。病例目录可用 `GET /api/v2/cases?view=index` 获取各病例最新版本的轻量索引，选中病例后再请求详情。

## 冻结盲标与配对评测

| 请求 | 响应与约束 |
| --- | --- |
| `GET /api/v2/annotations/tasks` | 当前各病例最新版本的任务队列，每项含场景、病例、版本、触发事件编号和是否已标。 |
| `GET /api/v2/annotations/material?case_id=…&version=1&trigger_event_id=…` | 返回 `scenario_id`、`events` 和 `input_sha256`。各事件只含编号、发生日期、类型、标题与事实。指纹取规范化 UTF-8 JSON 对象 `{scenario_id, events}` 的 SHA-256。 |
| `GET /api/v2/annotations/own?scenario_id=…&annotator_id=…` | 该编号已保存的单份参考。无匹配时返回 `data: null`。 |
| `PUT /api/v2/annotations/{scenario_id}` | 保存流程标签、必要专科、缺失字段、依据及 `evidence_ids`。可提交材料指纹，服务器为新记录写入校验后的指纹。引用范围为可见材料中的 `事件ID:事实键`。 |
| `DELETE /api/v2/annotations/{scenario_id}?annotator_id=…` | 按所给编号校验参考归属后删除。 |
| `GET /api/v2/annotations` | 本地评估者导出包含历史版本的全部参考。标注页只请求任务队列、当前材料和本人的记录。 |
| `POST /api/v2/experiments/evaluate` | 请求可含 `case_ids`、`case_versions`、`trigger_scope`（`all` 或 `latest`）。版本表与选集逐一对应，指定版本后可以复算历史截点。仅指定编号时读取所选病例最新版，两个字段均省略时读取全库。 |

材料截取沿用事件日期和同日事件编号的排序。材料投影去除全程摘要、未定位资料、已知系统结论字段及内置病例的作者提示。导入者自定义的标题和临床事实仍需在建立盲标队列时核查。标注人编号服务于本地单参考归属，系统保留评估者的全量导出接口。

评分与保存共用校验。材料指纹冲突返回 `409 ANNOTATION_INPUT_MISMATCH`，引用超出可见范围返回 `422 ANNOTATION_EVIDENCE_OUT_OF_SCOPE`，跨编号覆盖已有参考返回 `409 ANNOTATION_REVIEWER_CONFLICT`。无指纹的历史参考可继续评分，CLI 的统计摘要会单列有材料指纹的参考数。

评测协议 `mdt-library-eval-v3` 的 Mock 矩阵含八种方法和五项对比。配对 LLM 归档含七种方法，缺少 A2 时语义补齐对比标为 `not_applicable`。归档有可用首轮候选且开启证据消融时，另列 B3/A5。各对比提供 `metric_numerator`、`metric_denominator`、可评截点数及病例族数。分母为零时 `point_estimate` 为 `null`，少于两个可评病例族时区间上下界为 `null`。`mcnemar_status` 取 `ok`、`no_annotations`、`repeated_family` 或 `not_applicable`。

运行失败或零份有效意见时，评分表的门控前后决定留空，混淆矩阵和误差表记为 `NO_OUTPUT`。有有效决定的部分完成读数保留，并计入执行失败率。错误放行与过度暂缓分别用 `false_pass_denominator`、`over_deferral_denominator` 表示有相应参考类别的计划数。加 `evaluable_` 前缀的分母和比率只计有输出的读数。带参考标注时还返回 `macro_f1`、`confusion_matrix`、`missing_field_f1` 及逐例归因 `error_analysis` 和 `error_analysis_csv`。

`paired_statistics` 的 `paired_scenarios` 统计两种方法均有记录的截点，包含执行失败。B3/B2 的门控拦截比例以 B2 拟放行数为分母。离线评分指定 `--pilot-plan` 时，统计摘要另有按参考类别和完整配对计算的 `reference_analysis`。详见 [G05 先导复核](G05先导复核.md#从原件复算共识和配对差)。

## 多人盲标仲裁与独立时间边界审计

| 请求 | 响应与约束 |
| --- | --- |
| `GET /api/v2/review-panel/tasks?annotator_id=…` | 返回各截点提交人数、`own_submitted` 与 `adjudicated` 状态，不暴露同行标注内容。 |
| `GET /api/v2/review-panel/own?scenario_id=…&annotator_id=…` | 仅返回当前标注人本人在该截点的独立初标；无记录返回 `data: null`。 |
| `PUT / DELETE /api/v2/review-panel/submissions/{scenario_id}` | 按 `annotator_id` 保存或撤回，删除时编号放查询参数。同截点的初标及仲裁共用材料指纹和协议。新增、变更或撤回初标会撤销当前裁决。 |
| `GET /api/v2/review-panel/agreement` | 按初标统计一致性。争议队列比较流程标签、专科、缺项、证据及冲突，逐项返回 `disagreement_types` 和 `submissions_sha256`。 |
| `GET /api/v2/review-panel/adjudications` | 返回全部当前有效的人工裁决，排除已失效及无法核验初标绑定的历史记录。 |
| `PUT / DELETE /api/v2/review-panel/adjudications/{scenario_id}` | 至少两份初标存在分歧时才可裁决。仲裁人不得参与该截点初标，须填写理由。提交 `submissions_sha256` 可检查草稿是否过期，初标变化时返回 `409 REVIEW_SUBMISSIONS_CHANGED`。 |
| `GET /api/v2/review-panel/export/annotations.jsonl` | 下载全库当前初标，每行含 `panel_format_version=2`。同一截点可有多行。 |
| `GET /api/v2/review-panel/export/adjudication.jsonl` | 仅导出有效的人工裁决，不含多人一致项。五截点开发校准的完整参考见 [G03 工作台复核](G03工作台盲标复核.md)。 |
| `GET /api/v2/runs/{run_id}/temporal-audit` | 按运行创建时保存的请求选择原病例版本和截点，独立核查快照时间线、`unplaced_records`、证据注册表、意见引用、同日顺序及研究问题未来日期。ACRIN 6668 报告另查登记时点和患者字段。 |

工作台冲突字段 `expected_conflicts` 省略表示未评估，显式 `[]` 表示已确认无冲突。冲突项有分歧时，仲裁省略该字段返回 `422 CONFLICT_REVIEW_REQUIRED`。双方已明确且一致时，裁决其他分歧可沿用原冲突判断。初标摘要包含理由，排除创建和更新时间，列表重排不改变绑定。旧客户端未提交摘要时，服务端只能绑定保存时的初标。

修订已明确评估冲突的初标时，必须再次提交 `expected_conflicts`。修订人工裁决时，如果省略该字段会丢失或改变原裁决的冲突判断，也返回 `422 CONFLICT_REVIEW_REQUIRED`。变更已有裁决的证据集合须提交当前 `submissions_sha256`，缺失时返回 `409 REVIEW_BINDING_REQUIRED`。相同证据的重排无需重新绑定。

启动时若多人原件无法读取、初标结构异常，或同一截点混用材料指纹或协议，多人记录访问和 `merged` 评分返回 `503 REVIEW_PANEL_UNAVAILABLE`。服务保留原件，显式 `single_only` 可用。核对并恢复原件后重启服务。单独一份裁决的绑定失效时，该裁决退出当前列表，其余有效初标仍可复核。

评测默认使用 `merged`。已进入多人流程的截点只采用有效人工裁决或至少两人的一致记录。单份、全撤回和争议未决时均排除，其他截点仍可采用单人参考。显式传 `reference_source=single_only` 可单独复算原单人参考。

一致性响应中的 `rater_pair_agreement` 按固定双人组合返回三分类和逐专科 κ。每个共同标注截点在该组合的混淆矩阵中计一次，行和列依次对应 `annotators` 中的两位标注人。κ 的预期一致率取两位标注人各自类别比例乘积之和。当全队列涉及多个双人组合时，顶层保留按配对次数计算的原始一致率，顶层 `expected_agreement` 和 `cohens_kappa` 为 `null`。固定组合预期一致率等于 1 时，其 κ 也为 `null`。

### 工作台报告重审

重审仅返回本次检查结果，不改写报告、运行日志、历史批次或冻结清单。报告上的运行编号、病例编号、版本或触发事件与已存请求不符时，`run_request_binding` 失败。即使报告改写了截点，返回的 `trigger_event_id`、`cutoff_date` 和可见事件计数仍以原请求为准。

识别到 ACRIN 6668 来源声明后，`audit_version` 增加 `+acrin-registration-v1` 后缀。检查项 `acrin_registration_snapshot` 要求原病例中能定位唯一可靠的 A0 登记，登记同时位于独立重建的白名单和 `freeze_context` 截点内，且报告 `case_snapshot.patient` 与原病例版本逐字段、逐类型一致。登记当天按事件编号排序，排在登记前的截点仍不可见登记。同日多事件另保留 `same_day_ordering_notice` 提示。

以上任一检查失败时，`passed` 为 `false`。每个失败的附加检查在 `leaked_items` 中增加一项，`leaked_count` 等于该数组长度，原有检查和提示保留。该计数包括来源无法核实和快照不一致等情况。它不能证明模型曾收到相关资料，也不能用于统计发生过多少次网络传输。已归档的批次沿用各自的审计版本，复核方法见[资料时点与历史输入](G02资料时点核验.md)。

## 当前有效事实选择与信息可用时间后续契约说明

### 1. 冲突检测与共识指标同源口径

- **同源有效事实选择**：`engine.detect_conflicts` 与 `GET /api/v2/runs/{run_id}/consensus-metrics`（`consensus_metrics.compute_run_consensus_metrics`）共用 `engine.current_fact_records` / `current_fact_evidence_ids` / `select_current_claims` / `select_current_evidence_ids`。对于同一字段在历史截点前被后续日期更新或被同日显式 `supersedes_event_id` 替代的旧记录，允许意见继续在 `evidence_ids` 与 `claims` 中保留溯源，但不再作为“当前状态分歧”触发 `structured_fact_difference`，也不计入主共识一致率分母。
- **真实同日矛盾与零可比较项语义**：若同一字段在最新日期存在多条相反记录且缺少有效的无环 `supersedes_event_id` 顺序，门控继续保留 `source_fact_conflict` / `structured_fact_difference` 并拦截为 `DEFER_DECISION`（`safety_veto_applied=true`、`consensus_score=0.0`）。当有效最终意见少于 2 份、或跨专科不存在共享当前有效字段/可比较引用对时，对应一致率或 Jaccard 指标返回 `null`（前端显示为“不适用”），绝不填充 `0` 或 `1`。
- **历史全轨迹口径与已归档报告兼容性**：若需回顾意见中全部引用（含已替代的历史演变记录）的一致性，响应单独提供 `historical_trajectory_evidence_jaccard_mean`、`historical_trajectory_evidence_pair_count`、`historical_trajectory_claim_agreement_rate`、`historical_trajectory_comparable_claim_pairs`、`historical_trajectory_matched_claim_pairs` 与 `fact_selection_scope="current_effective"`。所有新字段在前端契约中保持向后兼容，已落盘的历史报告（含早期省略 `model_configuration` / `unplaced_records` 或保留旧误报 `DEFER_DECISION` 的归档报告）保持只读不改写，并可继续读取和计算当前口径共识指标。

### 2. 信息可用时间的后续契约（`occurred_at` vs `available_at`）

- **当前日粒度边界**：当前 `ClinicalEvent` 仅强制日期字段 `occurred_at`（`YYYY-MM-DD`），`original_timestamp` 与 `time_note` 仅作可选溯源附注。当同日存在多条记录且未声明 `supersedes_event_id` 时，运行截断按 `(occurred_at, event_id)` 确定技术回放序列，同时 `temporal_audit` 通过 `same_day_ordering_notice` 明确提示“同日次序未知，请人工复核临床先后关系”。无可用时间记录继续隔离在 `unplaced_records`，禁止进入模型提示与快照。
- **后续向后兼容演进方向**：为防止“检查/采样虽发生在截点前（`occurred_at <= cutoff`），但结果签发或入库晚于决策时刻”的隐性时间泄漏，后续契约拟在 `ClinicalEvent` 上引入可选的 `available_at` 字段（支持 ISO-8601 日期或带时区时间戳），并在决策截点上定义 `decision_time`：
  1. 若事件提供 `available_at`，则历史截点可见性须同时满足信息在决策时刻前已可用（`available_at <= decision_time`），而非仅看 `occurred_at`；
  2. 若缺失 `available_at`（旧版数据与日粒度公开临床表），向后兼容沿用 `occurred_at <= cutoff` 与 `(occurred_at, event_id)` 排序，并继续保留同日多事件的“同日次序未知”提示；
  3. 实际签发时间晚于 `decision_time` 的报告（如检查当日做完但数日后才签发判读）应在后续版本进入截点后屏蔽列表，并由独立时序审计器核验。
