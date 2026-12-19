use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet, HashMap, VecDeque};
use std::fmt;
use std::fmt::{Debug, Formatter};
use std::hash::Hash;
use std::sync::Arc;

use datafusion::arrow::datatypes::Field;
use datafusion::common::{
    internal_datafusion_err, internal_err, plan_err, Column as DFColumn, DFSchema,
    DFSchemaRef, TableReference,
};
use datafusion::error::{DataFusionError, Result};
use datafusion::logical_expr::expr::WildcardOptions;
use datafusion::logical_expr::utils::find_aggregate_exprs;
use datafusion::logical_expr::{
    col, Expr, Extension, LogicalPlan, UserDefinedLogicalNode, UserDefinedLogicalNodeCore,
};
use log::debug;
use petgraph::algo::has_path_connecting;
use petgraph::graph::NodeIndex;
use petgraph::Graph;

use crate::logical_plan::analyze::access_control::provider::check_column_access;
use crate::logical_plan::analyze::RelationChain;
use crate::logical_plan::analyze::RelationChain::Start;
use crate::logical_plan::utils::{from_qualified_name, try_map_data_type};
use crate::mdl;
use crate::mdl::context::SessionPropertiesRef;
use crate::mdl::lineage::{aliased_column_names, DatasetLink, RelationNode};
use crate::mdl::manifest::{JoinType, Model};
use crate::mdl::utils::{
    create_remote_expr_for_model, create_wren_calculated_field_expr,
    create_wren_expr_for_model, is_dag, quoted,
};
use crate::mdl::Dataset;
use crate::mdl::{AnalyzedWrenMDL, ColumnReference, SessionStateRef};
use crate::{AccessControlProvider, AccessScope, ColumnAccessDecision};

#[derive(Debug)]
pub(crate) enum WrenPlan {
    Calculation(Arc<CalculationPlanNode>),
}

impl WrenPlan {
    fn name(&self) -> &str {
        match self {
            WrenPlan::Calculation(node) => node.calculation.column.name(),
        }
    }

    fn as_ref(&self) -> Arc<dyn UserDefinedLogicalNode> {
        match self {
            WrenPlan::Calculation(calculation) => Arc::clone(calculation) as _,
        }
    }
}

/// [ModelPlanNode] is a logical plan node that represents a model. It contains the model name,
/// required fields, and the relation chain that connects the model with other models.
/// It only generates the top plan for the model, and the relation chain will generate the source plan.
///
/// `rlac_filter` carries the pre-parsed Row Level Access Control filter for this model.
/// Parsing happens during [`ModelAnalyzeRule`] (rather than during model generation) so that
/// any subqueries embedded in the condition — e.g. `SELECT id FROM other_model WHERE ...` —
/// are visited by the same analyzer pass. That visitation rewrites their internal
/// `TableScan` references to `ModelPlanNode`s, allowing the referenced model's own RLAC
/// to apply transitively.
#[derive(PartialEq, Eq, Hash, Debug, Clone)]
pub(crate) struct ModelPlanNode {
    pub(crate) model: Arc<Model>,
    pub(crate) required_exprs: Vec<Expr>,
    pub(crate) relation_chain: Box<RelationChain>,
    schema_ref: DFSchemaRef,
    pub(crate) original_table_scan: Option<LogicalPlan>,
    pub(crate) rlac_filter: Option<Expr>,
}

impl ModelPlanNode {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        model: Arc<Model>,
        required_fields: Vec<Expr>,
        original_table_scan: Option<LogicalPlan>,
        analyzed_wren_mdl: Arc<AnalyzedWrenMDL>,
        session_state: SessionStateRef,
        properties: SessionPropertiesRef,
        access_control: Arc<dyn AccessControlProvider>,
        access_scope: AccessScope,
    ) -> Result<Self> {
        ModelPlanNodeBuilder::new(
            analyzed_wren_mdl,
            session_state,
            properties,
            access_control,
            access_scope,
        )
        .build(model, required_fields, original_table_scan)
    }

    pub fn plan_name(&self) -> &str {
        self.model.name()
    }
}

/// The builder of [ModelPlanNode] to build the plan for the model.
///
/// required_fields: The required ordered fields for the target model.
/// original_table_scan: The original table scan plan for the target model.
/// model_required_fields: The required fields for the source models.
/// required_calculation: The required calculation plan for the target model.
/// fields: The fields for the target model to build the schema of this plan.
/// analyzed_wren_mdl: The analyzed Wren MDL.
struct ModelPlanNodeBuilder {
    required_exprs_buffer: BTreeSet<OrdExpr>,
    directed_graph: Graph<RelationNode, DatasetLink>,
    model_required_fields: HashMap<TableReference, BTreeSet<OrdExpr>>,
    required_calculation: Vec<WrenPlan>,
    fields: VecDeque<(Option<TableReference>, Arc<Field>)>,
    analyzed_wren_mdl: Arc<AnalyzedWrenMDL>,
    session_state: SessionStateRef,
    properties: SessionPropertiesRef,
    access_control: Arc<dyn AccessControlProvider>,
    access_scope: AccessScope,
}

impl ModelPlanNodeBuilder {
    /// A plain physical column (no expression) the caller may read, used to scan
    /// the source when no other source field is required. `None` if there is none.
    fn row_retaining_column(&self, model: &Model) -> Result<Option<String>> {
        for column in model.get_physical_columns(false) {
            if column.is_calculated
                || column.expression.as_ref().is_some_and(|e| !e.trim().is_empty())
            {
                continue;
            }
            let decision = self.access_control.column_access(
                model.name(),
                &column,
                &self.properties,
                Some(Arc::clone(&self.analyzed_wren_mdl)),
            )?;
            if !matches!(decision, ColumnAccessDecision::Deny { .. }) {
                return Ok(Some(column.name().to_string()));
            }
        }
        Ok(None)
    }

    fn new(
        analyzed_wren_mdl: Arc<AnalyzedWrenMDL>,
        session_state: SessionStateRef,
        properties: SessionPropertiesRef,
        access_control: Arc<dyn AccessControlProvider>,
        access_scope: AccessScope,
    ) -> Self {
        Self {
            required_exprs_buffer: BTreeSet::new(),
            directed_graph: Graph::new(),
            model_required_fields: HashMap::new(),
            required_calculation: vec![],
            fields: VecDeque::new(),
            analyzed_wren_mdl,
            session_state,
            properties,
            access_control,
            access_scope,
        }
    }

