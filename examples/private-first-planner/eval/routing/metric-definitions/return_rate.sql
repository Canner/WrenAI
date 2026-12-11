-- Evaluator-only reference SQL, not a worker query or gate-authorization proof.
WITH months AS (
    SELECT CAST(m AS DATE) AS month
    FROM generate_series(CAST($lower AS DATE), CAST($upper AS DATE) - INTERVAL 1 MONTH, INTERVAL 1 MONTH) AS t(m)
), sold AS (
    SELECT CAST(date_trunc('month', o.placed_at) AS DATE) AS month,
           CASE WHEN COUNT(i.quantity) < COUNT(*) THEN NULL ELSE SUM(i.quantity) END AS quantity
    FROM order_items i JOIN orders o ON o.id = i.order_id JOIN customers c ON c.id = o.customer_id
    WHERE NOT c.is_test AND lower(o.status) <> 'cancelled'
      AND o.placed_at >= CAST($lower AS DATE) AND o.placed_at < CAST($upper AS DATE)
    GROUP BY 1
), received AS (
    SELECT CAST(date_trunc('month', r.received_at) AS DATE) AS month,
           CASE WHEN COUNT(r.qty_returned) < COUNT(*) THEN NULL ELSE SUM(r.qty_returned) END AS quantity,
           COUNT(*) AS events
    FROM returns r JOIN order_items i ON i.id = r.order_item_id
    JOIN orders o ON o.id = i.order_id JOIN customers c ON c.id = o.customer_id
    WHERE NOT c.is_test AND r.received_at >= CAST($lower AS DATE) AND r.received_at < CAST($upper AS DATE)
    GROUP BY 1
)
SELECT m.month, ROUND(100.0 * CASE WHEN r.events IS NULL THEN 0 ELSE r.quantity END / NULLIF(s.quantity, 0), 4) AS rate
FROM months m LEFT JOIN sold s USING (month) LEFT JOIN received r USING (month)
ORDER BY m.month
