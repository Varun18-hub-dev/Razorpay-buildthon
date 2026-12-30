"""Compare screening strategies under a fixed review capacity on historical data."""

import argparse
import hashlib
import json
import platform
import sqlite3
from contextlib import closing
from importlib.metadata import version
from pathlib import Path
from shutil import copyfileobj
from time import perf_counter
from urllib.request import urlopen

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

URL = "https://storage.googleapis.com/download.tensorflow.org/data/creditcard.csv"
SHA256 = "76274b691b16a6c49d3f159c883398e03ccd6d1ee12d9d8ee38f4b4b98551a89"
FEATURES = [f"V{i}" for i in range(1, 29)] + ["Amount"]
BUDGETS = (10, 25, 50, 100)  # basis points of the batch
TARGET = 25


def data_file(path):
    if not path.exists():
        path.parent.mkdir(exist_ok=True, parents=True)
        temp = path.with_suffix(".part")
        with urlopen(URL, timeout=180) as src, temp.open("wb") as f:
            copyfileobj(src, f)
        verify(temp)
        temp.replace(path)
    verify(path)
    return path


def verify(path):
    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != SHA256:
            raise ValueError("Unexpected dataset checksum. Check the source file.")


def split(frame):
    """Keep identical timestamps in one window. Remove only exact row repeats."""
    df = frame.drop_duplicates().sort_values("Time", kind="stable")
    t = df.Time
    return {
        "train": df[t < 86400],
        "validation": df[(t >= 86400) & (t < 129600)],
        "test": df[t >= 129600],
    }


def features(df):
    x = df[FEATURES].copy()
    x["Amount"] = np.log1p(x.Amount)
    return x


def metrics(y, flagged):
    tp = int(y[flagged].sum())
    n = int(flagged.sum())
    positives = int(y.sum())
    fp = n - tp
    return {
        "reviewed": n,
        "caught": tp,
        "false_alerts": fp,
        "missed": positives - tp,
        "precision": tp / n if n else None,
        "recall": tp / positives if positives else None,
        "false_positive_rate": fp / (len(y) - positives)
        if len(y) > positives
        else None,
    }


def queue(scores, bps):
    """Rank by score, breaking ties in input order, without consulting labels."""
    count = len(scores) * bps // 10000
    order = np.argsort(-scores, kind="stable")
    flags = np.zeros(len(scores), dtype=bool)
    flags[order[:count]] = True
    return flags


def cutoff(scores):
    selected = queue(scores, TARGET)
    if not selected.any():
        raise ValueError("Validation set too small for target review rate")
    return float(scores[selected].min())


def evaluate(y, scores, threshold):
    return {
        "average_precision": float(average_precision_score(y, scores)),
        "roc_auc": float(roc_auc_score(y, scores)),
        "queues": {str(b): metrics(y, queue(scores, b)) for b in BUDGETS},
        "fixed_threshold": metrics(y, scores >= threshold),
    }


def hourly(times, y, scores, threshold):
    """Cross-check the fixed policy in SQL. Only aggregate counts leave memory."""
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        replay = pd.DataFrame(
            {
                "elapsed": times,
                "score": scores,
                "fraud": y,
                "flagged": (scores >= threshold).astype(int),
            }
        )
        replay.to_sql("replay", db, index=False)
        sql = Path(__file__).with_name("hourly.sql").read_text()
        rows = [dict(r) for r in db.execute(sql)]
        overall = metrics(y, scores >= threshold)
        for field in ("reviewed", "caught", "false_alerts", "missed"):
            if sum(r[field] for r in rows) != overall[field]:
                raise ValueError(f"SQL mismatch for {field}")
        # Match NumPy's stable tie handling using the original insertion order.
        totals = db.execute(
            """
            WITH ranked AS (
                SELECT fraud, ROW_NUMBER() OVER (ORDER BY score DESC, rowid) AS position
                FROM replay
            )
            SELECT COUNT(*), SUM(fraud) FROM ranked WHERE position <= ?
        """,
            (len(y) * TARGET // 10000,),
        ).fetchone()
        primary = metrics(y, queue(scores, TARGET))
        if (totals[0], totals[1] or 0) != (primary["reviewed"], primary["caught"]):
            raise ValueError("SQL mismatch for the review queue")
        return rows


def run(path):
    data = pd.read_csv(data_file(path))
    if list(data.columns) != ["Time", *FEATURES, "Class"] or data.isna().any().any():
        raise ValueError("Unexpected transaction schema or missing values")
    parts = split(data)
    x = {k: features(df) for k, df in parts.items()}
    y = {k: df.Class.to_numpy(dtype=int) for k, df in parts.items()}
    result = {
        "source_sha256": SHA256,
        "raw_rows": len(data),
        "exact_duplicates_removed": len(data) - sum(map(len, parts.values())),
        "splits": {k: {"n": len(a), "fraud": int(a.sum())} for k, a in y.items()},
        "target_bps": TARGET,
        "environment": {
            "python": platform.python_version(),
            **{
                name: version(name)
                for name in ("scikit-learn", "lightgbm", "numpy", "scipy", "pandas")
            },
        },
        "models": {},
    }
    models = {
        "Amount only": None,
        "Logistic regression": make_pipeline(
            StandardScaler(),
            LogisticRegression(class_weight="balanced", max_iter=1000, random_state=42),
        ),
        "LightGBM": LGBMClassifier(
            n_estimators=100,
            learning_rate=0.05,
            num_leaves=15,
            min_child_samples=100,
            scale_pos_weight=15,
            reg_lambda=2,
            random_state=42,
            n_jobs=2,
            deterministic=True,
            force_col_wise=True,
            verbosity=-1,
        ),
    }
    for name, model in models.items():
        start = perf_counter()
        if model is not None:
            model.fit(x["train"], y["train"])
        training = perf_counter() - start

        def score(key, estimator=model):
            if estimator is None:
                return x[key].Amount.to_numpy()
            return estimator.predict_proba(x[key])[:, 1]

        val = score("validation")
        threshold = cutoff(val)
        times = []
        for _ in range(5):
            start = perf_counter()
            test = score("test")
            times.append((perf_counter() - start) * 1000)
        result["models"][name] = {
            "fit_s": round(training, 4) if model is not None else None,
            "test_batch_median_ms": round(float(np.median(times)), 4),
            "threshold": threshold,
            "hourly_fixed_threshold": hourly(
                parts["test"].Time.to_numpy(), y["test"], test, threshold
            ),
            "validation": evaluate(y["validation"], val, threshold),
            "test": evaluate(y["test"], test, threshold),
        }
    result["selected_on_validation_ap"] = max(
        models, key=lambda m: result["models"][m]["validation"]["average_precision"]
    )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path(".risk-data/creditcard.csv"))
    parser.add_argument("--out", type=Path, default=Path(".risk-data/results.json"))
    args = parser.parse_args()
    results = run(args.data)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, indent=2, allow_nan=False) + "\n")
    print(results["splits"])
    for name, details in results["models"].items():
        print(
            name,
            details["test"]["average_precision"],
            details["test"]["queues"][str(TARGET)],
        )