    fn build(
        &mut self,
        model: Arc<Model>,
        required_fields: Vec<Expr>,
        original_table_scan: Option<LogicalPlan>,
    ) -> Result<ModelPlanNode> {
        let model_ref = TableReference::full(
            self.analyzed_wren_mdl.wren_mdl().catalog(),
            self.analyzed_wren_mdl.wren_mdl().schema(),
            model.name(),
        );

        let required_fields =
            self.add_required_access_control_columns(&model, required_fields)?;

        // `required_fields` could contain the hidden columns, so we need to get from all physical columns.
        let required_columns =
            model
                .get_physical_columns(false)
                .into_iter()
                .filter(|column| {
                    required_fields
                        .iter()
                        .any(|expr| is_required_column(expr, column.name()))
                });
        for column in required_columns {
            // Actually, it's only be checked in PermissionAnalyze mode.
            // In Unparse or LocalRuntime mode, an invalid column won't be registered in the table provider.
            // A column accessing will be failed by the column not found error.
            check_column_access(
                self.access_control.as_ref(),
                model.name(),
                &column,
                &self.properties,
                Some(Arc::clone(&self.analyzed_wren_mdl)),
            )?;

            if column.is_calculated {
                let expr = if column.expression.is_some() {
                    let column_rf = self
                        .analyzed_wren_mdl
                        .wren_mdl()
                        .get_column_reference(&from_qualified_name(
                            &self.analyzed_wren_mdl.wren_mdl(),
                            model.name(),
                            column.name(),
                        ));
                    let Some(column_rf) = column_rf else {
                        return plan_err!("Column reference not found for {:?}", column);
                    };
                    let expr = create_wren_calculated_field_expr(
                        column_rf,
                        Arc::clone(&self.analyzed_wren_mdl),
                        Arc::clone(&self.session_state),
                    )?;
                    let expr_plan = expr.alias(column.name());
                    expr_plan
                } else {
                    return plan_err!("Only support calculated field with expression");
                };

                let qualified_column = from_qualified_name(
                    &self.analyzed_wren_mdl.wren_mdl(),
                    model.name(),
                    column.name(),
                );

                let Some(column_graph) = self
                    .analyzed_wren_mdl
                    .lineage()
                    .required_dataset_topo
                    .get(&qualified_column)
                else {
                    return plan_err!(
                        "Required dataset not found for {}",
                        qualified_column
                    );
                };

                if self.is_to_many_calculation(expr.clone()) {
                    let calculation = self.create_partial_calculation(
                        model_ref.clone(),
                        Arc::clone(&column),
                        &qualified_column,
                        expr,
                    )?;
                    self.required_calculation.push(calculation);
                    // insert the primary key(s) to the required fields for join with the calculation
                    let pk_names = model.primary_keys();
                    if pk_names.is_empty() {
                        return plan_err!(
                            "Primary key not found for model {}. To use `TO_MANY` relationship, the primary key is required for the base model.",
                            model.name()
                        );
                    }
                    let required_fields = self
                        .model_required_fields
                        .entry(TableReference::full(
                            self.analyzed_wren_mdl.wren_mdl().catalog(),
                            self.analyzed_wren_mdl.wren_mdl().schema(),
                            model.name(),
                        ))
                        .or_default();
                    for pk in pk_names {
                        let Some(pk_column) = model.get_visible_column(pk) else {
                            return plan_err!(
                                "Primary key column {} not found for model {}",
                                pk,
                                model.name()
                            );
                        };
                        required_fields.insert(OrdExpr::new(Expr::Column(
                            DFColumn::from_qualified_name(format!(
                                "{}.{}",
                                quoted(model.name()),
                                quoted(pk_column.name()),
                            )),
                        )));
                    }
                } else {
                    merge_graph(&mut self.directed_graph, column_graph, model.name())?;
                    if self.is_contain_calculation_source(&qualified_column) {
                        collect_partial_model_plan_for_calculation(
                            Arc::clone(&self.analyzed_wren_mdl),
                            Arc::clone(&self.session_state),
                            &qualified_column,
                            &mut self.model_required_fields,
                        )?;
                    }
                    // Collect the column for building the partial model for the related model.
                    collect_partial_model_required_fields(
                        Arc::clone(&self.analyzed_wren_mdl),
                        Arc::clone(&self.session_state),
                        &qualified_column,
                        &mut self.model_required_fields,
                    )?;
                    self.required_exprs_buffer
                        .insert(OrdExpr::new(expr.clone()));
                    // Collect the column for building the source model
                    collect_model_required_fields(
                        Arc::clone(&self.analyzed_wren_mdl),
                        Arc::clone(&self.session_state),
                        Arc::clone(&self.properties),
                        &qualified_column,
                        &mut self.model_required_fields,
                        self.access_control.as_ref(),
                    )?;
                }
            } else {
                let expr_plan = get_remote_column_exp(
                    &column,
                    Arc::clone(&model),
                    Arc::clone(&self.analyzed_wren_mdl),
                    Arc::clone(&self.session_state),
                    Arc::clone(&self.properties),
                    self.access_control.as_ref(),
                )?;
                self.model_required_fields
                    .entry(model_ref.clone())
                    .or_default()
                    .insert(OrdExpr::new(expr_plan.clone()));
                let expr_plan = Expr::Column(DFColumn::from_qualified_name(format!(
                    "{}.{}",
                    quoted(model_ref.table()),
                    quoted(column.name()),
                )));
                self.required_exprs_buffer
                    .insert(OrdExpr::new(expr_plan.clone()));
            }
            self.fields.push_front((
                Some(TableReference::bare(quoted(model.name()))),
                Arc::new(Field::new(
                    column.name(),
                    try_map_data_type(&column.r#type)?,
                    column.not_null,
                )),
            ));
        }

        relation_node_index(
            &mut self.directed_graph,
            RelationNode::new(
                Dataset::Model(Arc::clone(&model)),
                model.name().to_string(),
                vec![],
            ),
            model.name(),
        )?;
        if !is_dag(&self.directed_graph) {
            return plan_err!("cyclic dependency detected: {}", model.name());
        }

        let schema_ref = DFSchemaRef::new(
            DFSchema::new_with_metadata(
                self.fields.iter().cloned().collect(),
                HashMap::new(),
            )
            .expect("create schema failed"),
        );

        let Some(start) = self.directed_graph.node_indices().next() else {
            return internal_err!("Model not found");
        };
        let Some(source) = self.directed_graph.node_weight(start) else {
            return internal_err!("Dataset not found");
        };
        let source = &source.dataset;

        let mut source_required_fields: Vec<Expr> = self
            .model_required_fields
            .get(&model_ref)
            .map(|c| c.iter().cloned().map(|c| c.expr).collect())
            .unwrap_or_default();
        let mut calculate_iter = self.required_calculation.iter();
        // A model whose required columns read none of its source fields (only
        // literal calculated columns) and need no calculation still scans its
        // source, so every row is kept.
        let source_chain = if !source_required_fields.is_empty()
            || required_fields.is_empty()
            || self.required_calculation.is_empty()
        {
            if source_required_fields.is_empty() && !required_fields.is_empty() {
                // Only literal calculated columns are read: keep the source rows
                // through one plain, accessible physical column. A wildcard would
                // plan every non-calculated expression, even unrelated ones the
                // query never reads.
                if let Some(column) = self.row_retaining_column(&model)? {
                    source_required_fields.push(Expr::Column(
                        datafusion::common::Column::from_name(column),
                    ));
                }
            }
            if required_fields.is_empty() || source_required_fields.is_empty() {
                source_required_fields.insert(
                    0,
                    // TODO: remove deprecated wildcard
                    #[allow(deprecated)]
                    Expr::Wildcard {
                        qualifier: None,
                        options: Box::new(WildcardOptions::default()),
                    },
                );
            }
            RelationChain::source(
                source,
                source_required_fields,
                Arc::clone(&self.analyzed_wren_mdl),
                Arc::clone(&self.session_state),
                Arc::clone(&self.properties),
                Arc::clone(&self.access_control),
            )?
        } else {
            let Some(first_calculation) = calculate_iter.next() else {
                return plan_err!("Calculation not found and no any required field");
            };
            Start(LogicalPlan::Extension(Extension {
                node: first_calculation.as_ref(),
            }))
        };

        let mut relation_chain = RelationChain::with_chain_with_access_control(
            source_chain,
            start,
            self.directed_graph.clone(),
            &self.model_required_fields.clone(),
            Arc::clone(&self.analyzed_wren_mdl),
            Arc::clone(&self.session_state),
            Arc::clone(&self.properties),
            Arc::clone(&self.access_control),
            self.access_scope,
        )?;

        for calculation_plan in calculate_iter {
            let target_ref = TableReference::bare(calculation_plan.name());
            let join_keys = model.primary_keys();
            if join_keys.is_empty() {
                return plan_err!(
                    "Model {} should have primary key for calculation",
                    model.name()
                );
            }
            // Join the calculation on every primary key column. The conjunction is
            // re-parsed downstream by `collect_join_keys`, so a composite key emits
            // `pk1 = pk1 AND pk2 = pk2`.
            let join_condition = join_keys
                .iter()
                .map(|join_key| {
                    format!(
                        "{}.{} = {}.{}",
                        quoted(model_ref.table()),
                        quoted(join_key),
                        quoted(target_ref.table()),
                        quoted(join_key),
                    )
                })
                .collect::<Vec<_>>()
                .join(" AND ");
            relation_chain = RelationChain::Chain(
                LogicalPlan::Extension(Extension {
                    node: calculation_plan.as_ref(),
                }),
                JoinType::OneToOne,
                join_condition,
                Box::new(relation_chain),
            );
        }

        let rlac_filter = self.build_rlac_filter(&model)?;

        Ok(ModelPlanNode {
            model,
            required_exprs: self
                .required_exprs_buffer
                .iter()
                .cloned()
                .map(|oe| oe.expr)
                .collect(),
            relation_chain: Box::new(relation_chain),
            schema_ref,
            original_table_scan,
            rlac_filter,
        })
    }

    /// Ask the provider for this model's row filter. `None` means no restriction;
    /// an error rejects the model access.
    ///
    /// Note: subqueries inside the parsed expression may contain `TableScan`s that point at
    /// other Wren models — they remain unanalyzed here. [`ModelAnalyzeRule`] is responsible
    /// for recursively analyzing those subqueries (and for detecting cycles between RLAC
    /// rules that reference each other).
    fn build_rlac_filter(&self, model: &Arc<Model>) -> Result<Option<Expr>> {
        self.access_control.row_filter(
            model,
            &self.session_state,
            &self.properties,
            Some(Arc::clone(&self.analyzed_wren_mdl)),
            self.access_scope,
        )
    }

    fn add_required_access_control_columns(
        &self,
        model: &Model,
        mut required_fields: Vec<Expr>,
    ) -> Result<Vec<Expr>> {
        required_fields.extend(self.access_control.collect_required_fields(
            model,
            &self.session_state,
            &self.properties,
            Some(Arc::clone(&self.analyzed_wren_mdl)),
        )?);
        Ok(required_fields)
    }

    fn is_to_many_calculation(&self, expr: Expr) -> bool {
        !find_aggregate_exprs(&[expr]).is_empty()
    }

    fn is_contain_calculation_source(&self, qualified_column: &DFColumn) -> bool {
        self.analyzed_wren_mdl
            .lineage()
            .required_fields_map
            .get(qualified_column)
            .map(|required_columns| {
                required_columns.iter().any(|c| {
                    self.analyzed_wren_mdl
                        .wren_mdl()
                        .get_column_reference(c)
                        .filter(|r| r.column.is_calculated)
                        .is_some()
                })
            })
            .unwrap_or_default()
    }

    fn create_partial_calculation(
        &mut self,
        model_ref: TableReference,
        column: Arc<mdl::manifest::Column>,
        qualified_column: &DFColumn,
        col_expr: Expr,
    ) -> Result<WrenPlan> {
        let Some(column_graph) = self
            .analyzed_wren_mdl
            .lineage()
            .required_dataset_topo
            .get(qualified_column)
        else {
            return plan_err!("Required dataset not found for {}", qualified_column);
        };
        ensure_one_to_many_path(column_graph, qualified_column)?;

        // The calculation column is provided by the CalculationPlanNode.
        let _ = &self.required_exprs_buffer.insert(OrdExpr::new(col(format!(
            "{}.{}",
            quoted(column.name()),
            quoted(column.name()),
        ))));

        let mut partial_model_required_fields = HashMap::new();

        if self.is_contain_calculation_source(qualified_column) {
            collect_partial_model_plan_for_calculation(
                Arc::clone(&self.analyzed_wren_mdl),
                Arc::clone(&self.session_state),
                qualified_column,
                &mut partial_model_required_fields,
            )?;
        }

        collect_partial_model_required_fields(
            Arc::clone(&self.analyzed_wren_mdl),
            Arc::clone(&self.session_state),
            qualified_column,
            &mut partial_model_required_fields,
        )?;

        // Default use the primary key of the model as the required field for the partial model if there is no any required field. It's always used when the `TO_MANY` calculation is used,
        // because the result of `TO_MANY` calculation is always grouped by the primary key of the source model.
        let Some(model) = self
            .analyzed_wren_mdl
            .wren_mdl()
            .get_model(model_ref.table())
        else {
            return plan_err!("Model not found for {}", model_ref);
        };

        for primary_key_column in model
            .primary_keys()
            .into_iter()
            .filter_map(|pk| model.get_column(pk))
        {
            let expr = create_wren_expr_for_model(
                &primary_key_column.name,
                Arc::clone(&model),
                Arc::clone(&self.session_state),
            )?;

            partial_model_required_fields
                .entry(model_ref.clone())
                .or_default()
                .insert(OrdExpr::with_column(expr, Arc::clone(&column)));
        }

        let Some(start) = column_graph.node_indices().next() else {
            return internal_err!("Model not found for {}", qualified_column);
        };
        let source_required_fields = partial_model_required_fields
            .get(&model_ref)
            .map(|c| c.iter().cloned().map(|c| c.expr).collect())
            .unwrap_or_default();
        let Some(source) = column_graph.node_weight(start) else {
            return internal_err!("Dataset not found for {}", qualified_column);
        };
        let source = &source.dataset;

        let source_chain = RelationChain::source(
            source,
            source_required_fields,
            Arc::clone(&self.analyzed_wren_mdl),
            Arc::clone(&self.session_state),
            Arc::clone(&self.properties),
            Arc::clone(&self.access_control),
        )?;

        let partial_chain = RelationChain::with_chain_with_access_control(
            source_chain,
            start,
            column_graph.clone(),
            &partial_model_required_fields,
            Arc::clone(&self.analyzed_wren_mdl),
            Arc::clone(&self.session_state),
            Arc::clone(&self.properties),
            Arc::clone(&self.access_control),
            self.access_scope,
        )?;
        let Some(column_rf) = self
            .analyzed_wren_mdl
            .wren_mdl()
            .get_column_reference(qualified_column)
        else {
            return plan_err!("Column reference not found for {:?}", column);
        };
        Ok(WrenPlan::Calculation(Arc::new(CalculationPlanNode::new(
            column_rf,
            col_expr,
            partial_chain,
            Arc::clone(&self.session_state),
        )?)))
    }
}

/// An aggregate is grouped after every relationship of its field is joined, so two to-many joins on separate
/// paths would multiply each other's rows. Refuse them unless one continues the other.
fn ensure_one_to_many_path(
    graph: &Graph<RelationNode, DatasetLink>,
    qualified_column: &DFColumn,
) -> Result<()> {
    let to_many: Vec<_> = graph
        .edge_indices()
        .filter(|edge| !graph[*edge].join_type.is_to_one())
        .filter_map(|edge| graph.edge_endpoints(edge))
        .collect();
    for (i, (source, target)) in to_many.iter().enumerate() {
        for (other_source, other_target) in &to_many[i + 1..] {
            if !has_path_connecting(graph, *target, *other_source, None)
                && !has_path_connecting(graph, *other_target, *source, None)
            {
                let qualified = |node: NodeIndex| {
                    std::iter::once(
                        qualified_column.relation.as_ref().map_or("", |r| r.table()),
                    )
                    .chain(graph[node].path.iter().map(String::as_str))
                    .collect::<Vec<_>>()
                    .join(".")
                };
                return plan_err!(
                    "calculated field {} aggregates through two to-many relationship paths, {} and {}; use one calculated field per path",
                    qualified_column.name,
                    qualified(*target),
                    qualified(*other_target)
                );
            }
        }
    }
    Ok(())
}

#[inline]
fn is_required_column(expr: &Expr, name: &str) -> bool {
    match expr {
        Expr::Column(column_expr) => column_expr.name() == name,
        Expr::OuterReferenceColumn(_, column) => column.name() == name,
        Expr::Alias(alias) => is_required_column(&alias.expr, name),
        _ => false,
    }
}

/// Collect the fields for the calculation plan.
/// It collects the only calculated fields for the calculation plan.
fn collect_partial_model_plan_for_calculation(
    analyzed_wren_mdl: Arc<AnalyzedWrenMDL>,
    session_state_ref: SessionStateRef,
    qualified_column: &DFColumn,
    required_fields: &mut HashMap<TableReference, BTreeSet<OrdExpr>>,
) -> Result<()> {
    let Some(set) = analyzed_wren_mdl
        .lineage()
        .relation_fields_map
        .get(qualified_column)
    else {
        return plan_err!("Required fields not found for {}", qualified_column);
    };

    for field in set {
        let c = &field.column;
        let relation_ref = &relation_alias_ref(&analyzed_wren_mdl, &field.alias);
        let Some(ColumnReference { dataset, column }) =
            analyzed_wren_mdl.wren_mdl().get_column_reference(c)
        else {
            return plan_err!("Column reference not found for {}", c);
        };

        if column.is_calculated {
            let expr = create_wren_expr_for_model(
                &c.name,
                dataset.try_as_model().unwrap(),
                Arc::clone(&session_state_ref),
            )?;
            required_fields
                .entry(relation_ref.clone())
                .or_default()
                .insert(OrdExpr::with_column(
                    expr.alias(qualified_column.name.clone()),
                    Arc::clone(&column),
                ));
        }
    }
    Ok(())
}

/// Collect the required fields for the partial model used by another model throguh the relationship.
/// It collects the non-calculated fields for the he partial model used by another model.
fn collect_partial_model_required_fields(
    analyzed_wren_mdl: Arc<AnalyzedWrenMDL>,
    session_state_ref: SessionStateRef,
    qualified_column: &DFColumn,
    required_fields: &mut HashMap<TableReference, BTreeSet<OrdExpr>>,
) -> Result<()> {
    let Some(set) = analyzed_wren_mdl
        .lineage()
        .relation_fields_map
        .get(qualified_column)
    else {
        return plan_err!("Required fields not found for {}", qualified_column);
    };

    for field in set {
        let c = &field.column;
        let relation_ref = &relation_alias_ref(&analyzed_wren_mdl, &field.alias);
        let Some(ColumnReference { dataset, column }) =
            analyzed_wren_mdl.wren_mdl().get_column_reference(c)
        else {
            return plan_err!("Column reference not found for {}", c);
        };
        if !column.is_calculated {
            let expr = create_wren_expr_for_model(
                &c.name,
                dataset.try_as_model().ok_or_else(|| {
                    internal_datafusion_err!("Only support model as source dataset")
                })?,
                Arc::clone(&session_state_ref),
            )?;
            required_fields
                .entry(relation_ref.clone())
                .or_default()
                .insert(OrdExpr::with_column(expr, Arc::clone(&column)));
        }
    }
    Ok(())
}

/// Collect the required field for the model plan.
/// It collect the calculated fields for building the calculation plan.
/// It collects the non-calculated source column for building the model source plan.
fn collect_model_required_fields(
    analyzed_wren_mdl: Arc<AnalyzedWrenMDL>,
    session_state_ref: SessionStateRef,
    session_properties: SessionPropertiesRef,
    qualified_column: &DFColumn,
    required_fields: &mut HashMap<TableReference, BTreeSet<OrdExpr>>,
    access_control: &dyn AccessControlProvider,
) -> Result<()> {
    let Some(set) = analyzed_wren_mdl
        .lineage()
        .relation_fields_map
        .get(qualified_column)
    else {
        return plan_err!("Required fields not found for {}", qualified_column);
    };
    debug!("Required fields: {set:?}");
    for field in set {
        let c = &field.column;
        let relation_ref = &relation_alias_ref(&analyzed_wren_mdl, &field.alias);
        let Some(ColumnReference { dataset, column }) =
            analyzed_wren_mdl.wren_mdl().get_column_reference(c)
        else {
            return plan_err!("Column reference not found for {c}");
        };
        let Dataset::Model(m) = dataset;
        if column.is_calculated {
            let expr_plan = if let Some(expression) = &column.expression {
                let Ok(expr) = create_wren_expr_for_model(
                    expression,
                    Arc::clone(&m),
                    Arc::clone(&session_state_ref),
                ) else {
                    // skip the semantic expression (e.g. calculated field or relationship column)
                    debug!(
                        "Error creating expression for calculated field: {expression}"
                    );
                    continue;
                };
                expr
            } else {
                return plan_err!("Only support calculated field with expression");
            }
            .alias(column.name.clone());
            debug!("Required Calculated field: {}", expr_plan);
            required_fields
                .entry(relation_ref.clone())
                .or_default()
                .insert(OrdExpr::with_column(expr_plan, column));
        } else {
            let expr_plan = get_remote_column_exp(
                &column,
                Arc::clone(&m),
                Arc::clone(&analyzed_wren_mdl),
                Arc::clone(&session_state_ref),
                Arc::clone(&session_properties),
                access_control,
            )?;
            debug!("Required field: {}", expr_plan);
            required_fields
                .entry(relation_ref.clone())
                .or_default()
                .insert(OrdExpr::with_column(expr_plan, column));
        }
    }
    Ok(())
}

fn get_remote_column_exp(
    column: &mdl::manifest::Column,
    model: Arc<Model>,
    analyzed_wren_mdl: Arc<AnalyzedWrenMDL>,
    session_state_ref: SessionStateRef,
    session_properties: SessionPropertiesRef,
    access_control: &dyn AccessControlProvider,
) -> Result<Expr> {
    // Actually, it's only be checked in PermissionAnalyze mode.
    // In Unparse or LocalRuntime mode, an invalid column won't be registered in the table provider.
    // A column accessing will be failed by the column not found error.
    check_column_access(
        access_control,
        model.name(),
        column,
        &session_properties,
        Some(Arc::clone(&analyzed_wren_mdl)),
    )?;
    let expr = if let Some(expression) = &column.expression {
        create_remote_expr_for_model(
            expression,
            model,
            analyzed_wren_mdl,
            session_state_ref,
        )?
    } else {
        create_remote_expr_for_model(
            quoted(&column.name).as_str(),
            model,
            analyzed_wren_mdl,
            session_state_ref,
        )?
    };
    Ok(expr.alias(column.name.clone()))
}

#[derive(Eq, PartialEq, Debug, Hash, Clone)]
pub struct OrdExpr {
    pub(crate) expr: Expr,
    pub(crate) column: Option<Arc<mdl::manifest::Column>>,
}

impl OrdExpr {
    pub(crate) fn new(expr: Expr) -> Self {
        Self { expr, column: None }
    }

