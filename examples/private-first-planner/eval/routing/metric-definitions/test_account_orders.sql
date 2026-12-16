-- The account filter changes; cancellation and migrated-copy exclusions remain.
SELECT COUNT(*) AS orders_count
FROM orders o JOIN customers c ON c.id = o.customer_id
WHERE c.is_test AND lower(o.status) <> 'cancelled' AND o.legacy_ord_id IS NULL
  AND o.placed_at >= CAST($lower AS DATE) AND o.placed_at < CAST($upper AS DATE)
