These artifacts were generated with dbt-core 1.12.8 and dbt-snowflake 1.12.6
(run against the fakesnow emulator) using `dbt build` and `dbt docs generate`,
then trimmed to the fields consumed by the importer. schema.yml names the
columns in lower case and leaves them unquoted, so the catalog lists the
folded physical names (`CUSTOMER_ID`). `dim_customers.customer_id` has
`unique` and `not_null` tests; `fct_orders.customer_id` has a `relationships`
test targeting `dim_customers` with `field: customer_id`. Both columns carry a
description. All five dbt build results passed.
