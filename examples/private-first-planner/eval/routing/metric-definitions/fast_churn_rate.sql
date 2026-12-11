-- Keep the existing start-month cohort and strictly-less-than-90-days boundary.
WITH months AS (
    SELECT CAST(m AS DATE) AS month
    FROM generate_series(CAST($lower AS DATE), CAST($upper AS DATE) - INTERVAL 1 MONTH, INTERVAL 1 MONTH) AS t(m)
), cohorts AS (
    SELECT CAST(date_trunc('month', s.started_at) AS DATE) AS month,
           COUNT(*) AS starts,
           COUNT(*) FILTER (WHERE s.canceled_at IS NOT NULL AND s.canceled_at < s.started_at + INTERVAL 90 DAY) AS cancellations
    FROM subscriptions s JOIN customers c ON c.id = s.customer_id
    WHERE NOT c.is_test AND s.started_at >= CAST($lower AS DATE) AND s.started_at < CAST($upper AS DATE)
    GROUP BY 1
)
SELECT m.month, ROUND(100.0 * c.cancellations / NULLIF(c.starts, 0), 4) AS rate
FROM months m LEFT JOIN cohorts c USING (month)
ORDER BY m.month
