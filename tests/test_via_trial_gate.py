import copy
import json
from pathlib import Path
import subprocess
import sys

import pytest

import cec_via_trial_gate as gate


@pytest.fixture
def trial(tmp_path):
    before_board = tmp_path / "baseline.kicad_pcb"
    after_board = tmp_path / "candidate.kicad_pcb"
    before_board.write_bytes(b"baseline native board")
    after_board.write_bytes(b"candidate native board")
    case = {"case_id": "loaded", "current": {"demand_A": 2, "capacity_A": 4},
            "thermal": {"peak_C": 60},
            "route": {"unconnected": 0, "drc_errors": 0, "length_mm": 20,
                      "unconnected_ids": [], "drc_error_ids": []},
            "guardrails": {"clearance": 0.3, "loss": 1}}
    before = {"schema": "cec.via_trial_evidence.v1", "board_id": "arbitrary",
              "board_sha256": gate._digest(before_board), "units": dict(gate.UNITS),
              "conditions": {"ambient_C": 25, "solver": "fixture-v1"}, "cases": [case]}
    after = copy.deepcopy(before)
    after["board_sha256"] = gate._digest(after_board)
    policy = {"schema": "cec.via_trial_policy.v1", "before_sha256": before["board_sha256"],
              "after_sha256": after["board_sha256"], "expected_cases": ["loaded"],
              "max_peak_C": 80, "max_current_utilization": 0.8,
              "guardrails": {"clearance": {"direction": "min", "limit": 0.2},
                             "loss": {"direction": "max", "limit": 2}}}

    def bind():
        for role, doc in (("before", before), ("after", after)):
            for row in doc["cases"]:
                row["sources"] = {}
                for metric in gate.METRICS:
                    path = tmp_path / f"{role}-{row['case_id']}-{metric}.json"
                    path.write_text(json.dumps(gate.metric_receipt(doc, row, metric)))
                    row["sources"][metric] = {"path": path.name, "sha256": gate._digest(path)}

    def run(rebind=True):
        if rebind:
            bind()
        return gate.evaluate(before, after, policy, before_board=before_board,
                             after_board=after_board, before_base=tmp_path, after_base=tmp_path)

    return before, after, policy, run, bind, tmp_path, before_board, after_board


def test_accepted_is_never_release_qualification(trial):
    result = trial[3]()
    assert result["ok"] and result["trial_accepted"]
    assert result["release_qualified"] is False


@pytest.mark.parametrize("metric,key,value,message", [
    ("current", "capacity_A", 1, "current limit"),
    ("current", "capacity_A", 3, "utilization worsened"),
    ("current", "demand_A", 1, "load demand mismatch"),
    ("thermal", "peak_C", 81, "thermal limit"),
    ("thermal", "peak_C", 61, "temperature worsened"),
    ("route", "unconnected", 1, "unconnected worsened"),
    ("route", "drc_errors", 1, "drc_errors worsened"),
    ("route", "length_mm", 21, "length worsened"),
    ("guardrails", "clearance", 0.1, "clearance limit"),
    ("guardrails", "clearance", 0.25, "clearance worsened"),
    ("guardrails", "loss", 3, "loss limit"),
    ("guardrails", "loss", 1.1, "loss worsened"),
])
def test_candidate_failure(trial, metric, key, value, message):
    trial[1]["cases"][0][metric][key] = value
    if metric == "route" and key in ("unconnected", "drc_errors"):
        identity_key = "unconnected_ids" if key == "unconnected" else "drc_error_ids"
        trial[1]["cases"][0][metric][identity_key] = ["new-violation"]
    result = trial[3]()
    assert not result["ok"]
    assert any(message in error for error in result["errors"])


@pytest.mark.parametrize("value", [None, True, "pending", float("nan"), float("inf")])
def test_missing_or_nonfinite_thermal_fails_closed(trial, value):
    trial[1]["cases"][0]["thermal"]["peak_C"] = value
    assert not trial[3]()["ok"]


@pytest.mark.parametrize("field,value", [("board_id", "different"), ("units", {}),
    ("conditions", {"ambient_C": 30}), ("cases", []), ("board_sha256", "0" * 64)])
def test_identity_and_coverage_mismatch(trial, field, value):
    trial[1][field] = value
    assert not trial[3]()["ok"]


def test_tampered_board_bytes(trial):
    trial[7].write_bytes(b"modified after measurement")
    assert not trial[3]()["ok"]


def test_tampered_source_bytes(trial):
    trial[4]()
    (trial[5] / "after-loaded-thermal.json").write_text('{"peak_C": 20}')
    assert not trial[3](False)["ok"]


def test_source_values_must_match_even_with_updated_digest(trial):
    trial[4]()
    source = trial[5] / "after-loaded-thermal.json"
    source.write_text('{"peak_C": 20}')
    trial[1]["cases"][0]["sources"]["thermal"]["sha256"] = gate._digest(source)
    assert not trial[3](False)["ok"]


def test_source_boolean_not_equivalent_to_numeric_one(trial):
    trial[1]["cases"][0]["thermal"]["peak_C"] = 1
    trial[4]()
    source = trial[5] / "after-loaded-thermal.json"
    source.write_text('{"peak_C": true}')
    trial[1]["cases"][0]["sources"]["thermal"]["sha256"] = gate._digest(source)
    assert not trial[3](False)["ok"]


