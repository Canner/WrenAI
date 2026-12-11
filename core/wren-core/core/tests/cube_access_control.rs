//! Access control for cube queries.
//!
//! `cube_query_to_sql` only builds SQL text; callers such as the `wren cube`
//! CLI and the MCP `query_cube` tool then plan that text through the normal
//! MDL path. These tests run the same composition and check that the MDL
//! column- and row-level rules still hold when the SQL comes from a cube
//! definition instead of a user.

use std::collections::HashMap;
use std::sync::Arc;

use datafusion::assert_batches_eq;
use datafusion::common::Result;
use datafusion::prelude::SessionContext;
use serde_json::{json, Value};
use wren_core::mdl::builder::{
    ColumnBuilder, CubeBuilder, CubeDimensionBuilder, ManifestBuilder, MeasureBuilder,
    ModelBuilder, TimeDimensionBuilder, ViewBuilder,
};
use wren_core::mdl::context::{
    apply_wren_on_ctx_with_access_control, Mode, SessionPropertiesRef,
};
use wren_core::mdl::manifest::{ColumnLevelOperator, Manifest, SessionProperty};
use wren_core::mdl::{
    create_wren_ctx, cube_query_to_sql, transform_sql_with_ctx, AnalyzedWrenMDL,
    CubeQuery,
};
use wren_core::WrenAccessControlProvider;

fn manifest() -> Manifest {
    let hidden = |name: &str, r#type: &str| {
        ColumnBuilder::new(name, r#type)
            .column_level_access_control(
                "secret rule",
                vec![SessionProperty::new_required("level")],
                ColumnLevelOperator::Equals,
                "1",
            )
            .build()
    };
    ManifestBuilder::new()
        .catalog("wren")
        .schema("test")
        .model(
            ModelBuilder::new("items")
                .table_reference("items_remote")
                .column(ColumnBuilder::new("id", "int").build())
                .column(ColumnBuilder::new("tenant_id", "int").build())
                .column(ColumnBuilder::new("amount", "int").build())
                .column(ColumnBuilder::new("created_at", "timestamp").build())
                .column(hidden("secret", "string"))
                .column(hidden("hidden_at", "timestamp"))
                .column(
                    ColumnBuilder::new("label", "string")
                        .calculated(true)
                        .expression("secret")
                        .build(),
                )
                .primary_key("id")
                .add_row_level_access_control(
                    "tenant rule",
                    vec![SessionProperty::new_required("tenant")],
                    "tenant_id = @tenant",
                )
                .build(),
        )
        .view(
            ViewBuilder::new("item_view")
                .statement("SELECT id, amount, secret FROM items")
                .build(),
        )
        .cube(
            CubeBuilder::new("ItemsCube", "items")
                .measure(MeasureBuilder::new("item_count", "COUNT(id)", "number").build())
                .measure(
                    MeasureBuilder::new("total_amount", "SUM(amount)", "number").build(),
                )
                .measure(
                    MeasureBuilder::new("secret_max", "MAX(secret)", "string").build(),
                )
                .measure(
                    MeasureBuilder::new("secret_len", "MAX(LENGTH(secret))", "number")
                        .build(),
                )
                .measure(
                    MeasureBuilder::new(
                        "secret_len_per_item",
                        "secret_len / item_count",
                        "number",
                    )
                    .build(),
                )
                .measure(
                    MeasureBuilder::new(
                        "secret_subquery",
                        "(SELECT MAX(secret) FROM items)",
                        "string",
                    )
                    .build(),
                )
                .measure(MeasureBuilder::new("label_max", "MAX(label)", "string").build())
                .dimension(
                    CubeDimensionBuilder::new("tenant", "tenant_id", "number").build(),
                )
                .dimension(
                    CubeDimensionBuilder::new("secret_dim", "secret", "string").build(),
                )
                .dimension(
                    CubeDimensionBuilder::new("label_dim", "label", "string").build(),
                )
                .time_dimension(
                    TimeDimensionBuilder::new("created", "created_at", "timestamp")
                        .build(),
                )
                .time_dimension(
                    TimeDimensionBuilder::new("hidden_time", "hidden_at", "timestamp")
                        .build(),
                )
                .build(),
        )
        .cube(
            CubeBuilder::new("ItemViewCube", "item_view")
                .measure(MeasureBuilder::new("item_count", "COUNT(id)", "number").build())
                .measure(
                    MeasureBuilder::new("total_amount", "SUM(amount)", "number").build(),
                )
                .measure(
                    MeasureBuilder::new("secret_max", "MAX(secret)", "string").build(),
                )
                .build(),
        )
        .build()
}

