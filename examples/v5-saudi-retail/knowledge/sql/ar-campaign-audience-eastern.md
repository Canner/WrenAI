---
nl: كم عضو ذهبي وبلاتيني في المنطقة الشرقية موافق على استقبال الرسائل التسويقية؟
sql: |
  SELECT
    c.loyalty_tier,
    COUNT(*) AS members
  FROM customers c
  JOIN stores st ON c.home_store_id = st.store_id
  WHERE st.region_en = 'Eastern'
    AND c.loyalty_tier IN ('gold', 'platinum')
    AND c.marketing_opt_in = true
  GROUP BY c.loyalty_tier
  ORDER BY c.loyalty_tier
source: user
tags:
  - arabic
  - loyalty
  - pdpl
---
EN: How many gold and platinum members in the Eastern Province have consented to marketing messages?
Campaign audiences must filter marketing_opt_in = true (Saudi PDPL).
