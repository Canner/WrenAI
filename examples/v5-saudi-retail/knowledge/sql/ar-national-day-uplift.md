---
nl: كم كانت مبيعات اليوم الوطني مقارنة بمتوسط باقي أيام سبتمبر؟
sql: |
  SELECT
    SUM(CASE WHEN sale_date = DATE '2025-09-23' THEN net_sar ELSE 0 END) AS national_day_sar,
    ROUND(
      SUM(CASE WHEN sale_date <> DATE '2025-09-23' THEN net_sar ELSE 0 END)
        / COUNT(DISTINCT CASE WHEN sale_date <> DATE '2025-09-23' THEN sale_date END),
      2) AS avg_other_september_day_sar
  FROM sales_lines
  WHERE sale_date BETWEEN DATE '2025-09-01' AND DATE '2025-09-30'
source: user
tags:
  - arabic
  - national-day
---
EN: How did Saudi National Day (23 September) sales compare with the average of the other days in September?
