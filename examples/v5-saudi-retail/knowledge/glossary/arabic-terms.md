# Arabic ↔ schema glossary

| Arabic term (as users type it) | Meaning | Column / expression |
|---|---|---|
| المبيعات، صافي المبيعات، الإيرادات | Net sales excl. VAT | `SUM(net_sar)` |
| المبيعات شامل الضريبة، المبلغ المدفوع | Sales incl. VAT | `SUM(total_sar)` |
| الضريبة، ضريبة القيمة المضافة، الضريبة المستحقة | Output VAT | `SUM(vat_sar)` |
| الخصومات، التخفيضات | Discounts | `SUM(discount_sar)` |
| عدد الفواتير، عدد العمليات، عدد الطلبات | Transactions | `COUNT(DISTINCT sale_id)` |
| متوسط الفاتورة، متوسط السلة | Average basket | `SUM(total_sar) / COUNT(DISTINCT sale_id)` |
| الكمية، عدد الحبات، عدد الوحدات | Units | `SUM(quantity)` |
| الفرع، الفروع | Store | `stores` |
| المدينة | City | `city_ar` / `city_en` |
| المنطقة | Region | `region_ar` / `region_en` |
| الفئة، القسم | Product category | `category_ar` / `category_en` |
| أعضاء الولاء، العملاء المسجلين | Loyalty members | `customer_id IS NOT NULL` |
| غير الأعضاء، العملاء العابرين | Walk-in customers | `customer_id IS NULL` |
| مدى | mada debit cards | `payment_method = 'mada'` |
| نقدي، كاش | Cash | `payment_method = 'cash'` |
| تابي، تمارا، اشتر الآن وادفع لاحقًا | Buy-now-pay-later | `payment_method = 'bnpl'` |
| أونلاين، المتجر الإلكتروني | Online channel | `channel = 'online'` |
| داخل الفرع | In-store channel | `channel = 'in_store'` |
| نهاية الأسبوع، الويكند | Friday and Saturday | `dayofweek(sale_date) IN (5, 6)` |
| رمضان، العيد، اليوم الوطني، يوم التأسيس | Seasons | see `knowledge/caveats/hijri-seasons.md` |
