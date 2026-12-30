-- Inspect a fixed cutoff in successive hours of the held-out period.
-- Cumulative queue size is useful when staffing reviewers across a shift.
WITH hourly AS (
    SELECT CAST((elapsed - 129600) / 3600 AS INTEGER) AS hour_index,
           COUNT(*) AS transactions,
           SUM(fraud) AS frauds,
           SUM(flagged) AS reviewed,
           SUM(fraud * flagged) AS caught,
           SUM((1 - fraud) * flagged) AS false_alerts,
           SUM(fraud * (1 - flagged)) AS missed
      FROM replay
     GROUP BY hour_index
)
SELECT *, SUM(reviewed) OVER (ORDER BY hour_index) AS cumulative_reviews
  FROM hourly
 ORDER BY hour_index
