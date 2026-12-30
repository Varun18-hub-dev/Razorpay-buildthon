import json
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from risk.benchmark import (
    FEATURES,
    cutoff,
    features,
    hourly,
    metrics,
    queue,
    split,
    verify,
)

os.environ["CIRCUITGUARD_TESTING"] = "1"
import app


def test_time_boundaries_and_exact_repeats():
    df = pd.DataFrame(
        {"Time": [129600, 0, 86400, 86400, 86400, 129599], "v": [1, 2, 3, 3, 4, 5]}
    )
    parts = split(df)
    assert parts["train"].Time.tolist() == [0]
    assert parts["validation"].Time.tolist() == [86400, 86400, 129599]
    assert parts["test"].Time.tolist() == [129600]


def test_features_exclude_time_and_label():
    x = features(
        pd.DataFrame([{**dict.fromkeys(FEATURES, 1.0), "Time": 86401, "Class": 1}])
    )
    assert x.columns.tolist() == FEATURES
    assert np.isclose(x.iloc[0].Amount, np.log(2))


def test_review_budget_ties_and_zero_alerts():
    scores = np.ones(800)
    assert np.flatnonzero(queue(scores, 25)).tolist() == [0, 1]
    assert cutoff(scores) == 1
    assert metrics(np.array([0, 1]), np.array([False, False]))["precision"] is None
    with pytest.raises(ValueError):
        cutoff(scores[:4])


def test_hourly_sql_and_fixed_cutoff():
    y = np.array([1, 0, 0, 1])
    rows = hourly(
        np.array([129600, 129700, 133200, 133201]),
        y,
        np.array([0.4, 0.5, 0.1, 0.8]),
        0.5,
    )
    assert [r["cumulative_reviews"] for r in rows] == [1, 2]
    assert rows[0]["missed"] == 1 and rows[0]["false_alerts"] == 1
    assert rows[1]["caught"] == 1


def test_incorrect_data_rejected(tmp_path):
    bad = tmp_path / "bad.csv"
    bad.write_text("wrong dataset")
    with pytest.raises(ValueError):
        verify(bad)


def test_saved_results_reconcile():
    report = json.loads(Path("risk/results.json").read_text())
    test = report["splits"]["test"]
    assert (
        sum(s["n"] for s in report["splits"].values())
        + report["exact_duplicates_removed"]
        == report["raw_rows"]
    )
    for model in report["models"].values():
        assert (
            sum(r["transactions"] for r in model["hourly_fixed_threshold"]) == test["n"]
        )
        for budget, q in model["test"]["queues"].items():
            assert q["caught"] + q["missed"] == test["fraud"]
            assert (
                q["caught"] + q["false_alerts"]
                == q["reviewed"]
                == test["n"] * int(budget) // 10000
            )


@pytest.mark.parametrize("policy", ["10", "25", "50", "100", "fixed"])
def test_dashboard_policies(policy, tmp_path, monkeypatch):
    db = tmp_path / "payment.db"
    monkeypatch.setattr(app, "DB_FILE", str(db))
    response = app.app.test_client().get("/risk", query_string={"policy": policy})
    assert response.status_code == 200
    assert b"Logistic regression" in response.data and b"LightGBM" in response.data
    assert not db.exists()


def test_dashboard_navigation():
    client = app.app.test_client()
    assert b'href="/risk"' in client.get("/").data
    assert client.get("/risk?policy=999").status_code == 400


def test_watchdog_advice_cannot_shorten_cooldown(monkeypatch):
    monkeypatch.setattr(app, "CIRCUIT_STATE", "OPEN")
    monkeypatch.setattr(app, "ACTIVE_GATEWAY", "process_secondary")
    monkeypatch.setattr(app, "LAST_FAILURE_TIME", app.time.time())
    monkeypatch.setattr(app, "get_last_transactions", lambda n: [])
    monkeypatch.setattr(
        app, "run_ai_analysis", lambda: {"target_circuit_state": "HALF_OPEN"}
    )
    monkeypatch.setattr(app, "add_watchdog_log", lambda msg: None)

    def one_tick(seconds):
        if seconds == 10:
            raise StopIteration

    monkeypatch.setattr(app.time, "sleep", one_tick)
    with pytest.raises(StopIteration):
        app.watchdog_loop()
    assert app.CIRCUIT_STATE == "OPEN"
