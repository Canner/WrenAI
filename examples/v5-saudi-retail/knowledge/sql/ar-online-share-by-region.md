---
nl: وش نسبة مبيعات الأونلاين في كل منطقة؟
sql: |
  SELECT
    region_ar,
    SUM(net_sar) AS net_sales_sar,
    ROUND(100.0 * SUM(CASE WHEN channel = 'online' THEN net_sar ELSE 0 END) / SUM(net_sar), 1)
      AS online_share_pct
  FROM sales_enriched
  GROUP BY region_ar
  ORDER BY online_share_pct DESC
source: user
tags:
  - arabic
  - channel
  - region
---
EN: What share of net sales came from the online channel in each region?
Express-format stores have no online channel, which lowers the share in regions that only have express stores.