def test_conditions_boolean_not_equivalent_to_numeric_one(trial):
    trial[0]["conditions"]["mode"] = 1
    trial[1]["conditions"]["mode"] = True
    assert not trial[3]()["ok"]


def test_same_metric_values_cannot_reuse_other_board_receipt(trial):
    trial[4]()
    first, second = trial[0]["cases"][0], trial[1]["cases"][0]
    assert first["thermal"] == second["thermal"]
    second["sources"]["thermal"] = first["sources"]["thermal"]
    assert not trial[3](False)["ok"]


def test_same_metric_values_cannot_reuse_other_case_receipt(trial):
    for doc in trial[:2]:
        another = copy.deepcopy(doc["cases"][0])
        another["case_id"] = "another-case"
        doc["cases"].append(another)
    trial[2]["expected_cases"].append("another-case")
    trial[4]()
    trial[1]["cases"][1]["sources"]["thermal"] = trial[1]["cases"][0]["sources"]["thermal"]
    assert not trial[3](False)["ok"]


@pytest.mark.parametrize("key,value", [("status", "pending"), ("board_id", "other"),
    ("board_sha256", "0" * 64), ("case_id", "other"),
    ("conditions", {"ambient_C": 26}), ("units", {"temperature": "K"}),
    ("domain", "current")])
def test_receipt_identity_and_completion_cannot_be_relabelled(trial, key, value):
    trial[4]()
    source = trial[5] / "after-loaded-thermal.json"
    receipt = json.loads(source.read_text())
    receipt[key] = value
    source.write_text(json.dumps(receipt))
    trial[1]["cases"][0]["sources"]["thermal"]["sha256"] = gate._digest(source)
    assert not trial[3](False)["ok"]


def test_duplicate_cases_rejected(trial):
    trial[1]["cases"].append(copy.deepcopy(trial[1]["cases"][0]))
    assert not trial[3]()["ok"]


@pytest.mark.parametrize("count_key,ids_key", [("unconnected", "unconnected_ids"),
                                               ("drc_errors", "drc_error_ids")])
def test_equal_violation_counts_cannot_hide_new_identity(trial, count_key, ids_key):
    for doc in trial[:2]:
        doc["cases"][0]["route"][count_key] = 1
        doc["cases"][0]["route"][ids_key] = ["existing"]
    assert trial[3]()["ok"]
    trial[1]["cases"][0]["route"][ids_key] = ["new"]
    assert not trial[3]()["ok"]


def test_missing_case_current_is_not_pass(trial):
    del trial[1]["cases"][0]["current"]["capacity_A"]
    assert not trial[3]()["ok"]


def test_failed_status_cannot_hide_beside_valid_numeric_fields(trial):
    trial[1]["cases"][0]["thermal"]["status"] = "pending"
    assert not trial[3]()["ok"]


def test_explicit_allowances_do_not_relax_limits_or_route_counts(trial):
    trial[2]["allowances"] = {"peak_C": 30, "utilization": 1, "length_mm": 2,
                                "guardrails": {"clearance": 0.1}}
    row = trial[1]["cases"][0]
    row["thermal"]["peak_C"] = 70
    row["route"]["length_mm"] = 21
    row["guardrails"]["clearance"] = 0.25
    assert trial[3]()["ok"]
    row["thermal"]["peak_C"] = 81
    assert not trial[3]()["ok"]
    row["thermal"]["peak_C"] = 70
    row["route"]["unconnected"] = 1
    assert not trial[3]()["ok"]
    row["route"]["unconnected"] = 0
    row["guardrails"]["clearance"] = 0.19
    assert not trial[3]()["ok"]


def test_improved_but_over_hard_thermal_limit_rejected(trial):
    trial[0]["cases"][0]["thermal"]["peak_C"] = 100
    trial[1]["cases"][0]["thermal"]["peak_C"] = 90
    assert not trial[3]()["ok"]


def test_cli_accept_reject_and_missing_input(trial):
    trial[4]()
    paths = []
    for name, document in zip(("before", "after", "policy"), trial[:3]):
        path = trial[5] / (name + ".json")
        path.write_text(json.dumps(document))
        paths.extend(("--" + name, str(path)))
    command = [sys.executable, str(Path(gate.__file__)), *paths,
               "--before-board", str(trial[6]), "--after-board", str(trial[7])]
    accepted = subprocess.run(command, capture_output=True, text=True, timeout=5)
    assert accepted.returncode == 0
    assert json.loads(accepted.stdout)["release_qualified"] is False
    trial[7].write_bytes(b"changed")
    assert subprocess.run(command, capture_output=True, timeout=5).returncode == 1
    assert subprocess.run(command[:2], capture_output=True, timeout=5).returncode == 2


def test_duplicate_json_keys_rejected(tmp_path):
    path = tmp_path / "duplicate.json"
    path.write_text('{"x": 1, "x": 2}')
    with pytest.raises(ValueError, match="duplicate"):
        gate.load_json(path)