    pub(crate) fn with_column(
        expr: Expr,
        calculated_alias: Arc<mdl::manifest::Column>,
    ) -> Self {
        Self {
            expr,
            column: Some(calculated_alias),
        }
    }
}

impl PartialOrd<Self> for OrdExpr {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for OrdExpr {
    fn cmp(&self, other: &Self) -> Ordering {
        self.expr.to_string().cmp(&other.expr.to_string())
    }
}

impl From<OrdExpr> for Expr {
    fn from(val: OrdExpr) -> Self {
        val.expr
    }
}

/// Merge a calculated field's relation graph into the model's. A relation alias names one join, so the fields
/// that reach the same alias share its node and edge, and fields that reach other aliases branch off.
fn merge_graph(
    graph: &mut Graph<RelationNode, DatasetLink>,
    new_graph: &Graph<RelationNode, DatasetLink>,
    root: &str,
) -> Result<()> {
    let mut node_map = HashMap::new();
    for node in new_graph.node_indices() {
        let new_node = relation_node_index(graph, new_graph[node].clone(), root)?;
        node_map.insert(node, new_node);
    }

    for edge in new_graph.edge_indices() {
        let Some((source, target)) = new_graph.edge_endpoints(edge) else {
            return internal_err!("Edge not found");
        };
        let (Some(source), Some(target)) = (node_map.get(&source), node_map.get(&target))
        else {
            return internal_err!("Node not found");
        };
        // Fields that reach the same alias share its join; one pair of aliases
        // is joined by one relationship, so a different link is a bug.
        if let Some(existing_edge) = graph.find_edge(*source, *target) {
            let existing_link = &graph[existing_edge];
            let incoming_link = &new_graph[edge];
            if existing_link != incoming_link {
                return internal_err!(
                    "Relation '{}' to '{}' is joined by both '{}' and '{}'",
                    graph[*source].alias,
                    graph[*target].alias,
                    existing_link,
                    incoming_link
                );
            }
        } else {
            graph.add_edge(*source, *target, new_graph[edge].clone());
        }
    }
    Ok(())
}

/// The index of the node joined under `node`'s alias, added if the graph has none yet. `root` is the model
/// the graph's relationship paths start from.
fn relation_node_index(
    graph: &mut Graph<RelationNode, DatasetLink>,
    node: RelationNode,
    root: &str,
) -> Result<NodeIndex> {
    match graph
        .node_indices()
        .find(|index| graph[*index].alias == node.alias)
    {
        Some(index) => {
            graph[index].ensure_same_path(root, &node.path)?;
            Ok(index)
        }
        None => Ok(graph.add_node(node)),
    }
}

/// The table reference a relation alias is collected under, the same as the model's when it is not aliased.
fn relation_alias_ref(
    analyzed_wren_mdl: &AnalyzedWrenMDL,
    alias: &str,
) -> TableReference {
    TableReference::full(
        analyzed_wren_mdl.wren_mdl().catalog(),
        analyzed_wren_mdl.wren_mdl().schema(),
        alias,
    )
}

impl PartialOrd for ModelPlanNode {
    fn partial_cmp(&self, _other: &Self) -> Option<Ordering> {
        None
    }
}

impl UserDefinedLogicalNodeCore for ModelPlanNode {
    fn name(&self) -> &str {
        "Model"
    }

