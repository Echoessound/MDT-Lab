# MDT-Lab 毕业论文工作区开发与安全规范

## 仓库与分支基线
- 主开发工作树：`/Users/echo/真正的代码库/毕业论文/mdt-demo`，统一开发分支为 `feat/unified-dev`。
- `mdt-codex` 与 `mdt-gemini` 为历史参照工作树；运行后端测试与脚本务必进入 `mdt-demo/` 执行：
  - 后端测试：`cd mdt-demo && .venv/bin/python -m pytest -q`
  - 前端校验：`npm --prefix mdt-demo/frontend run check && npm --prefix mdt-demo/frontend run build`

## 不可妥协的学术与安全红线
1. **历史截点防泄漏**：所有纵向推理、规则推导与自定义工作流节点上下文必须经 `mdt_demo.research.engine.freeze_context(case, trigger_event_id)` 截断；严禁将截点之后事件或 `unplaced_records` 注入模型 Prompt 或运行报告快照。
2. **禁止伪造医学指标**：严禁通过哈希、随机数或文件名猜测生成病灶径线、HU 值、SUVmax 或影像切片；DICOM 解析必须强制跳过/剥离 `0x0010` 患者身份隐私标签。
3. **可溯源规则归一化**：公开队列完备性推导统一维护在 `src/mdt_demo/research/canonical_rules.py`，每条派生布尔值必须附带 `source_event_id`、`source_evidence_id` 与 `rule_id`，不得仅凭检查/登记行存在性推断报告齐备。
4. **前端 UI 与 CSS Grid 门禁**：修改 `mdt-demo/frontend/src/` 时严禁使用 `transition: all`、`ease-in`、`width/height/grid-template-columns` 过渡、旧版墨绿色色值及非 `--*` 行内布局样式（提交前必过 `check-ui-standards.mjs`）。
5. **模型凭据与运行预算**：绝不将真实 API Key 写入代码、日志或实验清单；本地/离线验证优先使用 `mock` 模式与 `MockTransport`。

## 并行评审与数据队列自定义技能
- 当需要执行对标 `Echo-WorkStation` 的三路并行评审（代码与契约、时序与临床安全、论文统计严谨性）+ 汇总裁决时，激活技能 `.agents/skills/echo-parallel-review/SKILL.md` 并通过 `run_workflow` 运行 `scripts/parallel_mdt_review.py`。
- 当需要导入、核验或冻结公开 NSCLC 队列（`MSK-CHORD`、`ACRIN 6668`、`NLST`、`TCGA`、`TCIA`、`GENIE BPC`）时，激活技能 `.agents/skills/mdt-cohort-pipeline/SKILL.md`。
