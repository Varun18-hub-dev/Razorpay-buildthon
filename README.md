# CircuitGuard AI

Two payment engineering problems in one Flask application. The gateway simulator handles an outage during checkout. The fraud review dashboard compares how much confirmed fraud a team can find with limited review capacity. A failed gateway request is never treated as a fraud label.

## How much fraud can 230 reviews find?

On a chronological test window of **92,198 transactions with 114 frauds**, logistic regression found **91 frauds with 139 false alerts** by ranking the top 0.25% for review. LightGBM ranked better across all cutoffs and found more fraud at a tighter 92-review budget.

| Strategy | Average precision | ROC AUC | Caught / 230 reviews | Precision | Recall | Missed |
|---|---:|---:|---:|---:|---:|---:|
| Highest amount first | 0.0017 | 0.4230 | 0 | 0.0% | 0.0% | 114 |
| Logistic regression | 0.6766 | 0.9374 | 91 | 39.6% | 79.8% | 23 |
| LightGBM | 0.7028 | 0.9655 | 87 | 37.8% | 76.3% | 27 |

The review budget is a batch constraint. A fixed score cutoff selected on the earlier validation window produced different workloads. Logistic regression flagged 144 transactions and caught 83 frauds. LightGBM flagged 158 and caught 87.

[Experiment, trade-offs and limits](risk/README.md) · [Recorded aggregate results](risk/results.json) · [SQL review audit](risk/hourly.sql)

## Run the demo

Use Python 3.12 in a virtual environment. No credentials are required. The dashboard reads checked-in aggregate metrics, so the dataset and ML packages are optional for viewing.

```bash
python -m pip install -r requirements.txt
python app.py
```

- Open [the simulator](http://127.0.0.1:5000/) to send mock checkouts and trigger a primary outage.
- Open [the fraud benchmark](http://127.0.0.1:5000/risk) to compare four review budgets and a fixed score cutoff. Changing the policy affects only the report.

## How gateway recovery works

1. Checkout uses the active mock gateway and logs the response to SQLite. It runs independently of model calls. Healthy gateways simulate 100–300 ms latency. A primary outage simulates a 503 after roughly 2–2.5 seconds.
2. The background watchdog checks recent transactions and the failure toggle. It can switch from the simulated Razorpay primary to the simulated Juspay backup. A request can still fail before that switch.
3. The circuit stays open for at least 30 seconds before probing. Three consecutive successful primary probes under one second restore primary routing. A failed probe restarts the cooldown. The simulated outage is set to expire after 25 seconds and recovery is checked on primary access.

Use POST on `/checkout` and `/simulate-crash`. Use GET on `/status` and `/transactions`. The watchdog optionally requests analysis from Groq or xAI, with a local rule fallback. The diagnostics chat at POST `/chat` can also use Gemini. Optional environment variables are `GROQ_API_KEY`, `GROK_API_KEY` and `GEMINI_API_KEY`. Configured providers may receive recent simulator logs. Fraud benchmark rows stay local.

This is a single-process development simulator with unauthenticated controls. Run it on a trusted local network. It makes no real payments and the historical fraud scores never authorize or decline a checkout.

## Reproduce and test

```bash
python -m pip install -r risk/requirements.txt pytest
python -m pytest -q
python -m risk.benchmark
```

The benchmark downloads a checksum-verified dataset and writes fresh results to `.risk-data/results.json`. Tests use fixtures and the recorded report. No training, API keys or network access are needed for tests after installation.
