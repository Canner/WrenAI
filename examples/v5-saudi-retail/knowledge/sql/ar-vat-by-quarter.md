---
nl: كم ضريبة القيمة المضافة المستحقة لهيئة الزكاة والضريبة والجمارك لكل ربع في ٢٠٢٥؟
sql: |
  SELECT
    date_part('quarter', sale_date) AS quarter,
    SUM(net_sar) AS taxable_sales_sar,
    SUM(vat_sar) AS output_vat_sar
  FROM sales_lines
  WHERE sale_date BETWEEN DATE '2025-01-01' AND DATE '2025-12-31'
  GROUP BY 1
  ORDER BY 1
source: user
tags:
  - arabic
  - vat
  - zatca
---
EN: How much output VAT is owed to ZATCA for each quarter of 2025?
VAT is 15% of net_sar; quarterly totals match a quarterly VAT return.