fn properties(level: &str) -> SessionPropertiesRef {
    Arc::new(HashMap::from([
        ("level".into(), Some(level.into())),
        ("tenant".into(), Some("7".into())),
    ]))
}

fn query(value: Value) -> CubeQuery {
    serde_json::from_value(value).unwrap()
}

/// Build the cube SQL and plan it through MDL with the default provider,
/// as the CLI and MCP callers do.
async fn plan(cube: &CubeQuery, properties: SessionPropertiesRef) -> Result<String> {
    let manifest = manifest();
    let sql = cube_query_to_sql(cube, &manifest)?;
    let mdl = Arc::new(AnalyzedWrenMDL::analyze(
        manifest,
        Arc::clone(&properties),
        Mode::Unparse,
    )?);
    transform_sql_with_ctx(&create_wren_ctx(None, None), mdl, &[], properties, &sql).await
}

#[tokio::test]
async fn cube_members_cannot_read_a_denied_column() -> Result<()> {
    let cases = [
        (
            "measure",
            json!({"cube": "ItemsCube", "measures": ["secret_max"]}),
            "secret",
        ),
        (
            "measure wrapping the column in a function",
            json!({"cube": "ItemsCube", "measures": ["secret_len"]}),
            "secret",
        ),
        (
            "derived measure",
            json!({"cube": "ItemsCube", "measures": ["secret_len_per_item"]}),
            "secret",
        ),
        (
            "measure with a scalar subquery",
            json!({"cube": "ItemsCube", "measures": ["secret_subquery"]}),
            "secret",
        ),
        (
            "measure over a calculated column",
            json!({"cube": "ItemsCube", "measures": ["label_max"]}),
            "label",
        ),
        (
            "selected dimension",
            json!({
                "cube": "ItemsCube",
                "measures": ["item_count"],
                "dimensions": ["secret_dim"],
            }),
            "secret",
        ),
        (
            "dimension over a calculated column",
            json!({
                "cube": "ItemsCube",
                "measures": ["item_count"],
                "dimensions": ["label_dim"],
            }),
            "label",
        ),
        (
            "dimension used only in a filter",
            json!({
                "cube": "ItemsCube",
                "measures": ["item_count"],
                "filters": [
                    {"dimension": "secret_dim", "operator": "eq", "value": "x"}
                ],
            }),
            "secret",
        ),
        (
            "time dimension",
            json!({
                "cube": "ItemsCube",
                "measures": ["item_count"],
                "timeDimensions": [
                    {"dimension": "hidden_time", "granularity": "month"}
                ],
            }),
            "hidden_at",
        ),
        (
            "time dimension used only in a filter",
            json!({
                "cube": "ItemsCube",
                "measures": ["item_count"],
                "dimensions": ["tenant"],
                "filters": [
                    {"dimension": "hidden_time", "operator": "gte", "value": "2024-01-01"}
                ],
            }),
            "hidden_at",
        ),
        (
            "measure on a cube over a view",
            json!({"cube": "ItemViewCube", "measures": ["secret_max"]}),
            "secret",
        ),
    ];
    let mut failures = vec![];
    for (case, value, column) in cases {
        let cube = query(value);
        match plan(&cube, properties("0")).await {
            Ok(sql) => failures.push(format!("{case}: planned without access: {sql}")),
            Err(e) => {
                let error = e.to_string();
                if !(error.contains("Permission Denied")
                    && error.contains("secret rule")
                    && error.contains(&format!("\"{column}\"")))
                {
                    failures.push(format!("{case}: unexpected error: {error}"));
                }
            }
        }
        // The same query plans once the rule allows the column, so the denial
        // above comes from access control and not from an unplannable query.
        if let Err(e) = plan(&cube, properties("1")).await {
            failures.push(format!("{case}: failed with access: {e}"));
        }
    }
    assert!(failures.is_empty(), "{failures:#?}");
    Ok(())
}

