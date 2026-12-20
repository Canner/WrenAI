---
nl: كم متوسط قيمة الفاتورة في كل مدينة شامل الضريبة؟
sql: |
  SELECT
    city_ar,
    COUNT(DISTINCT sale_id) AS invoices,
    ROUND(SUM(total_sar) / COUNT(DISTINCT sale_id), 2) AS avg_invoice_sar
  FROM sales_enriched
  GROUP BY city_ar
  ORDER BY avg_invoice_sar DESC
source: user
tags:
  - arabic
  - basket
---
EN: What is the average invoice value (incl. VAT) in each city?
Invoices are COUNT(DISTINCT sale_id); sales_lines has one row per line, not per invoice.
