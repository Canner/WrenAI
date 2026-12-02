---
defaults:
  - id: exclude-test-customers
    kind: exclude_rows
    column: customers.is_test
    exclude: true
    covers: {reaching: customers, via: many_to_one, except_models: [orders]}
    when: aggregated
---
# Canonical labels in the synthetic example

Use customer_channels.channel for canonical acquisition-channel groups. Its authored
mapping combines Facebook, Google and Email variants, preserves Organic, and calls
NULL or unmapped channels Unknown. Customer counts exclude customers.is_test.

Use order_reporting.platform for platform labels, and order_date for native date
buckets. This example defines the platform transition at 2026-01-01; it does not
represent a production migration date. Orders retain the existing order defaults.

These views declare no default guarantees: callers must still apply the required
filters. Never substitute the raw channel strings for a requested canonical report.
