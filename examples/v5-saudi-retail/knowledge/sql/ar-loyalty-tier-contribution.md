---
nl: كم يساهم كل مستوى في برنامج الولاء من المبيعات مقارنة بغير الأعضاء؟
sql: |
  SELECT
    COALESCE(c.loyalty_tier, 'walk-in') AS loyalty_tier,
    COUNT(DISTINCT s.sale_id) AS invoices,
    SUM(s.net_sar) AS net_sales_sar,
    ROUND(100.0 * SUM(s.net_sar) / SUM(SUM(s.net_sar)) OVER (), 1) AS share_pct
  FROM sales_lines s
  LEFT JOIN customers c ON s.customer_id = c.customer_id
  GROUP BY 1
  ORDER BY net_sales_sar DESC
source: user
tags:
  - arabic
  - loyalty
---
EN: How much does each loyalty tier contribute to sales compared with walk-in customers?
customer_id NULL = walk-in (غير الأعضاء); use a LEFT JOIN so those sales are kept.
