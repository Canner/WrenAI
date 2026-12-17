---
nl: كم نسبة المبيعات المدفوعة بمدى مقارنة بباقي طرق الدفع؟
sql: |
  SELECT
    payment_method,
    SUM(total_sar) AS paid_sar,
    ROUND(100.0 * SUM(total_sar) / SUM(SUM(total_sar)) OVER (), 1) AS share_pct
  FROM sales_lines
  GROUP BY payment_method
  ORDER BY paid_sar DESC
source: user
tags:
  - arabic
  - payments
  - mada
---
EN: What share of sales was paid with mada compared with other payment methods?
Payment questions use total_sar (the amount actually paid, incl. VAT).
