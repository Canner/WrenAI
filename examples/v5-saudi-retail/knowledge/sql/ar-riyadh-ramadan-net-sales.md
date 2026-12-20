---
nl: كم صافي مبيعات فروع الرياض في رمضان ١٤٤٦؟
sql: |
  SELECT SUM(net_sar) AS net_sales_sar
  FROM sales_enriched
  WHERE city_en = 'Riyadh'
    AND sale_date BETWEEN DATE '2025-03-01' AND DATE '2025-03-29'
source: user
tags:
  - arabic
  - ramadan
  - revenue
---
EN: What were net sales for the Riyadh stores during Ramadan 1446 (March 2025)?
Ramadan 1446 maps to 2025-03-01 → 2025-03-29 (see knowledge/caveats/hijri-seasons.md).
