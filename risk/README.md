# Comparing transaction review policies

The decision is which transactions to review when an analyst can only investigate a small fraction of a batch. This benchmark replays historical labels. A caught fraud means a flagged row with a positive label. It says nothing about money recovered or the effect of declining payments.

## Data and experiment design

The [ULB and Worldline credit card fraud dataset](https://www.kaggle.com/datasets/mlg-ulb/creditcardfraud) covers European cards over about two days in September 2013. The [runner](benchmark.py) checks the SHA-256 of the [TensorFlow-hosted CSV](https://storage.googleapis.com/download.tensorflow.org/data/creditcard.csv). It removes 1,081 exact repeated rows from 284,807, then sorts by elapsed time. Exact repeats might represent real activity. This cleaning choice changes the population being studied.

| Elapsed hours | Use | Transactions | Frauds |
|---|---|---:|---:|
| 0 to under 24 | Fit models and scaler | 144,236 | 272 |
| 24 to under 36 | Select model and score cutoff | 47,292 | 87 |
| 36 onward | Test | 92,198 | 114 |

No timestamp crosses a split. Only V1–V28 and log(1 + amount) enter the learned models. Time sets the boundaries and Class supplies labels. Logistic regression uses training-only standardization and balanced class weights. LightGBM uses 100 trees, 15 leaves and positive weight 15. Scores are ranking signals. The experiment does not establish probability calibration.

The primary policy takes the top 0.25% of a batch, rounded down. Ties follow input order. The separate fixed policy uses the last selected validation score for each model and flags later scores at or above that value. Logistic regression had the highest validation average precision (0.771 vs 0.720 for LightGBM). Both models and the amount baseline are reported on the same test period.

## Sensitivity to staffing

| Review budget | Cases | Amount only | Logistic regression | LightGBM |
|---|---:|---:|---:|---:|
| 0.10% | 92 | 0 | 69 | 73 |
| 0.25% | 230 | 0 | 91 | 87 |
| 0.50% | 460 | 1 | 93 | 90 |
| 1.00% | 921 | 3 | 94 | 90 |

Cells show frauds caught out of 114. Increasing the logistic regression queue from 230 to 460 found two more frauds and added 228 false alerts. The value of that trade-off depends on review cost and loss severity. At the fixed cutoff, the same model had 57.6% precision and 72.8% recall. Measuring both policies avoids implying that a fixed cutoff guarantees a particular workload.

Average precision summarizes precision weighted by increases in recall. ROC AUC measures pairwise ranking. At a given budget, precision divides frauds found by reviews, and recall divides frauds found by all frauds. The [results](results.json) include confusion counts, false positive rates and the median time to score a prepared batch over five calls. The recorded run took 41.3 ms for logistic regression and 541.1 ms for LightGBM to score all 92,198 prepared rows. Timings vary by machine and exclude preparation, HTTP and database work.

The runner cross-checks the primary queue via SQLite ROW_NUMBER and the fixed cutoff via [hourly SQL aggregation](hourly.sql). It stores aggregate counts only. Three runs reproduced the same model metrics. Repeating a fixed run checks implementation consistency. It does not establish generalization across different periods.

## Limits

The final window holds only 114 positives. Cardholder identifiers, raw features behind the supplied PCA transformation and reliable label arrival times are unavailable. We cannot enforce cardholder separation, verify how the original PCA was fit or simulate label delay. The old two-day sample offers little evidence about future drift. Evaluate a later data source with delayed labels, rolling windows and explicit review costs before considering operational use.
