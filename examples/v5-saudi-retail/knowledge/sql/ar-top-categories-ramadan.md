---
nl: وش أكثر خمس فئات مبيعًا خلال رمضان؟
sql: |
  SELECT category_ar, SUM(net_sar) AS net_sales_sar
  FROM sales_enriched
  WHERE sale_date BETWEEN DATE '2025-03-01' AND DATE '2025-03-29'
  GROUP BY category_ar
  ORDER BY net_sales_sar DESC
  LIMIT 5
source: user
tags:
  - arabic
  - ramadan
  - category
---
EN: What were the top five product categories by net sales during Ramadan?
"وش" is the Saudi colloquial form of "ما" / "what". Arabic question → Arabic labels (category_ar).
