"""A synthetic frozen cohort travels from the draw CLI to the paired runner."""

import json
import socket
import sys

import pytest

from mdt_demo.research.cohort_freeze import manifest_files, prepare_cohort, publish_cohort
from mdt_demo.research.cohort_split import scenario_manifest_lines
from mdt_demo.research.experiments import digest
from mdt_demo.research.seeds import seed_cases
from scripts import prepare_acrin_pilot as pilot, run_llm_benchmark as benchmark
from test_review_replay import _sha, _tree


@pytest.fixture
def pilot_release(tmp_path, monkeypatch, capsys, request):
    """Draw from synthetic families only. Use real quota sizes in the six-cell integration case."""
    mode = getattr(request, "param", "uniform")
    large = mode == "six-cells"
    size, n = (28, 40) if large else (8, 12)
    if large:
        mode = "equal-family"
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("unexpected network access"))
    base = seed_cases()[0].model_dump(mode="json")
    event = base["timeline"][0]
    events = (("observation", "observation", "treatment", "imaging", "treatment", *("follow_up",) * 4)
              if large else (*pilot.coverage.TRIGGERS, "follow_up"))
    base["timeline"] = [
        {**event, "event_id": f"SYN_EVT_{i}", "occurred_at": f"2026-01-{i:02}",
         "event_type": kind, "title": "合成事件", "facts": {"offset_days": i}}
        for i, kind in enumerate(events, 1)
    ]
    source = tmp_path / "private-source.json"
    source.write_text(json.dumps({"cases": [{**base, "case_id": f"private-family-{i}"} for i in range(n)]}))
    cases, manifest, rows = prepare_cohort(
        [("research_json", source, n)], trigger_scope="all", dev_ratio=(n - 2) / n, seed=2026,
    )
    cohort = tmp_path / "private-frozen"
    publish_cohort(cohort, manifest_files(manifest, rows))
    # Include held-out rows in the whole-family scope, but never in the draw.
    excluded = manifest["split"]["dev_families"][0]
    in_scope = [row for row in rows if row["case_family_id"] != excluded]
    scope = tmp_path / "private-scope.jsonl"
    scope.write_text("".join(scenario_manifest_lines(in_scope)))
    dev = [row for row in in_scope if row["split"] == "dev"]
    assert (len(rows), len(in_scope), len(dev)) == tuple(k * len(events) for k in (n, n - 1, n - 3))
    if large:
        # Only three families can supply a short treatment cutoff. No actual cohort records are used.
        short = set(manifest["split"]["dev_families"][1:4])
        dev = [row for row in dev if row["visible_event_count"] != 3 or row["case_family_id"] in short]
    audit = {
        "dataset_sha256": _sha(cohort / "dataset_manifest.json"),
        "parent_scenarios_sha256": manifest["scenario_manifest_sha256"],
        "scope_sha256": _sha(scope), "calibration_sha256": digest([]), "sources": {"zip_sha256": {}},
        "cutoffs": {"capacity": {"visible_without_notice": {
            "exclude_reversed_families": pilot.sources.packets._capacity(dev),
        }}},
    }
    seed = tmp_path / "private-seed"
    seed.write_text("a3" * 32)
    directory = tmp_path / "private-release"
    with monkeypatch.context() as draw:
        if not large:
            draw.setattr(pilot.coverage, "SIZES", (8,))
        draw.setattr(pilot.sources, "_verified_candidates", lambda raw_dir: (audit, dev, cases))

        def invoke(stage, *args):
            draw.setattr(sys, "argv", ["pilot", stage, "--families", str(size), "--assignment", mode, *map(str, args)])
            assert pilot.main() == 0
            out, err = capsys.readouterr()
            assert not err
            return json.loads(out)

        plan = invoke("plan", "--seed-sha256", _sha(seed))
        options = ["--seed-file", seed, "--expected-design-sha256", plan["design_sha256"], "--directory", directory]
        built = invoke("build", *options)
        invoke("verify", *options, "--expected-selection-sha256", built["selection_sha256"])

    selection = directory / "selection.json"
    release = json.loads(selection.read_bytes())
    args = ["--mode", "paired", "--frozen-cohort", str(cohort), "--cohort-input", str(source),
            "--split-filter", "dev", "--scope-manifest", str(scope), "--selection", str(selection),
            "--expected-selection-sha256", built["selection_sha256"]]
    if large:
        roles = tmp_path / "roles.json"
        roles.write_text(json.dumps({"pathology": {"model": "fixture-pathology"}}))
        args.extend(["--interleave", "--interleave-seed", "17", "--role-config", str(roles)])
    return {
        "args": args, "source": source, "cohort": cohort, "scope": scope, "directory": directory,
        "selection": selection, "selection_sha256": built["selection_sha256"], "ids": release["scenario_ids"],
        "design_sha256": plan["design_sha256"], "request_bounds": plan["design"]["request_bounds"],
        "selected_scenario_manifest_sha256": release["selected_scenario_manifest_sha256"],
    }


