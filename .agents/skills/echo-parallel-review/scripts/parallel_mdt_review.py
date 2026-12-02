"""Three-way parallel specialist review + synthesis workflow modeled on Echo-WorkStation."""

TARGET = args.get("target", "mdt-demo")
FOCUS = args.get("focus", "Recent code, dataset rules, and orchestration changes")

REVIEW_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "reviewer": {"type": "string"},
        "status": {"type": "string", "enum": ["PASS", "WARN", "BLOCK"]},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["P0", "P1", "P2"]},
                    "location": {"type": "string"},
                    "issue": {"type": "string"},
                    "recommendation": {"type": "string"},
                },
                "required": ["severity", "location", "issue", "recommendation"],
            },
        },
        "summary": {"type": "string"},
    },
    "required": ["reviewer", "status", "findings", "summary"],
}

SYNTHESIS_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["READY_FOR_REVIEW", "NEED_MORE_INFORMATION", "DEFER_DECISION"],
        },
        "blocking_issues": {"type": "array", "items": {"type": "string"}},
        "recommendations": {"type": "array", "items": {"type": "string"}},
        "report_markdown": {"type": "string"},
    },
    "required": ["verdict", "blocking_issues", "recommendations", "report_markdown"],
}

SPECS = [
    (
        "Code & Contract Reviewer",
        f"Review `{TARGET}` for API/Zod contract consistency, duplicated logic, error handling, "
        f"and UI guardrail compliance (`frontend/scripts/check-ui-standards.mjs`). Focus: {FOCUS}. "
        "Inspect only relevant files with grep/read_file; do not modify files.",
    ),
    (
        "Temporal & Clinical Safety Auditor",
        f"Audit `{TARGET}` for historical cutoff leakage (`freeze_context`), strict `unplaced_records` "
        f"isolation, DICOM 0x0010 PII stripping, and evidence citation verification. Focus: {FOCUS}. "
        "Verify no future facts or unplaced columns can enter prompts or snapshots. Read-only inspection.",
    ),
    (
        "Thesis & Statistical Rigor Reviewer",
        f"Review `{TARGET}` for experimental protocol rigor: `case_family_id` clustering, paired "
        f"denominators (`B0-B3`, `A1-A4`), traceable canonical rules (`canonical_rules.py`), and honest "
        f"limitations/boundaries. Focus: {FOCUS}. Read-only inspection.",
    ),
]

phase("Parallel Specialist Review")
reviews = await parallel(
    SPECS,
    lambda spec: agent(
        spec[1],
        schema=REVIEW_ITEM_SCHEMA,
        role=spec[0],
        model="flash",
    ),
)

for item in reviews:
    log(f"[{item['reviewer']}] status={item['status']} findings={len(item['findings'])}")

phase("Consensus Synthesis")
synthesis = await agent(
    "Synthesize the three parallel specialist reviews into one gated MDT review verdict.\n"
    "Rules: any BLOCK or P0 finding must yield DEFER_DECISION; WARN without P0 yields "
    "NEED_MORE_INFORMATION; all PASS yields READY_FOR_REVIEW.\n\n"
    f"Reviews JSON:\n{reviews}",
    schema=SYNTHESIS_SCHEMA,
    role="Review Summary Synthesizer",
)

log(f"Synthesis verdict: {synthesis['verdict']} (blocking={len(synthesis['blocking_issues'])})")
synthesis
