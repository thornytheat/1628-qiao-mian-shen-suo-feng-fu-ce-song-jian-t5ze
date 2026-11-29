import csv
from io import StringIO
import json
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from jointfolio.api import app, SECTIONS
from jointfolio.settings import DEFAULT_BUDGET, DEFAULT_DAY


@pytest.fixture
def handler(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSHOP_DB", str(tmp_path / "http.db"))
    with TestClient(app) as client:
        yield client


def test_cli_http_and_csv_same_batch(handler):
    summary = subprocess.run(
        [sys.executable, "-m", "jointfolio.cli", "plan", "--summary"],
        check=True,
        capture_output=True,
        text=True,
    )
    cli = json.loads(summary.stdout)
    trial = handler.get("/api/plan").json()
    assert cli["run_id"] == trial["run_id"]
    assert cli["used"] == trial["summary"]["used"]
    records = list(
        csv.DictReader(
            StringIO(handler.get("/api/decisions.csv").text.lstrip("\ufeff"))
        )
    )
    assert len(records) == trial["summary"]["cases"]
    assert {row["case_id"] for row in records} == set(trial["row_evidence"])


def test_every_module_evidence_and_detail_are_reachable(handler):
    report = handler.get("/api/plan").json()
    for module in SECTIONS:
        response = handler.get(f"/api/modules/{module}")
        assert (
            response.status_code == 200
            and response.json()["run_id"] == report["run_id"]
        )
        assert response.json()["evidence"]
    row = report["decisions"][0]
    assert handler.get("/api/decisions/" + row["case_id"]).json()["decision"] == row
    assert handler.get("/api/modules/missing").status_code == 404
    assert handler.get("/api/decisions/INVALID-TEMP").status_code == 404


def test_invalid_quota_and_unknown_schema_return_422(handler):
    assert handler.get("/api/plan?capacity=-1").status_code == 422
    assert handler.post("/api/plan", json={"capacity": "4"}).status_code == 422
    assert (
        handler.post(
            "/api/plan", json={"packet": {"observations": [], "mystery": []}}
        ).status_code
        == 422
    )
    over = handler.post(
        "/api/plan",
        content=b" " * 2_000_001,
        headers={"Content-Type": "application/json"},
    )
    assert over.status_code == 413


def test_replay_audit_endpoints_compare_both_estimators(handler):
    audit = handler.get("/api/replay-audit").json()
    assert audit["as_of"] == DEFAULT_DAY
    assert audit["capacity"] == DEFAULT_BUDGET
    diff = audit["difference"]
    assert (
        diff["net_extra_action_cases"]
        == len(diff["new_only_above_line"]) - len(diff["old_only_above_line"])
    )
    assert set(audit["estimators"]) == {"trained", "incumbent"}
    for arm in audit["estimators"].values():
        assert arm["used"] <= DEFAULT_BUDGET
    # 业务锁单据在两边都不排车。
    for row in audit["comparisons"]:
        if row["locked"]:
            assert not row["new_scheduled"] and not row["old_scheduled"]
    # 交班收益把已结案与待回执分开，不能只报已结案导致方向被截断。
    for benefit in audit["benefits"]:
        assert benefit["closed"] + benefit["pending_receipt"] == benefit["scheduled"]
    # 自定义批次走 POST，回执核对日早于快照日时被拒。
    bad = handler.post(
        "/api/replay-audit/benefits",
        json={"reference_day": DEFAULT_DAY - 1},
    )
    assert bad.status_code == 422
    later = handler.post(
        "/api/replay-audit/benefits",
        json={"reference_day": DEFAULT_DAY + 30},
    ).json()
    assert later["rosters_frozen"]["trained"] == audit["estimators"]["trained"][
        "roster"
    ]
    assert later["audit_id"] == audit["audit_id"]


def test_explicit_plan_and_generation_guard_round_trip(handler, original):
    original_digest = handler.get("/api/plan").json()["run_id"]
    command = {"packet": original, "capacity": DEFAULT_BUDGET, "as_of": DEFAULT_DAY}
    assert handler.post("/api/plan", json=command).json()["run_id"] == original_digest
    command.update(expected_generation=0, run_id=original_digest)
    first = handler.post("/api/releases", json=command)
    assert first.status_code == 201 and first.json()["generation"] == 1
    assert handler.post("/api/releases", json=command).json()["replayed"]
    result = handler.get("/api/releases/1").json()
    assert result["run_id"] == original_digest
    assert handler.get("/api/releases?limit=1").json()[0]["generation"] == 1
    assert handler.get("/api/releases/99").status_code == 404
    different = handler.get("/api/plan?capacity=0").json()["run_id"]
    assert (
        handler.post(
            "/api/releases",
            json={"capacity": 0, "expected_generation": 0, "run_id": different},
        ).status_code
        == 409
    )
