# Latest Codex Handoff

- **Finished At**: `2026-12-16T06:19:49+08:00`
- **Work Package**: `WP-3` (Attempt `1`)
- **Codex Exit Code**: `0`
- **Codex Reported Status**: `completed`
- **Codex Reported Tests Passed**: `True`

## Codex Summary

已实现配对归档合并与条件校验、可选九文件论文复现包、按截点确定的交错执行顺序、规则提示消融和五角色模型配置。保留默认四文件导出。复现包已通过逐文件重放及发布中断回滚测试。完整后端测试在临时 MongoDB 副本集上通过 419 项。前端检查 34 项通过，构建成功。ACRIN 的 43 个开发病例族、549 个截点和 4,392 条结果逐字节复现。16 份 SHA256SUMS 共 85 个文件校验通过。

## Codex Listed Changed Files

- `scripts/build_repro_pack.py`
- `scripts/run_llm_benchmark.py`
- `src/mdt_demo/research/archived_scoring.py`
- `src/mdt_demo/research/llm_benchmark.py`
- `src/mdt_demo/research/llm_checkpoint.py`
- `src/mdt_demo/research/provider.py`
- `src/mdt_demo/research/archived_pack.py`
- `src/mdt_demo/research/role_models.py`
- `tests/test_batch_archive_merge.py`
- `tests/test_batch_experiment_controls.py`
- `tests/test_batch_repro_extensions.py`
- `tests/test_batch_role_config.py`

## Codex Open Issues

- 两份 ACRIN 历史开发归档共 5 个截点，独立参考待评阅。空参考被拒绝。九文件与 A5 验证使用离线测试材料。
- 历史批次有 109 次 HTTP 尝试和 36 次重试，仅 77 次有用量回执。已知输入 343,784 token、输出 47,519 token，完整总量未知。

## Codex Notes for Architect

WP-3 变更已留在 feat/unified-dev，供 Antigravity 评审。新模块 archived_pack.py 和 role_models.py 分别封装复现包写入与角色调度。请求预算按角色实际重试上限计算。WP-4 需使用 pilot_v1 与 calibration_v1 下实际存在的 llm_paired_results.json，按病例族报告精度，保留旧批未确认用量和失败记录。

## Live Git Status (`git status --short`)

```text
 M docs/autopilot/BOARD.json
 M docs/autopilot/BOARD.md
 M docs/autopilot/HISTORY.jsonl
 M scripts/build_repro_pack.py
 M scripts/run_llm_benchmark.py
 M src/mdt_demo/research/archived_scoring.py
 M src/mdt_demo/research/llm_benchmark.py
 M src/mdt_demo/research/llm_checkpoint.py
 M src/mdt_demo/research/provider.py
?? src/mdt_demo/research/archived_pack.py
?? src/mdt_demo/research/role_models.py
?? tests/test_batch_archive_merge.py
?? tests/test_batch_experiment_controls.py
?? tests/test_batch_repro_extensions.py
?? tests/test_batch_role_config.py
```

## Live Diff Stat (`git diff --stat`)

```text
docs/autopilot/BOARD.json                 |  10 +-
 docs/autopilot/BOARD.md                   |   6 +-
 docs/autopilot/HISTORY.jsonl              |   1 +
 scripts/build_repro_pack.py               |  12 +-
 scripts/run_llm_benchmark.py              | 124 ++++++++----
 src/mdt_demo/research/archived_scoring.py | 307 ++++++++++++++++++++++++------
 src/mdt_demo/research/llm_benchmark.py    | 174 ++++++++++++-----
 src/mdt_demo/research/llm_checkpoint.py   |  17 +-
 src/mdt_demo/research/provider.py         |  39 ++--
 9 files changed, 500 insertions(+), 190 deletions(-)
```

## Post-Codex Offline Pytest Check

- **Exit Code**: `0`
```text
........................................................................ [ 17%]
.............................................................s.s.s.s.s.. [ 34%]
........................................................................ [ 51%]
.................................ssssssssssss........................... [ 68%]
........................................................................ [ 86%]
..........................................................               [100%]
=============================== warnings summary ===============================
.venv/lib/python3.11/site-packages/fastapi/testclient.py:1
  /Users/echo/真正的代码库/毕业论文/mdt-demo/.venv/lib/python3.11/site-packages/fastapi/testclient.py:1: StarletteDeprecationWarning: Using `httpx` with `starlette.testclient` is deprecated; install `httpx2` instead.
    from starlette.testclient import TestClient as TestClient  # noqa

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
401 passed, 17 skipped, 1 deselected, 1 warning in 23.61s
```
