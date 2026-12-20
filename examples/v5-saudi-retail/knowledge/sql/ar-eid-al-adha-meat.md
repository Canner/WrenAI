---
nl: كم حبة لحم بعنا في عيد الأضحى، وكم قيمتها، لكل مدينة؟
sql: |
  SELECT
    city_ar,
    SUM(quantity) AS units,
    SUM(net_sar) AS net_sales_sar
  FROM sales_enriched
  WHERE category_en = 'Fresh Meat'
    AND sale_date BETWEEN DATE '2025-06-06' AND DATE '2025-06-09'
  GROUP BY city_ar
  ORDER BY units DESC
source: user
tags:
  - arabic
  - eid
  - category
---
EN: How many fresh-meat units did we sell during Eid al-Adha, and for how much, by city?
Eid al-Adha 1446 = 2025-06-06 → 2025-06-09.
