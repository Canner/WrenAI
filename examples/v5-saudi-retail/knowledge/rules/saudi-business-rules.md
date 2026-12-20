# Saudi retail business rules

## Money and tax
- All amounts are in Saudi riyals (SAR / ر.س). Never convert to USD unless asked.
- "Sales", "revenue", "المبيعات" and "صافي المبيعات" mean `net_sar` (excluding VAT) unless the user says "including VAT" / "شامل الضريبة", in which case use `total_sar`.
- VAT (ضريبة القيمة المضافة) is 15% of `net_sar` and is stored in `vat_sar`. VAT questions are about amounts owed to ZATCA (هيئة الزكاة والضريبة والجمارك).
- Number of transactions, receipts or invoices (عدد الفواتير / العمليات) is `COUNT(DISTINCT sale_id)`, never `COUNT(*)` on `sales_lines`.
- Average basket / average invoice value (متوسط الفاتورة) is `SUM(total_sar) / COUNT(DISTINCT sale_id)` unless the user asks for it excluding VAT.

## Calendar
- The Saudi weekend is **Friday and Saturday** (in DuckDB `dayofweek`: 5 and 6). Sunday is the first working day.
- Dates are Gregorian. Hijri seasons must be translated into Gregorian date ranges; see `knowledge/caveats/hijri-seasons.md`.
- Salaries are paid around the 27th of each month, so the last days of a month and the first two days of the next are busier ("salary week" / أسبوع الرواتب).

## Customers
- `customer_id` NULL means a walk-in (non-member) sale. Report it as "غير الأعضاء" / "walk-in", not as missing data.
- Only target members with `marketing_opt_in = true` for any campaign list, in line with the Saudi Personal Data Protection Law (PDPL / نظام حماية البيانات الشخصية).

## Language
- When the question is in Arabic, return Arabic labels (`city_ar`, `region_ar`, `category_ar`, `store_name_ar`, `product_name_ar`). When it is in English, use the `_en` columns.
- Match Arabic city names loosely: "مكة" = "مكة المكرمة", "المدينة" = "المدينة المنورة", "الشرقية" = "المنطقة الشرقية".
