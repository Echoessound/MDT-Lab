---
name: echo-parallel-review
description: >-
  Orchestrates a three-way parallel review (code & contract, temporal & clinical safety,
  thesis statistical rigor) followed by consensus synthesis, modeled on Echo-WorkStation.
  Use when the user asks to review changes, run a multi-agent code/thesis audit, or verify
  readiness before merging or running formal experiments.
---

# Echo-Style Parallel MDT Review Workflow

This skill reproduces the Echo-WorkStation parallel review topology inside Antigravity using `run_workflow`: three independent specialist reviewers run concurrently, and a synthesizer merges their findings into a single gated decision (`READY_FOR_REVIEW`, `NEED_MORE_INFORMATION`, or `DEFER_DECISION`).

## Steps

1. Read [parallel_mdt_review.py](./scripts/parallel_mdt_review.py) if any target scope or parameters need adjustment.
2. Execute the workflow with `run_workflow`:
   - `ScriptPath`: `/Users/echo/真正的代码库/毕业论文/.agents/skills/echo-parallel-review/scripts/parallel_mdt_review.py`
   - `Args`: `{"target": "mdt-demo", "focus": "<what changed or what to audit>"}`
   - `Description`: `"Three-way parallel Echo-style MDT review and synthesis"`
3. Wait for the background workflow notification, then report the synthesized `verdict`, `blocking_issues`, and `report_markdown` to the user.
4. Before claiming tests pass, verify by running:
   - `cd mdt-demo && .venv/bin/python -m pytest -q`
   - `npm --prefix mdt-demo/frontend run check`
