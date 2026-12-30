//! Column names that are not plain identifiers (`"a b"`, `"a-b"`) are legal model columns, and the
//! calculated fields and relationships that read them plan: the planner quotes a column's name
//! wherever it builds an expression from it (the primary keys of a to-many calculation, the fields
//! a calculation reads through a relationship).

use std::collections::HashMap;
use std::sync::Arc;

use datafusion::common::Result;
use wren_core::mdl::builder::{
    ColumnBuilder, ManifestBuilder, ModelBuilder, RelationshipBuilder,
};
use wren_core::mdl::context::Mode;
use wren_core::mdl::manifest::{JoinType, Manifest};
use wren_core::mdl::{create_wren_ctx, transform_sql_with_ctx, AnalyzedWrenMDL};

/// `customer` keyed by `name`, `orders` joined to it on `name` in both directions, each model with
/// a calculated field over `name` and one through the relationship.
fn manifest(name: &str) -> Manifest {
    let quoted = format!("\"{name}\"");
    ManifestBuilder::new()
        .catalog("wren")
        .schema("test")
        .model(
            ModelBuilder::new("customer")
                .table_reference("customer")
                .column(ColumnBuilder::new(name, "varchar").build())
                .column(ColumnBuilder::new("label", "varchar").build())
                .column(
                    ColumnBuilder::new_calculated("tagged", "varchar")
                        .expression(&format!("{quoted} || 'x'"))
                        .build(),
                )
                .column(
                    ColumnBuilder::new_relationship(
                        "orders",
                        "orders",
                        "customer_orders",
                    )
                    .build(),
                )
                .column(
                    ColumnBuilder::new_calculated("total", "bigint")
                        .expression("sum(orders.amount)")
                        .build(),
                )
                .primary_key(name)
                .build(),
        )
        .model(
            ModelBuilder::new("orders")
                .table_reference("orders")
                .column(ColumnBuilder::new("id", "bigint").build())
                .column(ColumnBuilder::new(name, "varchar").build())
                .column(ColumnBuilder::new("amount", "bigint").build())
                .column(
                    ColumnBuilder::new_relationship(
                        "customer",
                        "customer",
                        "customer_orders",
                    )
                    .build(),
                )
                .column(
                    ColumnBuilder::new_calculated("customer_label", "varchar")
                        .expression("customer.label")
                        .build(),
                )
                .primary_key("id")
                .build(),
        )
        .relationship(
            RelationshipBuilder::new("customer_orders")
                .model("customer")
                .model("orders")
                .join_type(JoinType::OneToMany)
                .condition(&format!("customer.{quoted} = orders.{quoted}"))
                .build(),
        )
        .build()
}

async fn plan(name: &str, sql: &str) -> Result<String> {
    let mdl = Arc::new(AnalyzedWrenMDL::analyze(
        manifest(name),
        Arc::new(HashMap::new()),
        Mode::Unparse,
    )?);
    transform_sql_with_ctx(
        &create_wren_ctx(None, None),
        mdl,
        &[],
        Arc::new(HashMap::new()),
        sql,
    )
    .await
}

#[tokio::test]
async fn calculated_fields_and_relationships_over_quoted_names() -> Result<()> {
    for name in ["a b", "a-b", "고객 번호"] {
        let quoted = format!("\"{name}\"");
        for sql in [
            // A calculated field reading the column.
            "SELECT tagged FROM customer",
            // A calculated field reading through a relationship whose condition names the column.
            "SELECT customer_label FROM orders",
            // A to-many calculation: grouped by the model's primary key, the column.
            "SELECT total FROM customer",
        ] {
            let planned = plan(name, sql)
                .await
                .unwrap_or_else(|e| panic!("{name}: {sql}: {e}"));
            assert!(planned.contains(&quoted), "{name}: {sql}: {planned}");
        }
    }
    Ok(())
}