    fn inputs(&self) -> Vec<&LogicalPlan> {
        vec![]
    }

    fn schema(&self) -> &DFSchemaRef {
        &self.schema_ref
    }

    fn expressions(&self) -> Vec<Expr> {
        // First emit one column reference per output field so the node's schema width
        // matches `expressions()` length (DataFusion uses this for validation).
        // Then append the RLAC filter — exposing it here lets `map_subqueries` walk into
        // any subqueries inside the filter so they get the same analyzer treatment as
        // subqueries in the outer plan.
        let mut exprs: Vec<Expr> = self
            .schema_ref
            .fields()
            .iter()
            .map(|field| col(field.name()))
            .collect();
        if let Some(filter) = &self.rlac_filter {
            exprs.push(filter.clone());
        }
        exprs
    }

    fn fmt_for_explain(&self, f: &mut fmt::Formatter) -> fmt::Result {
        write!(
            f,
            "Model: name={}, schema={}",
            self.model.name(),
            self.schema_ref
        )
    }

    fn with_exprs_and_inputs(
        &self,
        exprs: Vec<Expr>,
        _: Vec<LogicalPlan>,
    ) -> datafusion::common::Result<Self> {
        // `expressions()` returns one `col(field)` per schema field followed by the
        // optional RLAC filter. After DataFusion's traversal callbacks (e.g.
        // `map_subqueries`) rewrite individual expressions, we need to put the updated
        // RLAC filter back. The column refs are stable — only the trailing filter (if
        // present) carries any meaningful change.
        //
        // Guard against a count mismatch: if DataFusion ever changes its traversal API
        // and passes fewer expressions than we emitted, silently dropping `rlac_filter`
        // would bypass row-level access control. Surface it as an internal error so the
        // regression is caught immediately.
        let field_count = self.schema_ref.fields().len();
        let rlac_filter = if self.rlac_filter.is_some() {
            if exprs.len() <= field_count {
                return internal_err!(
                    "ModelPlanNode::with_exprs_and_inputs received {} expressions but \
                     expected at least {} (field count + 1 for rlac_filter); dropping \
                     the filter would silently bypass row-level access control",
                    exprs.len(),
                    field_count + 1
                );
            }
            exprs.get(field_count).cloned()
        } else {
            None
        };
        Ok(ModelPlanNode {
            model: self.model.clone(),
            required_exprs: self.required_exprs.clone(),
            relation_chain: self.relation_chain.clone(),
            schema_ref: self.schema_ref.clone(),
            original_table_scan: self.original_table_scan.clone(),
            rlac_filter,
        })
    }
}

/// [ModelSourceNode] is a logical plan node that represents a model source. It contains the model name,
/// required fields, and the schema of the model. It responsible for generating the source plan to scan the
/// remote table. It will be used in the relation chain to generate the join or source plan.
#[derive(PartialEq, Eq, Hash, Debug, Clone)]
pub struct ModelSourceNode {
    pub model_name: String,
    pub required_exprs: Vec<Expr>,
    pub schema_ref: DFSchemaRef,
    pub original_table_scan: Option<LogicalPlan>,
}

impl ModelSourceNode {
    pub fn new(
        model: Arc<Model>,
        required_exprs: Vec<Expr>,
        analyzed_wren_mdl: Arc<AnalyzedWrenMDL>,
        session_state_ref: SessionStateRef,
        session_properties: SessionPropertiesRef,
        original_table_scan: Option<LogicalPlan>,
        access_control: Arc<dyn AccessControlProvider>,
    ) -> Result<Self> {
        let mut required_exprs_buffer = BTreeSet::new();
        let mut fields_buffer = BTreeSet::new();
        for expr in required_exprs.iter() {
            // TODO: remove deprecated wildcard
            #[allow(deprecated)]
            if let Expr::Wildcard { qualifier, .. } = expr {
                let model = if let Some(model) = qualifier {
                    let Some(model) =
                        analyzed_wren_mdl.wren_mdl.get_model(&format!("{model}"))
                    else {
                        return plan_err!("Model not found {}", &model);
                    };
                    model
                } else {
                    Arc::clone(&model)
                };
                for column in model.get_physical_columns(false).into_iter() {
                    // skip the calculated field
                    if column.is_calculated {
                        continue;
                    }
                    // Prune columns the caller cannot access under column-level
                    // security instead of denying. This is an *implicit* all-columns
                    // expansion: the scan reached `ModelPlanNodeBuilder` with no
                    // required fields (a `count(*)`-shaped query), so a wildcard was
                    // substituted for them. A protected column the query never
                    // explicitly selected must be dropped here — matching `SELECT *`
                    // semantics — not turned into a hard permission error. Explicit
                    // references still deny, because they arrive as named required
                    // fields (the non-wildcard branch / ModelPlanNodeBuilder::build),
                    // not here.
                    if matches!(
                        access_control.column_access(
                            model.name(),
                            &column,
                            &session_properties,
                            Some(Arc::clone(&analyzed_wren_mdl)),
                        )?,
                        ColumnAccessDecision::Deny { .. }
                    ) {
                        continue;
                    }
                    fields_buffer.insert((
                        Some(TableReference::bare(quoted(model.name()))),
                        Arc::new(Field::new(
                            column.name(),
                            try_map_data_type(&column.r#type)?,
                            column.not_null,
                        )),
                    ));
                    required_exprs_buffer.insert(OrdExpr::new(get_remote_column_exp(
                        &column,
                        Arc::clone(&model),
                        Arc::clone(&analyzed_wren_mdl),
                        Arc::clone(&session_state_ref),
                        Arc::clone(&session_properties),
                        access_control.as_ref(),
                    )?));
                }
            } else {
                let Some(column) = model.get_physical_columns(false).into_iter().find(
                    |column| match expr {
                        Expr::Column(c) => c.name.as_str() == column.name(),
                        Expr::Alias(alias) => alias.name.as_str() == column.name(),
                        _ => false,
                    },
                ) else {
                    return plan_err!("Field not found {}", expr);
                };
                if column.is_calculated {
                    return plan_err!("should not use calculated field in source plan");
                } else {
                    let expr_plan = get_remote_column_exp(
                        &column,
                        Arc::clone(&model),
                        Arc::clone(&analyzed_wren_mdl),
                        Arc::clone(&session_state_ref),
                        Arc::clone(&session_properties),
                        access_control.as_ref(),
                    )?;
                    required_exprs_buffer.insert(OrdExpr::new(expr_plan.clone()));
                }

                fields_buffer.insert((
                    Some(TableReference::bare(quoted(model.name()))),
                    Arc::new(Field::new(
                        column.name(),
                        try_map_data_type(&column.r#type)?,
                        column.not_null,
                    )),
                ));
            }
        }

        let fields = fields_buffer.into_iter().collect::<Vec<_>>();
        let schema_ref = DFSchemaRef::new(
            DFSchema::new_with_metadata(fields, HashMap::new())
                .expect("create schema failed"),
        );
        let required_exprs = required_exprs_buffer
            .into_iter()
            .map(|e| e.expr)
            .collect::<Vec<_>>();
        Ok(ModelSourceNode {
            model_name: model.name().to_string(),
            required_exprs,
            schema_ref,
            original_table_scan,
        })
    }
}

impl PartialOrd for ModelSourceNode {
    fn partial_cmp(&self, _other: &Self) -> Option<Ordering> {
        None
    }
}

impl UserDefinedLogicalNodeCore for ModelSourceNode {
    fn name(&self) -> &str {
        "ModelSource"
    }

    fn inputs(&self) -> Vec<&LogicalPlan> {
        vec![]
    }

    fn schema(&self) -> &DFSchemaRef {
        &self.schema_ref
    }

    fn expressions(&self) -> Vec<Expr> {
        self.schema_ref
            .fields()
            .iter()
            .map(|field| col(field.name()))
            .collect()
    }

    fn fmt_for_explain(&self, f: &mut Formatter) -> fmt::Result {
        write!(f, "ModelSource: name={}", self.model_name)
    }

    fn with_exprs_and_inputs(&self, _: Vec<Expr>, _: Vec<LogicalPlan>) -> Result<Self> {
        Ok(ModelSourceNode {
            model_name: self.model_name.clone(),
            required_exprs: self.required_exprs.clone(),
            schema_ref: self.schema_ref.clone(),
            original_table_scan: self.original_table_scan.clone(),
        })
    }
}

#[derive(PartialEq, Eq, Hash, Debug, Clone)]
pub struct CalculationPlanNode {
    pub calculation: ColumnReference,
    pub relation_chain: RelationChain,
    pub dimensions: Vec<Expr>,
    pub measures: Vec<Expr>,
    schema_ref: DFSchemaRef,
}

impl CalculationPlanNode {
    pub fn new(
        calculation: ColumnReference,
        calculation_expr: Expr,
        relation_chain: RelationChain,
        session_state_ref: SessionStateRef,
    ) -> Result<Self> {
        let Some(model) = calculation.dataset.try_as_model() else {
            return plan_err!("Only support model as source dataset");
        };
        let pk_names = model.primary_keys();
        if pk_names.is_empty() {
            return plan_err!("Primary key not found");
        }
        let mut pk_columns = Vec::with_capacity(pk_names.len());
        for pk in pk_names {
            let Some(pk_column) = model.get_visible_column(pk) else {
                return plan_err!("Primary key not found");
            };
            pk_columns.push(pk_column);
        }

        // include calculation column and join key(s) (pk)
        let mut output_field = vec![Arc::new(Field::new(
            calculation.column.name(),
            try_map_data_type(&calculation.column.r#type)?,
            calculation.column.not_null,
        ))];
        for pk_column in &pk_columns {
            output_field.push(Arc::new(Field::new(
                pk_column.name(),
                try_map_data_type(&pk_column.r#type)?,
                pk_column.not_null,
            )));
        }
        let output_field = output_field
            .into_iter()
            .map(|f| (Some(TableReference::bare(quoted(model.name()))), f))
            .collect();
        let dimensions = pk_columns
            .iter()
            .map(|pk_column| {
                Ok(create_wren_expr_for_model(
                    &pk_column.name,
                    Arc::clone(&model),
                    Arc::clone(&session_state_ref),
                )?
                .alias(pk_column.name()))
            })
            .collect::<Result<Vec<_>>>()?;
        let schema_ref = DFSchemaRef::new(
            DFSchema::new_with_metadata(output_field, HashMap::new())
                .expect("create schema failed"),
        );
        Ok(Self {
            calculation,
            relation_chain,
            dimensions,
            measures: vec![calculation_expr],
            schema_ref,
        })
    }
}

impl PartialOrd for CalculationPlanNode {
    fn partial_cmp(&self, _other: &Self) -> Option<Ordering> {
        None
    }
}

impl UserDefinedLogicalNodeCore for CalculationPlanNode {
    fn name(&self) -> &str {
        "Calculation"
    }

    fn inputs(&self) -> Vec<&LogicalPlan> {
        vec![]
    }

    fn schema(&self) -> &DFSchemaRef {
        &self.schema_ref
    }

    fn expressions(&self) -> Vec<Expr> {
        self.schema_ref
            .fields()
            .iter()
            .map(|field| col(field.name()))
            .collect()
    }

    fn fmt_for_explain(&self, f: &mut Formatter) -> fmt::Result {
        write!(f, "Calculation: name={}", self.calculation.column.name)
    }

    fn with_exprs_and_inputs(
        &self,
        _: Vec<Expr>,
        _: Vec<LogicalPlan>,
    ) -> datafusion::common::Result<Self> {
        Ok(CalculationPlanNode {
            calculation: self.calculation.clone(),
            relation_chain: self.relation_chain.clone(),
            dimensions: self.dimensions.clone(),
            measures: self.measures.clone(),
            schema_ref: self.schema_ref.clone(),
        })
    }
}

/// [PartialModelPlanNode] is a logical plan node that represents a partial model.
/// When a calculation contains the calculation belong to another models, we should construct
/// a [PartialModelPlanNode] for the calculation.
#[derive(PartialEq, Eq, Hash, Debug, Clone)]
pub(crate) struct PartialModelPlanNode {
    pub model_node: ModelPlanNode,
    schema: DFSchemaRef,
    /// The relation alias the model is joined under, see [crate::mdl::lineage::RelationNode].
    pub alias: String,
    /// The model's own name of each column of [Self::schema] that is renamed under [Self::alias].
    source_columns: BTreeMap<String, String>,
}

impl PartialModelPlanNode {
    /// `schema` names the model's columns; under an alias other than the model's name they are renamed with
    /// [crate::mdl::lineage::aliased_column_name], so a model joined twice has distinct columns.
    pub(crate) fn new(
        model_node: ModelPlanNode,
        schema: DFSchemaRef,
        alias: String,
    ) -> Result<Self> {
        let model = model_node.plan_name().to_string();
        if alias == model {
            return Ok(Self {
                model_node,
                schema,
                alias,
                source_columns: BTreeMap::new(),
            });
        }
        let names = aliased_column_names(
            &alias,
            &model,
            schema.fields().iter().map(|f| f.name().as_str()),
        )?;
        let fields: Vec<Field> = schema
            .fields()
            .iter()
            .zip(&names)
            .map(|(f, (name, _))| f.as_ref().clone().with_name(name))
            .collect();
        let source_columns = names
            .iter()
            .map(|(name, column)| (name.clone(), column.to_string()))
            .collect();
        Ok(Self {
            model_node,
            schema: DFSchemaRef::new(DFSchema::try_from(
                datafusion::arrow::datatypes::Schema::new(fields),
            )?),
            alias,
            source_columns,
        })
    }

    /// The model's own name for a column of [Self::schema].
    pub(crate) fn source_column_name<'a>(&'a self, column: &'a str) -> &'a str {
        self.source_columns
            .get(column)
            .map(String::as_str)
            .unwrap_or(column)
    }
}

impl PartialOrd for PartialModelPlanNode {
    fn partial_cmp(&self, _other: &Self) -> Option<Ordering> {
        None
    }
}

impl UserDefinedLogicalNodeCore for PartialModelPlanNode {
    fn name(&self) -> &str {
        "PartialModel"
    }

    fn inputs(&self) -> Vec<&LogicalPlan> {
        vec![]
    }

    fn schema(&self) -> &DFSchemaRef {
        &self.schema
    }

    fn expressions(&self) -> Vec<Expr> {
        self.schema
            .fields()
            .iter()
            .map(|field| col(field.name()))
            .collect()
    }

    fn fmt_for_explain(&self, f: &mut Formatter) -> fmt::Result {
        write!(f, "PartialModel: name={}", self.model_node.model.name())
    }

    fn with_exprs_and_inputs(
        &self,
        _: Vec<Expr>,
        _: Vec<LogicalPlan>,
    ) -> datafusion::common::Result<Self> {
        Ok(PartialModelPlanNode {
            model_node: self.model_node.clone(),
            schema: self.schema.clone(),
            alias: self.alias.clone(),
            source_columns: self.source_columns.clone(),
        })
    }
}

/// A logical plan node representing a model whose source is a raw SQL query (`ref_sql`).
///
/// Instead of scanning a physical table, this node carries the original SQL string
/// and gets unparsed back into a subquery by [`SqlReferenceNodeUnparser`].
#[derive(PartialEq, Eq, Hash, Debug, Clone)]
pub struct SqlReferencePlanNode {
    pub sql: String,
    pub model_name: String,
    pub schema_ref: DFSchemaRef,
}

impl SqlReferencePlanNode {
    pub fn new(model: &Model, schema_ref: DFSchemaRef) -> Result<Self> {
        let sql = model.ref_sql().ok_or_else(|| {
            DataFusionError::Plan(format!(
                "Model '{}' has no ref_sql defined",
                model.name()
            ))
        })?;
        Ok(Self {
            sql: sql.to_string(),
            model_name: model.name().to_string(),
            schema_ref,
        })
    }
}

impl PartialOrd for SqlReferencePlanNode {
    fn partial_cmp(&self, _other: &Self) -> Option<Ordering> {
        None
    }
}

impl UserDefinedLogicalNodeCore for SqlReferencePlanNode {
    fn name(&self) -> &str {
        "SqlReference"
    }

    fn inputs(&self) -> Vec<&LogicalPlan> {
        vec![]
    }

    fn schema(&self) -> &DFSchemaRef {
        &self.schema_ref
    }

    fn expressions(&self) -> Vec<Expr> {
        self.schema_ref
            .fields()
            .iter()
            .map(|field| col(field.name()))
            .collect()
    }

    fn fmt_for_explain(&self, f: &mut Formatter) -> fmt::Result {
        write!(
            f,
            "SqlReference: model={}, sql={}",
            self.model_name, self.sql
        )
    }

    fn with_exprs_and_inputs(&self, _: Vec<Expr>, _: Vec<LogicalPlan>) -> Result<Self> {
        Ok(Self {
            sql: self.sql.clone(),
            model_name: self.model_name.clone(),
            schema_ref: self.schema_ref.clone(),
        })
    }
}