#[tokio::test]
async fn cube_members_on_allowed_columns_plan_without_the_denied_column() -> Result<()> {
    let cube = query(json!({
        "cube": "ItemsCube",
        "measures": ["item_count", "total_amount"],
        "dimensions": ["tenant"],
        "timeDimensions": [{"dimension": "created", "granularity": "month"}],
    }));
    let sql = plan(&cube, properties("0")).await?;
    assert!(
        !sql.contains("secret") && !sql.contains("hidden_at"),
        "{sql}"
    );
    Ok(())
}

#[tokio::test]
async fn cube_queries_apply_the_row_level_filter() -> Result<()> {
    for cube in ["ItemsCube", "ItemViewCube"] {
        // The query itself never mentions tenant_id, so the predicate can
        // only come from the row-level rule. Level 1 grants the column rule,
        // which item_view needs because its statement selects `secret`.
        let sql = plan(
            &query(json!({"cube": cube, "measures": ["total_amount"]})),
            properties("1"),
        )
        .await?;
        assert!(
            sql.replace('"', "").contains("items.tenant_id = 7"),
            "{cube}: {sql}"
        );
    }
    Ok(())
}

#[tokio::test]
async fn cube_queries_fail_without_the_row_level_session_property() {
    let without_tenant: SessionPropertiesRef =
        Arc::new(HashMap::from([("level".into(), Some("1".into()))]));
    let error = plan(
        &query(json!({"cube": "ItemsCube", "measures": ["total_amount"]})),
        without_tenant,
    )
    .await
    .unwrap_err()
    .to_string();
    assert!(
        error.contains("tenant rule") && error.contains("tenant"),
        "{error}"
    );
}

#[tokio::test]
async fn cube_aggregates_only_count_rows_the_filter_allows() -> Result<()> {
    let base = SessionContext::new();
    let rows = base
        .sql(
            "SELECT * FROM (VALUES \
             (1, 7, 10, TIMESTAMP '2024-01-01 00:00:00', 'a', TIMESTAMP '2024-01-01 00:00:00'), \
             (2, 7, 20, TIMESTAMP '2024-01-02 00:00:00', 'b', TIMESTAMP '2024-01-02 00:00:00'), \
             (3, 8, 300, TIMESTAMP '2024-01-03 00:00:00', 'c', TIMESTAMP '2024-01-03 00:00:00')) \
             AS t(id, tenant_id, amount, created_at, secret, hidden_at)",
        )
        .await?
        .into_view();
    let manifest = manifest();
    let sql = cube_query_to_sql(
        &query(json!({
            "cube": "ItemsCube",
            "measures": ["item_count", "total_amount"],
        })),
        &manifest,
    )?;
    let mdl = Arc::new(AnalyzedWrenMDL::analyze_with_tables(
        manifest,
        HashMap::from([("items_remote".into(), rows)]),
    )?);
    let ctx = apply_wren_on_ctx_with_access_control(
        &base,
        mdl,
        properties("0"),
        Mode::LocalRuntime,
        Arc::new(WrenAccessControlProvider),
    )
    .await?;
    let batches = ctx.sql(&sql).await?.collect().await?;
    assert_batches_eq!(
        [
            "+------------+--------------+",
            "| item_count | total_amount |",
            "+------------+--------------+",
            "| 2          | 30           |",
            "+------------+--------------+",
        ],
        &batches
    );
    Ok(())
}
