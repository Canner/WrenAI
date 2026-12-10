# Saudi retail: an Arabic-first Wren example

<div dir="rtl">

## مثال التجزئة السعودية: اسأل بياناتك بالعربي

مثال جاهز يوضح كيف يجاوب وكيل الذكاء الاصطناعي على أسئلة الأعمال **باللهجة السعودية والعربية الفصحى** عن طريق Wren، بدل ما يخمّن من أسماء الجداول.

البيانات لسلسلة تجزئة وهمية اسمها **"أسواق النخيل"** فيها ١٢ فرع في الرياض وجدة ومكة المكرمة والمدينة المنورة والدمام والخبر وأبها وبريدة وتبوك، ومبيعات سنة ٢٠٢٥ كاملة بالريال السعودي مع ضريبة القيمة المضافة ١٥٪.

**وش يميّز هذا المثال؟**

- **أسماء ثنائية اللغة:** المدن والمناطق والفئات والمنتجات محفوظة بالعربي والإنجليزي، والوكيل يرد بنفس لغة السؤال.
- **قواعد سعودية واضحة:** نهاية الأسبوع الجمعة والسبت، الضريبة ١٥٪ لهيئة الزكاة والضريبة والجمارك، المبالغ بالريال، أسبوع الرواتب، وطرق الدفع مثل مدى وتابي وتمارا.
- **المواسم الهجرية:** رمضان وعيد الفطر وعيد الأضحى محوّلة لتواريخ ميلادية، مع اليوم الوطني ويوم التأسيس والجمعة البيضاء.
- **حماية البيانات:** قوائم الحملات التسويقية تقتصر على العملاء الموافقين، تماشيًا مع نظام حماية البيانات الشخصية.
- **١٢ سؤال بالعربي مع استعلام SQL مُختبر** لكل سؤال، مثل:
  - كم صافي مبيعات فروع الرياض في رمضان ١٤٤٦؟
  - وش أكثر خمس فئات مبيعًا خلال رمضان؟
  - كم ضريبة القيمة المضافة المستحقة لكل ربع في ٢٠٢٥؟
  - قارن متوسط المبيعات اليومية في نهاية الأسبوع مع أيام الدوام

</div>

## What this example shows

Most text-to-SQL demos are English-only and assume a US calendar. This project
gives an AI agent the context it needs to answer **Arabic (including Saudi
colloquial) business questions** correctly:

| Context | Where it lives |
|---|---|
| Bilingual columns (`city_ar` / `city_en`, `category_ar` / `category_en`, …) with Arabic descriptions | `models/` |
| SAR, 15% VAT (ZATCA), Friday–Saturday weekend, salary week, walk-in vs member, PDPL consent | `knowledge/rules/saudi-business-rules.md` |
| Arabic business vocabulary → columns ("عدد الفواتير" → `COUNT(DISTINCT sale_id)`, "مدى" → `payment_method = 'mada'`) | `knowledge/glossary/arabic-terms.md` |
| Ramadan, Eid al-Fitr, Eid al-Adha, Founding Day, National Day, White Friday as Gregorian ranges | `knowledge/caveats/hijri-seasons.md` |
| 12 Arabic NL→SQL pairs, each with an English translation, all tested | `knowledge/sql/` |
| Retail KPIs: net sales, VAT, paid amount, discounts, units, transactions | `cubes/sales_metrics/` |
| One flattened, bilingual view for Arabic questions about cities, regions and categories | `views/sales_enriched/` |

## Dataset

"Nakheel Market" is fictional and fully synthetic (no real people or
companies). `seed/build_db.py` generates it deterministically:

| Table | Rows | Notes |
|---|---|---|
| `stores` | 12 | 9 cities, 7 regions; hypermarket / supermarket / express |
| `products` | 20 | Dates, coffee & cardamom, laban, Naimi lamb, Vimto, oud, Eid gift boxes… |
| `customers` | 1,200 | Loyalty tier, home store, marketing consent only, no personal data |
| `sales_lines` | ~440k | Every line of every receipt in 2025, SAR, 15% VAT, channel, payment method |

Seasonality is built in, so the questions have meaningful answers: dates and
Vimto spike in Ramadan, gift boxes in Eid al-Fitr, lamb in Eid al-Adha, and
traffic rises on Thursdays and Fridays, in salary week, on National Day and
during White Friday.

## Run it

```bash
pip install "wrenai[main]"            # DuckDB is included by default
cd examples/v5-saudi-retail

python seed/build_db.py               # → data/saudi_retail.duckdb (a few seconds)

cat > /tmp/saudi-profile.yml <<EOF
datasource: duckdb
url: $(pwd)/data
format: duckdb
EOF
wren profile add saudi-retail --from-file /tmp/saudi-profile.yml
wren context set-profile saudi-retail

wren context validate
wren context build
python seed/check_examples.py         # runs all 12 Arabic examples through Wren
```

Then ask in Arabic through your agent (with the `wren` skill installed), or
query directly:

```bash
wren --sql "SELECT city_ar, SUM(net_sar) AS net_sales_sar
            FROM sales_enriched GROUP BY city_ar ORDER BY 2 DESC"
```

```
        city_ar  net_sales_sar
         الرياض     6963132.75
            جدة     5843998.20
         الدمام     3556082.60
            ...
```

## Notes

- Hijri dates follow the Umm al-Qura calendar for 1446 AH. Confirm them
  before reusing the ranges for another year.
- A cube measure must not have the same name as a column of its base model
  (for example a measure named `vat_sar` over `sales_lines.vat_sar`): the
  engine then reports `circular dependency detected in measure expressions`.
  That is why the measures here are named `total_vat_sar` and
  `total_discount_sar`.