@pytest.fixture
def check_selection(pilot_release, tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("selection preflight accessed credentials, DNS, provider or checkpoint")

    class NoEnvironment:
        environ = property(forbidden)

    monkeypatch.setattr(benchmark, "os", NoEnvironment())
    for name in ("dotenv_values", "load_role_configs", "public_dns_routing", "RunLLM", "open_checkpoint"):
        monkeypatch.setattr(benchmark, name, forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)

    def invoke(args=None, *, limit=5, code=0):
        argv = ["benchmark", *(pilot_release["args"] if args is None else args), "--check-selection"]
        if limit is not None:
            argv.extend(["--max-requests", str(limit)])
        monkeypatch.setattr(sys, "argv", argv)
        before = _tree(tmp_path)
        if code:
            with pytest.raises(SystemExit) as exc:
                benchmark.main()
            assert exc.value.code == code
        else:
            assert benchmark.main() == 0
        out, err = capsys.readouterr()
        assert _tree(tmp_path) == before
        assert all(token not in out + err for token in (
            str(tmp_path), "private-", "SYN_EVT_", "合成事件", "a3" * 32, "Traceback",
        ))
        if code:
            assert not out and err
            return
        assert not err
        return json.loads(out)
    return invoke


@pytest.mark.parametrize("pilot_release", ["uniform", "equal-family"], indirect=True)
def test_machine_can_preflight_with_only_the_detached_selection(pilot_release, check_selection, tmp_path):
    release = pilot_release
    # Keep the seed, review materials and packets on the organizer side.
    detached = tmp_path / "private-compute"
    detached.mkdir()
    selection = detached / "selection.json"
    selection.write_bytes(release["selection"].read_bytes())
    args = release["args"].copy()
    args[args.index("--selection") + 1] = str(selection)
    result = check_selection(args)
    assert result["scenario_count"] == result["family_count"] == 8
    assert result["request_limit"] == 5
    assert result["provider_requests_sent"] == result["test_scenarios_evaluated"] == 0
    for key in ("design_sha256", "selection_sha256", "selected_scenario_manifest_sha256", "request_bounds"):
        assert result[key] == release[key]
    assert result["request_bounds"]["planned_trajectories"] == 48
    assert result["request_bounds"]["routed_request_bound"] == 328
    assert result["request_bounds"]["default_request_limit"] == 528
    assert result["covers_routed_bound"] is False
    assert sum(result["by_history"].values()) == 8
    assert all(sum(q.values()) == 2 for q in result["by_trigger"].values())
    for limit in (0, 327, 328, 528):
        arg_list = [*args, "--output-dir", str(tmp_path / "private-must-not-exist")]
        report = check_selection(arg_list, limit=limit)
        assert report["request_limit"] == limit
        assert report["covers_routed_bound"] is (limit >= 328)


@pytest.mark.parametrize("missing", ["--selection", "--scope-manifest", "--expected-selection-sha256",
                                     "--cohort-input", "--frozen-cohort", "--split-filter"])
def test_preflight_requires_all_selection_inputs(pilot_release, check_selection, missing):
    args = pilot_release["args"].copy()
    pos = args.index(missing)
    del args[pos:pos + 2]
    check_selection(args, code=2)


@pytest.mark.parametrize("limit", [None, -1, 529])
def test_selection_requires_an_explicit_limit_within_design(pilot_release, check_selection, limit):
    check_selection(limit=limit, code=2)


def test_independent_preflight_commitment_catches_changed_limit(pilot_release, check_selection):
    preview = check_selection(limit=400)
    args = [*pilot_release["args"], "--expected-run-binding-sha256", preview["run_binding_sha256"].upper()]
    assert check_selection(args, limit=400) == preview
    check_selection(args, limit=401, code=2)
    check_selection(args, limit=399, code=2)
    check_selection(["--mode", "paired", *args[-2:]], limit=400, code=2)


@pytest.mark.parametrize("option,value", [
    ("--mode", "smoke"), ("--split-filter", "test"), ("--scenario-id", "private-other"),
    ("--transport-retries", "2"), ("--repeat-index", "2"), ("--expected-selection-sha256", "0" * 64),
])
def test_preflight_rejects_manual_overrides_and_wrong_commitment(pilot_release, check_selection, option, value):
    args = pilot_release["args"].copy()
    if option in args:
        args[args.index(option) + 1] = value
    else:
        args.extend([option, value])
    check_selection(args, code=2)


@pytest.mark.parametrize("fault", ["missing", "changed", "invalid", "wrong_scope", "partial_scope", "source"])
def test_preflight_rejects_drift_before_loading_configuration(pilot_release, check_selection, fault):
    selection = pilot_release["selection"]
    scope = pilot_release["scope"]
    args = pilot_release["args"].copy()
    if fault == "missing":
        selection.unlink()
    elif fault == "changed":
        selection.write_bytes(selection.read_bytes() + b"\n")
    elif fault == "invalid":
        selection.write_text('{"private-invalid":')
        args[args.index("--expected-selection-sha256") + 1] = _sha(selection)
    elif fault == "wrong_scope":
        scope.write_bytes((pilot_release["cohort"] / "scenario_manifest.jsonl").read_bytes())
    elif fault == "partial_scope":
        scope.write_bytes(scope.read_bytes().split(b"\n", 1)[1])
    else:
        source = pilot_release["source"]
        source.write_bytes(source.read_bytes() + b"\n")
    check_selection(args, code=2)


@pytest.mark.parametrize("fault", [
    "per_trigger", "by_trigger", "by_history", "transport_retries", "repeats", "planned_trajectories",
    "default_request_limit", "routed_request_bound", "extra",
])
def test_preflight_recomputes_quotas_and_bounds_even_after_resigning(pilot_release, check_selection, fault):
    path = pilot_release["selection"]
    value = json.loads(path.read_bytes())
    design = value["design"]
    if fault in ("per_trigger", "transport_retries", "repeats"):
        design[fault] = True
    elif fault == "by_trigger":
        cells = design["coverage_with_reserve"]["by_trigger"]["observation"]
        cells["1-3"] -= 1
        cells["4-8"] += 1
    elif fault == "by_history":
        design["coverage_with_reserve"]["by_history"]["9+"] += 1
    elif fault == "extra":
        design["request_bounds"]["private-extra"] = "private-value"
    else:
        design["request_bounds"][fault] += 1
    value["design_sha256"] = digest(design)
    path.write_text(json.dumps(value))
    args = pilot_release["args"].copy()
    args[args.index("--expected-selection-sha256") + 1] = _sha(path)
    check_selection(args, code=2)


def test_roles_cannot_override_registered_retries(pilot_release, check_selection, tmp_path):
    roles = tmp_path / "private-roles.json"
    args = [*pilot_release["args"], "--role-config", str(roles), "--public-dns",
            "--env-file", str(tmp_path / "private-unavailable")]
    for retries in (1, 2, True, 1.0, "1", None):
        roles.write_text(json.dumps({"surgery": {"transport_retries": retries}}))
        check_selection(args, code=0 if type(retries) is int and retries == 1 else 2)
    roles.write_text('{"surgery":{"transport_retries":2,"transport_retries":1}}')
    check_selection(args, code=2)


def test_preflight_indicates_protected_paths_and_never_opens_checkpoints(pilot_release, check_selection):
    for name in ("directory", "cohort"):
        check_selection([*pilot_release["args"], "--output-dir", str(pilot_release[name] / "nested")], code=2)
    check_selection([*pilot_release["args"], "--resume"], code=2)


def test_execution_rejects_wrong_scope_before_credentials_and_dns(pilot_release, tmp_path, monkeypatch, capsys):
    target = tmp_path / "private-output"
    args = [*pilot_release["args"], "--output-dir", str(target), "--max-requests", "100", "--public-dns",
            "--env-file", str(tmp_path / "private-dotenv")]
    args[args.index("--scope-manifest") + 1] = str(pilot_release["source"])
    monkeypatch.setattr(sys, "argv", ["benchmark", *args])
    monkeypatch.setattr(benchmark, "public_dns_routing", lambda *a: pytest.fail("DNS reached"))
    monkeypatch.setattr(benchmark, "RunLLM", lambda *a, **kw: pytest.fail("provider reached"))
    with pytest.raises(SystemExit) as exc:
        benchmark.main()
    out, err = capsys.readouterr()
    assert exc.value.code == 2 and not out and "开发选样核对失败" in err and "private-" not in err
    assert not target.exists()
