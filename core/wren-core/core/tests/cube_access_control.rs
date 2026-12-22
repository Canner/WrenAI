//! Access control for cube queries.
//!
//! `cube_query_to_sql` only builds SQL text over MDL model names; callers such
//! as the `wren cube` CLI and the MCP `query_cube` tool then plan that text
//! through the normal MDL path, where column- and row-level rules apply. These
//! tests guard that the generated SQL stays inside the MDL layer: if the
//! generator ever emitted the physical table or expanded members itself, the
//! rules would be bypassed and these tests would fail.

use std::collections::HashMap;
use std::sync::Arc;

use datafusion::common::Result;
use serde_json::{json, Value};
use wren_core::mdl::builder::{
    ColumnBuilder, CubeBuilder, ManifestBuilder, MeasureBuilder, ModelBuilder,
};
use wren_core::mdl::context::{Mode, SessionPropertiesRef};
use wren_core::mdl::manifest::{ColumnLevelOperator, Manifest, SessionProperty};
use wren_core::mdl::{
    create_wren_ctx, cube_query_to_sql, transform_sql_with_ctx, AnalyzedWrenMDL,
    CubeQuery,
};

fn manifest() -> Manifest {
    ManifestBuilder::new()
        .catalog("wren")
        .schema("test")
        .model(
            ModelBuilder::new("items")
                .table_reference("items_remote")
                .column(ColumnBuilder::new("id", "int").build())
                .column(ColumnBuilder::new("tenant_id", "int").build())
                .column(ColumnBuilder::new("amount", "int").build())
                .column(
                    ColumnBuilder::new("secret", "string")
                        .column_level_access_control(
                            "secret rule",
                            vec![SessionProperty::new_required("level")],
                            ColumnLevelOperator::Equals,
                            "1",
                        )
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
        .cube(
            CubeBuilder::new("ItemsCube", "items")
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
async fn cube_measure_reading_a_denied_column_is_denied() -> Result<()> {
    let cube = query(json!({"cube": "ItemsCube", "measures": ["secret_max"]}));
    let error = plan(&cube, properties("0")).await.unwrap_err().to_string();
    assert!(
        error.contains(
            "Permission Denied: Access denied to column \"items\".\"secret\": \
             violates access control rule \"secret rule\""
        ),
        "{error}"
    );
    // The same query plans once the rule allows the column, so the denial
    // above comes from access control and not from an unplannable query.
    plan(&cube, properties("1")).await?;
    Ok(())
}

#[tokio::test]
async fn cube_query_applies_the_row_level_filter() -> Result<()> {
    // The query never mentions tenant_id, so the predicate can only come from
    // the row-level rule.
    let sql = plan(
        &query(json!({"cube": "ItemsCube", "measures": ["total_amount"]})),
        properties("0"),
    )
    .await?;
    assert!(
        sql.replace('"', "").contains("items.tenant_id = 7"),
        "{sql}"
    );
    Ok(())
}
