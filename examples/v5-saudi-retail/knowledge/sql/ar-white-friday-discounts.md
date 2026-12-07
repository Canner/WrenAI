---
nl: كم مجموع الخصومات في الجمعة البيضاء، وكم صافي المبيعات بعد الخصم؟
sql: |
  SELECT
    SUM(gross_sar) AS gross_sales_sar,
    SUM(discount_sar) AS discounts_sar,
    SUM(net_sar) AS net_sales_sar,
    ROUND(100.0 * SUM(discount_sar) / SUM(gross_sar), 1) AS discount_rate_pct
  FROM sales_lines
  WHERE sale_date BETWEEN DATE '2025-11-21' AND DATE '2025-11-30'
source: user
tags:
  - arabic
  - promotions
---
EN: What were total discounts during White Friday, and net sales after discount?
