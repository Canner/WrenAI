---
nl: قارن متوسط المبيعات اليومية في نهاية الأسبوع مع أيام الدوام
sql: |
  SELECT
    CASE WHEN dayofweek(sale_date) IN (5, 6) THEN 'نهاية الأسبوع (الجمعة والسبت)'
         ELSE 'أيام الدوام (الأحد - الخميس)' END AS day_type,
    COUNT(DISTINCT sale_date) AS days,
    ROUND(SUM(net_sar) / COUNT(DISTINCT sale_date), 2) AS avg_daily_net_sales_sar
  FROM sales_lines
  GROUP BY 1
  ORDER BY 1
source: user
tags:
  - arabic
  - calendar
  - weekend
---
EN: Compare average daily net sales on weekends versus working days.
The Saudi weekend is Friday + Saturday (dayofweek 5 and 6), not Saturday + Sunday.
