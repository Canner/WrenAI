use crate::logical_plan::analyze::access_control::validate_clac_rule;
use crate::logical_plan::error::WrenError;
use crate::logical_plan::utils::{from_qualified_name_str, try_map_data_type};
use crate::mdl::builder::ManifestBuilder;
use crate::mdl::context::{apply_wren_on_ctx_with_access_control, Mode, WrenDataSource};
use crate::mdl::dialect::inner_dialect::get_inner_dialect;
use crate::mdl::function::{
    ByPassAggregateUDF, ByPassScalarUDF, ByPassWindowFunction, FunctionType,
    RemoteFunction,
};
use crate::mdl::manifest::{Column, Manifest, Model, View};
use crate::mdl::utils::{dequote_identifier, quoted, to_field};
use crate::DataFusionError;
use crate::{AccessControlProvider, WrenAccessControlProvider};
use context::SessionPropertiesRef;
use datafusion::arrow::datatypes::Field;
use datafusion::common::TableReference;
use datafusion::common::{internal_datafusion_err, plan_err};
use datafusion::datasource::TableProvider;
use datafusion::error::Result;
use datafusion::execution::context::SessionState;
use datafusion::execution::{SessionStateBuilder, SessionStateDefaults};
use datafusion::logical_expr::{AggregateUDF, ScalarUDF, WindowUDF};
use datafusion::prelude::{SessionConfig, SessionContext};
use datafusion::sql::parser::DFParser;
use datafusion::sql::sqlparser::ast::{
    visit_expressions_mut, visit_relations_mut, Expr, ExprWithAlias, Function, Ident,
    Statement, WindowFrame, WindowFrameBound, WindowFrameUnits, WindowType,
};
use datafusion::sql::sqlparser::dialect::dialect_from_str;
use datafusion::sql::unparser::Unparser;
pub use dataset::Dataset;
use dialect::WrenDialect;
use log::{debug, info, warn};
use manifest::Relationship;
use parking_lot::RwLock;
use std::hash::Hash;
use std::{collections::HashMap, sync::Arc};
use wren_core_base::mdl::DataSource;

pub mod builder {
    pub use wren_core_base::mdl::builder::*;
}
pub mod context;
pub(crate) mod cube;
pub use cube::{cube_query_to_sql, CubeOrderBy, CubeQuery, SortDirection};
pub(crate) mod dataset;
mod dialect;
pub mod function;
pub mod lineage;
pub mod manifest {
    pub use wren_core_base::mdl::manifest::*;
}
pub mod type_planner;
pub mod utils;

pub type SessionStateRef = Arc<RwLock<SessionState>>;

pub struct AnalyzedWrenMDL {
    pub wren_mdl: Arc<WrenMDL>,
    pub lineage: Arc<lineage::Lineage>,
}

impl Hash for AnalyzedWrenMDL {
    fn hash<H: std::hash::Hasher>(&self, state: &mut H) {
        self.wren_mdl.hash(state);
    }
}

impl Default for AnalyzedWrenMDL {
    fn default() -> Self {
        let manifest = ManifestBuilder::default().build();
        let wren_mdl = WrenMDL::new(manifest);
        let lineage = lineage::Lineage::new(&wren_mdl).unwrap();
        AnalyzedWrenMDL {
            wren_mdl: Arc::new(wren_mdl),
            lineage: Arc::new(lineage),
        }
    }
}

impl AnalyzedWrenMDL {
    pub fn analyze(
        manifest: Manifest,
        properties: SessionPropertiesRef,
        mode: Mode,
    ) -> Result<Self> {
        let wren_mdl = Arc::new(WrenMDL::infer_and_register_remote_table(
            manifest, properties, mode,
        )?);
        lineage::validate_cubes(&wren_mdl)?;
        let lineage = Arc::new(lineage::Lineage::new(&wren_mdl)?);
        Ok(AnalyzedWrenMDL { wren_mdl, lineage })
    }

    /// Infer the complete physical source schema for custom access control.
    ///
    /// This only prepares types and lineage; it does not authorize queries.
    /// Apply a provider using `apply_wren_on_ctx_with_access_control` or
    /// `transform_sql_with_ctx_with_access_control` before planning a query.
    /// Keeping physical columns here lets the selected provider replace MDL
    /// column rules, instead of inheriting columns removed by those rules.
    pub fn analyze_with_unfiltered_schema(manifest: Manifest) -> Result<Self> {
        Self::analyze(manifest, Arc::new(HashMap::new()), Mode::PermissionAnalyze)
    }

    pub fn analyze_with_tables(
        manifest: Manifest,
        register_tables: HashMap<String, Arc<dyn TableProvider>>,
    ) -> Result<Self> {
        let mut wren_mdl = WrenMDL::new(manifest);
        for (name, table) in register_tables {
            wren_mdl.register_table(name, table);
        }
        lineage::validate_cubes(&wren_mdl)?;
        let lineage = lineage::Lineage::new(&wren_mdl)?;
        Ok(AnalyzedWrenMDL {
            wren_mdl: Arc::new(wren_mdl),
            lineage: Arc::new(lineage),
        })
    }

    /// Analyze MDL with URL-based table references.
    ///
    /// Instead of using `DynamicListTableFactory` (which requires WebDAV PROPFIND),
    /// directly creates `ListingTable` for each model by:
    /// 1. Parsing the tableReference as a URL
    /// 2. Setting format to Parquet (known from file extension)
    /// 3. Only calling `infer_schema` (uses GET + Range to read Parquet footer)
    ///
    /// This follows the DuckDB-WASM pattern: known URL + known format = no listing needed.
    pub async fn analyze_with_url_tables(
        manifest: Manifest,
        ctx: &SessionContext,
    ) -> Result<Self> {
        use datafusion::datasource::file_format::parquet::ParquetFormat;
        use datafusion::datasource::listing::{
            ListingOptions, ListingTable, ListingTableConfig, ListingTableUrl,
        };

        let mut wren_mdl = WrenMDL::new(manifest);
        // Allow manifests that omit `dataSource` (treat as file-backed). Only
        // reject when `dataSource` is explicitly set to a non-file backend.
        if let Some(data_source) = wren_mdl.data_source() {
            match data_source {
                DataSource::LocalFile
                | DataSource::MinioFile
                | DataSource::S3File
                | DataSource::GcsFile => {}
                _ => {
                    return plan_err!(
                        "Only file-based data source is supported for analyze_with_url_tables"
                    )
                }
            }
        }

        let state = ctx.state();
        for model in wren_mdl.models().to_vec() {
            let Some(table_reference) = model.table_reference() else {
                warn!("Model '{}' does not have a table reference, skipping URL-based analysis", model.name());
                continue;
            };
            let url_str = dequote_identifier(table_reference);
            let table_url = ListingTableUrl::parse(url_str)?;

            // Skip infer_options (which does PROPFIND/list).
            // We know the format is Parquet from the tableReference extension.
            let options = ListingOptions::new(Arc::new(ParquetFormat::default()))
                .with_file_extension(".parquet");

            let config = ListingTableConfig::new(table_url)
                .with_listing_options(options)
                .infer_schema(&state)
                .await?;

            let table = ListingTable::try_new(config)?;
            wren_mdl.register_table(table_reference.to_string(), Arc::new(table));
        }

        lineage::validate_cubes(&wren_mdl)?;
        let lineage = lineage::Lineage::new(&wren_mdl)?;
        Ok(AnalyzedWrenMDL {
            wren_mdl: Arc::new(wren_mdl),
            lineage: Arc::new(lineage),
        })
    }

    pub fn wren_mdl(&self) -> Arc<WrenMDL> {
        Arc::clone(&self.wren_mdl)
    }

    pub fn lineage(&self) -> &lineage::Lineage {
        &self.lineage
    }
}

pub type RegisterTables = HashMap<String, Arc<dyn TableProvider>>;
// This is the main struct that holds the manifest and provides methods to access the models
pub struct WrenMDL {
    pub manifest: Manifest,
    pub qualified_references: HashMap<datafusion::common::Column, ColumnReference>,
    pub register_tables: RegisterTables,
    pub catalog_schema_prefix: String,
}

impl Hash for WrenMDL {
    fn hash<H: std::hash::Hasher>(&self, state: &mut H) {
        self.manifest.hash(state);
    }
}

impl WrenMDL {
    pub fn new(manifest: Manifest) -> Self {
        let mut qualifed_references = HashMap::new();
        manifest.models.iter().for_each(|model| {
            model.columns.iter().for_each(|column| {
                qualifed_references.insert(
                    from_qualified_name_str(
                        &manifest.catalog,
                        &manifest.schema,
                        model.name(),
                        column.name(),
                    ),
                    ColumnReference::new(
                        Dataset::Model(Arc::clone(model)),
                        Arc::clone(column),
                    ),
                );
            });
        });
        WrenMDL {
            catalog_schema_prefix: format!("{}.{}.", manifest.catalog, manifest.schema),
            manifest,
            qualified_references: qualifed_references,
            register_tables: HashMap::new(),
        }
    }

    pub fn new_ref(manifest: Manifest) -> Arc<Self> {
        Arc::new(WrenMDL::new(manifest))
    }

    /// Create a WrenMDL from a manifest and register the table reference of the model as a remote table.
    /// All the column without expression will be considered a column
    pub fn infer_and_register_remote_table(
        manifest: Manifest,
        properties: SessionPropertiesRef,
        mode: Mode,
    ) -> Result<Self> {
        use wren_core_base::mdl::ModelSource;

        let mut mdl = WrenMDL::new(manifest);
        let sources: Vec<_> =
            mdl.models()
                .iter()
                .map(|model| match model.source() {
                    ModelSource::TableReference => {
                        let name = TableReference::from(model.table_reference().expect(
                            "table_reference must exist for TableReference source",
                        ));
                        let available_columns = model
                            .columns
                            .iter()
                            .map(|column| {
                                if mode.is_permission_analyze()
                                    || validate_clac_rule(
                                        model.name(),
                                        column,
                                        &properties,
                                        None,
                                    )?
                                    .0
                                {
                                    Ok(Some(Arc::clone(column)))
                                } else {
                                    Ok(None)
                                }
                            })
                            .collect::<Result<Vec<_>>>()?;
                        let fields: Vec<_> = available_columns
                            .into_iter()
                            .filter(|c| c.is_some())
                            .filter_map(|column| {
                                Self::infer_source_column(&column.unwrap()).ok().flatten()
                            })
                            .collect();
                        let schema =
                            Arc::new(datafusion::arrow::datatypes::Schema::new(fields));
                        let datasource = WrenDataSource::new_with_schema(schema);
                        Ok(Some((name.to_quoted_string(), Arc::new(datasource))))
                    }
                    ModelSource::RefSql => {
                        let fields: Vec<_> = model
                            .get_physical_columns(false)
                            .iter()
                            .filter_map(|column| to_field(column).ok())
                            .collect();
                        let schema =
                            Arc::new(datafusion::arrow::datatypes::Schema::new(fields));
                        let datasource = WrenDataSource::new_with_schema(schema);
                        Ok(Some((quoted(model.name()), Arc::new(datasource))))
                    }
                    ModelSource::Invalid(reason) => {
                        Err(datafusion::error::DataFusionError::Plan(reason))
                    }
                })
                .collect::<Result<Vec<_>>>()?;
        sources
            .into_iter()
            .flatten()
            .for_each(|(name, ds_ref)| mdl.register_table(name, ds_ref));
        Ok(mdl)
    }

    /// Infer the source column from the column expression.
    ///
    /// If the column is calculated or has a relationship, it's not a source column.
    /// If the column without expression, it's a source column.
    /// If the column has an expression, it will try to infer the source column from the expression.
    /// If the expression is a simple column reference, it's the source column name.
    /// If the expression is a complex expression, it can't be inferred.
    ///
    fn infer_source_column(column: &Column) -> Result<Option<Field>> {
        if column.is_calculated || column.relationship.is_some() {
            return Ok(None);
        }

        if let Some(expression) = column.expression() {
            let ExprWithAlias { expr, alias } = WrenMDL::sql_to_expr(expression)?;
            // if the column is a simple column reference, we can infer the column name
            if let Some(name) = Self::collect_one_column(&expr) {
                Ok(Some(Field::new(
                    alias.map(|a| a.value).unwrap_or_else(|| name.value.clone()),
                    try_map_data_type(&column.r#type)?,
                    column.not_null,
                )))
            } else {
                Ok(None)
            }
        } else {
            Ok(Some(to_field(column)?))
        }
    }

    fn sql_to_expr(sql: &str) -> Result<ExprWithAlias> {
        let dialect = dialect_from_str("generic").ok_or_else(|| {
            internal_datafusion_err!("Failed to create dialect from generic")
        })?;

        let expr = DFParser::parse_sql_into_expr_with_dialect(sql, dialect.as_ref())?;
        Ok(expr)
    }

    /// Collect the last identifier of the expression
    /// e.g. "a"."b"."c" -> c
    /// e.g. "a" -> a
    /// others -> None
    fn collect_one_column(expr: &Expr) -> Option<&Ident> {
        match expr {
            Expr::CompoundIdentifier(idents) => idents.last(),
            Expr::Identifier(ident) => Some(ident),
            _ => None,
        }
    }

    pub fn register_table(&mut self, name: String, table: Arc<dyn TableProvider>) {
        self.register_tables.insert(name, table);
    }

    pub fn get_table(&self, name: &str) -> Option<Arc<dyn TableProvider>> {
        self.register_tables.get(name).cloned()
    }

    pub fn get_register_tables(&self) -> &RegisterTables {
        &self.register_tables
    }

    pub fn catalog(&self) -> &str {
        &self.manifest.catalog
    }

    pub fn schema(&self) -> &str {
        &self.manifest.schema
    }

    pub fn models(&self) -> &[Arc<Model>] {
        &self.manifest.models
    }

    pub fn views(&self) -> &[Arc<View>] {
        &self.manifest.views
    }

    pub fn relationships(&self) -> &[Arc<Relationship>] {
        &self.manifest.relationships
    }

    pub fn data_source(&self) -> Option<DataSource> {
        self.manifest.data_source
    }

    pub fn get_model(&self, name: &str) -> Option<Arc<Model>> {
        self.manifest
            .models
            .iter()
            .find(|model| model.name == name)
            .cloned()
    }

    pub fn get_view(&self, name: &str) -> Option<Arc<View>> {
        self.manifest
            .views
            .iter()
            .find(|view| view.name == name)
            .cloned()
    }

    pub fn get_relationship(&self, name: &str) -> Option<Arc<Relationship>> {
        self.manifest
            .relationships
            .iter()
            .find(|relationship| relationship.name == name)
            .cloned()
    }

    pub fn get_column_reference(
        &self,
        column: &datafusion::common::Column,
    ) -> Option<ColumnReference> {
        self.qualified_references.get(column).cloned()
    }

    pub fn catalog_schema_prefix(&self) -> &str {
        &self.catalog_schema_prefix
    }
}

/// Create a SessionContext with the default functions registered
pub fn create_wren_ctx(
    config: Option<SessionConfig>,
    data_source: Option<&DataSource>,
) -> SessionContext {
    let builder = SessionStateBuilder::new()
        .with_expr_planners(SessionStateDefaults::default_expr_planners())
        .with_table_function_list(crate::mdl::function::table_functions());

    let builder = if let Some(data_source) = data_source {
        let dialect = get_inner_dialect(data_source);
        builder
            .with_scalar_functions(dialect.supported_udfs())
            .with_aggregate_functions(dialect.supported_udafs())
            .with_window_functions(dialect.supported_udwfs())
    } else {
        builder
            .with_scalar_functions(crate::mdl::function::scalar_functions())
            .with_aggregate_functions(crate::mdl::function::aggregate_functions())
            .with_window_functions(crate::mdl::function::window_functions())
    };

    let mut config = config.unwrap_or_default();

    if config.options().execution.time_zone.is_none() {
        // Set default time zone to UTC to avoid time zone related issues in timestamp inference and comparison. It can be overridden by the user config.
        config
            .options_mut()
            .set("datafusion.execution.time_zone", "+00:00")
            .unwrap();
    }

    let builder = builder.with_config(config);

    SessionContext::new_with_state(builder.build())
}

/// Transform SQL using MDL rules in a newly created multi-thread Tokio runtime.
///
/// Not available on WASM — use [`transform_sql_with_ctx`] directly in async context.
/// Returns an error when called from an active Tokio runtime.
#[cfg(feature = "multi-thread")]
pub fn transform_sql(
    analyzed_mdl: Arc<AnalyzedWrenMDL>,
    remote_functions: &[RemoteFunction],
    properties: HashMap<String, Option<String>>,
    sql: &str,
) -> Result<String> {
    transform_sql_with_access_control(
        analyzed_mdl,
        remote_functions,
        properties,
        sql,
        Arc::new(WrenAccessControlProvider),
    )
}

/// Synchronous SQL generation with an explicit provider in a new Tokio runtime.
///
/// Returns an error if a Tokio runtime is already active, runtime creation fails,
/// or SQL planning fails. Async callers should use
/// [`transform_sql_with_ctx_with_access_control`], which is available on all targets.
#[cfg(feature = "multi-thread")]
pub fn transform_sql_with_access_control(
    analyzed_mdl: Arc<AnalyzedWrenMDL>,
    remote_functions: &[RemoteFunction],
    properties: HashMap<String, Option<String>>,
    sql: &str,
    access_control: Arc<dyn AccessControlProvider>,
) -> Result<String> {
    if tokio::runtime::Handle::try_current().is_ok() {
        return plan_err!(
            "Synchronous SQL generation cannot run inside an active Tokio runtime; \
             use transform_sql_with_ctx_with_access_control instead"
        );
    }
    let runtime = tokio::runtime::Runtime::new()
        .map_err(|error| DataFusionError::External(Box::new(error)))?;
    runtime.block_on(transform_sql_with_ctx_with_access_control(
        &create_wren_ctx(None, analyzed_mdl.wren_mdl().data_source().as_ref()),
        analyzed_mdl,
        remote_functions,
        Arc::new(properties),
        sql,
        access_control,
    ))
}

/// Transform the SQL based on the MDL with the SessionContext
pub async fn transform_sql_with_ctx(
    ctx: &SessionContext,
    analyzed_mdl: Arc<AnalyzedWrenMDL>,
    remote_functions: &[RemoteFunction],
    properties: SessionPropertiesRef,
    sql: &str,
) -> Result<String> {
    transform_sql_with_ctx_with_access_control(
        ctx,
        analyzed_mdl,
        remote_functions,
        properties,
        sql,
        Arc::new(WrenAccessControlProvider),
    )
    .await
}

/// Generate SQL with the same provider in normal planning and permission diagnostics.
///
/// Use [`AnalyzedWrenMDL::analyze_with_unfiltered_schema`] for inferred sources,
/// or supply actual tables with [`AnalyzedWrenMDL::analyze_with_tables`].
/// Unlike the default transform entrypoint, this explicitly preserves the caller's
/// provider when rebuilding the planning context.
pub async fn transform_sql_with_ctx_with_access_control(
    ctx: &SessionContext,
    analyzed_mdl: Arc<AnalyzedWrenMDL>,
    remote_functions: &[RemoteFunction],
    properties: SessionPropertiesRef,
    sql: &str,
    access_control: Arc<dyn AccessControlProvider>,
) -> Result<String> {
    info!("wren-core received SQL: {sql}");
    remote_functions.iter().try_for_each(|remote_function| {
        debug!("Registering remote function: {remote_function:?}");
        register_remote_function(ctx, remote_function)?;
        Ok::<_, DataFusionError>(())
    })?;
    let ctx = apply_wren_on_ctx_with_access_control(
        ctx,
        Arc::clone(&analyzed_mdl),
        Arc::clone(&properties),
        Mode::Unparse,
        Arc::clone(&access_control),
    )
    .await?;
    let plan = match ctx.state().create_logical_plan(sql).await {
        Ok(plan) => plan,
        Err(e) => {
            eprintln!("Failed to create logical plan: {e}");
            match permission_analyze(
                analyzed_mdl.wren_mdl().manifest.clone(),
                sql,
                remote_functions,
                properties,
                Arc::clone(&access_control),
            )
            .await
            {
                Ok(_) => {
                    return Err(e);
                }
                Err(e) => {
                    return Err(e);
                }
            }
        }
    };
    debug!("wren-core original plan:\n {plan}");
    let analyzed = ctx.state().optimize(&plan)?;
    debug!("wren-core final planned:\n {analyzed}");

    let data_source = analyzed_mdl.wren_mdl().data_source().unwrap_or_default();
    let wren_dialect = WrenDialect::new(&data_source);
    let unparser = Unparser::new(&wren_dialect)
        .with_pretty(true)
        .with_extension_unparsers(vec![Arc::new(
            crate::logical_plan::unparser::SqlReferenceNodeUnparser,
        )]);
    let analyzed = wren_dialect.prepare_window_null_treatment(analyzed)?;
    match unparser.plan_to_sql(&analyzed) {
        Ok(mut sql) => {
            let wren_mdl = analyzed_mdl.wren_mdl();
            let _ = visit_relations_mut(&mut sql, |relation| {
                if relation.0.len() >= 3
                    && relation.0[0]
                        .as_ident()
                        .is_some_and(|ident| ident.value == wren_mdl.catalog())
                    && relation.0[1]
                        .as_ident()
                        .is_some_and(|ident| ident.value == wren_mdl.schema())
                {
                    relation.0.drain(..2);
                }
                std::ops::ControlFlow::<()>::Continue(())
            });
            // Drop the implicit RANGE frame on the AST. An explicit ROWS or
            // GROUPS frame with the same bounds must stay: engines that omit
            // the frame default to RANGE and include peer rows (issue 2745).
            strip_default_range_frame(&mut sql);
            let sql = sql.to_string();
            info!("wren-core planned SQL: {sql}");
            Ok(sql)
        }
        Err(e) => Err(e),
    }
}

/// Remove the default `RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW`
/// frame from window functions, leaving explicit ROWS/GROUPS frames intact.
fn strip_default_range_frame(statement: &mut Statement) {
    let _ = visit_expressions_mut(statement, |expr| {
        if let Expr::Function(Function {
            over: Some(WindowType::WindowSpec(spec)),
            ..
        }) = expr
        {
            if matches!(
                &spec.window_frame,
                Some(WindowFrame {
                    units: WindowFrameUnits::Range,
                    start_bound: WindowFrameBound::Preceding(None),
                    end_bound: Some(WindowFrameBound::CurrentRow),
                })
            ) {
                spec.window_frame = None;
            }
        }
        std::ops::ControlFlow::<()>::Continue(())
    });
}

/// Try to check if the fail reason is a permission denied error.
///
/// In a normal exeuction flow, if a column is not allowed to be used in the model plan,
/// it will return an column not found error because the column won't be registered in the [WrenDataSource].
/// Through this function, we can check if the error is a permission denied error, then provide a more user-friendly error message.
async fn permission_analyze(
    manifest: Manifest,
    sql: &str,
    remote_functions: &[RemoteFunction],
    properties: SessionPropertiesRef,
    access_control: Arc<dyn AccessControlProvider>,
) -> Result<()> {
    let ctx = create_wren_ctx(None, manifest.data_source.as_ref());
    let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
        manifest,
        Arc::clone(&properties),
        Mode::PermissionAnalyze,
    )?);
    remote_functions.iter().try_for_each(|remote_function| {
        debug!("Registering remote function: {remote_function:?}");
        register_remote_function(&ctx, remote_function)?;
        Ok::<_, DataFusionError>(())
    })?;
    let ctx = apply_wren_on_ctx_with_access_control(
        &ctx,
        analyzed_mdl,
        properties,
        Mode::PermissionAnalyze,
        access_control,
    )
    .await?;

    let plan = match ctx.state().create_logical_plan(sql).await {
        Ok(plan) => plan,
        Err(e) => {
            debug!("Failed to create logical plan: {e}");
            return Ok(());
        }
    };
    debug!("wren-core start to anlayze:\n {plan}");
    match ctx.state().optimize(&plan) {
        Ok(_) => {
            info!("SQL is allowed to be planned");
        }
        // A permission denied error, or a plan error such as a provider rejecting
        // a whole model, explains the failure better than the original error.
        Err(e) => match e.find_root() {
            DataFusionError::Plan(_) => return Err(e),
            DataFusionError::External(we) if we.downcast_ref::<WrenError>().is_some() => {
                return Err(e)
            }
            _ => {}
        },
    }
    Ok(())
}

fn register_remote_function(
    ctx: &SessionContext,
    remote_function: &RemoteFunction,
) -> Result<()> {
    // DataFusion normalizes function names to lowercase during SQL parsing,
    // but we need to register with the original name for SQL generation
    // and add the lowercase name as an alias for parsing.
    let normalized_name = remote_function.name.to_lowercase();
    let original_name = &remote_function.name;

    match &remote_function.function_type {
        FunctionType::Scalar => ctx.register_udf(ScalarUDF::new_from_impl(
            ByPassScalarUDF::new_with_original_name(
                original_name,
                &normalized_name,
                try_map_data_type(&remote_function.return_type)?,
            ),
        )),
        FunctionType::Aggregate => ctx.register_udaf(AggregateUDF::new_from_impl(
            ByPassAggregateUDF::new_with_return_type(
                &normalized_name,
                try_map_data_type(&remote_function.return_type)?,
            ),
        )),
        FunctionType::Window => ctx.register_udwf(WindowUDF::new_from_impl(
            ByPassWindowFunction::new_with_return_type(
                &normalized_name,
                try_map_data_type(&remote_function.return_type)?,
            ),
        )),
    };
    Ok(())
}

/// Analyze the decision point. It's same as the /v1/analysis/sql API in wren engine
pub fn decision_point_analyze(_wren_mdl: Arc<WrenMDL>, _sql: &str) {}

/// Cheap clone of the ColumnReference
#[derive(Clone, Debug, Eq, Hash, PartialEq)]
pub struct ColumnReference {
    pub dataset: Dataset,
    pub column: Arc<Column>,
}

impl ColumnReference {
    fn new(dataset: Dataset, column: Arc<Column>) -> Self {
        ColumnReference { dataset, column }
    }

    pub fn get_qualified_name(&self) -> String {
        format!("{}.{}", self.dataset.name(), self.column.name)
    }
}

#[cfg(test)]
mod test {
    use crate::mdl::lineage::RELATION_COLUMN_NAME_LIMIT;
    use core::panic;
    use std::collections::{BTreeSet, HashMap, HashSet};
    use std::fs;
    use std::path::PathBuf;
    use std::sync::Arc;

    use crate::mdl::builder::{
        ColumnBuilder, CubeBuilder, ManifestBuilder, MeasureBuilder, ModelBuilder,
    };
    use crate::mdl::context::{apply_wren_on_ctx, Mode, SessionPropertiesRef};
    use crate::mdl::function::RemoteFunction;
    use crate::mdl::manifest::DataSource::MySQL;
    use crate::mdl::manifest::Manifest;
    use crate::mdl::{
        self, create_wren_ctx, cube_query_to_sql, transform_sql_with_ctx,
        AnalyzedWrenMDL, CubeQuery,
    };
    use datafusion::arrow::array::{
        ArrayRef, Int64Array, RecordBatch, StringArray, TimestampNanosecondArray,
    };
    use datafusion::arrow::util::pretty::pretty_format_batches_with_options;
    use datafusion::common::format::DEFAULT_FORMAT_OPTIONS;
    use datafusion::common::not_impl_err;
    use datafusion::common::Result;
    use datafusion::sql::sqlparser::dialect::GenericDialect;
    use datafusion::sql::sqlparser::tokenizer::{Token, Tokenizer};
    use datafusion::sql::unparser::plan_to_sql;
    use insta::assert_snapshot;
    use wren_core_base::mdl::{
        ColumnLevelOperator, DataSource, JoinType, RelationshipBuilder, SessionProperty,
    };

    /// An aliased model scan should build its `ModelPlanNode` once, not once as a
    /// discarded wildcard build and once for real.
    #[tokio::test]
    async fn test_aliased_model_scan_builds_model_plan_node_once() -> Result<()> {
        let test_data: PathBuf =
            [env!("CARGO_MANIFEST_DIR"), "tests", "data", "mdl.json"]
                .iter()
                .collect();
        let mdl_json = fs::read_to_string(test_data.as_path())?;
        let mdl = match serde_json::from_str::<Manifest>(&mdl_json) {
            Ok(mdl) => mdl,
            Err(e) => return not_impl_err!("Failed to parse mdl json: {}", e),
        };
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            mdl,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let ctx = create_wren_ctx(None, analyzed_mdl.wren_mdl().data_source().as_ref());

        crate::logical_plan::analyze::model_anlayze::BUILD_MODEL_PLAN_NODE_CALLS
            .with(|c| c.set(0));
        let actual = mdl::transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            "select e.c_custkey from test.test.customer e",
        )
        .await?;
        assert_eq!(
            crate::logical_plan::analyze::model_anlayze::BUILD_MODEL_PLAN_NODE_CALLS
                .with(|c| c.get()),
            1,
            "an aliased model scan should build its ModelPlanNode once, not build a \
             throwaway wildcard node first"
        );
        assert_sql_valid_executable(&actual).await?;
        assert_snapshot!(actual, @"SELECT e.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS e");

        // count(*) on an aliased model has no required columns, so it's the only
        // remaining path that reaches the `visited_dataset` fallback (`field =
        // vec![]`) for an aliased scan; it must still build once, not twice.
        crate::logical_plan::analyze::model_anlayze::BUILD_MODEL_PLAN_NODE_CALLS
            .with(|c| c.set(0));
        let actual = mdl::transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            "select count(*) from test.test.customer e",
        )
        .await?;
        assert_eq!(
            crate::logical_plan::analyze::model_anlayze::BUILD_MODEL_PLAN_NODE_CALLS
                .with(|c| c.get()),
            1,
            "count(*) on an aliased model should still build its ModelPlanNode once"
        );
        assert_sql_valid_executable(&actual).await?;
        assert_snapshot!(actual, @r#"SELECT count(1) AS "count(*)" FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS e"#);

        // A join of two aliased models exercises the shortcut on both sides of one
        // walk: each aliased scan must still build its ModelPlanNode exactly once.
        crate::logical_plan::analyze::model_anlayze::BUILD_MODEL_PLAN_NODE_CALLS
            .with(|c| c.set(0));
        let actual = mdl::transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            "select e.c_custkey, o.o_orderkey from test.test.customer e join test.test.orders o on e.c_custkey = o.o_custkey",
        )
        .await?;
        assert_eq!(
            crate::logical_plan::analyze::model_anlayze::BUILD_MODEL_PLAN_NODE_CALLS
                .with(|c| c.get()),
            2,
            "a join of two aliased models should build each ModelPlanNode once"
        );
        assert_sql_valid_executable(&actual).await?;
        assert_snapshot!(actual, @"SELECT e.c_custkey, o.o_orderkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS e INNER JOIN (SELECT orders.o_custkey, orders.o_orderkey FROM (SELECT __source.o_custkey AS o_custkey, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders) AS o ON e.c_custkey = o.o_custkey");

        Ok(())
    }

    #[cfg(feature = "multi-thread")]
    #[test]
    fn test_sync_transform() -> Result<()> {
        let test_data: PathBuf =
            [env!("CARGO_MANIFEST_DIR"), "tests", "data", "mdl.json"]
                .iter()
                .collect();
        let mdl_json = fs::read_to_string(test_data.as_path())?;
        let mdl = match serde_json::from_str::<Manifest>(&mdl_json) {
            Ok(mdl) => mdl,
            Err(e) => return not_impl_err!("Failed to parse mdl json: {}", e),
        };
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            mdl,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let _ = mdl::transform_sql(
            Arc::clone(&analyzed_mdl),
            &[],
            HashMap::new(),
            "select o_orderkey + o_orderkey from test.test.orders",
        )?;
        Ok(())
    }

    #[tokio::test]
    async fn test_access_model() -> Result<()> {
        let test_data: PathBuf =
            [env!("CARGO_MANIFEST_DIR"), "tests", "data", "mdl.json"]
                .iter()
                .collect();
        let mdl_json = fs::read_to_string(test_data.as_path())?;
        let mdl = match serde_json::from_str::<Manifest>(&mdl_json) {
            Ok(mdl) => mdl,
            Err(e) => return not_impl_err!("Failed to parse mdl json: {}", e),
        };
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            mdl,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);

        let tests: Vec<&str> = vec![
                "select o_orderkey + o_orderkey from test.test.orders",
                "select o_orderkey from test.test.orders where orders.o_totalprice > 10",
                "select orders.o_orderkey from test.test.orders left join test.test.customer on (orders.o_custkey = customer.c_custkey) where orders.o_totalprice > 10",
                "select o_orderkey, sum(o_totalprice) from test.test.orders group by 1",
                "select o_orderkey, count(*) from test.test.orders where orders.o_totalprice > 10 group by 1",
                "select totalcost from test.test.profile",
                "select totalcost from profile",
                "select sum(c_custkey) over (order by c_name) from test.test.customer limit 1",
        // TODO: support calculated without relationship
        //     "select orderkey_plus_custkey from orders",
        ];

        for sql in tests {
            println!("Original: {sql}");
            let actual = mdl::transform_sql_with_ctx(
                &create_wren_ctx(None, analyzed_mdl.wren_mdl().data_source().as_ref()),
                Arc::clone(&analyzed_mdl),
                &[],
                Arc::new(HashMap::new()),
                sql,
            )
            .await?;
            println!("After transform: {actual}");
            assert_sql_valid_executable(&actual).await?;
        }

        Ok(())
    }

    #[tokio::test]
    async fn test_transform_sql_preserves_catalog_schema_prefix_in_string_literals(
    ) -> Result<()> {
        let test_data: PathBuf =
            [env!("CARGO_MANIFEST_DIR"), "tests", "data", "mdl.json"]
                .iter()
                .collect();
        let mdl_json = fs::read_to_string(test_data.as_path())?;
        let mdl = serde_json::from_str::<Manifest>(&mdl_json).unwrap();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            mdl,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let ctx = create_wren_ctx(None, analyzed_mdl.wren_mdl().data_source().as_ref());

        let actual = transform_sql_with_ctx(
            &ctx,
            analyzed_mdl,
            &[],
            Arc::new(HashMap::new()),
            "SELECT 'test.test.keep' AS marker, \
             CASE WHEN c_name LIKE 'test.test.%' \
             THEN 'test.test.match' ELSE 'test.test.miss' END AS category, \
             c_custkey FROM test.test.customer",
        )
        .await?;

        assert!(actual.contains("'test.test.keep'"), "actual SQL: {actual}");
        assert!(
            actual.contains("LIKE 'test.test.%'"),
            "actual SQL: {actual}"
        );
        assert!(actual.contains("'test.test.match'"), "actual SQL: {actual}");
        assert!(actual.contains("'test.test.miss'"), "actual SQL: {actual}");
        assert!(!actual.contains("FROM test.test."), "actual SQL: {actual}");

        Ok(())
    }

    #[tokio::test]
    async fn test_access_view() -> Result<()> {
        let test_data: PathBuf =
            [env!("CARGO_MANIFEST_DIR"), "tests", "data", "mdl.json"]
                .iter()
                .collect();
        let mdl_json = fs::read_to_string(test_data.as_path())?;
        let mdl = match serde_json::from_str::<Manifest>(&mdl_json) {
            Ok(mdl) => mdl,
            Err(e) => return not_impl_err!("Failed to parse mdl json: {e}"),
        };
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            mdl,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "select * from test.test.customer_view";
        println!("Original: {sql}");
        let _ = transform_sql_with_ctx(
            &create_wren_ctx(None, analyzed_mdl.wren_mdl().data_source().as_ref()),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        // TODO: There are some issues for round trip of the view plan
        // Disable the roundtrip testing before fixed.
        // see https://github.com/apache/datafusion/issues/13272
        // assert_sql_valid_executable(&actual).await?;
        Ok(())
    }

    #[tokio::test]
    async fn test_plan_calculation_without_unnamed_subquery() -> Result<()> {
        let test_data: PathBuf =
            [env!("CARGO_MANIFEST_DIR"), "tests", "data", "mdl.json"]
                .iter()
                .collect();
        let mdl_json = fs::read_to_string(test_data.as_path())?;
        let mdl = match serde_json::from_str::<Manifest>(&mdl_json) {
            Ok(mdl) => mdl,
            Err(e) => return not_impl_err!("Failed to parse mdl json: {e}"),
        };
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            mdl,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "select totalcost from profile";
        let result = transform_sql_with_ctx(
            &create_wren_ctx(None, analyzed_mdl.wren_mdl().data_source().as_ref()),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(result, @r#"SELECT "profile".totalcost FROM (SELECT __relation__1.totalcost AS totalcost FROM (SELECT "profile".p_custkey AS __column__1, totalcost.p_custkey AS __column__2, totalcost.totalcost AS totalcost FROM (SELECT __relation__2.p_custkey AS p_custkey, sum(CAST(__relation__2.o_totalprice AS BIGINT)) AS totalcost FROM (SELECT __relation__1.c_custkey AS c_custkey, orders.o_custkey AS o_custkey, orders.o_totalprice AS o_totalprice, __relation__1.p_custkey AS p_custkey FROM (SELECT orders.o_custkey, orders.o_totalprice FROM (SELECT orders.o_custkey, orders.o_totalprice FROM (SELECT __source.o_custkey AS o_custkey, __source.o_totalprice AS o_totalprice FROM orders AS __source) AS orders) AS orders) AS orders RIGHT OUTER JOIN (SELECT customer.c_custkey AS c_custkey, "profile".p_custkey AS p_custkey FROM (SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer) AS customer RIGHT OUTER JOIN (SELECT __source.p_custkey AS p_custkey FROM "profile" AS __source) AS "profile" ON customer.c_custkey = "profile".p_custkey) AS __relation__1 ON orders.o_custkey = __relation__1.c_custkey) AS __relation__2 GROUP BY __relation__2.p_custkey) AS totalcost RIGHT OUTER JOIN (SELECT __source.p_custkey AS p_custkey FROM "profile" AS __source) AS "profile" ON totalcost.p_custkey = "profile".p_custkey) AS __relation__1) AS "profile""#);

        let sql = "select totalcost from profile where p_sex = 'M'";
        let result = transform_sql_with_ctx(
            &create_wren_ctx(None, analyzed_mdl.wren_mdl().data_source().as_ref()),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(result,
          @r#"SELECT "profile".totalcost FROM (SELECT __relation__1.p_sex AS p_sex, __relation__1.totalcost AS totalcost FROM (SELECT "profile".p_custkey AS __column__1, "profile".p_sex AS p_sex, totalcost.p_custkey AS __column__2, totalcost.totalcost AS totalcost FROM (SELECT __relation__2.p_custkey AS p_custkey, sum(CAST(__relation__2.o_totalprice AS BIGINT)) AS totalcost FROM (SELECT __relation__1.c_custkey AS c_custkey, orders.o_custkey AS o_custkey, orders.o_totalprice AS o_totalprice, __relation__1.p_custkey AS p_custkey FROM (SELECT orders.o_custkey, orders.o_totalprice FROM (SELECT orders.o_custkey, orders.o_totalprice FROM (SELECT __source.o_custkey AS o_custkey, __source.o_totalprice AS o_totalprice FROM orders AS __source) AS orders) AS orders) AS orders RIGHT OUTER JOIN (SELECT customer.c_custkey AS c_custkey, "profile".p_custkey AS p_custkey FROM (SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer) AS customer RIGHT OUTER JOIN (SELECT __source.p_custkey AS p_custkey FROM "profile" AS __source) AS "profile" ON customer.c_custkey = "profile".p_custkey) AS __relation__1 ON orders.o_custkey = __relation__1.c_custkey) AS __relation__2 GROUP BY __relation__2.p_custkey) AS totalcost RIGHT OUTER JOIN (SELECT __source.p_custkey AS p_custkey, __source.p_sex AS p_sex FROM "profile" AS __source) AS "profile" ON totalcost.p_custkey = "profile".p_custkey) AS __relation__1) AS "profile" WHERE "profile".p_sex = 'M'"#);
        Ok(())
    }

    /// `tests/data/mdl.json` with a second relationship between `customer` and `orders`, whose relationship
    /// columns cannot be named after the other model, and a relationship from `orders` to `profile`.
    fn relationship_alias_mdl() -> Result<Arc<AnalyzedWrenMDL>> {
        let test_data: PathBuf =
            [env!("CARGO_MANIFEST_DIR"), "tests", "data", "mdl.json"]
                .iter()
                .collect();
        let mut mdl_json: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(test_data.as_path())?).unwrap();
        let relationships = mdl_json["relationships"].as_array_mut().unwrap();
        relationships.push(serde_json::json!({
            "name": "CustomerOrdersByKey",
            "models": ["customer", "orders"],
            "joinType": "ONE_TO_MANY",
            "condition": "customer.c_custkey = orders.o_orderkey"
        }));
        relationships.push(serde_json::json!({
            "name": "OrdersProfile",
            "models": ["orders", "profile"],
            "joinType": "MANY_TO_ONE",
            "condition": "orders.o_custkey = profile.p_custkey"
        }));
        for model in mdl_json["models"].as_array_mut().unwrap() {
            let name = model["name"].as_str().unwrap().to_string();
            let columns = model["columns"].as_array_mut().unwrap();
            let new_columns = match name.as_str() {
                "orders" => serde_json::json!([
                    {"name": "customer_o_orderkey", "type": "customer", "relationship": "CustomerOrdersByKey"},
                    {"name": "customer_name_by_key", "type": "varchar", "expression": "customer_o_orderkey.c_name", "isCalculated": true},
                    {"name": "both_names", "type": "varchar", "expression": "concat(customer.c_name, customer_o_orderkey.c_name)", "isCalculated": true},
                    {"name": "profile", "type": "profile", "relationship": "OrdersProfile"},
                    {"name": "profile_sex", "type": "varchar", "expression": "profile.p_sex", "isCalculated": true},
                    {"name": "customer_profile_sex", "type": "varchar", "expression": "customer.profile.p_sex", "isCalculated": true},
                    {"name": "sex_by_key", "type": "varchar", "expression": "customer_o_orderkey.profile.p_sex", "isCalculated": true},
                    {"name": "custkey_plus_by_key", "type": "integer", "expression": "customer_o_orderkey.custkey_plus", "isCalculated": true},
                    {"name": "customer_name_via_profile", "type": "varchar", "expression": "customer_o_orderkey.profile.customer.c_name", "isCalculated": true},
                    {"name": "nested_profile_sex", "type": "varchar", "expression": "customer.profile_sex", "isCalculated": true},
                    {"name": "customer_o_orderkey__profile", "type": "profile", "relationship": "OrdersProfile"},
                    {"name": "colliding_sex", "type": "varchar", "expression": "customer_o_orderkey__profile.p_sex", "isCalculated": true},
                    {"name": "客戶", "type": "customer", "relationship": "CustomerOrdersByKey"},
                    {"name": "客戶名稱", "type": "varchar", "expression": "\"客戶\".c_name", "isCalculated": true},
                    {"name": "客戶名稱_無引號", "type": "varchar", "expression": "客戶.c_name", "isCalculated": true},
                    {"name": "客戶性別", "type": "varchar", "expression": "客戶.profile.p_sex", "isCalculated": true},
                    {"name": "Customer Key", "type": "customer", "relationship": "CustomerOrdersByKey"},
                    {"name": "name_by_spaced_key", "type": "varchar", "expression": "\"Customer Key\".c_name", "isCalculated": true},
                    {"name": "深層客戶名稱", "type": "varchar", "expression": "客戶.客戶檔案.檔案客戶.客戶檔案.檔案客戶.c_name", "isCalculated": true}
                ]),
                "customer" => serde_json::json!([
                    {"name": "profile", "type": "profile", "relationship": "CustomerProfile"},
                    {"name": "orders_c_custkey", "type": "orders", "relationship": "CustomerOrdersByKey"},
                    {"name": "profile_sex", "type": "varchar", "expression": "profile.p_sex", "isCalculated": true},
                    {"name": "order_count", "type": "bigint", "expression": "count(orders.o_orderkey)", "isCalculated": true},
                    {"name": "order_count_by_key", "type": "bigint", "expression": "count(orders_c_custkey.o_orderkey)", "isCalculated": true},
                    {"name": "both_order_counts", "type": "bigint", "expression": "count(orders.o_orderkey) + count(orders_c_custkey.o_orderkey)", "isCalculated": true},
                    {"name": "客戶檔案", "type": "profile", "relationship": "CustomerProfile"}
                ]),
                "profile" => serde_json::json!([
                    {"name": "檔案客戶", "type": "customer", "relationship": "CustomerProfile"}
                ]),
                _ => serde_json::json!([]),
            };
            columns.extend(new_columns.as_array().unwrap().iter().cloned());
        }
        let mdl = serde_json::from_value::<Manifest>(mdl_json).unwrap();
        Ok(Arc::new(AnalyzedWrenMDL::analyze(
            mdl,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?))
    }

    async fn plan_relationship_alias(sql: &str) -> Result<String> {
        let analyzed_mdl = relationship_alias_mdl()?;
        let properties = Arc::new(HashMap::new());
        transform_sql_with_ctx(
            &create_wren_ctx(None, analyzed_mdl.wren_mdl().data_source().as_ref()),
            Arc::clone(&analyzed_mdl),
            &[],
            properties,
            sql,
        )
        .await
    }

    #[tokio::test]
    async fn test_unsupported_join_condition_fails_only_where_planned() -> Result<()> {
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("order_id", "int").build())
                    .column(ColumnBuilder::new("customer_id", "int").build())
                    .column(
                        ColumnBuilder::new_relationship("buyer", "customers", "orders_buyer")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("buyer_name", "string")
                            .expression("buyer.name")
                            .build(),
                    )
                    .primary_key("order_id")
                    .build(),
            )
            .model(
                ModelBuilder::new("customers")
                    .table_reference("customers")
                    .column(ColumnBuilder::new("customer_id", "int").build())
                    .column(ColumnBuilder::new("name", "string").build())
                    .primary_key("customer_id")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("orders_buyer")
                    .model("orders")
                    .model("customers")
                    .join_type(JoinType::ManyToOne)
                    .condition(
                        "orders.customer_id = customers.customer_id OR orders.order_id = customers.customer_id",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let plan = |sql: &'static str| {
            let analyzed_mdl = Arc::clone(&analyzed_mdl);
            async move {
                transform_sql_with_ctx(
                    &create_wren_ctx(None, None),
                    analyzed_mdl,
                    &[],
                    Arc::new(HashMap::new()),
                    sql,
                )
                .await
            }
        };
        plan("SELECT order_id FROM orders").await?;
        let err = plan("SELECT buyer_name FROM orders")
            .await
            .expect_err("the join needs a conjunction of equalities");
        assert!(
            err.to_string()
                .contains("Join condition must be a conjunction of column equalities"),
            "{err}"
        );
        Ok(())
    }

    /// `visit` reads `first` and `second` of `station` through `site`, a relationship column not named after
    /// `station`, so `station` is joined under a relation alias and its columns are renamed.
    fn station_reading_manifest(first: &str, second: &str) -> Manifest {
        ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("visit")
                    .table_reference("visit")
                    .column(ColumnBuilder::new("visit_id", "int").build())
                    .column(ColumnBuilder::new("station_id", "int").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "site",
                            "station",
                            "visit_station",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("first_reading", "int")
                            .expression(&format!("site.{first}"))
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("second_reading", "int")
                            .expression(&format!("site.{second}"))
                            .build(),
                    )
                    .primary_key("visit_id")
                    .build(),
            )
            .model(
                ModelBuilder::new("station")
                    .table_reference("station")
                    .column(ColumnBuilder::new("station_id", "int").build())
                    .column(ColumnBuilder::new(first, "int").build())
                    .column(ColumnBuilder::new(second, "int").build())
                    .primary_key("station_id")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("visit_station")
                    .model("visit")
                    .model("station")
                    .join_type(JoinType::ManyToOne)
                    .condition("visit.station_id = station.station_id")
                    .build(),
            )
            .build()
    }

    /// The identifiers of `sql` that name no model or column of `manifest`.
    fn generated_identifiers(sql: &str, manifest: &Manifest) -> BTreeSet<String> {
        let original: HashSet<&str> = manifest
            .models
            .iter()
            .flat_map(|m| {
                std::iter::once(m.name()).chain(m.columns.iter().map(|c| c.name()))
            })
            .collect();
        Tokenizer::new(&GenericDialect {}, sql)
            .tokenize()
            .unwrap()
            .into_iter()
            .filter_map(|token| match token {
                Token::Word(word) if !original.contains(word.value.as_str()) => {
                    Some(word.value)
                }
                _ => None,
            })
            .collect()
    }

    #[tokio::test]
    async fn test_long_columns_through_a_relation_alias_keep_distinct_bounded_names(
    ) -> Result<()> {
        // 43 bytes each, alike but for the last byte: renamed `<alias>__<column>` they were 64 bytes, and
        // Postgres, which truncates identifiers past 63 bytes, read both as one ambiguous column.
        const PREFIX: &str = "reading_recorded_by_the_sensor_at_station_";
        let (first, second) = (format!("{PREFIX}1"), format!("{PREFIX}2"));
        assert_eq!(first.len(), 43);
        let manifest = station_reading_manifest(&first, &second);
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let planned = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            analyzed_mdl,
            &[],
            Arc::new(HashMap::new()),
            "SELECT first_reading, second_reading FROM visit",
        )
        .await?;

        let generated = generated_identifiers(&planned, &manifest);
        assert!(
            generated.iter().any(|word| word.starts_with("__rel_")),
            "station is joined under a relation alias: {planned}"
        );
        for word in &generated {
            assert!(
                word.len() <= RELATION_COLUMN_NAME_LIMIT,
                "{word} is {} bytes: {planned}",
                word.len()
            );
        }

        let ctx = create_wren_ctx(None, None);
        ctx.register_batch(
            "visit",
            RecordBatch::try_from_iter(vec![
                ("visit_id", Arc::new(Int64Array::from(vec![1])) as ArrayRef),
                (
                    "station_id",
                    Arc::new(Int64Array::from(vec![7])) as ArrayRef,
                ),
            ])?,
        )?;
        ctx.register_batch(
            "station",
            RecordBatch::try_from_iter(vec![
                (
                    "station_id",
                    Arc::new(Int64Array::from(vec![7])) as ArrayRef,
                ),
                (
                    first.as_str(),
                    Arc::new(Int64Array::from(vec![10])) as ArrayRef,
                ),
                (
                    second.as_str(),
                    Arc::new(Int64Array::from(vec![20])) as ArrayRef,
                ),
            ])?,
        )?;
        let batches = ctx.sql(&planned).await?.collect().await?;
        assert_snapshot!(batches_to_string(&batches), @r"
        +---------------+----------------+
        | first_reading | second_reading |
        +---------------+----------------+
        | 10            | 20             |
        +---------------+----------------+
        ");
        Ok(())
    }

    #[tokio::test]
    async fn test_columns_renamed_alike_under_a_relation_alias_are_refused() -> Result<()>
    {
        // Two names whose hashed renamed forms are the same 9 digits.
        let manifest = station_reading_manifest("column_31376909", "column_67380620");
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let err = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            analyzed_mdl,
            &[],
            Arc::new(HashMap::new()),
            "SELECT first_reading FROM visit",
        )
        .await
        .expect_err("two columns would take one name");
        assert!(
            err.to_string().contains(
                "Columns 'column_31376909' and 'column_67380620' of model 'station' are both named"
            ),
            "{err}"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_calculated_field_through_renamed_relationship_column() -> Result<()> {
        // customer_o_orderkey reaches customer, but is not named after it: customer is joined under the column.
        let result =
            plan_relationship_alias("select customer_name_by_key from orders").await?;
        assert_snapshot!(result, @"SELECT orders.customer_name_by_key FROM (SELECT __relation__1.__rel_0k6o7o475hglv__c_name AS customer_name_by_key FROM (SELECT __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__c_name AS __rel_0k6o7o475hglv__c_name, __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__uepajcycz AS __rel_0k6o7o475hglv__uepajcycz, orders.o_orderkey AS o_orderkey FROM (SELECT customer.c_name AS __rel_0k6o7o475hglv__c_name, customer.c_custkey AS __rel_0k6o7o475hglv__uepajcycz FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer) AS __rel_0k6o7o475hglv RIGHT OUTER JOIN (SELECT __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders ON __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__uepajcycz = orders.o_orderkey) AS __relation__1) AS orders");
        Ok(())
    }

    #[tokio::test]
    async fn test_calculated_fields_through_two_relationships_to_one_model() -> Result<()>
    {
        // Each relationship joins customer once, on its own condition.
        let result = plan_relationship_alias(
            "select customer_name, customer_name_by_key from orders",
        )
        .await?;
        assert_snapshot!(result, @"SELECT orders.customer_name, orders.customer_name_by_key FROM (SELECT __relation__2.c_name AS customer_name, __relation__2.__rel_0k6o7o475hglv__c_name AS customer_name_by_key FROM (SELECT __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__c_name AS __rel_0k6o7o475hglv__c_name, __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__uepajcycz AS __rel_0k6o7o475hglv__uepajcycz, __relation__1.c_custkey AS c_custkey, __relation__1.c_name AS c_name, __relation__1.o_custkey AS o_custkey, __relation__1.o_orderkey AS o_orderkey FROM (SELECT customer.c_name AS __rel_0k6o7o475hglv__c_name, customer.c_custkey AS __rel_0k6o7o475hglv__uepajcycz FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer) AS __rel_0k6o7o475hglv RIGHT OUTER JOIN (SELECT customer.c_custkey AS c_custkey, customer.c_name AS c_name, orders.o_custkey AS o_custkey, orders.o_orderkey AS o_orderkey FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer) AS customer RIGHT OUTER JOIN (SELECT __source.o_custkey AS o_custkey, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders ON customer.c_custkey = orders.o_custkey) AS __relation__1 ON __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__uepajcycz = __relation__1.o_orderkey) AS __relation__2) AS orders");
        // The same in one expression.
        let result = plan_relationship_alias("select both_names from orders").await?;
        assert_snapshot!(result, @"SELECT orders.both_names FROM (SELECT concat(__relation__2.c_name, __relation__2.__rel_0k6o7o475hglv__c_name) AS both_names FROM (SELECT __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__c_name AS __rel_0k6o7o475hglv__c_name, __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__uepajcycz AS __rel_0k6o7o475hglv__uepajcycz, __relation__1.c_custkey AS c_custkey, __relation__1.c_name AS c_name, __relation__1.o_custkey AS o_custkey, __relation__1.o_orderkey AS o_orderkey FROM (SELECT customer.c_name AS __rel_0k6o7o475hglv__c_name, customer.c_custkey AS __rel_0k6o7o475hglv__uepajcycz FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer) AS __rel_0k6o7o475hglv RIGHT OUTER JOIN (SELECT customer.c_custkey AS c_custkey, customer.c_name AS c_name, orders.o_custkey AS o_custkey, orders.o_orderkey AS o_orderkey FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer) AS customer RIGHT OUTER JOIN (SELECT __source.o_custkey AS o_custkey, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders ON customer.c_custkey = orders.o_custkey) AS __relation__1 ON __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__uepajcycz = __relation__1.o_orderkey) AS __relation__2) AS orders");
        Ok(())
    }

    #[tokio::test]
    async fn test_calculated_fields_through_relationships_to_two_models() -> Result<()> {
        let result =
            plan_relationship_alias("select customer_name, profile_sex from orders")
                .await?;
        assert_snapshot!(result, @r#"SELECT orders.customer_name, orders.profile_sex FROM (SELECT __relation__2.c_name AS customer_name, __relation__2.__rel_1mqt9c2cxfm32__p_sex AS profile_sex FROM (SELECT __rel_1mqt9c2cxfm32.__rel_1mqt9c2cxfm32__p_sex AS __rel_1mqt9c2cxfm32__p_sex, __rel_1mqt9c2cxfm32.__rel_1mqt9c2cxfm32__vbv2j0a6y AS __rel_1mqt9c2cxfm32__vbv2j0a6y, __relation__1.c_custkey AS c_custkey, __relation__1.c_name AS c_name, __relation__1.o_custkey AS o_custkey FROM (SELECT "profile".p_sex AS __rel_1mqt9c2cxfm32__p_sex, "profile".p_custkey AS __rel_1mqt9c2cxfm32__vbv2j0a6y FROM (SELECT "profile".p_custkey, "profile".p_sex FROM (SELECT __source.p_custkey AS p_custkey, __source.p_sex AS p_sex FROM "profile" AS __source) AS "profile") AS "profile") AS __rel_1mqt9c2cxfm32 RIGHT OUTER JOIN (SELECT customer.c_custkey AS c_custkey, customer.c_name AS c_name, orders.o_custkey AS o_custkey FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer) AS customer RIGHT OUTER JOIN (SELECT __source.o_custkey AS o_custkey FROM orders AS __source) AS orders ON customer.c_custkey = orders.o_custkey) AS __relation__1 ON __rel_1mqt9c2cxfm32.__rel_1mqt9c2cxfm32__vbv2j0a6y = __relation__1.o_custkey) AS __relation__2) AS orders"#);
        Ok(())
    }

    #[tokio::test]
    async fn test_calculated_fields_through_paths_reaching_one_model() -> Result<()> {
        // profile and customer.profile are both named after the models they reach but are two joins, so each
        // is joined under its path; so is customer_o_orderkey.profile, below an aliased step.
        let result = plan_relationship_alias(
            "select profile_sex, customer_profile_sex, sex_by_key from orders",
        )
        .await?;
        assert_snapshot!(result, @r#"SELECT orders.profile_sex, orders.customer_profile_sex, orders.sex_by_key FROM (SELECT __relation__5.__rel_3o3btcnfu8zti__p_sex AS customer_profile_sex, __relation__5.__rel_1mqt9c2cxfm32__p_sex AS profile_sex, __relation__5.__rel_0keehvhxiwg5d__p_sex AS sex_by_key FROM (SELECT __relation__4.__rel_0k6o7o475hglv__uepajcycz AS __rel_0k6o7o475hglv__uepajcycz, __rel_0keehvhxiwg5d.__rel_0keehvhxiwg5d__p_sex AS __rel_0keehvhxiwg5d__p_sex, __rel_0keehvhxiwg5d.__rel_0keehvhxiwg5d__vbv2j0a6y AS __rel_0keehvhxiwg5d__vbv2j0a6y, __relation__4.__rel_1mqt9c2cxfm32__p_sex AS __rel_1mqt9c2cxfm32__p_sex, __relation__4.__rel_1mqt9c2cxfm32__vbv2j0a6y AS __rel_1mqt9c2cxfm32__vbv2j0a6y, __relation__4.__rel_3o3btcnfu8zti__p_sex AS __rel_3o3btcnfu8zti__p_sex, __relation__4.__rel_3o3btcnfu8zti__vbv2j0a6y AS __rel_3o3btcnfu8zti__vbv2j0a6y, __relation__4.c_custkey AS c_custkey, __relation__4.o_custkey AS o_custkey, __relation__4.o_orderkey AS o_orderkey FROM (SELECT "profile".p_sex AS __rel_0keehvhxiwg5d__p_sex, "profile".p_custkey AS __rel_0keehvhxiwg5d__vbv2j0a6y FROM (SELECT "profile".p_custkey, "profile".p_sex FROM (SELECT __source.p_custkey AS p_custkey, __source.p_sex AS p_sex FROM "profile" AS __source) AS "profile") AS "profile") AS __rel_0keehvhxiwg5d RIGHT OUTER JOIN (SELECT __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__uepajcycz AS __rel_0k6o7o475hglv__uepajcycz, __relation__3.__rel_1mqt9c2cxfm32__p_sex AS __rel_1mqt9c2cxfm32__p_sex, __relation__3.__rel_1mqt9c2cxfm32__vbv2j0a6y AS __rel_1mqt9c2cxfm32__vbv2j0a6y, __relation__3.__rel_3o3btcnfu8zti__p_sex AS __rel_3o3btcnfu8zti__p_sex, __relation__3.__rel_3o3btcnfu8zti__vbv2j0a6y AS __rel_3o3btcnfu8zti__vbv2j0a6y, __relation__3.c_custkey AS c_custkey, __relation__3.o_custkey AS o_custkey, __relation__3.o_orderkey AS o_orderkey FROM (SELECT customer.c_custkey AS __rel_0k6o7o475hglv__uepajcycz FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer) AS __rel_0k6o7o475hglv RIGHT OUTER JOIN (SELECT __relation__2.__rel_1mqt9c2cxfm32__p_sex AS __rel_1mqt9c2cxfm32__p_sex, __relation__2.__rel_1mqt9c2cxfm32__vbv2j0a6y AS __rel_1mqt9c2cxfm32__vbv2j0a6y, __rel_3o3btcnfu8zti.__rel_3o3btcnfu8zti__p_sex AS __rel_3o3btcnfu8zti__p_sex, __rel_3o3btcnfu8zti.__rel_3o3btcnfu8zti__vbv2j0a6y AS __rel_3o3btcnfu8zti__vbv2j0a6y, __relation__2.c_custkey AS c_custkey, __relation__2.o_custkey AS o_custkey, __relation__2.o_orderkey AS o_orderkey FROM (SELECT "profile".p_sex AS __rel_3o3btcnfu8zti__p_sex, "profile".p_custkey AS __rel_3o3btcnfu8zti__vbv2j0a6y FROM (SELECT "profile".p_custkey, "profile".p_sex FROM (SELECT __source.p_custkey AS p_custkey, __source.p_sex AS p_sex FROM "profile" AS __source) AS "profile") AS "profile") AS __rel_3o3btcnfu8zti RIGHT OUTER JOIN (SELECT __relation__1.__rel_1mqt9c2cxfm32__p_sex AS __rel_1mqt9c2cxfm32__p_sex, __relation__1.__rel_1mqt9c2cxfm32__vbv2j0a6y AS __rel_1mqt9c2cxfm32__vbv2j0a6y, customer.c_custkey AS c_custkey, __relation__1.o_custkey AS o_custkey, __relation__1.o_orderkey AS o_orderkey FROM (SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer) AS customer RIGHT OUTER JOIN (SELECT __rel_1mqt9c2cxfm32.__rel_1mqt9c2cxfm32__p_sex AS __rel_1mqt9c2cxfm32__p_sex, __rel_1mqt9c2cxfm32.__rel_1mqt9c2cxfm32__vbv2j0a6y AS __rel_1mqt9c2cxfm32__vbv2j0a6y, orders.o_custkey AS o_custkey, orders.o_orderkey AS o_orderkey FROM (SELECT "profile".p_sex AS __rel_1mqt9c2cxfm32__p_sex, "profile".p_custkey AS __rel_1mqt9c2cxfm32__vbv2j0a6y FROM (SELECT "profile".p_custkey, "profile".p_sex FROM (SELECT __source.p_custkey AS p_custkey, __source.p_sex AS p_sex FROM "profile" AS __source) AS "profile") AS "profile") AS __rel_1mqt9c2cxfm32 RIGHT OUTER JOIN (SELECT __source.o_custkey AS o_custkey, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders ON __rel_1mqt9c2cxfm32.__rel_1mqt9c2cxfm32__vbv2j0a6y = orders.o_custkey) AS __relation__1 ON customer.c_custkey = __relation__1.o_custkey) AS __relation__2 ON __rel_3o3btcnfu8zti.__rel_3o3btcnfu8zti__vbv2j0a6y = __relation__2.c_custkey) AS __relation__3 ON __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__uepajcycz = __relation__3.o_orderkey) AS __relation__4 ON __rel_0keehvhxiwg5d.__rel_0keehvhxiwg5d__vbv2j0a6y = __relation__4.__rel_0k6o7o475hglv__uepajcycz) AS __relation__5) AS orders"#);
        Ok(())
    }

    #[tokio::test]
    async fn test_calculated_field_reads_calculated_field_through_renamed_relationship(
    ) -> Result<()> {
        let result =
            plan_relationship_alias("select custkey_plus_by_key from orders").await?;
        assert_snapshot!(result, @"SELECT orders.custkey_plus_by_key FROM (SELECT __relation__1.__rel_0k6o7o475hglv__4npz1cv92 AS custkey_plus_by_key FROM (SELECT __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__4npz1cv92 AS __rel_0k6o7o475hglv__4npz1cv92, __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__uepajcycz AS __rel_0k6o7o475hglv__uepajcycz, orders.o_orderkey AS o_orderkey FROM (SELECT customer.custkey_plus AS __rel_0k6o7o475hglv__4npz1cv92, customer.c_custkey AS __rel_0k6o7o475hglv__uepajcycz FROM (SELECT customer.c_custkey, customer.c_custkey + 1 AS custkey_plus FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer) AS __rel_0k6o7o475hglv RIGHT OUTER JOIN (SELECT __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders ON __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__uepajcycz = orders.o_orderkey) AS __relation__1) AS orders");
        Ok(())
    }

    #[tokio::test]
    async fn test_calculated_field_through_three_relationships() -> Result<()> {
        // Every step after an aliased one is aliased too, and each renames its columns.
        let result =
            plan_relationship_alias("select customer_name_via_profile from orders")
                .await?;
        assert_snapshot!(result, @r#"SELECT orders.customer_name_via_profile FROM (SELECT __relation__3.__rel_0ex978uj0l8fp__c_name AS customer_name_via_profile FROM (SELECT __rel_0ex978uj0l8fp.__rel_0ex978uj0l8fp__c_name AS __rel_0ex978uj0l8fp__c_name, __rel_0ex978uj0l8fp.__rel_0ex978uj0l8fp__uepajcycz AS __rel_0ex978uj0l8fp__uepajcycz, __relation__2.__rel_0k6o7o475hglv__uepajcycz AS __rel_0k6o7o475hglv__uepajcycz, __relation__2.__rel_0keehvhxiwg5d__vbv2j0a6y AS __rel_0keehvhxiwg5d__vbv2j0a6y, __relation__2.o_orderkey AS o_orderkey FROM (SELECT customer.c_name AS __rel_0ex978uj0l8fp__c_name, customer.c_custkey AS __rel_0ex978uj0l8fp__uepajcycz FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer) AS __rel_0ex978uj0l8fp RIGHT OUTER JOIN (SELECT __relation__1.__rel_0k6o7o475hglv__uepajcycz AS __rel_0k6o7o475hglv__uepajcycz, __rel_0keehvhxiwg5d.__rel_0keehvhxiwg5d__vbv2j0a6y AS __rel_0keehvhxiwg5d__vbv2j0a6y, __relation__1.o_orderkey AS o_orderkey FROM (SELECT "profile".p_custkey AS __rel_0keehvhxiwg5d__vbv2j0a6y FROM (SELECT "profile".p_custkey FROM (SELECT __source.p_custkey AS p_custkey FROM "profile" AS __source) AS "profile") AS "profile") AS __rel_0keehvhxiwg5d RIGHT OUTER JOIN (SELECT __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__uepajcycz AS __rel_0k6o7o475hglv__uepajcycz, orders.o_orderkey AS o_orderkey FROM (SELECT customer.c_custkey AS __rel_0k6o7o475hglv__uepajcycz FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer) AS __rel_0k6o7o475hglv RIGHT OUTER JOIN (SELECT __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders ON __rel_0k6o7o475hglv.__rel_0k6o7o475hglv__uepajcycz = orders.o_orderkey) AS __relation__1 ON __rel_0keehvhxiwg5d.__rel_0keehvhxiwg5d__vbv2j0a6y = __relation__1.__rel_0k6o7o475hglv__uepajcycz) AS __relation__2 ON __rel_0ex978uj0l8fp.__rel_0ex978uj0l8fp__uepajcycz = __relation__2.__rel_0keehvhxiwg5d__vbv2j0a6y) AS __relation__3) AS orders"#);
        Ok(())
    }

    #[tokio::test]
    async fn test_nested_calculated_field_and_direct_path_reach_one_model() -> Result<()>
    {
        // customer.profile_sex joins profile inside customer's own plan, so it does not share the join of
        // orders.profile.
        let result =
            plan_relationship_alias("select nested_profile_sex, profile_sex from orders")
                .await?;
        assert_snapshot!(result, @r#"SELECT orders.nested_profile_sex, orders.profile_sex FROM (SELECT __relation__2.profile_sex AS nested_profile_sex, __relation__2.__rel_1mqt9c2cxfm32__p_sex AS profile_sex FROM (SELECT __relation__1.__rel_1mqt9c2cxfm32__p_sex AS __rel_1mqt9c2cxfm32__p_sex, __relation__1.__rel_1mqt9c2cxfm32__vbv2j0a6y AS __rel_1mqt9c2cxfm32__vbv2j0a6y, customer.c_custkey AS c_custkey, customer.profile_sex AS profile_sex, __relation__1.o_custkey AS o_custkey FROM (SELECT customer.c_custkey, customer.profile_sex FROM (SELECT __relation__1.c_custkey AS c_custkey, __relation__1.p_sex AS profile_sex FROM (SELECT customer.c_custkey AS c_custkey, "profile".p_custkey AS p_custkey, "profile".p_sex AS p_sex FROM (SELECT "profile".p_custkey, "profile".p_sex FROM (SELECT "profile".p_custkey, "profile".p_sex FROM (SELECT __source.p_custkey AS p_custkey, __source.p_sex AS p_sex FROM "profile" AS __source) AS "profile") AS "profile") AS "profile" RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer ON "profile".p_custkey = customer.c_custkey) AS __relation__1) AS customer) AS customer RIGHT OUTER JOIN (SELECT __rel_1mqt9c2cxfm32.__rel_1mqt9c2cxfm32__p_sex AS __rel_1mqt9c2cxfm32__p_sex, __rel_1mqt9c2cxfm32.__rel_1mqt9c2cxfm32__vbv2j0a6y AS __rel_1mqt9c2cxfm32__vbv2j0a6y, orders.o_custkey AS o_custkey FROM (SELECT "profile".p_sex AS __rel_1mqt9c2cxfm32__p_sex, "profile".p_custkey AS __rel_1mqt9c2cxfm32__vbv2j0a6y FROM (SELECT "profile".p_custkey, "profile".p_sex FROM (SELECT __source.p_custkey AS p_custkey, __source.p_sex AS p_sex FROM "profile" AS __source) AS "profile") AS "profile") AS __rel_1mqt9c2cxfm32 RIGHT OUTER JOIN (SELECT __source.o_custkey AS o_custkey FROM orders AS __source) AS orders ON __rel_1mqt9c2cxfm32.__rel_1mqt9c2cxfm32__vbv2j0a6y = orders.o_custkey) AS __relation__1 ON customer.c_custkey = __relation__1.o_custkey) AS __relation__2) AS orders"#);
        Ok(())
    }

    #[tokio::test]
    async fn test_calculated_fields_through_non_ascii_relationship_columns() -> Result<()>
    {
        // The alias and the renamed columns come from the relationship column's name, so they are quoted
        // like any other identifier.
        let result = plan_relationship_alias(r#"select "客戶名稱" from orders"#).await?;
        assert_snapshot!(result, @r#"SELECT orders."客戶名稱" FROM (SELECT __relation__1.__rel_2ki7c7h8ccsod__c_name AS "客戶名稱" FROM (SELECT __rel_2ki7c7h8ccsod.__rel_2ki7c7h8ccsod__c_name AS __rel_2ki7c7h8ccsod__c_name, __rel_2ki7c7h8ccsod.__rel_2ki7c7h8ccsod__uepajcycz AS __rel_2ki7c7h8ccsod__uepajcycz, orders.o_orderkey AS o_orderkey FROM (SELECT customer.c_name AS __rel_2ki7c7h8ccsod__c_name, customer.c_custkey AS __rel_2ki7c7h8ccsod__uepajcycz FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer) AS __rel_2ki7c7h8ccsod RIGHT OUTER JOIN (SELECT __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders ON __rel_2ki7c7h8ccsod.__rel_2ki7c7h8ccsod__uepajcycz = orders.o_orderkey) AS __relation__1) AS orders"#);
        let unquoted =
            plan_relationship_alias(r#"select "客戶名稱_無引號" from orders"#).await?;
        assert_eq!(
            unquoted.replace("客戶名稱_無引號", "客戶名稱"),
            result,
            "an unquoted path plans like a quoted one"
        );
        let result = plan_relationship_alias(r#"select "客戶性別" from orders"#).await?;
        assert_snapshot!(result, @r#"SELECT orders."客戶性別" FROM (SELECT __relation__2.__rel_3dsvei4v86iiv__p_sex AS "客戶性別" FROM (SELECT __relation__1.__rel_2ki7c7h8ccsod__uepajcycz AS __rel_2ki7c7h8ccsod__uepajcycz, __rel_3dsvei4v86iiv.__rel_3dsvei4v86iiv__p_sex AS __rel_3dsvei4v86iiv__p_sex, __rel_3dsvei4v86iiv.__rel_3dsvei4v86iiv__vbv2j0a6y AS __rel_3dsvei4v86iiv__vbv2j0a6y, __relation__1.o_orderkey AS o_orderkey FROM (SELECT "profile".p_sex AS __rel_3dsvei4v86iiv__p_sex, "profile".p_custkey AS __rel_3dsvei4v86iiv__vbv2j0a6y FROM (SELECT "profile".p_custkey, "profile".p_sex FROM (SELECT __source.p_custkey AS p_custkey, __source.p_sex AS p_sex FROM "profile" AS __source) AS "profile") AS "profile") AS __rel_3dsvei4v86iiv RIGHT OUTER JOIN (SELECT __rel_2ki7c7h8ccsod.__rel_2ki7c7h8ccsod__uepajcycz AS __rel_2ki7c7h8ccsod__uepajcycz, orders.o_orderkey AS o_orderkey FROM (SELECT customer.c_custkey AS __rel_2ki7c7h8ccsod__uepajcycz FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer) AS __rel_2ki7c7h8ccsod RIGHT OUTER JOIN (SELECT __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders ON __rel_2ki7c7h8ccsod.__rel_2ki7c7h8ccsod__uepajcycz = orders.o_orderkey) AS __relation__1 ON __rel_3dsvei4v86iiv.__rel_3dsvei4v86iiv__vbv2j0a6y = __relation__1.__rel_2ki7c7h8ccsod__uepajcycz) AS __relation__2) AS orders"#);
        let result =
            plan_relationship_alias("select name_by_spaced_key from orders").await?;
        assert_snapshot!(result, @"SELECT orders.name_by_spaced_key FROM (SELECT __relation__1.__rel_1m8q1mkt7op49__c_name AS name_by_spaced_key FROM (SELECT __rel_1m8q1mkt7op49.__rel_1m8q1mkt7op49__c_name AS __rel_1m8q1mkt7op49__c_name, __rel_1m8q1mkt7op49.__rel_1m8q1mkt7op49__uepajcycz AS __rel_1m8q1mkt7op49__uepajcycz, orders.o_orderkey AS o_orderkey FROM (SELECT customer.c_name AS __rel_1m8q1mkt7op49__c_name, customer.c_custkey AS __rel_1m8q1mkt7op49__uepajcycz FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer) AS __rel_1m8q1mkt7op49 RIGHT OUTER JOIN (SELECT __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders ON __rel_1m8q1mkt7op49.__rel_1m8q1mkt7op49__uepajcycz = orders.o_orderkey) AS __relation__1) AS orders");
        Ok(())
    }

    #[tokio::test]
    async fn test_aggregate_over_two_to_many_paths_fails() -> Result<()> {
        // Both paths would join before the group by, so each count would be multiplied by the other's rows.
        plan_relationship_alias("select order_count, order_count_by_key from customer")
            .await?;
        let err = plan_relationship_alias("select both_order_counts from customer")
            .await
            .unwrap_err();
        assert!(
            err.to_string().contains("calculated field both_order_counts aggregates through two to-many relationship paths, customer.orders and customer.orders_c_custkey; use one calculated field per path"),
            "{err}"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_relationship_column_named_like_a_path_plans_its_own_join() -> Result<()>
    {
        // The column customer_o_orderkey__profile and the path customer_o_orderkey.profile once came out with
        // the same alias, the path joined by `__`. Path aliases are hashes of the path now, so each is its own
        // join.
        let result =
            plan_relationship_alias("select sex_by_key, colliding_sex from orders")
                .await?;
        let aliases: HashSet<_> = generated_relation_aliases(&result).collect();
        // customer_o_orderkey, customer_o_orderkey.profile, customer_o_orderkey__profile
        assert_eq!(aliases.len(), 3, "{result}");
        Ok(())
    }

    /// The path aliases a plan joins under, each once.
    fn generated_relation_aliases(sql: &str) -> impl Iterator<Item = String> + '_ {
        sql.split(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
            .filter(|word| word.starts_with("__rel_"))
            .map(|word| word[.."__rel_".len() + 13].to_string())
    }

    #[tokio::test]
    async fn test_deep_non_ascii_relationship_path_identifiers_fit_identifier_limits(
    ) -> Result<()> {
        // Five CJK relationship columns: joined by `__`, the path would be a 62-byte alias with 73-byte renamed
        // columns. Postgres truncates identifiers past 63 bytes and Oracle before 12.2 refuses them past 30.
        let analyzed_mdl = relationship_alias_mdl()?;
        let result =
            plan_relationship_alias(r#"select "深層客戶名稱" from orders"#).await?;

        // Every identifier the planner made up, renamed columns included, whole.
        for word in generated_identifiers(&result, &analyzed_mdl.wren_mdl().manifest) {
            assert!(
                word.len() <= RELATION_COLUMN_NAME_LIMIT,
                "{word} is {} bytes: {result}",
                word.len()
            );
        }
        // orders.客戶, then each of the four steps after it.
        let aliases: HashSet<_> = generated_relation_aliases(&result).collect();
        assert_eq!(aliases.len(), 5, "{result}");
        assert!(
            !result.contains("客戶檔案") && !result.contains("檔案客戶"),
            "no relationship column name is part of an identifier: {result}"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_to_many_calculation_through_renamed_relationship_column() -> Result<()>
    {
        let result = plan_relationship_alias(
            "select order_count, order_count_by_key from customer",
        )
        .await?;
        assert_snapshot!(result, @"SELECT customer.order_count, customer.order_count_by_key FROM (SELECT __relation__2.order_count AS order_count, __relation__2.order_count_by_key AS order_count_by_key FROM (SELECT __relation__1.__column__1 AS __column__1, __relation__1.__column__2 AS __column__2, __relation__1.order_count AS order_count, order_count_by_key.c_custkey AS __column__3, order_count_by_key.order_count_by_key AS order_count_by_key FROM (SELECT __relation__1.c_custkey AS c_custkey, count(__relation__1.__rel_101hu8sh51gp7__taxytoqsc) AS order_count_by_key FROM (SELECT __rel_101hu8sh51gp7.__rel_101hu8sh51gp7__taxytoqsc AS __rel_101hu8sh51gp7__taxytoqsc, customer.c_custkey AS c_custkey FROM (SELECT orders.o_orderkey AS __rel_101hu8sh51gp7__taxytoqsc FROM (SELECT orders.o_orderkey FROM (SELECT __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders) AS orders) AS __rel_101hu8sh51gp7 RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer ON __rel_101hu8sh51gp7.__rel_101hu8sh51gp7__taxytoqsc = customer.c_custkey) AS __relation__1 GROUP BY __relation__1.c_custkey) AS order_count_by_key RIGHT OUTER JOIN (SELECT customer.c_custkey AS __column__1, order_count.c_custkey AS __column__2, order_count.order_count AS order_count FROM (SELECT __relation__1.c_custkey AS c_custkey, count(__relation__1.o_orderkey) AS order_count FROM (SELECT customer.c_custkey AS c_custkey, orders.o_custkey AS o_custkey, orders.o_orderkey AS o_orderkey FROM (SELECT orders.o_custkey, orders.o_orderkey FROM (SELECT orders.o_custkey, orders.o_orderkey FROM (SELECT __source.o_custkey AS o_custkey, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders) AS orders) AS orders RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer ON orders.o_custkey = customer.c_custkey) AS __relation__1 GROUP BY __relation__1.c_custkey) AS order_count RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer ON order_count.c_custkey = customer.c_custkey) AS __relation__1 ON order_count_by_key.c_custkey = __relation__1.__column__1) AS __relation__2) AS customer");
        Ok(())
    }

    #[tokio::test]
    async fn test_uppercase_catalog_schema() -> Result<()> {
        let manifest = ManifestBuilder::new()
            .catalog("CTest")
            .schema("STest")
            .model(
                ModelBuilder::new("Customer")
                    .table_reference("datafusion.public.customer")
                    .column(ColumnBuilder::new("Custkey", "int").build())
                    .column(ColumnBuilder::new("Name", "string").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = r#"select * from CTest.STest.Customer"#;
        let actual = mdl::transform_sql_with_ctx(
            &create_wren_ctx(None, analyzed_mdl.wren_mdl().data_source().as_ref()),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual,
            @"SELECT \"Customer\".\"Custkey\", \"Customer\".\"Name\" FROM \
            (SELECT \"Customer\".\"Custkey\", \"Customer\".\"Name\" FROM \
            (SELECT __source.\"Custkey\" AS \"Custkey\", __source.\"Name\" AS \"Name\" FROM datafusion.\"public\".customer AS __source) AS \"Customer\") AS \"Customer\"");
        Ok(())
    }

    #[tokio::test]
    async fn test_in_list_mixed_string_numeric_prefers_string() -> Result<()> {
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "varchar").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let ctx = create_wren_ctx(None, analyzed_mdl.wren_mdl().data_source().as_ref());

        let sql = "select c_custkey from customer where c_name in (1, 2)";
        let actual = mdl::transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual,
            @"SELECT customer.c_custkey FROM (SELECT customer.c_custkey, customer.c_name FROM \
            (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer \
            WHERE customer.c_name IN (CAST(1 AS VARCHAR), CAST(2 AS VARCHAR))");

        let sql = "select c_custkey from customer where c_custkey in ('1', '2')";
        let actual = mdl::transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual,
            @"SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM \
            (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer \
            WHERE CAST(customer.c_custkey AS VARCHAR) IN ('1', '2')");
        Ok(())
    }

    #[tokio::test]
    async fn test_remote_function() -> Result<()> {
        env_logger::init();
        let test_data: PathBuf =
            [env!("CARGO_MANIFEST_DIR"), "tests", "data", "functions.csv"]
                .iter()
                .collect();
        let functions = csv::Reader::from_path(test_data)
            .unwrap()
            .into_deserialize::<RemoteFunction>()
            .filter_map(Result::ok)
            .collect::<Vec<_>>();
        let manifest = ManifestBuilder::new()
            .catalog("CTest")
            .schema("STest")
            .model(
                ModelBuilder::new("Customer")
                    .table_reference("datafusion.public.customer")
                    .column(ColumnBuilder::new("Custkey", "int").build())
                    .column(ColumnBuilder::new("Name", "string").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let ctx = create_wren_ctx(None, analyzed_mdl.wren_mdl().data_source().as_ref());
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &functions,
            Arc::new(HashMap::new()),
            r#"select add_two(Custkey) from Customer"#,
        )
        .await?;
        assert_snapshot!(actual, @"SELECT add_two(\"Customer\".\"Custkey\") FROM (SELECT \"Customer\".\"Custkey\" \
        FROM (SELECT __source.\"Custkey\" AS \"Custkey\" FROM datafusion.\"public\".customer AS __source) AS \"Customer\") AS \"Customer\"");

        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &functions,
            Arc::new(HashMap::new()),
            r#"select median("Custkey") from "CTest"."STest"."Customer" group by "Name""#,
        )
        .await?;
        assert_snapshot!(actual, @"SELECT median(\"Customer\".\"Custkey\") FROM (SELECT \"Customer\".\"Custkey\", \"Customer\".\"Name\" \
        FROM (SELECT __source.\"Custkey\" AS \"Custkey\", __source.\"Name\" AS \"Name\" FROM datafusion.\"public\".customer AS __source) AS \"Customer\") AS \"Customer\" \
        GROUP BY \"Customer\".\"Name\"");

        // TODO: support window functions analysis
        // let actual = transform_sql_with_ctx(
        //     &ctx,
        //     Arc::clone(&analyzed_mdl),
        //     &functions,
        //     r#"select max_if("Custkey") OVER (PARTITION BY "Name") from "Customer""#,
        // ).await?;
        // assert_eq!(actual, "");

        Ok(())
    }

    #[tokio::test]
    async fn test_unicode_remote_column_name() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        ctx.register_batch("artist", artist())?;
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("artist")
                    .table_reference("artist")
                    .column(ColumnBuilder::new("名字", "string").build())
                    .column(
                        ColumnBuilder::new("name_append", "string")
                            .expression(r#"名字 || 名字"#)
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new("group", "string")
                            .expression(r#"組別"#)
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new("subscribe", "int")
                            .expression(r#"訂閱數"#)
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new("subscribe_plus", "int")
                            .expression(r#"訂閱數 + 1"#)
                            .build(),
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = r#"select * from wren.test.artist"#;
        let actual = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual,
                           @r#"SELECT artist."名字", artist.name_append, artist."group", artist.subscribe, artist.subscribe_plus FROM (SELECT artist."group", artist.name_append, artist.subscribe, artist.subscribe_plus, artist."名字" FROM (SELECT __source."名字" AS "名字", __source."名字" || __source."名字" AS name_append, __source."組別" AS "group", __source."訂閱數" + 1 AS subscribe_plus, __source."訂閱數" AS subscribe FROM artist AS __source) AS artist) AS artist"#
        );
        ctx.sql(&actual).await?.show().await?;

        let sql = r#"select group from wren.test.artist"#;
        let actual = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual,
                   @"SELECT artist.\"group\" FROM (SELECT artist.\"group\" FROM (SELECT __source.\"組別\" AS \"group\" FROM artist AS __source) AS artist) AS artist");
        ctx.sql(&actual).await?.show().await?;

        let sql = r#"select subscribe_plus from wren.test.artist"#;
        let actual = mdl::transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual,
                   @r#"SELECT artist.subscribe_plus FROM (SELECT artist.subscribe_plus FROM (SELECT __source."訂閱數" + 1 AS subscribe_plus FROM artist AS __source) AS artist) AS artist"#);
        ctx.sql(&actual).await?.show().await
    }

    #[tokio::test]
    async fn test_invalid_infer_remote_table() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        ctx.register_batch("artist", artist())?;
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("artist")
                    .table_reference("artist")
                    .column(
                        ColumnBuilder::new("name_append", "string")
                            .expression(r#"名字 || 名字"#)
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new("lower_name", "string")
                            .expression(r#"lower(名字)"#)
                            .build(),
                    )
                    .build(),
            )
            .build();

        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = r#"select name_append from wren.test.artist"#;
        let _ = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await
        .map_err(|e| {
            assert_snapshot!(
                e.to_string(),
                @"ModelAnalyzeRule\ncaused by\nSchema error: No field named \"名字\"."
            )
        });

        let sql = r#"select lower_name from wren.test.artist"#;
        let _ = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await
        .map_err(|e| {
            assert_snapshot!(
                e.to_string(),
                @"ModelAnalyzeRule\ncaused by\nSchema error: No field named \"名字\"."
            )
        });
        Ok(())
    }

    #[tokio::test]
    async fn test_query_hidden_column() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        ctx.register_batch("artist", artist())?;
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("artist")
                    .table_reference("artist")
                    .column(ColumnBuilder::new("名字", "string").hidden(true).build())
                    .column(
                        ColumnBuilder::new("串接名字", "string")
                            .expression(r#"名字 || 名字"#)
                            .build(),
                    )
                    .build(),
            )
            .build();

        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = r#"select 串接名字 from wren.test.artist"#;
        let actual = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual,
                   @"SELECT artist.\"串接名字\" FROM (SELECT artist.\"串接名字\" FROM (SELECT __source.\"名字\" || __source.\"名字\" AS \"串接名字\" FROM artist AS __source) AS artist) AS artist");
        let sql = r#"select * from wren.test.artist"#;
        let actual = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual,
                   @"SELECT artist.\"串接名字\" FROM (SELECT artist.\"串接名字\" FROM (SELECT __source.\"名字\" || __source.\"名字\" AS \"串接名字\" FROM artist AS __source) AS artist) AS artist");

        let sql = r#"select "名字" from wren.test.artist"#;
        let _ = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
            .await.map_err(|e| {
                assert_snapshot!(
                    e.to_string(),
                    @r#"
                Schema error: No field named "名字". Did you mean 'wren.test.artist."串接名字"'?
                Valid fields are wren.test.artist."串接名字".
                "#
                )
            });
        Ok(())
    }

    /// Issue #2916: a cube measure named like a base-model column must not fail
    /// MDL analysis, so a cube query on that measure plans and reads the column.
    #[tokio::test]
    async fn test_cube_query_on_measure_named_like_base_column() -> Result<()> {
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("order_id", "integer").build())
                    .column(ColumnBuilder::new("amount", "double").build())
                    .build(),
            )
            .cube(
                CubeBuilder::new("order_metrics", "orders")
                    .measure(
                        MeasureBuilder::new("amount", "SUM(amount)", "DOUBLE").build(),
                    )
                    .build(),
            )
            .build();
        let query = CubeQuery {
            cube: "order_metrics".to_string(),
            measures: vec!["amount".to_string()],
            ..Default::default()
        };
        let sql = cube_query_to_sql(&query, &manifest)?;
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let actual = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            analyzed_mdl,
            &[],
            Arc::new(HashMap::new()),
            &sql,
        )
        .await?;
        assert_snapshot!(actual, @"SELECT sum(orders.amount) AS amount FROM (SELECT orders.amount FROM (SELECT __source.amount AS amount FROM orders AS __source) AS orders) AS orders");
        Ok(())
    }

    #[tokio::test]
    async fn test_disable_simplify_expression() -> Result<()> {
        let sql = "select current_date";
        let actual = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::new(AnalyzedWrenMDL::default()),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual, @"SELECT current_date()");
        Ok(())
    }

    #[tokio::test]
    async fn test_disable_decorrelate_predicate_subquery() -> Result<()> {
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("artist")
                    .table_reference("artist")
                    .column(ColumnBuilder::new("出道時間", "timestamp").build())
                    .column(ColumnBuilder::new("名字", "string").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = r#"select * from wren.test.artist where 名字 in (SELECT 名字 FROM wren.test.artist)"#;
        let actual = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual,
                   @r#"SELECT artist."出道時間", artist."名字" FROM (SELECT artist."出道時間", artist."名字" FROM (SELECT __source."出道時間" AS "出道時間", __source."名字" AS "名字" FROM artist AS __source) AS artist) AS artist WHERE artist."名字" IN (SELECT artist."名字" FROM (SELECT artist."名字" FROM (SELECT __source."名字" AS "名字" FROM artist AS __source) AS artist) AS artist)"#);
        Ok(())
    }

    /// This test will be failed if the `出道時間` is not inferred as a timestamp column correctly.
    #[tokio::test]
    async fn test_infer_timestamp_column() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        ctx.register_batch("artist", artist())?;
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("artist")
                    .table_reference("artist")
                    .column(ColumnBuilder::new("出道時間", "timestamp").build())
                    .build(),
            )
            .build();

        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = r#"select current_date > "出道時間" from wren.test.artist"#;
        let actual = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual,
                   @"SELECT CAST(current_date() AS TIMESTAMP) > artist.\"出道時間\" FROM \
                   (SELECT artist.\"出道時間\" FROM (SELECT __source.\"出道時間\" AS \"出道時間\" FROM artist AS __source) AS artist) AS artist");
        Ok(())
    }

    #[tokio::test]
    async fn test_disable_count_wildcard_rule() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::default());
        let sql = "select count(*) from (select 1)";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        // TODO: BigQuery doesn't support the alias include invalid characters (e.g. `*`, `()`).
        //      We should remove the invalid characters for the alias.
        assert_snapshot!(actual, @"SELECT count(1) AS \"count(*)\" FROM (SELECT 1)");
        Ok(())
    }

    async fn assert_sql_valid_executable(sql: &str) -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        // To roundtrip testing, we should register the mock table for the planned sql.
        ctx.register_batch("orders", orders())?;
        ctx.register_batch("customer", customer())?;
        ctx.register_batch("profile", profile())?;

        // show the planned sql
        let df = ctx.sql(sql).await?;
        let plan = df.into_optimized_plan()?;
        let after_roundtrip = plan_to_sql(&plan).map(|sql| sql.to_string())?;
        println!("After roundtrip: {after_roundtrip}");
        match ctx.sql(sql).await?.collect().await {
            Ok(_) => Ok(()),
            Err(e) => {
                eprintln!("Error: {e}");
                Err(e)
            }
        }
    }

    #[tokio::test]
    async fn test_mysql_style_interval() -> Result<()> {
        let ctx = create_wren_ctx(None, Some(&DataSource::MySQL));
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::default());
        let sql = "select interval 1 day";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual, @"SELECT INTERVAL 1 DAY");

        let sql = "SELECT INTERVAL '1 YEAR 1 MONTH'";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual, @"SELECT INTERVAL 13 MONTH");

        let sql = "SELECT INTERVAL '1' YEAR + INTERVAL '2' MONTH + INTERVAL '3' DAY";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(
            actual,
            @"SELECT INTERVAL 12 MONTH + INTERVAL 2 MONTH + INTERVAL 3 DAY"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_unnest_as_table_factor() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new().build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "select * from unnest([1, 2, 3])";
        let actual = transform_sql_with_ctx(
            &ctx,
            analyzed_mdl,
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual, @r#"SELECT "UNNEST(make_array(Int64(1),Int64(2),Int64(3)))" FROM (SELECT UNNEST([1, 2, 3]) AS "UNNEST(make_array(Int64(1),Int64(2),Int64(3)))") AS derived_projection ("UNNEST(make_array(Int64(1),Int64(2),Int64(3)))")"#);

        let manifest = ManifestBuilder::new()
            .data_source(DataSource::BigQuery)
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "select * from unnest([1, 2, 3])";
        let actual = transform_sql_with_ctx(
            &ctx,
            analyzed_mdl,
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual, @r#"SELECT "UNNEST_40make_array_40Int64_401_41_44Int64_402_41_44Int64_403_41_41_41" FROM UNNEST([1, 2, 3])"#);
        Ok(())
    }

    #[tokio::test]
    async fn test_simplify_timestamp() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::default());
        let sql = "select timestamp '2011-01-01 18:00:00 +08:00'";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual, @"SELECT CAST('2011-01-01 10:00:00' AS TIMESTAMP) AS \"Utf8(\"\"2011-01-01 18:00:00 +08:00\"\")\"");

        let sql = "select timestamp '2011-01-01 18:00:00 Asia/Taipei'";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual, @"SELECT CAST('2011-01-01 10:00:00' AS TIMESTAMP) AS \"Utf8(\"\"2011-01-01 18:00:00 Asia/Taipei\"\")\"");
        Ok(())
    }

    #[tokio::test]
    async fn test_eval_timestamp_with_session_timezone() -> Result<()> {
        let mut headers = HashMap::new();
        headers.insert("x-wren-timezone".to_string(), Some("+08:00".to_string()));
        let headers_ref = Arc::new(headers);
        let ctx = create_wren_ctx(None, None);
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::default());
        let sql = "select timestamp '2011-01-01 18:00:00'";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::clone(&headers_ref),
            sql,
        )
        .await?;
        // TIMESTAMP doesn't have timezone, so the timezone will be ignored
        assert_snapshot!(actual, @"SELECT CAST('2011-01-01 18:00:00' AS TIMESTAMP) AS \"Utf8(\"\"2011-01-01 18:00:00\"\")\"");

        let sql = "select timestamp with time zone '2011-01-01 18:00:00'";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::clone(&headers_ref),
            sql,
        )
        .await?;
        // TIMESTAMP WITH TIME ZONE will be converted to the session timezone
        assert_snapshot!(actual, @"SELECT CAST('2011-01-01 10:00:00' AS TIMESTAMP) AS \"Utf8(\"\"2011-01-01 18:00:00\"\")\"");

        let ctx = create_wren_ctx(None, None);
        let mut headers = HashMap::new();
        headers.insert(
            "x-wren-timezone".to_string(),
            Some("America/New_York".to_string()),
        );
        let headers_ref = Arc::new(headers);
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::default());
        // TIMESTAMP WITH TIME ZONE will be converted to the session timezone with daylight saving (UTC -5)
        let sql = "select timestamp with time zone '2024-01-15 18:00:00'";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::clone(&headers_ref),
            sql,
        )
        .await?;
        assert_snapshot!(actual, @"SELECT CAST('2024-01-15 23:00:00' AS TIMESTAMP) AS \"Utf8(\"\"2024-01-15 18:00:00\"\")\"");

        // TIMESTAMP WITH TIME ZONE will be converted to the session timezone without daylight saving (UTC -4)
        let sql = "select timestamp with time zone '2024-07-15 18:00:00'";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::clone(&headers_ref),
            sql,
        )
        .await?;
        assert_snapshot!(actual, @"SELECT CAST('2024-07-15 22:00:00' AS TIMESTAMP) AS \"Utf8(\"\"2024-07-15 18:00:00\"\")\"");

        let headers = HashMap::new();
        let headers_ref = Arc::new(headers);
        let ctx = create_wren_ctx(None, None);
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::default());
        let sql = "select timestamp with time zone '2011-01-01 18:00:00' - timestamp with time zone '2011-01-01 10:00:00'";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::clone(&headers_ref),
            sql,
        )
        .await?;
        // TIMESTAMP doesn't have timezone, so the timezone will be ignored
        assert_snapshot!(actual, @"SELECT CAST('2011-01-01 18:00:00' AS TIMESTAMP) - CAST('2011-01-01 10:00:00' AS TIMESTAMP)");

        Ok(())
    }

    #[tokio::test]
    async fn test_disable_pushdown_filter() -> Result<()> {
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("artist")
                    .table_reference("artist")
                    .column(
                        ColumnBuilder::new("出道時間", "timestamp")
                            .hidden(true)
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new("cast_timestamptz", "timestamptz")
                            .expression(r#"cast(出道時間 as timestamp with time zone)"#)
                            .build(),
                    )
                    .build(),
            )
            .build();

        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = r#"select count(*) from wren.test.artist where cast(cast_timestamptz as timestamp) > timestamp '2011-01-01 21:00:00'"#;
        let actual = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual,
                   // TODO: BigQuery doesn't support the alias include invalid characters (e.g. `*`, `()`).
                   //      We should remove the invalid characters for the alias.
                   @"SELECT count(1) AS \"count(*)\" FROM (SELECT artist.cast_timestamptz FROM \
                   (SELECT CAST(__source.\"出道時間\" AS TIMESTAMP WITH TIME ZONE) AS cast_timestamptz \
                   FROM artist AS __source) AS artist) AS artist WHERE CAST(artist.cast_timestamptz AS TIMESTAMP) > CAST('2011-01-01 21:00:00' AS TIMESTAMP)");
        Ok(())
    }

    #[tokio::test]
    async fn test_register_timestamptz() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        ctx.register_batch("timestamp_table", timestamp_table())?;
        let provider = ctx
            .catalog("datafusion")
            .unwrap()
            .schema("public")
            .unwrap()
            .table("timestamp_table")
            .await?
            .unwrap();
        let mut registers = HashMap::new();
        registers.insert(
            "datafusion.public.timestamp_table".to_string(),
            Arc::clone(&provider),
        );
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("timestamp_table")
                    .table_reference("datafusion.public.timestamp_table")
                    .column(ColumnBuilder::new("timestamp_col", "timestamp").build())
                    .column(ColumnBuilder::new("timestamptz_col", "timestamptz").build())
                    .build(),
            )
            .build();

        let analyzed_mdl =
            Arc::new(AnalyzedWrenMDL::analyze_with_tables(manifest, registers)?);
        let properties_ref = Arc::new(HashMap::new());
        let ctx = apply_wren_on_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            properties_ref,
            Mode::LocalRuntime,
        )
        .await?;
        let sql = r#"select arrow_typeof(timestamp_col), arrow_typeof(timestamptz_col) from wren.test.timestamp_table limit 1"#;
        let result = ctx.sql(sql).await?.collect().await?;
        assert_snapshot!(batches_to_string(&result), @r#"
        +---------------------------------------------+-----------------------------------------------+
        | arrow_typeof(timestamp_table.timestamp_col) | arrow_typeof(timestamp_table.timestamptz_col) |
        +---------------------------------------------+-----------------------------------------------+
        | Timestamp(ns)                               | Timestamp(ns, "UTC")                          |
        +---------------------------------------------+-----------------------------------------------+
        "#);
        Ok(())
    }

    #[tokio::test]
    async fn test_coercion_timestamptz() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        ctx.register_batch("timestamp_table", timestamp_table())?;
        for timezone_type in [
            "timestamptz",
            "timestamp_with_timezone",
            "timestamp_with_time_zone",
        ] {
            let manifest = ManifestBuilder::new()
                .catalog("wren")
                .schema("test")
                .model(
                    ModelBuilder::new("timestamp_table")
                        .table_reference("datafusion.public.timestamp_table")
                        .column(ColumnBuilder::new("timestamp_col", "timestamp").build())
                        .column(
                            ColumnBuilder::new("timestamptz_col", timezone_type).build(),
                        )
                        .build(),
                )
                .build();
            let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
                manifest,
                Arc::new(HashMap::default()),
                Mode::Unparse,
            )?);
            let sql = r#"select timestamp_col = timestamptz_col from wren.test.timestamp_table"#;
            let actual = transform_sql_with_ctx(
                &create_wren_ctx(None, None),
                Arc::clone(&analyzed_mdl),
                &[],
                Arc::new(HashMap::new()),
                sql,
            )
            .await?;
            assert_eq!(actual,
                       "SELECT CAST(timestamp_table.timestamp_col AS TIMESTAMP WITH TIME ZONE) = timestamp_table.timestamptz_col \
                       FROM (SELECT timestamp_table.timestamp_col, timestamp_table.timestamptz_col FROM \
                       (SELECT __source.timestamp_col AS timestamp_col, __source.timestamptz_col AS timestamptz_col \
                       FROM datafusion.\"public\".timestamp_table AS __source) AS timestamp_table) AS timestamp_table");

            let sql = r#"select timestamptz_col > cast('2011-01-01 18:00:00' as TIMESTAMP WITH TIME ZONE) from wren.test.timestamp_table"#;
            let actual = transform_sql_with_ctx(
                &create_wren_ctx(None, None),
                Arc::clone(&analyzed_mdl),
                &[],
                Arc::new(HashMap::new()),
                sql,
            )
            .await?;
            // assert the simplified literal will be casted to the timestamp tz
            assert_eq!(actual,
              "SELECT timestamp_table.timestamptz_col > CAST(CAST('2011-01-01 18:00:00' AS TIMESTAMP) AS TIMESTAMP WITH TIME ZONE) FROM (SELECT timestamp_table.timestamptz_col FROM (SELECT __source.timestamptz_col AS timestamptz_col FROM datafusion.\"public\".timestamp_table AS __source) AS timestamp_table) AS timestamp_table"
);

            let sql = r#"select timestamptz_col > '2011-01-01 18:00:00' from wren.test.timestamp_table"#;
            let actual = transform_sql_with_ctx(
                &create_wren_ctx(None, None),
                Arc::clone(&analyzed_mdl),
                &[],
                Arc::new(HashMap::new()),
                sql,
            )
            .await?;
            // assert the string literal will be casted to the timestamp tz
            assert_eq!(actual,
                       "SELECT timestamp_table.timestamptz_col > CAST('2011-01-01 18:00:00' AS TIMESTAMP WITH TIME ZONE) \
                       FROM (SELECT timestamp_table.timestamptz_col FROM (SELECT __source.timestamptz_col AS timestamptz_col \
                       FROM datafusion.\"public\".timestamp_table AS __source) AS timestamp_table) AS timestamp_table");

            let sql = r#"select timestamp_col > cast('2011-01-01 18:00:00' as TIMESTAMP WITH TIME ZONE) from wren.test.timestamp_table"#;
            let actual = transform_sql_with_ctx(
                &create_wren_ctx(None, None),
                Arc::clone(&analyzed_mdl),
                &[],
                Arc::new(HashMap::new()),
                sql,
            )
            .await?;
            // assert the simplified literal won't be casted to the timestamp tz
            assert_eq!(actual,
                "SELECT timestamp_table.timestamp_col > CAST('2011-01-01 18:00:00' AS TIMESTAMP) FROM (SELECT timestamp_table.timestamp_col FROM (SELECT __source.timestamp_col AS timestamp_col FROM datafusion.\"public\".timestamp_table AS __source) AS timestamp_table) AS timestamp_table");
        }
        Ok(())
    }

    #[tokio::test]
    async fn test_list() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("list_table")
                    .table_reference("list_table")
                    .column(ColumnBuilder::new("list_col", "array<int>").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "select list_col[1] from wren.test.list_table";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual, @"SELECT list_table.list_col[1] FROM (SELECT list_table.list_col FROM \
        (SELECT __source.list_col AS list_col FROM list_table AS __source) AS list_table) AS list_table");
        Ok(())
    }

    #[tokio::test]
    async fn test_union_all_local_runtime() -> Result<()> {
        // Reproduce wren-core-wasm bug: UNION ALL traps in LocalRuntime mode
        // even with an empty manifest. The WASM panic shows up as RuntimeError
        // unreachable; the native equivalent here lets us see the Rust message.
        let ctx = create_wren_ctx(None, None);
        let analyzed = Arc::new(AnalyzedWrenMDL::default());
        let ctx = apply_wren_on_ctx(
            &ctx,
            Arc::clone(&analyzed),
            Arc::new(HashMap::new()),
            Mode::LocalRuntime,
        )
        .await?;
        let sql = "SELECT a FROM (SELECT 1 AS a UNION ALL SELECT 2) t";
        let batches = ctx.sql(sql).await?.collect().await?;
        assert_eq!(
            batches.iter().map(|b| b.num_rows()).sum::<usize>(),
            2,
            "UNION ALL should return 2 rows"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_disable_eliminate_nested_union() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let sql = r#"SELECT * FROM (SELECT 1 x, 'a' y UNION ALL
    SELECT 1 x, 'b' y UNION ALL
    SELECT 2 x, 'a' y UNION ALL
    SELECT 2 x, 'c' y)"#;
        let result = transform_sql_with_ctx(
            &ctx,
            Arc::new(AnalyzedWrenMDL::default()),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(
            result,
            @"SELECT x, y FROM (SELECT 1 AS x, 'a' AS y \
        UNION ALL SELECT 1 AS x, 'b' AS y \
        UNION ALL SELECT 2 AS x, 'a' AS y \
        UNION ALL SELECT 2 AS x, 'c' AS y)"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_dialect_specific_function_rewrite() -> Result<()> {
        let manifest = ManifestBuilder::default().data_source(MySQL).build();
        let mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let ctx = create_wren_ctx(None, None);
        let sql = "SELECT trim(' abc')";
        let actual = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(actual, @"SELECT trim(' abc')");
        Ok(())
    }

    #[tokio::test]
    async fn test_disable_single_distinct_to_group_by() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .build(),
            )
            .build();
        let sql = r#"SELECT c_custkey, count(distinct c_name) FROM customer GROUP BY c_custkey"#;
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let result = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(
            result,
            @"SELECT customer.c_custkey, count(DISTINCT customer.c_name) FROM \
            (SELECT customer.c_custkey, customer.c_name FROM \
            (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer \
            GROUP BY customer.c_custkey"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_disable_distinct_to_group_by() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .build(),
            )
            .build();
        let sql = r#"SELECT DISTINCT c_custkey, c_name FROM customer"#;
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let result = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(
            result,
            @"SELECT DISTINCT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_disable_scalar_subquery() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .build(),
            )
            .build();
        let sql = r#"SELECT c_custkey, (SELECT c_name FROM customer WHERE c_custkey = 1) FROM customer"#;
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let result = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(
            result,
            @"SELECT customer.c_custkey, (SELECT customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer WHERE customer.c_custkey = 1) FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_wildcard_where() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .build(),
            )
            .build();
        let sql = r#"SELECT * FROM customer WHERE c_custkey = 1"#;
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let result = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(
            result,
            @"SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer WHERE customer.c_custkey = 1"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_uppercase_table_reference() -> Result<()> {
        let mdl_json = r#"
        {
            "catalog": "wren",
            "schema": "test",
            "models": [
                {
                    "name": "customer",
                    "tableReference": {
                        "table": "CUSTOMER",
                        "schema": "test",
                        "catalog": "remote"
                    },
                    "columns": [
                        {
                            "name": "c_custkey",
                            "type": "int"
                        },
                        {
                            "name": "c_name",
                            "type": "string"
                        }
                    ]
                }
            ]
        }
        "#;
        let manifest: Manifest = serde_json::from_str(mdl_json).unwrap();
        let ctx = create_wren_ctx(None, None);
        let sql = r#"SELECT * FROM customer WHERE c_custkey = 1"#;
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let result = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(
            result,
            @r#"SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM "remote".test."CUSTOMER" AS __source) AS customer) AS customer WHERE customer.c_custkey = 1"#
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_unicode_table_reference() -> Result<()> {
        let mdl_json = r#"
        {
            "catalog": "wren",
            "schema": "test",
            "models": [
                {
                    "name": "customer",
                    "tableReference": {
                        "table": "客戶",
                        "schema": "test",
                        "catalog": "遠端"
                    },
                    "columns": [
                        {
                            "name": "c_custkey",
                            "type": "int"
                        },
                        {
                            "name": "c_name",
                            "type": "string"
                        }
                    ]
                }
            ]
        }
        "#;
        let manifest: Manifest = serde_json::from_str(mdl_json).unwrap();
        let ctx = create_wren_ctx(None, None);
        let sql = r#"SELECT * FROM customer WHERE c_custkey = 1"#;
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let result = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert_snapshot!(
            result,
            @r#"SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM "遠端".test."客戶" AS __source) AS customer) AS customer WHERE customer.c_custkey = 1"#
        );
        Ok(())
    }

    /// Test the calculated column with to-many relationship. The join condtion of the to-many relationship is based on a normal column (not the primary key column).
    #[tokio::test]
    async fn test_to_many_calculate_join_with_normal_column() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("mock_id", "int").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "whitelist",
                            "whitelist",
                            "customer_whitelist",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("whitelist_name", "array<string>")
                            .expression("array_agg(whitelist.allow_name)")
                            .build(),
                    )
                    .primary_key("c_custkey")
                    .build(),
            )
            .model(
                ModelBuilder::new("whitelist")
                    .table_reference("whitelist")
                    .column(ColumnBuilder::new("allow_name", "string").build())
                    .column(ColumnBuilder::new("mock_id", "int").build())
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("customer_whitelist")
                    .model("customer")
                    .model("whitelist")
                    .join_type(JoinType::OneToMany)
                    .condition("customer.mock_id = whitelist.mock_id")
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);

        let sql = "SELECT c_custkey, whitelist_name FROM customer";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::new(HashMap::new()), sql).await?,
            @"SELECT customer.c_custkey, customer.whitelist_name FROM (SELECT __relation__1.__column__1 AS c_custkey, __relation__1.whitelist_name AS whitelist_name FROM (SELECT customer.c_custkey AS __column__1, whitelist_name.c_custkey AS __column__2, whitelist_name.whitelist_name AS whitelist_name FROM (SELECT __relation__1.c_custkey AS c_custkey, array_agg(__relation__1.allow_name) AS whitelist_name FROM (SELECT customer.c_custkey AS c_custkey, customer.mock_id AS __column__1, whitelist.allow_name AS allow_name, whitelist.mock_id AS __column__2 FROM (SELECT whitelist.allow_name, whitelist.mock_id FROM (SELECT whitelist.allow_name, whitelist.mock_id FROM (SELECT __source.allow_name AS allow_name, __source.mock_id AS mock_id FROM whitelist AS __source) AS whitelist) AS whitelist) AS whitelist RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey, __source.mock_id AS mock_id FROM customer AS __source) AS customer ON whitelist.mock_id = customer.mock_id) AS __relation__1 GROUP BY __relation__1.c_custkey) AS whitelist_name RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer ON whitelist_name.c_custkey = customer.c_custkey) AS __relation__1) AS customer"
        );
        Ok(())
    }

    /// A relationship handle names the join locally, so it may differ from the model it
    /// points at. Here the handle `customer` on `orders` resolves to the model `customers`.
    #[tokio::test]
    async fn test_calculated_column_with_aliased_relationship_handle() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("order_id", "int").build())
                    .column(ColumnBuilder::new("customer_id", "int").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "customer",
                            "customers",
                            "orders_customers",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("customer_name", "string")
                            .expression("customer.name")
                            .build(),
                    )
                    .primary_key("order_id")
                    .build(),
            )
            .model(
                ModelBuilder::new("customers")
                    .table_reference("customers")
                    .column(ColumnBuilder::new("customer_id", "int").build())
                    .column(ColumnBuilder::new("name", "string").build())
                    .primary_key("customer_id")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("orders_customers")
                    .model("orders")
                    .model("customers")
                    .join_type(JoinType::ManyToOne)
                    .condition("orders.customer_id = customers.customer_id")
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);

        let sql = "SELECT order_id, customer_name FROM orders";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::new(HashMap::new()), sql).await?,
            @r#"SELECT orders.order_id, orders.customer_name FROM (SELECT __relation__1.__rel_0wqgc02o2b94a__name AS customer_name, __relation__1.order_id AS order_id FROM (SELECT __rel_0wqgc02o2b94a.__rel_0wqgc02o2b94a__8b72oofrz AS __rel_0wqgc02o2b94a__8b72oofrz, __rel_0wqgc02o2b94a.__rel_0wqgc02o2b94a__name AS __rel_0wqgc02o2b94a__name, orders.customer_id AS customer_id, orders.order_id AS order_id FROM (SELECT customers.customer_id AS __rel_0wqgc02o2b94a__8b72oofrz, customers."name" AS __rel_0wqgc02o2b94a__name FROM (SELECT customers.customer_id, customers."name" FROM (SELECT __source.customer_id AS customer_id, __source."name" AS "name" FROM customers AS __source) AS customers) AS customers) AS __rel_0wqgc02o2b94a RIGHT OUTER JOIN (SELECT __source.customer_id AS customer_id, __source.order_id AS order_id FROM orders AS __source) AS orders ON __rel_0wqgc02o2b94a.__rel_0wqgc02o2b94a__8b72oofrz = orders.customer_id) AS __relation__1) AS orders"#
        );
        Ok(())
    }

    /// Every model in `finding -> project -> client` exposes `id`, and `project` and
    /// `client` both expose `name`. Each projected column must keep the model it was
    /// declared on when a relation chain flattens the joined schema, including the
    /// owners recovered from an inner chain's subquery alias.
    #[tokio::test]
    async fn test_nested_relationship_preserves_column_identity() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        ctx.register_batch("finding", nested_finding())?;
        ctx.register_batch("project", nested_project())?;
        ctx.register_batch("client", nested_client())?;
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("finding")
                    .table_reference("finding")
                    .column(ColumnBuilder::new("id", "string").build())
                    .column(ColumnBuilder::new("project_id", "string").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "project",
                            "project",
                            "finding_project",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("project_key", "string")
                            .expression("project.id")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("project_name", "string")
                            .expression("project.name")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("client_key", "string")
                            .expression("project.client.id")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("client_name", "string")
                            .expression("project.client.name")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("label", "string")
                            .expression("concat(id, ':', project.client.name)")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("project_client_name", "string")
                            .expression("project.client_name")
                            .build(),
                    )
                    .primary_key("id")
                    .build(),
            )
            .model(
                ModelBuilder::new("project")
                    .table_reference("project")
                    .column(ColumnBuilder::new("id", "string").build())
                    .column(ColumnBuilder::new("name", "string").build())
                    .column(ColumnBuilder::new("client_id", "string").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "client",
                            "client",
                            "project_client",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("client_name", "string")
                            .expression("client.name")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_relationship(
                            "findings",
                            "finding",
                            "finding_project",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("finding_count", "bigint")
                            .expression("COUNT(DISTINCT findings.id)")
                            .build(),
                    )
                    .primary_key("id")
                    .build(),
            )
            .model(
                ModelBuilder::new("client")
                    .table_reference("client")
                    .column(ColumnBuilder::new("id", "string").build())
                    .column(ColumnBuilder::new("name", "string").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "projects",
                            "project",
                            "project_client",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("project_count", "bigint")
                            .expression("COUNT(DISTINCT projects.id)")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("last_project", "string")
                            .expression("MAX(projects.name)")
                            .build(),
                    )
                    .primary_key("id")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("finding_project")
                    .model("finding")
                    .model("project")
                    .join_type(JoinType::ManyToOne)
                    .condition("finding.project_id = project.id")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("project_client")
                    .model("project")
                    .model("client")
                    .join_type(JoinType::ManyToOne)
                    .condition("project.client_id = client.id")
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let query = |sql: &'static str| {
            let ctx = ctx.clone();
            let analyzed_mdl = Arc::clone(&analyzed_mdl);
            async move {
                let planned = transform_sql_with_ctx(
                    &ctx,
                    analyzed_mdl,
                    &[],
                    Arc::new(HashMap::new()),
                    sql,
                )
                .await?;
                let batches = ctx.sql(&planned).await?.collect().await?;
                Ok::<_, datafusion::error::DataFusionError>(batches_to_string(&batches))
            }
        };

        assert_snapshot!(
            query("SELECT id, project_key, project_name, client_key, client_name FROM finding ORDER BY id").await?,
            @r"
        +----+-------------+--------------+------------+-------------+
        | id | project_key | project_name | client_key | client_name |
        +----+-------------+--------------+------------+-------------+
        | f1 | p1          | Project One  | c1         | Client One  |
        | f2 | p1          | Project One  | c1         | Client One  |
        | f3 | p2          | Project Two  |            |             |
        | f4 |             |              |            |             |
        +----+-------------+--------------+------------+-------------+
        "
        );
        assert_snapshot!(
            query("SELECT id, client_name FROM finding ORDER BY id").await?,
            @r"
        +----+-------------+
        | id | client_name |
        +----+-------------+
        | f1 | Client One  |
        | f2 | Client One  |
        | f3 |             |
        | f4 |             |
        +----+-------------+
        "
        );
        assert_snapshot!(
            query("SELECT client_key, id FROM finding ORDER BY id").await?,
            @r"
        +------------+----+
        | client_key | id |
        +------------+----+
        | c1         | f1 |
        | c1         | f2 |
        |            | f3 |
        |            | f4 |
        +------------+----+
        "
        );
        assert_snapshot!(
            query("SELECT id, client_name, project_name FROM finding ORDER BY id").await?,
            @r"
        +----+-------------+--------------+
        | id | client_name | project_name |
        +----+-------------+--------------+
        | f1 | Client One  | Project One  |
        | f2 | Client One  | Project One  |
        | f3 |             | Project Two  |
        | f4 |             |              |
        +----+-------------+--------------+
        "
        );
        assert_snapshot!(
            query("SELECT id, label FROM finding ORDER BY id").await?,
            @r"
        +----+---------------+
        | id | label         |
        +----+---------------+
        | f1 | f1:Client One |
        | f2 | f2:Client One |
        | f3 | f3:           |
        | f4 | f4:           |
        +----+---------------+
        "
        );
        assert_snapshot!(
            query("SELECT id, project_client_name FROM finding ORDER BY id").await?,
            @r"
        +----+---------------------+
        | id | project_client_name |
        +----+---------------------+
        | f1 | Client One          |
        | f2 | Client One          |
        | f3 |                     |
        | f4 |                     |
        +----+---------------------+
        "
        );
        assert_snapshot!(
            query("SELECT id FROM finding WHERE client_name = 'Client One' ORDER BY id").await?,
            @r"
        +----+
        | id |
        +----+
        | f1 |
        | f2 |
        +----+
        "
        );
        assert_snapshot!(
            query("SELECT id, finding_count FROM project ORDER BY id").await?,
            @r"
        +----+---------------+
        | id | finding_count |
        +----+---------------+
        | p1 | 2             |
        | p2 | 1             |
        | p3 | 0             |
        +----+---------------+
        "
        );
        assert_snapshot!(
            query("SELECT id, project_count, last_project FROM client ORDER BY id").await?,
            @r"
        +----+---------------+---------------+
        | id | project_count | last_project  |
        +----+---------------+---------------+
        | c1 | 2             | Project Three |
        | c2 | 0             |               |
        +----+---------------+---------------+
        "
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_rlac_with_requried_properties() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        // test required property
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .add_row_level_access_control(
                        "nation",
                        vec![SessionProperty::new_required("session_nation")],
                        "c_nationkey = @session_nation",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT * FROM customer";
        let headers =
            build_headers(&[("session_nation".to_string(), Some("1".to_string()))]);
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::new(headers), sql).await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1) AS customer"
        );

        match transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await
        {
            Err(e) => {
                assert_snapshot!(
                    e.to_string(),
                    @r"
                ModelAnalyzeRule
                caused by
                Error during planning: session property session_nation is required for `nation` rule but not found in headers
                "
                )
            }
            _ => panic!("Expected error"),
        }

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .add_row_level_access_control(
                        "nation",
                        vec![SessionProperty::new_required("session_nation")],
                        "c_nationkey = @session_nation",
                    )
                    .add_row_level_access_control(
                        "name",
                        vec![SessionProperty::new_required("session_user")],
                        "c_name = @session_user",
                    )
                    .build(),
            )
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_orderkey", "int").build())
                    .column(ColumnBuilder::new("o_custkey", "int").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT * FROM customer";
        let headers = Arc::new(build_headers(&[
            ("session_nation".to_string(), Some("1".to_string())),
            ("session_user".to_string(), Some("'Gura'".to_string())),
        ]));
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers.clone(), sql,).await?,
            @"SELECT customer.c_custkey, customer.c_nationkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name, customer.c_nationkey FROM (SELECT customer.c_custkey, customer.c_name, customer.c_nationkey FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1 AND customer.c_name = 'Gura') AS customer"
        );

        let sql = "SELECT * FROM customer WHERE c_custkey = 1";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_custkey, customer.c_nationkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name, customer.c_nationkey FROM (SELECT customer.c_custkey, customer.c_name, customer.c_nationkey FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1 AND customer.c_name = 'Gura') AS customer WHERE customer.c_custkey = 1"
        );

        // test other model won't be affected
        let sql = "SELECT o_orderkey FROM orders";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx,Arc::clone(&analyzed_mdl),&[],Arc::new(HashMap::new()),sql).await?,
            @"SELECT orders.o_orderkey FROM (SELECT orders.o_orderkey FROM (SELECT __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders) AS orders"
        );

        let sql = "SELECT o_orderkey FROM customer JOIN orders ON customer.c_custkey = orders.o_custkey";
        let headers = Arc::new(build_headers(&[
            ("session_nation".to_string(), Some("1".to_string())),
            ("session_user".to_string(), Some("'Gura'".to_string())),
        ]));
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT orders.o_orderkey FROM (SELECT customer.c_custkey, customer.c_name, customer.c_nationkey FROM (SELECT customer.c_custkey, customer.c_name, customer.c_nationkey FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1 AND customer.c_name = 'Gura') AS customer INNER JOIN (SELECT orders.o_custkey, orders.o_orderkey FROM (SELECT __source.o_custkey AS o_custkey, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders) AS orders ON customer.c_custkey = orders.o_custkey"
        );

        // test property is required
        let headers = Arc::new(build_headers(&[(
            "session_nation".to_string(),
            Some("1".to_string()),
        )]));
        let sql = "SELECT * FROM customer";
        match transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
            .await
        {
            Err(e) => {
                assert_snapshot!(
                    e.to_string(),
                    @r"
                ModelAnalyzeRule
                caused by
                Error during planning: session property session_user is required for `name` rule but not found in headers
                "
                )
            }
            _ => panic!("Expected error"),
        }

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .add_row_level_access_control(
                        "nation",
                        vec![
                            SessionProperty::new_required("session_nation"),
                            SessionProperty::new_optional("session_user", None),
                        ],
                        "c_nationkey = @session_nation AND c_name = @session_user",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT * FROM customer";

        let headers = Arc::new(build_headers(&[
            ("session_nation".to_string(), Some("1".to_string())),
            ("session_user".to_string(), Some("'Peko'".to_string())),
        ]));
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1 AND customer.c_name = 'Peko') AS customer"
        );

        // expect ignore the rule because session_user is optional without default value
        let headers = Arc::new(build_headers(&[(
            "session_nation".to_string(),
            Some("1".to_string()),
        )]));
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer"
        );
        // expect error because session_user is required
        let headers = Arc::new(build_headers(&[(
            "session_user".to_string(),
            Some("'Peko'".to_string()),
        )]));
        match transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
            .await
        {
            Err(e) => {
                assert_snapshot!(
                    e.to_string(),
                    @r"
                ModelAnalyzeRule
                caused by
                Error during planning: session property session_nation is required for `nation` rule but not found in headers
                "
                )
            }
            _ => panic!("Expected error"),
        }
        Ok(())
    }

    #[tokio::test]
    async fn test_rlac_with_optional_properties() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        // test required property
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .add_row_level_access_control(
                        "nation",
                        vec![SessionProperty::new_optional(
                            "session_nation",
                            Some("3".to_string()),
                        )],
                        "c_nationkey = @session_nation",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT * FROM customer";
        let headers = Arc::new(build_headers(&[(
            "session_nation".to_string(),
            Some("1".to_string()),
        )]));
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
                .await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1) AS customer"
        );
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::new(HashMap::new()), sql)
                .await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 3) AS customer"
        );

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .add_row_level_access_control(
                        "nation",
                        vec![SessionProperty::new_optional("session_nation", None)],
                        "c_nationkey = @session_nation",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(build_headers(&[(
            "session_nation".to_string(),
            Some("1".to_string()),
        )]));
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
                .await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1) AS customer"
        );
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::new(HashMap::new()), sql)
                .await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer"
        );

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .add_row_level_access_control(
                        "nation",
                        vec![
                            SessionProperty::new_optional("session_nation", None),
                            SessionProperty::new_optional(
                                "session_user",
                                Some("'Gura'".to_string()),
                            ),
                        ],
                        "c_nationkey = @session_nation and c_name = @session_user",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(build_headers(&[(
            "session_nation".to_string(),
            Some("1".to_string()),
        )]));
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
                .await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1 AND customer.c_name = 'Gura') AS customer"
        );
        // the rule is expected to be skipped because the optional property is None without default value
        let headers = Arc::new(build_headers(&[(
            "session_user".to_string(),
            Some("'Peko'".to_string()),
        )]));
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
                .await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer"
        );
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::new(HashMap::new()), sql)
                .await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer"
        );

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .add_row_level_access_control(
                        "nation",
                        vec![
                            // if the default value is empty, it will be skipped
                            SessionProperty::new_optional(
                                "session_nation",
                                Some("".to_string()),
                            ),
                            SessionProperty::new_optional(
                                "session_user",
                                Some("'Gura'".to_string()),
                            ),
                        ],
                        "c_nationkey = @session_nation and c_name = @session_user",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(build_headers(&[(
            "session_nation".to_string(),
            Some("1".to_string()),
        )]));
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
                .await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1 AND customer.c_name = 'Gura') AS customer"
        );
        // the rule is expected to be skipped because the optional property is None without default value
        let headers = Arc::new(build_headers(&[(
            "session_user".to_string(),
            Some("'Peko'".to_string()),
        )]));
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
                .await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer"
        );
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::new(HashMap::new()), sql)
                .await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_rlac_on_calculated_field() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .primary_key("c_custkey")
                    .build(),
            )
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_orderkey", "int").build())
                    .column(ColumnBuilder::new("o_custkey", "int").build())
                    .column(
                        ColumnBuilder::new("customer", "customer")
                            .relationship("customer_orders")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new("customer_name", "string")
                            .calculated(true)
                            .expression("customer.c_name")
                            .build(),
                    )
                    .primary_key("o_orderkey")
                    .add_row_level_access_control(
                        "customer name",
                        vec![SessionProperty::new_required("session_user")],
                        "customer_name = @session_user",
                    )
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("customer_orders")
                    .model("customer")
                    .model("orders")
                    .join_type(JoinType::OneToMany)
                    .condition("customer.c_custkey = orders.o_custkey")
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(build_headers(&[(
            "session_user".to_string(),
            Some("'Gura'".to_string()),
        )]));
        let sql = "SELECT * FROM orders";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers.clone(), sql).await?,
            @"SELECT orders.o_orderkey, orders.o_custkey, orders.customer_name FROM (SELECT orders.customer_name, orders.o_custkey, orders.o_orderkey FROM (SELECT __relation__1.c_name AS customer_name, __relation__1.o_custkey AS o_custkey, __relation__1.o_orderkey AS o_orderkey FROM (SELECT customer.c_custkey AS c_custkey, customer.c_name AS c_name, orders.o_custkey AS o_custkey, orders.o_orderkey AS o_orderkey FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer) AS customer RIGHT OUTER JOIN (SELECT __source.o_custkey AS o_custkey, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders ON customer.c_custkey = orders.o_custkey) AS __relation__1) AS orders WHERE orders.customer_name = 'Gura') AS orders"
        );

        let sql = "SELECT * FROM orders where o_orderkey > 10";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT orders.o_orderkey, orders.o_custkey, orders.customer_name FROM (SELECT orders.customer_name, orders.o_custkey, orders.o_orderkey FROM (SELECT __relation__1.c_name AS customer_name, __relation__1.o_custkey AS o_custkey, __relation__1.o_orderkey AS o_orderkey FROM (SELECT customer.c_custkey AS c_custkey, customer.c_name AS c_name, orders.o_custkey AS o_custkey, orders.o_orderkey AS o_orderkey FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer) AS customer RIGHT OUTER JOIN (SELECT __source.o_custkey AS o_custkey, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders ON customer.c_custkey = orders.o_custkey) AS __relation__1) AS orders WHERE orders.customer_name = 'Gura') AS orders WHERE orders.o_orderkey > 10"
        );

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "orders",
                            "orders",
                            "customer_orders",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("totalprice", "int")
                            .expression("sum(orders.o_totalprice)")
                            .build(),
                    )
                    .primary_key("c_custkey")
                    .add_row_level_access_control(
                        "nation rule",
                        vec![SessionProperty::new_optional("session_nation", None)],
                        "c_nationkey = @session_nation",
                    )
                    .build(),
            )
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_orderkey", "int").build())
                    .column(ColumnBuilder::new("o_custkey", "int").build())
                    .column(ColumnBuilder::new("o_totalprice", "int").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "customer",
                            "customer",
                            "customer_orders",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("customer_name", "string")
                            .expression("customer.c_name")
                            .build(),
                    )
                    .primary_key("o_orderkey")
                    .add_row_level_access_control(
                        "user rule",
                        vec![SessionProperty::new_optional("session_user", None)],
                        "o_custkey = @session_user",
                    )
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("customer_orders")
                    .model("customer")
                    .model("orders")
                    .join_type(JoinType::OneToMany)
                    .condition("customer.c_custkey = orders.o_custkey")
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(build_headers(&[(
            "session_nation".to_string(),
            Some("1".to_string()),
        )]));
        let sql = "SELECT customer_name FROM orders";
        // test custoer model used by customer_name should be filtered by nation rule.
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT orders.customer_name FROM (SELECT __relation__1.c_name AS customer_name FROM (SELECT customer.c_custkey AS c_custkey, customer.c_name AS c_name, orders.o_custkey AS o_custkey FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name, customer.c_nationkey FROM (SELECT customer.c_custkey, customer.c_name, customer.c_nationkey FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1) AS customer) AS customer RIGHT OUTER JOIN (SELECT __source.o_custkey AS o_custkey FROM orders AS __source) AS orders ON customer.c_custkey = orders.o_custkey) AS __relation__1) AS orders"
        );
        let headers = Arc::new(build_headers(&[(
            "session_user".to_string(),
            Some("1".to_string()),
        )]));
        let sql = "SELECT totalprice FROM customer";
        // test orders model used by totalprice should be filtered by user rule.
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT customer.totalprice FROM (SELECT __relation__1.totalprice AS totalprice FROM (SELECT customer.c_custkey AS __column__1, totalprice.c_custkey AS __column__2, totalprice.totalprice AS totalprice FROM (SELECT __relation__1.c_custkey AS c_custkey, sum(CAST(__relation__1.o_totalprice AS BIGINT)) AS totalprice FROM (SELECT customer.c_custkey AS c_custkey, orders.o_custkey AS o_custkey, orders.o_totalprice AS o_totalprice FROM (SELECT orders.o_custkey, orders.o_totalprice FROM (SELECT orders.o_custkey, orders.o_totalprice FROM (SELECT orders.o_custkey, orders.o_totalprice FROM (SELECT __source.o_custkey AS o_custkey, __source.o_totalprice AS o_totalprice FROM orders AS __source) AS orders) AS orders WHERE orders.o_custkey = 1) AS orders) AS orders RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer ON orders.o_custkey = customer.c_custkey) AS __relation__1 GROUP BY __relation__1.c_custkey) AS totalprice RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer ON totalprice.c_custkey = customer.c_custkey) AS __relation__1) AS customer",
        );

        let sql = "SELECT totalprice FROM customer c";
        // test orders model used by totalprice should be filtered by user rule.
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT c.totalprice FROM (SELECT __relation__1.totalprice AS totalprice FROM (SELECT customer.c_custkey AS __column__1, totalprice.c_custkey AS __column__2, totalprice.totalprice AS totalprice FROM (SELECT __relation__1.c_custkey AS c_custkey, sum(CAST(__relation__1.o_totalprice AS BIGINT)) AS totalprice FROM (SELECT customer.c_custkey AS c_custkey, orders.o_custkey AS o_custkey, orders.o_totalprice AS o_totalprice FROM (SELECT orders.o_custkey, orders.o_totalprice FROM (SELECT orders.o_custkey, orders.o_totalprice FROM (SELECT orders.o_custkey, orders.o_totalprice FROM (SELECT __source.o_custkey AS o_custkey, __source.o_totalprice AS o_totalprice FROM orders AS __source) AS orders) AS orders WHERE orders.o_custkey = 1) AS orders) AS orders RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer ON orders.o_custkey = customer.c_custkey) AS __relation__1 GROUP BY __relation__1.c_custkey) AS totalprice RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer ON totalprice.c_custkey = customer.c_custkey) AS __relation__1) AS c",
        );
        Ok(())
    }

    /// Regression test for the multi-relationship calculated-column bug.
    ///
    /// A model with multiple calculated columns that traverse *different*
    /// relationships used to fail at planning time because the merged dataset
    /// graph contained duplicate copies of the base model (one per merged
    /// sub-graph). `RelationChain::with_chain` located the next link via
    /// `directed_graph.find_edge(start, next)`; when the second sub-graph
    /// started with a duplicate base-model node, no edge was found from the
    /// first relationship's terminal node and the chain was silently
    /// truncated. The result was an error like
    ///
    ///     No field named __relation__1.<col_from_second_relationship>
    ///
    /// because only the first relationship's columns ended up in the
    /// projection. `merge_graph` now keys nodes by relation alias, so the base
    /// model is one node, and `with_chain` joins every edge after its parent,
    /// so star fan-outs across multiple relationships plan correctly.
    #[tokio::test]
    async fn test_multiple_relationship_calculated_columns() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        // dc_inventory has two distinct relationships: one to `product`, one to
        // `market_retailer`. Three calculated columns reference those
        // relationships: `market` and `retailer` go through `market_retailer`,
        // `item_num` goes through `product`.
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("dc_inventory")
                    .table_reference("dc_inventory")
                    .column(ColumnBuilder::new("keypm", "int").build())
                    .column(ColumnBuilder::new("market_retailer_key", "int").build())
                    .column(ColumnBuilder::new("oh_units", "int").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "product",
                            "product",
                            "dc_inventory_to_product",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_relationship(
                            "market_retailer",
                            "market_retailer",
                            "dc_inventory_to_market_retailer",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("market", "string")
                            .expression("market_retailer.market")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("retailer", "string")
                            .expression("market_retailer.retailer")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("item_num", "string")
                            .expression("product.item_num")
                            .build(),
                    )
                    .primary_key("keypm")
                    .build(),
            )
            .model(
                ModelBuilder::new("product")
                    .table_reference("product")
                    .column(ColumnBuilder::new("keypm", "int").build())
                    .column(ColumnBuilder::new("item_num", "string").build())
                    .primary_key("keypm")
                    .build(),
            )
            .model(
                ModelBuilder::new("market_retailer")
                    .table_reference("market_retailer")
                    .column(ColumnBuilder::new("market_retailer_key", "int").build())
                    .column(ColumnBuilder::new("market", "string").build())
                    .column(ColumnBuilder::new("retailer", "string").build())
                    .primary_key("market_retailer_key")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("dc_inventory_to_product")
                    .model("dc_inventory")
                    .model("product")
                    .join_type(JoinType::ManyToOne)
                    .condition("dc_inventory.keypm = product.keypm")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("dc_inventory_to_market_retailer")
                    .model("dc_inventory")
                    .model("market_retailer")
                    .join_type(JoinType::ManyToOne)
                    .condition(
                        "dc_inventory.market_retailer_key = market_retailer.market_retailer_key",
                    )
                    .build(),
            )
            .build();

        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);

        // Reproduces the production failure: SELECT * forces all calculated
        // columns to be projected, exercising both relationships.
        let sql = "SELECT * FROM dc_inventory";
        let result = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await;

        // Before the fix this errors with:
        //   Schema error: No field named __relation__N.item_num
        // (or .market / .retailer depending on traversal order).
        let transformed =
            result.expect("multi-relationship calc cols should plan successfully");
        // All three calc cols must be projected for SELECT *.
        assert!(
            transformed.contains("market"),
            "transformed SQL missing 'market': {transformed}"
        );
        assert!(
            transformed.contains("retailer"),
            "transformed SQL missing 'retailer': {transformed}"
        );
        assert!(
            transformed.contains("item_num"),
            "transformed SQL missing 'item_num': {transformed}"
        );
        Ok(())
    }

    /// `orders` reaches `addresses` through two relationships, one per role
    /// (role-playing dimension). `with_primary_key` decides whether `orders`
    /// has a primary key.
    fn role_playing_manifest(with_primary_key: bool) -> Manifest {
        let mut orders = ModelBuilder::new("orders")
            .table_reference("orders")
            .column(ColumnBuilder::new("order_id", "int").build())
            .column(ColumnBuilder::new("shipping_address_id", "int").build())
            .column(ColumnBuilder::new("billing_address_id", "int").build())
            .column(
                ColumnBuilder::new_relationship(
                    "shipping_addr",
                    "addresses",
                    "orders_to_shipping_address",
                )
                .build(),
            )
            .column(
                ColumnBuilder::new_relationship(
                    "billing_addr",
                    "addresses",
                    "orders_to_billing_address",
                )
                .build(),
            )
            .column(
                ColumnBuilder::new_calculated("shipping_city", "string")
                    .expression("shipping_addr.city")
                    .build(),
            )
            .column(
                ColumnBuilder::new_calculated("billing_city", "string")
                    .expression("billing_addr.city")
                    .build(),
            );
        if with_primary_key {
            orders = orders.primary_key("order_id");
        }
        ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(orders.build())
            .model(
                ModelBuilder::new("addresses")
                    .table_reference("addresses")
                    .column(ColumnBuilder::new("address_id", "int").build())
                    .column(ColumnBuilder::new("city", "string").build())
                    .primary_key("address_id")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("orders_to_shipping_address")
                    .model("orders")
                    .model("addresses")
                    .join_type(JoinType::ManyToOne)
                    .condition("orders.shipping_address_id = addresses.address_id")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("orders_to_billing_address")
                    .model("orders")
                    .model("addresses")
                    .join_type(JoinType::ManyToOne)
                    .condition("orders.billing_address_id = addresses.address_id")
                    .build(),
            )
            .build()
    }

    /// Plan `sql` against [`role_playing_manifest`] and run the planned SQL on
    /// two orders shipped to one city and billed to another.
    async fn plan_and_run_role_playing_sql(sql: &str) -> Result<(String, String)> {
        plan_and_run_role_playing_sql_with(sql, true).await
    }

    async fn plan_and_run_role_playing_sql_with(
        sql: &str,
        with_primary_key: bool,
    ) -> Result<(String, String)> {
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            role_playing_manifest(with_primary_key),
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let planned = transform_sql_with_ctx(
            &create_wren_ctx(None, None),
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;

        let ctx = create_wren_ctx(None, None);
        ctx.register_batch(
            "orders",
            RecordBatch::try_from_iter(vec![
                (
                    "order_id",
                    Arc::new(Int64Array::from(vec![1, 2])) as ArrayRef,
                ),
                (
                    "shipping_address_id",
                    Arc::new(Int64Array::from(vec![10, 20])) as ArrayRef,
                ),
                (
                    "billing_address_id",
                    Arc::new(Int64Array::from(vec![20, 30])) as ArrayRef,
                ),
            ])?,
        )?;
        ctx.register_batch(
            "addresses",
            RecordBatch::try_from_iter(vec![
                (
                    "address_id",
                    Arc::new(Int64Array::from(vec![10, 20, 30])) as ArrayRef,
                ),
                (
                    "city",
                    Arc::new(StringArray::from_iter_values(["Taipei", "Osaka", "Lyon"]))
                        as ArrayRef,
                ),
            ])?,
        )?;
        let batches = ctx
            .sql(&format!("{planned} ORDER BY 1"))
            .await?
            .collect()
            .await?;
        Ok((planned, batches_to_string(&batches)))
    }

    /// https://github.com/Canner/WrenAI/issues/2731: two calculated columns
    /// that reach the same model through two different relationships are each
    /// joined through their own relationship, not collapsed into one join.
    #[tokio::test]
    async fn test_role_playing_relationships_to_the_same_model() -> Result<()> {
        let (planned, result) = plan_and_run_role_playing_sql(
            "SELECT shipping_city, billing_city FROM orders",
        )
        .await?;
        assert_snapshot!(planned, @"SELECT orders.shipping_city, orders.billing_city FROM (SELECT __relation__2.__rel_0pxgsz947lsll__city AS billing_city, __relation__2.__rel_2d286yph9yz29__city AS shipping_city FROM (SELECT __rel_0pxgsz947lsll.__rel_0pxgsz947lsll__c81nl8mx5 AS __rel_0pxgsz947lsll__c81nl8mx5, __rel_0pxgsz947lsll.__rel_0pxgsz947lsll__city AS __rel_0pxgsz947lsll__city, __relation__1.__rel_2d286yph9yz29__c81nl8mx5 AS __rel_2d286yph9yz29__c81nl8mx5, __relation__1.__rel_2d286yph9yz29__city AS __rel_2d286yph9yz29__city, __relation__1.billing_address_id AS billing_address_id, __relation__1.shipping_address_id AS shipping_address_id FROM (SELECT addresses.address_id AS __rel_0pxgsz947lsll__c81nl8mx5, addresses.city AS __rel_0pxgsz947lsll__city FROM (SELECT addresses.address_id, addresses.city FROM (SELECT __source.address_id AS address_id, __source.city AS city FROM addresses AS __source) AS addresses) AS addresses) AS __rel_0pxgsz947lsll RIGHT OUTER JOIN (SELECT __rel_2d286yph9yz29.__rel_2d286yph9yz29__c81nl8mx5 AS __rel_2d286yph9yz29__c81nl8mx5, __rel_2d286yph9yz29.__rel_2d286yph9yz29__city AS __rel_2d286yph9yz29__city, orders.billing_address_id AS billing_address_id, orders.shipping_address_id AS shipping_address_id FROM (SELECT addresses.address_id AS __rel_2d286yph9yz29__c81nl8mx5, addresses.city AS __rel_2d286yph9yz29__city FROM (SELECT addresses.address_id, addresses.city FROM (SELECT __source.address_id AS address_id, __source.city AS city FROM addresses AS __source) AS addresses) AS addresses) AS __rel_2d286yph9yz29 RIGHT OUTER JOIN (SELECT __source.billing_address_id AS billing_address_id, __source.shipping_address_id AS shipping_address_id FROM orders AS __source) AS orders ON __rel_2d286yph9yz29.__rel_2d286yph9yz29__c81nl8mx5 = orders.shipping_address_id) AS __relation__1 ON __rel_0pxgsz947lsll.__rel_0pxgsz947lsll__c81nl8mx5 = __relation__1.billing_address_id) AS __relation__2) AS orders");
        assert_snapshot!(result, @r#"
        +---------------+--------------+
        | shipping_city | billing_city |
        +---------------+--------------+
        | Osaka         | Lyon         |
        | Taipei        | Osaka        |
        +---------------+--------------+
        "#);

        // `SELECT *` needs every calculated column at once.
        let (_, result) = plan_and_run_role_playing_sql(
            "SELECT order_id, shipping_city, billing_city FROM (SELECT * FROM orders) o",
        )
        .await?;
        assert_snapshot!(result, @r#"
        +----------+---------------+--------------+
        | order_id | shipping_city | billing_city |
        +----------+---------------+--------------+
        | 1        | Taipei        | Osaka        |
        | 2        | Osaka         | Lyon         |
        +----------+---------------+--------------+
        "#);

        // Each column alone keeps planning through the shared join graph.
        let (planned, _) =
            plan_and_run_role_playing_sql("SELECT billing_city FROM orders").await?;
        assert!(
            planned.contains("billing_address_id"),
            "billing_city must join on billing_address_id: {planned}"
        );
        Ok(())
    }

    /// Without a primary key a separately planned column cannot be joined back,
    /// so two relationships between the same models keep failing loudly
    /// instead of silently reusing one join.
    #[tokio::test]
    async fn test_role_playing_relationships_without_primary_key() -> Result<()> {
        // Each relationship is joined under its own alias, so no join back on a primary key is needed.
        let (_, result) = plan_and_run_role_playing_sql_with(
            "SELECT order_id, shipping_city, billing_city FROM orders",
            false,
        )
        .await?;
        assert_snapshot!(result, @r#"
        +----------+---------------+--------------+
        | order_id | shipping_city | billing_city |
        +----------+---------------+--------------+
        | 1        | Taipei        | Osaka        |
        | 2        | Osaka         | Lyon         |
        +----------+---------------+--------------+
        "#);
        Ok(())
    }

    #[tokio::test]
    async fn test_rlac_on_to_many_calculated_field() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .column(ColumnBuilder::new("mock_id", "int").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "whitelist",
                            "whitelist",
                            "customer_whitelist",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("whitelist_name", "array<string>")
                            .expression("array_agg(whitelist.allow_name)")
                            .build(),
                    )
                    .add_row_level_access_control(
                        "allow_user_name",
                        vec![SessionProperty::new_required("session_user")],
                        "array_contains(whitelist_name, @session_user)",
                    )
                    .primary_key("c_custkey")
                    .build(),
            )
            .model(
                ModelBuilder::new("whitelist")
                    .table_reference("whitelist")
                    .column(ColumnBuilder::new("allow_name", "string").build())
                    .column(ColumnBuilder::new("mock_id", "int").build())
                    .primary_key("mock_id")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("customer_whitelist")
                    .model("customer")
                    .model("whitelist")
                    .join_type(JoinType::OneToMany)
                    .condition("customer.mock_id = whitelist.mock_id")
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(build_headers(&[(
            "session_user".to_string(),
            Some("'Gura'".to_string()),
        )]));
        let sql = "SELECT c_custkey FROM customer";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers.clone(), sql).await?,
            @"SELECT customer.c_custkey FROM (SELECT customer.c_custkey, customer.whitelist_name FROM (SELECT __relation__1.__column__1 AS c_custkey, __relation__1.whitelist_name AS whitelist_name FROM (SELECT customer.c_custkey AS __column__1, whitelist_name.c_custkey AS __column__2, whitelist_name.whitelist_name AS whitelist_name FROM (SELECT __relation__1.c_custkey AS c_custkey, array_agg(__relation__1.allow_name) AS whitelist_name FROM (SELECT customer.c_custkey AS c_custkey, customer.mock_id AS __column__1, whitelist.allow_name AS allow_name, whitelist.mock_id AS __column__2 FROM (SELECT whitelist.allow_name, whitelist.mock_id FROM (SELECT whitelist.allow_name, whitelist.mock_id FROM (SELECT __source.allow_name AS allow_name, __source.mock_id AS mock_id FROM whitelist AS __source) AS whitelist) AS whitelist) AS whitelist RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey, __source.mock_id AS mock_id FROM customer AS __source) AS customer ON whitelist.mock_id = customer.mock_id) AS __relation__1 GROUP BY __relation__1.c_custkey) AS whitelist_name RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer ON whitelist_name.c_custkey = customer.c_custkey) AS __relation__1) AS customer WHERE array_has(customer.whitelist_name, 'Gura')) AS customer"
        );

        Ok(())
    }

    #[tokio::test]
    async fn test_rlac_on_to_many_hidden_calculated_field() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("mock_id", "int").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "whitelist",
                            "whitelist",
                            "customer_whitelist",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("whitelist_name", "array<string>")
                            .expression("array_agg(whitelist.allow_name)")
                            .hidden(true)
                            .build(),
                    )
                    .add_row_level_access_control(
                        "allow_user_name",
                        vec![SessionProperty::new_required("session_user")],
                        "array_contains(whitelist_name, @session_user)",
                    )
                    .primary_key("c_custkey")
                    .build(),
            )
            .model(
                ModelBuilder::new("whitelist")
                    .table_reference("whitelist")
                    .column(ColumnBuilder::new("allow_name", "string").build())
                    .column(ColumnBuilder::new("mock_id", "int").build())
                    .primary_key("mock_id")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("customer_whitelist")
                    .model("customer")
                    .model("whitelist")
                    .join_type(JoinType::OneToMany)
                    .condition("customer.mock_id = whitelist.mock_id")
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(build_headers(&[(
            "session_user".to_string(),
            Some("'Gura'".to_string()),
        )]));

        let sql = "SELECT * FROM customer";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers.clone(), sql).await?,
            @"SELECT customer.c_custkey, customer.mock_id FROM (SELECT customer.c_custkey, customer.mock_id, customer.whitelist_name FROM (SELECT __relation__1.__column__1 AS c_custkey, __relation__1.mock_id AS mock_id, __relation__1.whitelist_name AS whitelist_name FROM (SELECT customer.c_custkey AS __column__1, customer.mock_id AS mock_id, whitelist_name.c_custkey AS __column__2, whitelist_name.whitelist_name AS whitelist_name FROM (SELECT __relation__1.c_custkey AS c_custkey, array_agg(__relation__1.allow_name) AS whitelist_name FROM (SELECT customer.c_custkey AS c_custkey, customer.mock_id AS __column__1, whitelist.allow_name AS allow_name, whitelist.mock_id AS __column__2 FROM (SELECT whitelist.allow_name, whitelist.mock_id FROM (SELECT whitelist.allow_name, whitelist.mock_id FROM (SELECT __source.allow_name AS allow_name, __source.mock_id AS mock_id FROM whitelist AS __source) AS whitelist) AS whitelist) AS whitelist RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey, __source.mock_id AS mock_id FROM customer AS __source) AS customer ON whitelist.mock_id = customer.mock_id) AS __relation__1 GROUP BY __relation__1.c_custkey) AS whitelist_name RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey, __source.mock_id AS mock_id FROM customer AS __source) AS customer ON whitelist_name.c_custkey = customer.c_custkey) AS __relation__1) AS customer WHERE array_has(customer.whitelist_name, 'Gura')) AS customer"
        );

        let sql = "SELECT c_custkey FROM customer";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers.clone(), sql).await?,
            @"SELECT customer.c_custkey FROM (SELECT customer.c_custkey, customer.whitelist_name FROM (SELECT __relation__1.__column__1 AS c_custkey, __relation__1.whitelist_name AS whitelist_name FROM (SELECT customer.c_custkey AS __column__1, whitelist_name.c_custkey AS __column__2, whitelist_name.whitelist_name AS whitelist_name FROM (SELECT __relation__1.c_custkey AS c_custkey, array_agg(__relation__1.allow_name) AS whitelist_name FROM (SELECT customer.c_custkey AS c_custkey, customer.mock_id AS __column__1, whitelist.allow_name AS allow_name, whitelist.mock_id AS __column__2 FROM (SELECT whitelist.allow_name, whitelist.mock_id FROM (SELECT whitelist.allow_name, whitelist.mock_id FROM (SELECT __source.allow_name AS allow_name, __source.mock_id AS mock_id FROM whitelist AS __source) AS whitelist) AS whitelist) AS whitelist RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey, __source.mock_id AS mock_id FROM customer AS __source) AS customer ON whitelist.mock_id = customer.mock_id) AS __relation__1 GROUP BY __relation__1.c_custkey) AS whitelist_name RIGHT OUTER JOIN (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer ON whitelist_name.c_custkey = customer.c_custkey) AS __relation__1) AS customer WHERE array_has(customer.whitelist_name, 'Gura')) AS customer"
        );

        let sql = "SELECT whitelist_name FROM customer";
        match transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            headers.clone(),
            sql,
        )
        .await
        {
            Ok(_) => {
                panic!("whitelist_name is hidden, it should not be selected directly")
            }
            Err(e) => {
                assert_snapshot!(e.to_string(), @r"
                Schema error: No field named whitelist_name.
                Valid fields are customer.c_custkey, customer.mock_id.
                ")
            }
        }

        Ok(())
    }

    #[tokio::test]
    async fn test_rlac_alias_model() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .add_row_level_access_control(
                        "nation",
                        vec![SessionProperty::new_optional("session_nation", None)],
                        "c_nationkey = @session_nation",
                    )
                    .build(),
            )
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_orderkey", "int").build())
                    .column(ColumnBuilder::new("o_custkey", "int").build())
                    .column(ColumnBuilder::new("o_totalprice", "int").build())
                    .add_row_level_access_control(
                        "user rule",
                        vec![SessionProperty::new_optional("session_user", None)],
                        "o_custkey = @session_user",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(build_headers(&[(
            "session_nation".to_string(),
            Some("1".to_string()),
        )]));
        let sql = "SELECT c_name FROM customer c";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
                .await?,
            @"SELECT c.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1) AS c"
        );

        let headers = Arc::new(build_headers(&[
            ("session_nation".to_string(), Some("1".to_string())),
            ("session_user".to_string(), Some("1".to_string())),
        ]));
        let sql =
            "SELECT c_name FROM customer c JOIN orders o ON c.c_custkey = o.o_custkey";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
                .await?,
            @"SELECT c.c_name FROM (SELECT customer.c_custkey, customer.c_name, customer.c_nationkey FROM (SELECT customer.c_custkey, customer.c_name, customer.c_nationkey FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1) AS c INNER JOIN (SELECT orders.o_custkey FROM (SELECT orders.o_custkey FROM (SELECT __source.o_custkey AS o_custkey FROM orders AS __source) AS orders) AS orders WHERE orders.o_custkey = 1) AS o ON c.c_custkey = o.o_custkey"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_rlac_unicode_model_column_name() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("VTU藝人")
                    .table_reference("artist")
                    .column(ColumnBuilder::new("名字", "string").build())
                    .column(ColumnBuilder::new("組別", "string").build())
                    .column(ColumnBuilder::new("訂閱數", "int").build())
                    .add_row_level_access_control(
                        "rule",
                        vec![SessionProperty::new_required("預定組別A")],
                        "組別 = @預定組別A",
                    )
                    .build(),
            )
            .build();
        let headers = Arc::new(build_headers(&[(
            "預定組別A".to_string(),
            Some("'JP'".to_string()),
        )]));

        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::clone(&headers),
            Mode::Unparse,
        )?);

        let sql = r#"SELECT 名字, 組別, 訂閱數 FROM VTU藝人"#;
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
                .await?,
            @r#"SELECT "VTU藝人"."名字", "VTU藝人"."組別", "VTU藝人"."訂閱數" FROM (SELECT "VTU藝人"."名字", "VTU藝人"."組別", "VTU藝人"."訂閱數" FROM (SELECT "VTU藝人"."名字", "VTU藝人"."組別", "VTU藝人"."訂閱數" FROM (SELECT __source."名字" AS "名字", __source."組別" AS "組別", __source."訂閱數" AS "訂閱數" FROM artist AS __source) AS "VTU藝人") AS "VTU藝人" WHERE "VTU藝人"."組別" = 'JP') AS "VTU藝人""#
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_ralc_condition_contain_hidden() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").hidden(true).build())
                    .add_row_level_access_control(
                        "hidden condition",
                        vec![],
                        "c_name = 'Peko'",
                    )
                    .build(),
            )
            .build();

        let headers = SessionPropertiesRef::default();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);
        let sql = "SELECT * FROM customer";

        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT customer.c_custkey FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer WHERE customer.c_name = 'Peko') AS customer"
        );

        // assert the hidden column can't be used directly
        let sql = "SELECT c_name FROm customer";
        match transform_sql_with_ctx(&ctx, analyzed_mdl, &[], headers, sql).await {
            Ok(_) => panic!("Expected error"),
            Err(e) => {
                assert_snapshot!(
                    e.to_string(),
                    @r"
                Schema error: No field named c_name.
                Valid fields are customer.c_custkey.
                "
                )
            }
        }
        Ok(())
    }

    #[tokio::test]
    async fn test_clac_with_required_properties() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(
                        ColumnBuilder::new("c_name", "string")
                            .column_level_access_control(
                                "cls rule",
                                vec![SessionProperty::new_required("Session_level")],
                                ColumnLevelOperator::Equals,
                                "1",
                            )
                            .build(),
                    )
                    .build(),
            )
            .build();
        let headers = Arc::new(build_headers(&[(
            "session_level".to_string(),
            Some("1".to_string()),
        )]));
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);
        let sql = "SELECT * FROM customer";

        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer"
        );

        let headers = Arc::new(build_headers(&[(
            "session_level".to_string(),
            Some("0".to_string()),
        )]));
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer"
        );

        let headers = Arc::new(HashMap::default());
        match AnalyzedWrenMDL::analyze(manifest.clone(), headers.clone(), Mode::Unparse) {
            Err(e) => {
                assert_snapshot!(
                    e.to_string(),
                    @"Error during planning: session property Session_level is required for `cls rule` rule but not found in headers"
                )
            }
            _ => panic!("Expected error"),
        }

        let headers = Arc::new(build_headers(&[(
            "session_level".to_string(),
            Some("0".to_string()),
        )]));
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);
        let sql = "SELECT c_name FROM customer";

        match transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
            .await
        {
            Err(e) => {
                assert_snapshot!(
                    e.to_string(),
                    @r#"
                ModelAnalyzeRule
                caused by
                External error: Permission Denied: Access denied to column "customer"."c_name": violates access control rule "cls rule"
                "#
                )
            }
            Ok(sql) => {
                panic!("Expected error, but got SQL: {sql}");
            }
        }

        Ok(())
    }

    #[tokio::test]
    async fn test_clac_permission_denied() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(
                        ColumnBuilder::new("c_name", "string")
                            .column_level_access_control(
                                "cls rule",
                                vec![SessionProperty::new_required("session_level")],
                                ColumnLevelOperator::Equals,
                                "1",
                            )
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new("c_name_2", "string")
                            .column_level_access_control(
                                "cls rule",
                                vec![SessionProperty::new_required("session_level")],
                                ColumnLevelOperator::Equals,
                                "2",
                            )
                            .build(),
                    )
                    .add_row_level_access_control(
                        "rls",
                        vec![SessionProperty::new_optional(
                            "session_role",
                            Some("'member'".to_string()),
                        )],
                        "@session_role = c_name_2",
                    )
                    .build(),
            )
            .build();

        let headers = Arc::new(build_headers(&[(
            "session_level".to_string(),
            Some("1".to_string()),
        )]));
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);
        let sql = "SELECT c_name FROM customer";

        match transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
            .await
        {
            Err(e) => {
                assert_snapshot!(
                    e.to_string(),
                    @r#"
                ModelAnalyzeRule
                caused by
                External error: Permission Denied: Access denied to column "customer"."c_name_2": violates access control rule "cls rule"
                "#
                )
            }
            Ok(sql) => {
                panic!("Expected error, but got SQL: {sql}");
            }
        }
        Ok(())
    }

    #[tokio::test]
    async fn test_clac_unreferenced_column_pruned_not_denied() -> Result<()> {
        // A CLS-protected column the query does NOT reference must be pruned, not
        // denied, in every scan shape (bare, aliased, count(*), wildcard). Before
        // the fix, an aliased or count(*) scan of `customer` still denied `c_name`.
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(
                        ColumnBuilder::new("c_name", "string")
                            .column_level_access_control(
                                "cls rule",
                                vec![SessionProperty::new_required("session_level")],
                                ColumnLevelOperator::Equals,
                                "1",
                            )
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new("c_secret", "string")
                            .column_level_access_control(
                                "cls rule 2",
                                vec![SessionProperty::new_required("session_level")],
                                ColumnLevelOperator::Equals,
                                "2",
                            )
                            .build(),
                    )
                    .primary_key("c_custkey")
                    .build(),
            )
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_orderkey", "int").build())
                    .column(ColumnBuilder::new("o_custkey", "int").build())
                    .primary_key("o_orderkey")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("customer_orders")
                    .model("customer")
                    .model("orders")
                    .join_type(JoinType::OneToMany)
                    .condition("customer.c_custkey = orders.o_custkey")
                    .build(),
            )
            .build();

        // session_level=0 → NO access to the protected columns (c_name, c_secret).
        let headers = Arc::new(build_headers(&[(
            "session_level".to_string(),
            Some("0".to_string()),
        )]));
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);

        // The protected columns are never referenced → each of these must succeed
        // with them pruned, not denied.
        let prune_cases = [
            ("unaliased join", "SELECT customer.c_custkey, orders.o_orderkey FROM customer JOIN orders ON customer.c_custkey = orders.o_custkey"),
            ("aliased join", "SELECT e.c_custkey, o.o_orderkey FROM customer e JOIN orders o ON e.c_custkey = o.o_custkey"),
            ("aliased standalone", "SELECT e.c_custkey FROM customer e"),
            ("unaliased standalone", "SELECT customer.c_custkey FROM customer"),
            ("aliased count(*)", "SELECT count(*) FROM customer e"),
            ("unaliased count(*)", "SELECT count(*) FROM customer"),
            ("qualified wildcard", "SELECT e.* FROM customer e"),
            ("bare wildcard", "SELECT * FROM customer"),
        ];
        for (label, sql) in prune_cases {
            if let Err(e) = transform_sql_with_ctx(
                &ctx,
                Arc::clone(&analyzed_mdl),
                &[],
                headers.clone(),
                sql,
            )
            .await
            {
                panic!(
                    "[{label}] unreferenced CLS column should be pruned, not denied: {e}"
                );
            }
        }

        // An EXPLICIT reference to a protected column must still be denied, wherever
        // it appears — the fix only prunes columns the query never references.
        let deny_cases = [
            ("aliased explicit select", "SELECT e.c_custkey, e.c_name FROM customer e JOIN orders o ON e.c_custkey = o.o_custkey"),
            ("aliased explicit standalone", "SELECT e.c_name FROM customer e"),
            ("unaliased explicit select", "SELECT c_name FROM customer"),
            ("second protected column", "SELECT e.c_secret FROM customer e"),
            ("explicit in WHERE", "SELECT e.c_custkey FROM customer e WHERE e.c_name = 'x'"),
            ("explicit in GROUP BY", "SELECT count(*) FROM customer e GROUP BY e.c_name"),
            ("explicit in JOIN ON", "SELECT e.c_custkey FROM customer e JOIN orders o ON e.c_name = o.o_custkey"),
        ];
        for (label, sql) in deny_cases {
            match transform_sql_with_ctx(
                &ctx,
                Arc::clone(&analyzed_mdl),
                &[],
                headers.clone(),
                sql,
            )
            .await
            {
                Ok(out) => {
                    panic!("[{label}] must deny explicit CLS reference, got: {out}")
                }
                Err(e) => assert!(
                    e.to_string().contains("violates access control rule"),
                    "[{label}] expected CLS denial, got: {e}"
                ),
            }
        }
        Ok(())
    }

    #[tokio::test]
    async fn test_calc_primary_key() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(
                        ColumnBuilder::new("c_name", "string")
                            .column_level_access_control(
                                "cls rule",
                                vec![SessionProperty::new_required("session_level")],
                                ColumnLevelOperator::Equals,
                                "1",
                            )
                            .build(),
                    )
                    .primary_key("c_name")
                    .build(),
            )
            .build();
        let headers = Arc::new(build_headers(&[(
            "session_level".to_string(),
            Some("0".to_string()),
        )]));
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);
        let sql = "SELECT c_custkey FROM customer";

        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_clac_numeric_threshold_compares_values() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let sql = "SELECT c_name FROM customer";
        let manifest = |operator: ColumnLevelOperator| {
            ManifestBuilder::new()
                .catalog("wren")
                .schema("test")
                .model(
                    ModelBuilder::new("customer")
                        .table_reference("customer")
                        .column(ColumnBuilder::new("c_custkey", "int").build())
                        .column(
                            ColumnBuilder::new("c_name", "string")
                                .column_level_access_control(
                                    "cls rule",
                                    vec![SessionProperty::new_required("session_level")],
                                    operator,
                                    "1",
                                )
                                .build(),
                        )
                        .build(),
                )
                .build()
        };
        let transform = |operator: ColumnLevelOperator, value: &str| {
            let headers = Arc::new(build_headers(&[(
                "session_level".to_string(),
                Some(value.to_string()),
            )]));
            let ctx = &ctx;
            async move {
                let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
                    manifest(operator),
                    headers.clone(),
                    Mode::Unparse,
                )?);
                transform_sql_with_ctx(ctx, analyzed_mdl, &[], headers, sql).await
            }
        };

        // `1.0` is numerically equal to the threshold `1`. The full operator
        // table is covered by the unit tests in `wren-core-base` `mdl::cls`.
        assert_eq!(
            transform(ColumnLevelOperator::Equals, "1.0").await?,
            "SELECT customer.c_name FROM (SELECT customer.c_name FROM (SELECT __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer"
        );

        // A non-numeric value does not satisfy a numeric comparison.
        match transform(ColumnLevelOperator::GreaterThan, "admin").await {
            Err(e) => {
                assert_snapshot!(
                    e.to_string(),
                    @r#"
                ModelAnalyzeRule
                caused by
                External error: Permission Denied: Access denied to column "customer"."c_name": violates access control rule "cls rule"
                "#
                )
            }
            Ok(sql) => panic!("Expected error, but got SQL: {sql}"),
        }
        Ok(())
    }

    #[tokio::test]
    async fn test_clac_with_optional_properties() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(
                        ColumnBuilder::new("c_name", "string")
                            .column_level_access_control(
                                "cls rule",
                                vec![SessionProperty::new_optional(
                                    "session_level",
                                    Some("2".to_string()),
                                )],
                                ColumnLevelOperator::Equals,
                                "1",
                            )
                            .build(),
                    )
                    .build(),
            )
            .build();
        let headers = Arc::new(build_headers(&[(
            "session_level".to_string(),
            Some("1".to_string()),
        )]));
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);
        let sql = "SELECT * FROM customer";

        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer"
        );

        let headers = Arc::new(build_headers(&[(
            "session_level".to_string(),
            Some("0".to_string()),
        )]));
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer"
        );

        // test the rule is applied the default value if the optional property is None
        let headers = Arc::new(HashMap::default());
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer"
        );

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(
                        ColumnBuilder::new("c_name", "string")
                            .column_level_access_control(
                                "cls rule",
                                vec![SessionProperty::new_optional(
                                    "session_level",
                                    None,
                                )],
                                ColumnLevelOperator::Equals,
                                "1",
                            )
                            .build(),
                    )
                    .build(),
            )
            .build();
        let sql = "SELECT * FROM customer";

        // test the rule is skipped when the optional property is None
        let headers = Arc::new(HashMap::default());
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_custkey, customer.c_name FROM (SELECT customer.c_custkey, customer.c_name FROM (SELECT __source.c_custkey AS c_custkey, __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_clac_on_calculated_field() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(
                        ColumnBuilder::new("c_name", "string")
                            .column_level_access_control(
                                "cls rule",
                                vec![SessionProperty::new_required("session_level")],
                                ColumnLevelOperator::Equals,
                                "1",
                            )
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("c_name_upper", "string")
                            .expression("upper(c_name)")
                            .build(),
                    )
                    .build(),
            )
            .build();
        let headers = Arc::new(build_headers(&[(
            "session_level".to_string(),
            Some("1".to_string()),
        )]));
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);
        let sql = "SELECT c_name_upper FROM customer";

        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_name_upper FROM (SELECT upper(customer.c_name) AS c_name_upper FROM (SELECT __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer"
        );

        let headers = Arc::new(build_headers(&[(
            "session_level".to_string(),
            Some("0".to_string()),
        )]));
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);

        match transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::clone(&headers),
            sql,
        )
        .await
        {
            Err(e) => {
                assert_snapshot!(
                    e.to_string(),
                    @r#"
                ModelAnalyzeRule
                caused by
                External error: Permission Denied: Access denied to column "customer"."c_name_upper": violates access control rule "cls rule"
                "#
                )
            }
            _ => panic!("Expected error"),
        }

        let sql = "SELECT * FROM customer";

        assert_snapshot!(transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer"
        );

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(
                        ColumnBuilder::new("c_name", "string")
                            .column_level_access_control(
                                "cls rule",
                                vec![SessionProperty::new_required("session_level")],
                                ColumnLevelOperator::Equals,
                                "1",
                            )
                            .build(),
                    )
                    .build(),
            )
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_orderkey", "int").build())
                    .column(ColumnBuilder::new("o_custkey", "int").build())
                    .column(
                        ColumnBuilder::new("customer", "customer")
                            .relationship("customer_orders")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("customer_name", "string")
                            .expression("customer.c_name")
                            .build(),
                    )
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("customer_orders")
                    .model("customer")
                    .model("orders")
                    .join_type(JoinType::OneToMany)
                    .condition("customer.c_custkey = orders.o_custkey")
                    .build(),
            )
            .build();

        let headers = Arc::new(build_headers(&[(
            "session_level".to_string(),
            Some("0".to_string()),
        )]));
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest.clone(),
            headers.clone(),
            Mode::Unparse,
        )?);

        let sql = "SELECT * FROM orders";
        let headers = Arc::new(build_headers(&[(
            "session_level".to_string(),
            Some("0".to_string()),
        )]));
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT orders.o_orderkey, orders.o_custkey FROM (SELECT orders.o_custkey, orders.o_orderkey FROM (SELECT __source.o_custkey AS o_custkey, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders) AS orders"
        );

        Ok(())
    }

    #[tokio::test]
    async fn test_rlac_case_insensitive() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        // test required property
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .add_row_level_access_control(
                        "nation",
                        vec![SessionProperty::new_required("session_nation")],
                        "c_nationkey = @session_nation",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT * FROM customer";
        let headers = Arc::new(build_headers(&[(
            "SESSION_NATION".to_string(),
            Some("1".to_string()),
        )]));
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer WHERE customer.c_nationkey = 1) AS customer"
        );
        Ok(())
    }

    /// RLAC condition references another model in a subquery. The subquery's TableScan
    /// should be rewritten into a ModelPlanNode so the inner model's own RLAC/CLAC and
    /// remote table reference apply transitively.
    #[tokio::test]
    async fn test_rlac_with_cross_model_subquery() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer_remote")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .add_row_level_access_control(
                        "allowed_customers",
                        vec![SessionProperty::new_required("session_user")],
                        "c_custkey IN (SELECT allowed_id FROM allowed WHERE allowed_user = @session_user)",
                    )
                    .build(),
            )
            .model(
                ModelBuilder::new("allowed")
                    .table_reference("allowed_remote")
                    .column(ColumnBuilder::new("allowed_id", "int").build())
                    .column(ColumnBuilder::new("allowed_user", "string").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT c_custkey FROM customer";
        let headers = Arc::new(build_headers(&[(
            "session_user".to_string(),
            Some("'alice'".to_string()),
        )]));
        // The subquery's `allowed` reference must unparse to the remote table
        // `allowed_remote`, proving ModelAnalyzeRule recursed into the RLAC subquery
        // and rewrote its TableScan into a ModelPlanNode.
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer_remote AS __source) AS customer) AS customer WHERE customer.c_custkey IN (SELECT allowed.allowed_id FROM (SELECT allowed.allowed_id, allowed.allowed_user FROM (SELECT __source.allowed_id AS allowed_id, __source.allowed_user AS allowed_user FROM allowed_remote AS __source) AS allowed) AS allowed WHERE allowed.allowed_user = 'alice')) AS customer"
        );
        Ok(())
    }

    /// When an RLAC subquery selects from a model that also has its own RLAC, that
    /// inner model's RLAC must apply too — proving the rewritten ModelPlanNode inside
    /// the subquery is processed by the same pipeline as the outer model.
    #[tokio::test]
    async fn test_rlac_subquery_applies_inner_rlac() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer_remote")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .add_row_level_access_control(
                        "by_allowed",
                        vec![SessionProperty::new_required("session_user")],
                        "c_custkey IN (SELECT allowed_id FROM allowed)",
                    )
                    .build(),
            )
            .model(
                ModelBuilder::new("allowed")
                    .table_reference("allowed_remote")
                    .column(ColumnBuilder::new("allowed_id", "int").build())
                    .column(ColumnBuilder::new("allowed_user", "string").build())
                    .add_row_level_access_control(
                        "by_user",
                        vec![SessionProperty::new_required("session_user")],
                        "allowed_user = @session_user",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT c_custkey FROM customer";
        let headers = Arc::new(build_headers(&[(
            "session_user".to_string(),
            Some("'alice'".to_string()),
        )]));
        // The inner `allowed` model has its own RLAC filtering by `allowed_user =
        // @session_user`; that filter must appear in the unparsed SQL because the
        // subquery's TableScan was rewritten into a ModelPlanNode that goes through
        // ModelGenerationRule's RLAC-application path.
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer_remote AS __source) AS customer) AS customer WHERE customer.c_custkey IN (SELECT allowed.allowed_id FROM (SELECT allowed.allowed_id, allowed.allowed_user FROM (SELECT allowed.allowed_id, allowed.allowed_user FROM (SELECT __source.allowed_id AS allowed_id, __source.allowed_user AS allowed_user FROM allowed_remote AS __source) AS allowed) AS allowed WHERE allowed.allowed_user = 'alice') AS allowed)) AS customer"
        );
        Ok(())
    }

    /// Two models reference each other in their RLAC conditions. The analyzer must
    /// detect the cycle and surface a planning error rather than recurse infinitely.
    #[tokio::test]
    async fn test_rlac_subquery_cycle_detected() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("a")
                    .table_reference("a_remote")
                    .column(ColumnBuilder::new("id", "int").build())
                    .add_row_level_access_control(
                        "via_b",
                        vec![SessionProperty::new_required("session_x")],
                        "id IN (SELECT id FROM b)",
                    )
                    .build(),
            )
            .model(
                ModelBuilder::new("b")
                    .table_reference("b_remote")
                    .column(ColumnBuilder::new("id", "int").build())
                    .add_row_level_access_control(
                        "via_a",
                        vec![SessionProperty::new_required("session_x")],
                        "id IN (SELECT id FROM a)",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT id FROM a";
        let headers = Arc::new(build_headers(&[(
            "session_x".to_string(),
            Some("1".to_string()),
        )]));
        let result =
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
                .await;
        match result {
            Err(e) => {
                let msg = e.to_string();
                assert!(
                    msg.contains("cycle in row level access control"),
                    "expected cycle detection error, got: {msg}"
                );
            }
            Ok(plan) => panic!("expected cycle error, got plan: {plan}"),
        }
        Ok(())
    }

    /// A self-referential RLAC condition (subquery selecting from the same model)
    /// must be rejected as a cycle rather than looping infinitely.
    #[tokio::test]
    async fn test_rlac_self_reference_is_cycle() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer_remote")
                    .column(ColumnBuilder::new("id", "int").build())
                    .add_row_level_access_control(
                        "self_ref",
                        vec![SessionProperty::new_required("session_x")],
                        "id IN (SELECT id FROM customer)",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT id FROM customer";
        let headers = Arc::new(build_headers(&[(
            "session_x".to_string(),
            Some("1".to_string()),
        )]));
        match transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql)
            .await
        {
            Err(e) => {
                let msg = e.to_string();
                assert!(
                    msg.contains("cycle in row level access control"),
                    "expected cycle detection error, got: {msg}"
                );
            }
            Ok(plan) => panic!("expected cycle error, got plan: {plan}"),
        }
        Ok(())
    }

    #[tokio::test]
    async fn test_disable_eliminate_limit() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        // test required property
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT * FROM customer limit 0";
        let headers = Arc::new(HashMap::default());
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_nationkey, customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer LIMIT 0"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_default_nulls_last() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        // test required property
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(HashMap::default());
        let sql = "SELECT c_name FROM customer order by c_nationkey";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer ORDER BY customer.c_nationkey ASC NULLS LAST"
        );

        let sql = "SELECT c_name FROM customer order by c_nationkey asc";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer ORDER BY customer.c_nationkey ASC NULLS LAST"
        );

        let sql = "SELECT c_name FROM customer order by c_nationkey desc";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer ORDER BY customer.c_nationkey DESC NULLS LAST"
        );

        let sql = "SELECT c_name FROM customer order by c_nationkey asc nulls first";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer ORDER BY customer.c_nationkey ASC NULLS FIRST"
        );

        let sql = "SELECT c_name FROM customer order by c_nationkey, c_name";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer ORDER BY customer.c_nationkey ASC NULLS LAST, customer.c_name ASC NULLS LAST"
        );

        let sql =
            "SELECT c_name FROM customer order by c_nationkey, c_name desc nulls first";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT customer.c_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer ORDER BY customer.c_nationkey ASC NULLS LAST, customer.c_name DESC NULLS FIRST"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_extract_roundtrip_bigquery() -> Result<()> {
        let ctx = create_wren_ctx(None, Some(&DataSource::BigQuery));
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_orderdate", "date").build())
                    .build(),
            )
            .data_source(DataSource::BigQuery)
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(HashMap::default());
        let sql = "SELECT EXTRACT(YEAR FROM o_orderdate) FROM orders";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT EXTRACT(YEAR FROM orders.o_orderdate) FROM (SELECT orders.o_orderdate FROM (SELECT __source.o_orderdate AS o_orderdate FROM orders AS __source) AS orders) AS orders"
        );

        let sql = "SELECT EXTRACT(WEEK FROM o_orderdate) FROM orders";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT EXTRACT(WEEK FROM orders.o_orderdate) FROM (SELECT orders.o_orderdate FROM (SELECT __source.o_orderdate AS o_orderdate FROM orders AS __source) AS orders) AS orders"
        );

        let sql = "SELECT EXTRACT(WEEK(MONDAY) FROM o_orderdate) FROM orders";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT EXTRACT(WEEK(MONDAY) FROM orders.o_orderdate) FROM (SELECT orders.o_orderdate FROM (SELECT __source.o_orderdate AS o_orderdate FROM orders AS __source) AS orders) AS orders"
        );

        let sql = "SELECT EXTRACT(WEEK(NOTFOUND) FROM o_orderdate) FROM orders";
        match transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::clone(&headers),
            sql,
        )
        .await
        {
            Ok(_) => {
                panic!("Expected error, but got SQL");
            }
            Err(e) => assert_snapshot!(
                e.to_string(),
                @"Error during planning: Invalid weekday 'NOTFOUND' for WEEK. Valid values are SUNDAY, MONDAY, TUESDAY, WEDNESDAY, THURSDAY, FRIDAY, and SATURDAY"
            ),
        }
        Ok(())
    }

    async fn transform_window_sql(source: DataSource, sql: &str) -> Result<String> {
        let ctx = create_wren_ctx(None, Some(&source));
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("t")
                    .table_reference("t")
                    .column(ColumnBuilder::new("id", "int").build())
                    .column(ColumnBuilder::new("v", "int").build())
                    .build(),
            )
            .data_source(source)
            .build();
        let headers = Arc::new(HashMap::default());
        let mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::clone(&headers),
            Mode::Unparse,
        )?);
        transform_sql_with_ctx(&ctx, mdl, &[], headers, sql).await
    }

    #[tokio::test]
    async fn test_window_null_treatment() -> Result<()> {
        let sql = "SELECT LAST_VALUE(v IGNORE NULLS) OVER (ORDER BY id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) AS lv FROM t";
        let actual = transform_window_sql(DataSource::DuckDB, sql).await?;
        assert_snapshot!(actual, @r#"SELECT last_value(t.v IGNORE NULLS) OVER (ORDER BY t."id" ASC NULLS LAST ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) AS lv FROM (SELECT t."id", t.v FROM (SELECT __source."id" AS "id", __source.v AS v FROM t AS __source) AS t) AS t"#);

        let sql = "SELECT FIRST_VALUE(v IGNORE NULLS) OVER (ORDER BY id),
                          NTH_VALUE(v, 2 IGNORE NULLS) OVER (ORDER BY id),
                          LEAD(v IGNORE NULLS) OVER (ORDER BY id),
                          LAG(v) IGNORE NULLS OVER (ORDER BY id) FROM t";
        let actual = transform_window_sql(DataSource::DuckDB, sql).await?;
        assert_snapshot!(actual, @r#"SELECT first_value(t.v IGNORE NULLS) OVER (ORDER BY t."id" ASC NULLS LAST), nth_value(t.v, 2 IGNORE NULLS) OVER (ORDER BY t."id" ASC NULLS LAST), lead(t.v IGNORE NULLS) OVER (ORDER BY t."id" ASC NULLS LAST), lag(t.v IGNORE NULLS) OVER (ORDER BY t."id" ASC NULLS LAST) FROM (SELECT t."id", t.v FROM (SELECT __source."id" AS "id", __source.v AS v FROM t AS __source) AS t) AS t"#);

        // Wrapped in a scalar expression in SELECT (window lifted into LogicalPlan::Window).
        let sql = "SELECT COALESCE(LAST_VALUE(v IGNORE NULLS) OVER (ORDER BY id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW), 0) AS lv FROM t";
        let actual = transform_window_sql(DataSource::DuckDB, sql).await?;
        assert!(
            actual.contains("last_value(t.v IGNORE NULLS) OVER"),
            "expected IGNORE NULLS to survive COALESCE wrapping, got: {actual}"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_window_null_treatment_dialects() -> Result<()> {
        // Identical windows must retain their individual modifiers, including none.
        let sql = "SELECT LAST_VALUE(v) IGNORE NULLS OVER (ORDER BY id),
                          LAST_VALUE(v RESPECT NULLS) OVER (ORDER BY id),
                          LAST_VALUE(v) OVER (ORDER BY id) FROM t";
        let over = r#"OVER (ORDER BY t."id" ASC NULLS LAST)"#;
        let inside = format!("SELECT last_value(t.v IGNORE NULLS) {over}, last_value(t.v RESPECT NULLS) {over}, last_value(t.v) {over} FROM ");
        let outside = format!("SELECT last_value(t.v) IGNORE NULLS {over}, last_value(t.v) RESPECT NULLS {over}, last_value(t.v) {over} FROM ");
        let starrocks = format!("SELECT last_value(t.v) IGNORE NULLS {over}, last_value(t.v) {over}, last_value(t.v) {over} FROM ");
        let doris = format!("SELECT last_value(t.v, true) {over}, last_value(t.v) {over}, last_value(t.v) {over} FROM ");
        let oracle = outside
            .replace("t.v", r#""t"."v""#)
            .replace("t.", r#""t"."#);
        for (source, expected) in [
            (DataSource::DuckDB, &inside),
            (DataSource::BigQuery, &inside),
            (DataSource::LocalFile, &inside),
            (DataSource::S3File, &inside),
            (DataSource::MinioFile, &inside),
            (DataSource::GcsFile, &inside),
            (DataSource::StarRocks, &starrocks),
            (DataSource::Snowflake, &outside),
            (DataSource::Canner, &outside),
            (DataSource::Trino, &outside),
            (DataSource::MSSQL, &outside),
            (DataSource::Doris, &doris),
            (DataSource::Pinot, &outside),
            (DataSource::Oracle, &oracle),
            (DataSource::Athena, &outside),
            (DataSource::Redshift, &outside),
            (DataSource::Databricks, &outside),
            (DataSource::Spark, &outside),
            (DataSource::Clickhouse, &outside),
            (DataSource::Datafusion, &outside),
        ] {
            let actual = transform_window_sql(source, sql).await?;
            assert!(actual.starts_with(expected), "{source} generated {actual}");
        }

        for (source, call, expected) in [
            (
                DataSource::StarRocks,
                "LEAD(v, 2)",
                "lead(t.v, 2) IGNORE NULLS",
            ),
            (
                DataSource::StarRocks,
                "LAG(v, 2)",
                "lag(t.v, 2) IGNORE NULLS",
            ),
            (
                DataSource::BigQuery,
                "FIRST_VALUE(v)",
                "first_value(t.v IGNORE NULLS)",
            ),
            (
                DataSource::BigQuery,
                "NTH_VALUE(v, 2)",
                "nth_value(t.v, 2 IGNORE NULLS)",
            ),
            (
                DataSource::Doris,
                "FIRST_VALUE(v)",
                "first_value(t.v, true)",
            ),
        ] {
            let query = format!("SELECT {call} IGNORE NULLS OVER (ORDER BY id) FROM t");
            let actual = transform_window_sql(source, &query).await?;
            assert!(
                actual.starts_with(&format!("SELECT {expected} {over} FROM ")),
                "{source} generated {actual}"
            );
        }

        for (source, call) in [
            (DataSource::BigQuery, "LEAD(v)"),
            (DataSource::BigQuery, "LAG(v)"),
            (DataSource::Doris, "LEAD(v)"),
            (DataSource::Doris, "LAG(v)"),
            (DataSource::Doris, "NTH_VALUE(v, 2)"),
        ] {
            let query = format!("SELECT {call} IGNORE NULLS OVER (ORDER BY id) FROM t");
            let err = transform_window_sql(source, &query).await.unwrap_err();
            assert!(
                matches!(&err, crate::DataFusionError::Plan(message)
                    if message.contains("IGNORE NULLS") && message.contains(&format!("{source:?}"))),
                "{source} returned {err} for {query}"
            );
            assert_eq!(
                transform_window_sql(source, &query.replace("IGNORE", "RESPECT")).await?,
                transform_window_sql(source, &query.replace(" IGNORE NULLS", "")).await?,
                "{source} should omit RESPECT NULLS for {call}"
            );
        }

        let respect = "SELECT LAST_VALUE(v) RESPECT NULLS OVER (ORDER BY id) FROM t";
        let plain = "SELECT LAST_VALUE(v) OVER (ORDER BY id) FROM t";
        for source in [DataSource::Postgres, DataSource::MySQL] {
            assert_eq!(
                transform_window_sql(source, respect).await?,
                transform_window_sql(source, plain).await?,
                "{source} should omit RESPECT NULLS"
            );
            for query in [
                "SELECT LAST_VALUE(v) IGNORE NULLS OVER (ORDER BY id) FROM t",
                "SELECT lv FROM (SELECT COALESCE(LAST_VALUE(v IGNORE NULLS) OVER (ORDER BY id), 0) AS lv FROM t) AS q",
            ] {
                let err = transform_window_sql(source, query).await.unwrap_err();
                assert!(
                    matches!(&err, crate::DataFusionError::Plan(message)
                        if message.contains("IGNORE NULLS") && message.contains(&source.to_string())),
                    "{source} returned {err} for {query}"
                );
            }
        }
        Ok(())
    }

    #[tokio::test]
    async fn test_window_function_frame() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_orderkey", "int").build())
                    .column(ColumnBuilder::new("o_custkey", "int").build())
                    .column(ColumnBuilder::new("o_orderdate", "date").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(HashMap::default());
        // assert default won't generate the window frame
        let sql = "SELECT rank() OVER (PARTITION BY o_custkey ORDER BY o_orderdate) FROM orders";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT rank() OVER (PARTITION BY orders.o_custkey ORDER BY orders.o_orderdate ASC NULLS LAST) FROM (SELECT orders.o_custkey, orders.o_orderdate FROM (SELECT __source.o_custkey AS o_custkey, __source.o_orderdate AS o_orderdate FROM orders AS __source) AS orders) AS orders"
        );

        // Explicit ROWS UNBOUNDED PRECEDING .. CURRENT ROW must survive planning.
        // Dropping it lets engines default to RANGE, which includes peer rows.
        let sql = "SELECT sum(o_orderkey) OVER (ORDER BY o_custkey ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS running_sum FROM orders";
        assert_snapshot!(
            transform_sql_with_ctx(
                &ctx,
                Arc::clone(&analyzed_mdl),
                &[],
                Arc::clone(&headers),
                sql,
            )
            .await?,
            @"SELECT sum(CAST(orders.o_orderkey AS BIGINT)) OVER (ORDER BY orders.o_custkey ASC NULLS LAST ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS running_sum FROM (SELECT orders.o_custkey, orders.o_orderkey FROM (SELECT __source.o_custkey AS o_custkey, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders) AS orders"
        );

        // assert generate window frame if given
        let sql = "SELECT count(*) OVER (PARTITION BY o_custkey ORDER BY o_orderdate ROWS BETWEEN 1 PRECEDING AND 2 FOLLOWING) as window_col FROM orders";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT count(1) OVER (PARTITION BY orders.o_custkey ORDER BY orders.o_orderdate ASC NULLS LAST ROWS BETWEEN 1 PRECEDING AND 2 FOLLOWING) AS window_col FROM (SELECT orders.o_custkey, orders.o_orderdate FROM (SELECT __source.o_custkey AS o_custkey, __source.o_orderdate AS o_orderdate FROM orders AS __source) AS orders) AS orders"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_distinct_on() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_orderkey", "int").build())
                    .column(ColumnBuilder::new("o_custkey", "int").build())
                    .column(ColumnBuilder::new("o_orderdate", "date").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(HashMap::default());
        // DISTINCT ON is planned without a Projection, so the model must still
        // expose the columns of the select list, the ON keys and the ORDER BY.
        let sql = "SELECT DISTINCT ON (o_custkey) o_custkey, o_orderkey FROM orders ORDER BY o_custkey, o_orderdate DESC";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT DISTINCT ON (orders.o_custkey) orders.o_custkey, orders.o_orderkey FROM (SELECT orders.o_custkey, orders.o_orderdate, orders.o_orderkey FROM (SELECT __source.o_custkey AS o_custkey, __source.o_orderdate AS o_orderdate, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders) AS orders ORDER BY orders.o_custkey ASC NULLS LAST, orders.o_orderdate DESC NULLS LAST"
        );

        // A column used only in ORDER BY must be exposed as well.
        let sql = "SELECT DISTINCT ON (o_custkey) o_custkey FROM orders ORDER BY o_custkey, o_orderdate DESC";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT DISTINCT ON (orders.o_custkey) orders.o_custkey FROM (SELECT orders.o_custkey, orders.o_orderdate FROM (SELECT __source.o_custkey AS o_custkey, __source.o_orderdate AS o_orderdate FROM orders AS __source) AS orders) AS orders ORDER BY orders.o_custkey ASC NULLS LAST, orders.o_orderdate DESC NULLS LAST"
        );

        // Latest row per key under an aggregate.
        let sql = "SELECT count(*) FROM (SELECT DISTINCT ON (o_custkey) o_custkey, o_orderkey FROM orders ORDER BY o_custkey, o_orderdate DESC) AS latest";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @r#"SELECT count(1) AS "count(*)" FROM (SELECT DISTINCT ON (orders.o_custkey) orders.o_custkey, orders.o_orderkey FROM (SELECT orders.o_custkey, orders.o_orderdate, orders.o_orderkey FROM (SELECT __source.o_custkey AS o_custkey, __source.o_orderdate AS o_orderdate, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders) AS orders ORDER BY orders.o_custkey ASC NULLS LAST, orders.o_orderdate DESC NULLS LAST) AS latest"#
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_window_functions_without_frame_bigquery() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_orderkey", "int").build())
                    .column(ColumnBuilder::new("o_custkey", "int").build())
                    .column(ColumnBuilder::new("o_orderdate", "date").build())
                    .build(),
            )
            .data_source(DataSource::BigQuery)
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(HashMap::default());
        let sql = "SELECT rank() OVER (PARTITION BY o_custkey ORDER BY o_orderdate) FROM orders";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT rank() OVER (PARTITION BY orders.o_custkey ORDER BY orders.o_orderdate ASC NULLS LAST) FROM (SELECT orders.o_custkey, orders.o_orderdate FROM (SELECT __source.o_custkey AS o_custkey, __source.o_orderdate AS o_orderdate FROM orders AS __source) AS orders) AS orders"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_cte_used_in_scalar_subquery() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_orderkey", "int").build())
                    .column(ColumnBuilder::new("o_custkey", "int").build())
                    .build(),
            )
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(HashMap::default());
        let sql = r#"
        with cte1 as (
            select c_custkey from customer
        ),
        cte2 as (
            select o_orderkey from orders where o_custkey in (select c_custkey from cte1)
        )
        select * from cte2
        "#;
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT cte2.o_orderkey FROM (SELECT orders.o_orderkey FROM (SELECT orders.o_custkey, orders.o_orderkey FROM (SELECT __source.o_custkey AS o_custkey, __source.o_orderkey AS o_orderkey FROM orders AS __source) AS orders) AS orders WHERE orders.o_custkey IN (SELECT cte1.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT customer.c_custkey FROM (SELECT __source.c_custkey AS c_custkey FROM customer AS __source) AS customer) AS customer) AS cte1)) AS cte2"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_ambiguous_table_name() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_name", "int").build())
                    .column(ColumnBuilder::new("C_name", "string").build())
                    .build(),
            )
            .model(
                ModelBuilder::new("Customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_name", "int").build())
                    .column(ColumnBuilder::new("C_name", "string").build())
                    .build(),
            )
            .build();

        let headers = Arc::new(HashMap::default());
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::clone(&headers),
            Mode::Unparse,
        )?);

        let sql = "select c_name, C_name from customer";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @r#"SELECT customer.c_name, customer."C_name" FROM (SELECT customer."C_name", customer.c_name FROM (SELECT __source."C_name" AS "C_name", __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer"#
        );

        let sql = "select c_name, C_name from Customer";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @r#"SELECT "Customer".c_name, "Customer"."C_name" FROM (SELECT "Customer"."C_name", "Customer".c_name FROM (SELECT __source."C_name" AS "C_name", __source.c_name AS c_name FROM customer AS __source) AS "Customer") AS "Customer""#
        );

        let sql = "select * from CUSTOMER";
        match transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::clone(&headers),
            sql,
        )
        .await
        {
            Ok(_) => {
                panic!("Expected error, but got SQL");
            }
            Err(e) => assert_snapshot!(
                e.to_string(),
                @"Error during planning: table 'wren.test.CUSTOMER' not found"
            ),
        }

        Ok(())
    }

    #[tokio::test]
    async fn test_unicode_literal() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        let manifest = ManifestBuilder::default().build();
        let properties = SessionPropertiesRef::default();
        let mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::clone(&properties),
            Mode::Unparse,
        )?);
        let sql = "select 'ZUTOMAYO', '永遠是深夜有多好'";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&mdl), &[], Arc::clone(&properties), sql).await?,
            @"SELECT 'ZUTOMAYO', '永遠是深夜有多好'"
        );

        let manifest = ManifestBuilder::default()
            .data_source(DataSource::MSSQL)
            .build();
        let properties = SessionPropertiesRef::default();
        let mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::clone(&properties),
            Mode::Unparse,
        )?);
        let sql = "select 'ZUTOMAYO', '永遠是深夜有多好'";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&mdl), &[], Arc::clone(&properties), sql).await?,
            @"SELECT 'ZUTOMAYO', '永遠是深夜有多好'"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_compatible_type() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        let manifest = ManifestBuilder::default().build();
        let properties = SessionPropertiesRef::default();
        let mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::clone(&properties),
            Mode::Unparse,
        )?);
        let sql = "select cast(1 as int64)";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&mdl), &[], Arc::clone(&properties), sql).await?,
            @"SELECT CAST(1 AS BIGINT)"
        );
        Ok(())
    }

    // bigquery and mssql will transform trim to trim, others to btrim
    #[tokio::test]
    async fn test_trim_function_bigquery_and_mssql() -> Result<()> {
        let ctx = create_wren_ctx(None, Some(&DataSource::BigQuery));
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .build(),
            )
            .data_source(DataSource::BigQuery)
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(HashMap::default());
        let sql = "SELECT trim(c_name) FROM customer";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT trim(customer.c_name) FROM (SELECT customer.c_name FROM (SELECT __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer"
        );

        let ctx = create_wren_ctx(None, Some(&DataSource::MSSQL));
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .build(),
            )
            .data_source(DataSource::MSSQL)
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);

        let headers = Arc::new(HashMap::default());
        let sql = "SELECT trim(c_name) FROM customer";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT trim(customer.c_name) FROM (SELECT customer.c_name FROM (SELECT __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer"
        );

        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .build(),
            )
            .data_source(DataSource::MSSQL)
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);

        let headers = Arc::new(HashMap::default());
        let sql = "SELECT trim(c_name) FROM customer";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT trim(customer.c_name) FROM (SELECT customer.c_name FROM (SELECT __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer"
        );

        let ctx = create_wren_ctx(None, None);
        // normal data source will be transformed to btrim
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_custkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(HashMap::default());
        let sql = "SELECT trim(c_name) FROM customer";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT btrim(customer.c_name) FROM (SELECT customer.c_name FROM (SELECT __source.c_name AS c_name FROM customer AS __source) AS customer) AS customer"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_to_char() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_date", "date").build())
                    .column(ColumnBuilder::new("c_timestamp", "timestamp").build())
                    .column(ColumnBuilder::new("c_timestamptz", "timestamptz").build())
                    .column(ColumnBuilder::new("c_int", "int").build())
                    .column(ColumnBuilder::new("c_bigint", "bigint").build())
                    .column(ColumnBuilder::new("c_float", "float").build())
                    .column(ColumnBuilder::new("c_double", "double").build())
                    .column(ColumnBuilder::new("c_decimal", "decimal").build())
                    .build(),
            )
            .data_source(DataSource::BigQuery)
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(HashMap::default());
        let sql = "SELECT to_char(c_date, '%Y-%m-%d'), to_char(c_timestamp, '%Y-%m-%d'), to_char(c_timestamptz, '%Y-%m-%d') FROM customer";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT to_char(customer.c_date, '%Y-%m-%d'), to_char(customer.c_timestamp, '%Y-%m-%d'), to_char(customer.c_timestamptz, '%Y-%m-%d') FROM (SELECT customer.c_date, customer.c_timestamp, customer.c_timestamptz FROM (SELECT __source.c_date AS c_date, __source.c_timestamp AS c_timestamp, __source.c_timestamptz AS c_timestamptz FROM customer AS __source) AS customer) AS customer"
        );

        let sql = "SELECT to_char(c_int, '999'), to_char(c_bigint, '999'), to_char(c_float, '999.99'), to_char(c_double, '999.99'), to_char(c_decimal, '999.99') FROM customer";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT to_char(customer.c_int, '999'), to_char(customer.c_bigint, '999'), to_char(customer.c_float, '999.99'), to_char(customer.c_double, '999.99'), to_char(customer.c_decimal, '999.99') FROM (SELECT customer.c_bigint, customer.c_decimal, customer.c_double, customer.c_float, customer.c_int FROM (SELECT __source.c_bigint AS c_bigint, __source.c_decimal AS c_decimal, __source.c_double AS c_double, __source.c_float AS c_float, __source.c_int AS c_int FROM customer AS __source) AS customer) AS customer"
        );

        Ok(())
    }

    /// A column declared `decimal(p, s)` is a decimal, so a calculated column can do
    /// arithmetic over it. It used to fall back to `Utf8` and fail to plan.
    #[tokio::test]
    async fn test_calculated_column_over_parameterized_decimals() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("item")
                    .table_reference("item")
                    .column(ColumnBuilder::new("id", "int").build())
                    .column(ColumnBuilder::new("price", "decimal(12, 2)").build())
                    .column(ColumnBuilder::new("freight", "numeric(12,2)").build())
                    .column(
                        ColumnBuilder::new_calculated("total", "decimal(13, 2)")
                            .expression("price + freight")
                            .build(),
                    )
                    .primary_key("id")
                    .build(),
            )
            .data_source(DataSource::DuckDB)
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(HashMap::default());
        let sql = "SELECT SUM(total) FROM item";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT sum(item.total) FROM (SELECT item.price + item.freight AS total FROM (SELECT __source.freight AS freight, __source.price AS price FROM item AS __source) AS item) AS item"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_disable_eliminate_cross_join() -> Result<()> {
        let ctx = create_wren_ctx(None, None);

        // test required property
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("customer")
                    .table_reference("customer")
                    .column(ColumnBuilder::new("c_nationkey", "int").build())
                    .column(ColumnBuilder::new("c_name", "string").build())
                    .build(),
            )
            .model(
                ModelBuilder::new("nation")
                    .table_reference("nation")
                    .column(ColumnBuilder::new("n_nationkey", "int").build())
                    .column(ColumnBuilder::new("n_name", "string").build())
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT * FROM customer, nation WHERE customer.c_nationkey = nation.n_nationkey";
        let headers = Arc::new(HashMap::default());
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], headers, sql).await?,
            @"SELECT customer.c_nationkey, customer.c_name, nation.n_nationkey, nation.n_name FROM (SELECT customer.c_name, customer.c_nationkey FROM (SELECT __source.c_name AS c_name, __source.c_nationkey AS c_nationkey FROM customer AS __source) AS customer) AS customer CROSS JOIN (SELECT nation.n_name, nation.n_nationkey FROM (SELECT __source.n_name AS n_name, __source.n_nationkey AS n_nationkey FROM nation AS __source) AS nation) AS nation WHERE customer.c_nationkey = nation.n_nationkey"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_snowflake_unnest() -> Result<()> {
        let ctx = create_wren_ctx(None, Some(&DataSource::Snowflake));
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_items", "array<string>").build())
                    .build(),
            )
            .data_source(DataSource::Snowflake)
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(HashMap::default());
        let sql = "SELECT item FROM orders o, unnest(o.o_items) as t(item)";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT t.item FROM (SELECT orders.o_items FROM (SELECT __source.o_items AS o_items FROM orders AS __source) AS orders) AS o CROSS JOIN UNNEST(o.o_items) AS t (item)"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_extract_roundtrip_mysql() -> Result<()> {
        let ctx = create_wren_ctx(None, Some(&DataSource::MySQL));
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_orderdate", "date").build())
                    .build(),
            )
            .data_source(DataSource::MySQL)
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let headers = Arc::new(HashMap::default());
        let sql = "SELECT EXTRACT(YEAR FROM o_orderdate) FROM orders";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT EXTRACT(YEAR FROM orders.o_orderdate) FROM (SELECT orders.o_orderdate FROM (SELECT __source.o_orderdate AS o_orderdate FROM orders AS __source) AS orders) AS orders"
        );

        let sql = "SELECT EXTRACT(WEEK FROM o_orderdate) FROM orders";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @"SELECT EXTRACT(WEEK FROM orders.o_orderdate) FROM (SELECT orders.o_orderdate FROM (SELECT __source.o_orderdate AS o_orderdate FROM orders AS __source) AS orders) AS orders"
        );
        Ok(())
    }

    #[tokio::test]
    async fn test_bigquery_json() -> Result<()> {
        let ctx = create_wren_ctx(None, Some(&DataSource::BigQuery));
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("json_table")
                    .table_reference("json_table")
                    .column(ColumnBuilder::new("json_col", "json").build())
                    .build(),
            )
            .data_source(DataSource::BigQuery)
            .build();
        let headers = SessionPropertiesRef::default();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT GET_PATH(json_col, '$.field') FROM json_table";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @r#"SELECT JSON_EXTRACT("json_table".json_col, '$.field') FROM (SELECT "json_table".json_col FROM (SELECT __source.json_col AS json_col FROM "json_table" AS __source) AS "json_table") AS "json_table""#
        );

        let sql = "SELECT AS_ARRAY(GET_PATH(json_col, '$.field')) FROM json_table";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::clone(&headers), sql).await?,
            @r#"SELECT JSON_EXTRACT_ARRAY("json_table".json_col, '$.field') FROM (SELECT "json_table".json_col FROM (SELECT __source.json_col AS json_col FROM "json_table" AS __source) AS "json_table") AS "json_table""#
        );
        Ok(())
    }

    /// Return a RecordBatch with made up data about customer
    fn customer() -> RecordBatch {
        let custkey: ArrayRef = Arc::new(Int64Array::from(vec![1, 2, 3]));
        let name: ArrayRef =
            Arc::new(StringArray::from_iter_values(["Gura", "Azki", "Ina"]));
        RecordBatch::try_from_iter(vec![("c_custkey", custkey), ("c_name", name)])
            .unwrap()
    }

    /// Return a RecordBatch with made up data about profile
    fn profile() -> RecordBatch {
        let custkey: ArrayRef = Arc::new(Int64Array::from(vec![1, 2, 3]));
        let phone: ArrayRef = Arc::new(StringArray::from_iter_values([
            "123456", "234567", "345678",
        ]));
        let sex: ArrayRef = Arc::new(StringArray::from_iter_values(["M", "M", "F"]));
        RecordBatch::try_from_iter(vec![
            ("p_custkey", custkey),
            ("p_phone", phone),
            ("p_sex", sex),
        ])
        .unwrap()
    }

    /// Return a RecordBatch with made up data about orders
    fn orders() -> RecordBatch {
        let orderkey: ArrayRef = Arc::new(Int64Array::from(vec![1, 2, 3]));
        let custkey: ArrayRef = Arc::new(Int64Array::from(vec![1, 2, 3]));
        let totalprice: ArrayRef = Arc::new(Int64Array::from(vec![100, 200, 300]));
        RecordBatch::try_from_iter(vec![
            ("o_orderkey", orderkey),
            ("o_custkey", custkey),
            ("o_totalprice", totalprice),
        ])
        .unwrap()
    }

    fn artist() -> RecordBatch {
        let name: ArrayRef =
            Arc::new(StringArray::from_iter_values(["Ina", "Azki", "Kaela"]));
        let group: ArrayRef = Arc::new(StringArray::from_iter_values(["EN", "JP", "ID"]));
        let subscribe: ArrayRef = Arc::new(Int64Array::from(vec![100, 200, 300]));
        let debut_time: ArrayRef =
            Arc::new(TimestampNanosecondArray::from(vec![1, 2, 3]));
        RecordBatch::try_from_iter(vec![
            ("名字", name),
            ("組別", group),
            ("訂閱數", subscribe),
            ("出道時間", debut_time),
        ])
        .unwrap()
    }

    fn nested_finding() -> RecordBatch {
        let id: ArrayRef =
            Arc::new(StringArray::from_iter_values(["f1", "f2", "f3", "f4"]));
        let project_id: ArrayRef = Arc::new(StringArray::from(vec![
            Some("p1"),
            Some("p1"),
            Some("p2"),
            None,
        ]));
        RecordBatch::try_from_iter(vec![("id", id), ("project_id", project_id)]).unwrap()
    }

    fn nested_project() -> RecordBatch {
        let id: ArrayRef = Arc::new(StringArray::from_iter_values(["p1", "p2", "p3"]));
        let name: ArrayRef = Arc::new(StringArray::from_iter_values([
            "Project One",
            "Project Two",
            "Project Three",
        ]));
        let client_id: ArrayRef =
            Arc::new(StringArray::from(vec![Some("c1"), None, Some("c1")]));
        RecordBatch::try_from_iter(vec![
            ("id", id),
            ("name", name),
            ("client_id", client_id),
        ])
        .unwrap()
    }

    fn nested_client() -> RecordBatch {
        let id: ArrayRef = Arc::new(StringArray::from_iter_values(["c1", "c2"]));
        let name: ArrayRef =
            Arc::new(StringArray::from_iter_values(["Client One", "Client Two"]));
        RecordBatch::try_from_iter(vec![("id", id), ("name", name)]).unwrap()
    }

    fn timestamp_table() -> RecordBatch {
        let timestamp: ArrayRef = Arc::new(TimestampNanosecondArray::from(vec![1, 2, 3]));
        let timestamptz: ArrayRef =
            Arc::new(TimestampNanosecondArray::from(vec![1, 2, 3]).with_timezone("UTC"));
        RecordBatch::try_from_iter(vec![
            ("timestamp_col", timestamp),
            ("timestamptz_col", timestamptz),
        ])
        .unwrap()
    }

    fn batches_to_string(batches: &[RecordBatch]) -> String {
        let actual = pretty_format_batches_with_options(batches, &DEFAULT_FORMAT_OPTIONS)
            .unwrap()
            .to_string();

        actual.trim().to_string()
    }

    fn build_headers(
        field: &[(String, Option<String>)],
    ) -> HashMap<String, Option<String>> {
        let mut headers = HashMap::new();
        for (key, value) in field {
            headers.insert(key.to_lowercase(), value.clone());
        }
        headers
    }

    #[tokio::test]
    async fn test_analyze_with_url_tables_rejects_non_file_datasource() {
        let manifest = ManifestBuilder::new()
            .data_source(DataSource::BigQuery)
            .model(
                ModelBuilder::new("test")
                    .table_reference(r#""file:///tmp/test.parquet""#)
                    .column(ColumnBuilder::new("id", "int").build())
                    .build(),
            )
            .build();

        let ctx = datafusion::prelude::SessionContext::new();
        let result = AnalyzedWrenMDL::analyze_with_url_tables(manifest, &ctx).await;
        match result {
            Err(e) => assert!(
                e.to_string().contains("Only file-based data source"),
                "unexpected error: {e}"
            ),
            Ok(_) => panic!("expected error for non-file data source"),
        }
    }

    #[tokio::test]
    async fn test_analyze_with_url_tables_allows_no_datasource() {
        use datafusion::arrow::array::Int32Array;
        use datafusion::arrow::datatypes::{DataType, Schema};
        use datafusion::parquet::arrow::ArrowWriter;

        // Write a small Parquet file to a temp path
        let dir = std::env::temp_dir().join("wren_test_url_tables_no_ds");
        let _ = std::fs::create_dir_all(&dir);
        let parquet_path = dir.join("data.parquet");

        let schema =
            Arc::new(Schema::new(vec![datafusion::arrow::datatypes::Field::new(
                "id",
                DataType::Int32,
                false,
            )]));
        let batch = RecordBatch::try_new(
            schema.clone(),
            vec![Arc::new(Int32Array::from(vec![1, 2, 3])) as ArrayRef],
        )
        .unwrap();
        let file = std::fs::File::create(&parquet_path).unwrap();
        let mut writer = ArrowWriter::try_new(file, schema, None).unwrap();
        writer.write(&batch).unwrap();
        writer.close().unwrap();

        // Manifest with NO data_source set — should be allowed
        let url = format!("\"{}\"", parquet_path.display());
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("test")
                    .table_reference(&url)
                    .column(ColumnBuilder::new("id", "int").build())
                    .build(),
            )
            .build();

        let ctx = datafusion::prelude::SessionContext::new();
        let result = AnalyzedWrenMDL::analyze_with_url_tables(manifest, &ctx).await;
        assert!(result.is_ok(), "expected Ok, got: {:?}", result.err());
        let analyzed = result.unwrap();
        assert!(analyzed.wren_mdl().get_model("test").is_some());

        // Cleanup
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_analyze_with_url_tables_local_file_datasource() {
        use datafusion::arrow::array::Int32Array;
        use datafusion::arrow::datatypes::{DataType, Schema};
        use datafusion::parquet::arrow::ArrowWriter;

        let dir = std::env::temp_dir().join("wren_test_url_tables_local");
        let _ = std::fs::create_dir_all(&dir);
        let parquet_path = dir.join("orders.parquet");

        let schema = Arc::new(Schema::new(vec![
            datafusion::arrow::datatypes::Field::new("order_id", DataType::Int32, false),
            datafusion::arrow::datatypes::Field::new("amount", DataType::Int32, false),
        ]));
        let batch = RecordBatch::try_new(
            schema.clone(),
            vec![
                Arc::new(Int32Array::from(vec![1, 2])) as ArrayRef,
                Arc::new(Int32Array::from(vec![100, 200])) as ArrayRef,
            ],
        )
        .unwrap();
        let file = std::fs::File::create(&parquet_path).unwrap();
        let mut writer = ArrowWriter::try_new(file, schema, None).unwrap();
        writer.write(&batch).unwrap();
        writer.close().unwrap();

        let url = format!("\"{}\"", parquet_path.display());
        let manifest = ManifestBuilder::new()
            .data_source(DataSource::LocalFile)
            .model(
                ModelBuilder::new("orders")
                    .table_reference(&url)
                    .column(ColumnBuilder::new("order_id", "int").build())
                    .column(ColumnBuilder::new("amount", "int").build())
                    .build(),
            )
            .build();

        let ctx = datafusion::prelude::SessionContext::new();
        let analyzed = AnalyzedWrenMDL::analyze_with_url_tables(manifest, &ctx)
            .await
            .expect("analyze_with_url_tables should succeed for LocalFile");

        // Verify the model exists and the table is registered
        assert!(analyzed.wren_mdl().get_model("orders").is_some());
        assert!(
            analyzed.wren_mdl().register_tables.contains_key(&url),
            "table should be registered with its quoted table_reference"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_ref_sql_model() -> Result<()> {
        let mdl_json = r#"
        {
            "catalog": "wren",
            "schema": "test",
            "models": [
                {
                    "name": "revenue_summary",
                    "refSql": "SELECT region, SUM(amount) AS total FROM raw_sales GROUP BY region",
                    "columns": [
                        {
                            "name": "region",
                            "type": "string"
                        },
                        {
                            "name": "total",
                            "type": "int"
                        }
                    ]
                }
            ]
        }
        "#;
        let manifest: Manifest = serde_json::from_str(mdl_json).unwrap();
        let ctx = create_wren_ctx(None, None);
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);

        // Simple SELECT on refSql model
        let sql = r#"SELECT region, total FROM revenue_summary"#;
        let result = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        // The refSql should appear as a subquery in the output
        assert!(
            result.contains(
                "SELECT region, SUM(amount) AS total FROM raw_sales GROUP BY region"
            ),
            "Expected refSql subquery in output, got: {result}"
        );

        // SELECT with WHERE filter on refSql model
        let sql = r#"SELECT region FROM revenue_summary WHERE total > 100"#;
        let result = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert!(
            result.contains(
                "SELECT region, SUM(amount) AS total FROM raw_sales GROUP BY region"
            ),
            "Expected refSql subquery in filtered output, got: {result}"
        );
        assert!(
            result.contains("total > 100"),
            "Expected WHERE filter in output, got: {result}"
        );

        Ok(())
    }

    #[tokio::test]
    async fn test_ref_sql_model_with_table_ref_model() -> Result<()> {
        let mdl_json = r#"
        {
            "catalog": "wren",
            "schema": "test",
            "models": [
                {
                    "name": "orders",
                    "tableReference": {
                        "table": "orders"
                    },
                    "columns": [
                        {
                            "name": "o_orderkey",
                            "type": "int"
                        },
                        {
                            "name": "o_totalprice",
                            "type": "float"
                        }
                    ]
                },
                {
                    "name": "order_summary",
                    "refSql": "SELECT o_orderkey, SUM(o_totalprice) AS total FROM orders GROUP BY o_orderkey",
                    "columns": [
                        {
                            "name": "o_orderkey",
                            "type": "int"
                        },
                        {
                            "name": "total",
                            "type": "float"
                        }
                    ]
                }
            ]
        }
        "#;
        let manifest: Manifest = serde_json::from_str(mdl_json).unwrap();
        let ctx = create_wren_ctx(None, None);
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);

        // Query the refSql model — coexistence with table_reference model
        let sql = r#"SELECT o_orderkey, total FROM order_summary"#;
        let result = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert!(
            result.contains("SELECT o_orderkey, SUM(o_totalprice) AS total FROM orders GROUP BY o_orderkey"),
            "Expected refSql subquery in output, got: {result}"
        );

        // Query the table_reference model — should still work normally
        let sql = r#"SELECT o_orderkey FROM orders"#;
        let result = transform_sql_with_ctx(
            &ctx,
            Arc::clone(&analyzed_mdl),
            &[],
            Arc::new(HashMap::new()),
            sql,
        )
        .await?;
        assert!(
            !result.contains("refSql"),
            "Table reference model output should not contain refSql, got: {result}"
        );

        Ok(())
    }

    /// Verify that a relationship `condition` containing a conjunction of equalities
    /// (composite-key join) propagates ALL equality predicates into the generated SQL,
    /// instead of silently dropping any beyond the first pair.
    #[tokio::test]
    async fn test_composite_key_relationship() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("part")
                    .table_reference("part")
                    .column(ColumnBuilder::new("p_partkey", "int").build())
                    .column(ColumnBuilder::new("p_suppkey", "int").build())
                    .column(ColumnBuilder::new("p_brand", "string").build())
                    .primary_key("p_partkey")
                    .build(),
            )
            .model(
                ModelBuilder::new("partsupp")
                    .table_reference("partsupp")
                    .column(ColumnBuilder::new("ps_partkey", "int").build())
                    .column(ColumnBuilder::new("ps_suppkey", "int").build())
                    .column(ColumnBuilder::new("ps_availqty", "int").build())
                    .column(
                        ColumnBuilder::new_relationship("part", "part", "partsupp_part")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("part_brand", "string")
                            .expression("part.p_brand")
                            .build(),
                    )
                    .primary_key("ps_partkey")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("partsupp_part")
                    .model("partsupp")
                    .model("part")
                    .join_type(JoinType::ManyToOne)
                    .condition(
                        "partsupp.ps_partkey = part.p_partkey AND \
                         partsupp.ps_suppkey = part.p_suppkey",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT part_brand FROM partsupp";
        // The ON clause must carry BOTH equality predicates joined by AND —
        // the second pair (ps_suppkey/p_suppkey) was silently dropped before
        // composite-key support landed.
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::new(HashMap::default()), sql).await?,
            @r#"SELECT partsupp.part_brand FROM (SELECT __relation__1.p_brand AS part_brand FROM (SELECT "part".p_brand AS p_brand, "part".p_partkey AS p_partkey, "part".p_suppkey AS p_suppkey, partsupp.ps_partkey AS ps_partkey, partsupp.ps_suppkey AS ps_suppkey FROM (SELECT "part".p_brand, "part".p_partkey, "part".p_suppkey FROM (SELECT "part".p_brand, "part".p_partkey, "part".p_suppkey FROM (SELECT __source.p_brand AS p_brand, __source.p_partkey AS p_partkey, __source.p_suppkey AS p_suppkey FROM "part" AS __source) AS "part") AS "part") AS "part" RIGHT OUTER JOIN (SELECT __source.ps_partkey AS ps_partkey, __source.ps_suppkey AS ps_suppkey FROM partsupp AS __source) AS partsupp ON "part".p_partkey = partsupp.ps_partkey AND "part".p_suppkey = partsupp.ps_suppkey) AS __relation__1) AS partsupp"#
        );
        Ok(())
    }

    /// Verify that a TO_MANY calculation on a model with a *composite* primary key
    /// joins the calculation back on EVERY primary key column (`pk1 = pk1 AND
    /// pk2 = pk2`), exercising the primary-key consumption sites in `plan.rs`.
    #[tokio::test]
    async fn test_composite_key_calculation() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("part")
                    .table_reference("part")
                    .column(ColumnBuilder::new("p_partkey", "int").build())
                    .column(ColumnBuilder::new("p_suppkey", "int").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "partsupp",
                            "partsupp",
                            "part_partsupp",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("total_availqty", "int")
                            .expression("sum(partsupp.ps_availqty)")
                            .build(),
                    )
                    .primary_keys(&["p_partkey", "p_suppkey"])
                    .build(),
            )
            .model(
                ModelBuilder::new("partsupp")
                    .table_reference("partsupp")
                    .column(ColumnBuilder::new("ps_partkey", "int").build())
                    .column(ColumnBuilder::new("ps_suppkey", "int").build())
                    .column(ColumnBuilder::new("ps_availqty", "int").build())
                    .primary_keys(&["ps_partkey", "ps_suppkey"])
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("part_partsupp")
                    .model("part")
                    .model("partsupp")
                    .join_type(JoinType::OneToMany)
                    .condition(
                        "part.p_partkey = partsupp.ps_partkey AND \
                         part.p_suppkey = partsupp.ps_suppkey",
                    )
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT total_availqty FROM part";
        // The calculation must be joined back to `part` on BOTH primary key
        // columns: `... ON totalavailqty.p_partkey = part.p_partkey AND
        // totalavailqty.p_suppkey = part.p_suppkey`.
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::new(HashMap::default()), sql).await?,
            @r#"SELECT "part".total_availqty FROM (SELECT __relation__1.total_availqty AS total_availqty FROM (SELECT "part".p_partkey AS __column__1, "part".p_suppkey AS __column__2, total_availqty.p_partkey AS __column__3, total_availqty.p_suppkey AS __column__4, total_availqty.total_availqty AS total_availqty FROM (SELECT __relation__1.p_partkey AS p_partkey, __relation__1.p_suppkey AS p_suppkey, sum(CAST(__relation__1.ps_availqty AS BIGINT)) AS total_availqty FROM (SELECT "part".p_partkey AS p_partkey, "part".p_suppkey AS p_suppkey, partsupp.ps_availqty AS ps_availqty, partsupp.ps_partkey AS ps_partkey, partsupp.ps_suppkey AS ps_suppkey FROM (SELECT partsupp.ps_availqty, partsupp.ps_partkey, partsupp.ps_suppkey FROM (SELECT partsupp.ps_availqty, partsupp.ps_partkey, partsupp.ps_suppkey FROM (SELECT __source.ps_availqty AS ps_availqty, __source.ps_partkey AS ps_partkey, __source.ps_suppkey AS ps_suppkey FROM partsupp AS __source) AS partsupp) AS partsupp) AS partsupp RIGHT OUTER JOIN (SELECT __source.p_partkey AS p_partkey, __source.p_suppkey AS p_suppkey FROM "part" AS __source) AS "part" ON partsupp.ps_partkey = "part".p_partkey AND partsupp.ps_suppkey = "part".p_suppkey) AS __relation__1 GROUP BY __relation__1.p_partkey, __relation__1.p_suppkey) AS total_availqty RIGHT OUTER JOIN (SELECT __source.p_partkey AS p_partkey, __source.p_suppkey AS p_suppkey FROM "part" AS __source) AS "part" ON total_availqty.p_partkey = "part".p_partkey AND total_availqty.p_suppkey = "part".p_suppkey) AS __relation__1) AS "part""#
        );
        Ok(())
    }

    /// Verify that a TO_MANY calculation on a model with a composite primary key
    /// still groups by and joins back on EVERY primary key column when the
    /// relationship condition only covers part of the key.
    #[tokio::test]
    async fn test_composite_key_calculation_partial_relationship_key() -> Result<()> {
        let ctx = create_wren_ctx(None, None);
        let manifest = ManifestBuilder::new()
            .catalog("wren")
            .schema("test")
            .model(
                ModelBuilder::new("part")
                    .table_reference("part")
                    .column(ColumnBuilder::new("p_partkey", "int").build())
                    .column(ColumnBuilder::new("p_suppkey", "int").build())
                    .column(
                        ColumnBuilder::new_relationship(
                            "partsupp",
                            "partsupp",
                            "part_partsupp",
                        )
                        .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("total_availqty", "int")
                            .expression("sum(partsupp.ps_availqty)")
                            .build(),
                    )
                    .primary_keys(&["p_partkey", "p_suppkey"])
                    .build(),
            )
            .model(
                ModelBuilder::new("partsupp")
                    .table_reference("partsupp")
                    .column(ColumnBuilder::new("ps_partkey", "int").build())
                    .column(ColumnBuilder::new("ps_suppkey", "int").build())
                    .column(ColumnBuilder::new("ps_availqty", "int").build())
                    .primary_keys(&["ps_partkey", "ps_suppkey"])
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("part_partsupp")
                    .model("part")
                    .model("partsupp")
                    .join_type(JoinType::OneToMany)
                    .condition("part.p_partkey = partsupp.ps_partkey")
                    .build(),
            )
            .build();
        let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        )?);
        let sql = "SELECT total_availqty FROM part";
        assert_snapshot!(
            transform_sql_with_ctx(&ctx, Arc::clone(&analyzed_mdl), &[], Arc::new(HashMap::default()), sql).await?,
            @r#"SELECT "part".total_availqty FROM (SELECT __relation__1.total_availqty AS total_availqty FROM (SELECT "part".p_partkey AS __column__1, "part".p_suppkey AS __column__2, total_availqty.p_partkey AS __column__3, total_availqty.p_suppkey AS __column__4, total_availqty.total_availqty AS total_availqty FROM (SELECT __relation__1.p_partkey AS p_partkey, __relation__1.p_suppkey AS p_suppkey, sum(CAST(__relation__1.ps_availqty AS BIGINT)) AS total_availqty FROM (SELECT "part".p_partkey AS p_partkey, "part".p_suppkey AS p_suppkey, partsupp.ps_availqty AS ps_availqty, partsupp.ps_partkey AS ps_partkey FROM (SELECT partsupp.ps_availqty, partsupp.ps_partkey FROM (SELECT partsupp.ps_availqty, partsupp.ps_partkey FROM (SELECT __source.ps_availqty AS ps_availqty, __source.ps_partkey AS ps_partkey FROM partsupp AS __source) AS partsupp) AS partsupp) AS partsupp RIGHT OUTER JOIN (SELECT __source.p_partkey AS p_partkey, __source.p_suppkey AS p_suppkey FROM "part" AS __source) AS "part" ON partsupp.ps_partkey = "part".p_partkey) AS __relation__1 GROUP BY __relation__1.p_partkey, __relation__1.p_suppkey) AS total_availqty RIGHT OUTER JOIN (SELECT __source.p_partkey AS p_partkey, __source.p_suppkey AS p_suppkey FROM "part" AS __source) AS "part" ON total_availqty.p_partkey = "part".p_partkey AND total_availqty.p_suppkey = "part".p_suppkey) AS __relation__1) AS "part""#
        );
        Ok(())
    }

    /// Contract tests for `apply_wren_on_ctx`'s catalog isolation: each call
    /// builds its catalog on a private catalog-list snapshot, so the base
    /// context and any other concurrent call against the same base context
    /// are unaffected by it.
    mod catalog_race {
        use super::*;
        use crate::mdl::builder::ViewBuilder;
        use datafusion::catalog::memory::MemoryCatalogProvider;
        use datafusion::catalog::CatalogProvider;
        use datafusion::catalog::SchemaProvider;
        use datafusion::common::TableReference;
        use std::sync::Barrier;
        use std::thread;

        fn single_model_manifest(catalog: &str, marker_column: &str) -> Manifest {
            ManifestBuilder::new()
                .catalog(catalog)
                .schema("test")
                .model(
                    ModelBuilder::new("m")
                        .table_reference("m")
                        .column(ColumnBuilder::new(marker_column, "int").build())
                        .build(),
                )
                .build()
        }

        /// Same as [`single_model_manifest`] but also registers a view `v`
        /// selecting the marker column from `m`, exercising the async
        /// `create_logical_plan` path that `register_table_with_mdl` awaits
        /// when registering views.
        fn single_model_with_view_manifest(
            catalog: &str,
            marker_column: &str,
        ) -> Manifest {
            ManifestBuilder::new()
                .catalog(catalog)
                .schema("test")
                .model(
                    ModelBuilder::new("m")
                        .table_reference("m")
                        .column(ColumnBuilder::new(marker_column, "int").build())
                        .build(),
                )
                .view(
                    ViewBuilder::new("v")
                        .statement(&format!(
                            "select {marker_column} from {catalog}.test.m"
                        ))
                        .build(),
                )
                .build()
        }

        /// `apply_wren_on_ctx` leaves the base context's sentinel catalog
        /// unchanged, while the returned derived context contains the model
        /// and view built from the current MDL.
        #[tokio::test]
        async fn apply_does_not_mutate_base_ctx_catalog_list() -> Result<()> {
            let catalog_name = "wren_race_sentinel";
            let manifest = single_model_with_view_manifest(catalog_name, "marker_col");
            let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
                manifest,
                Arc::new(HashMap::default()),
                Mode::Unparse,
            )?);

            let base_ctx = create_wren_ctx(None, None);
            let sentinel: Arc<dyn CatalogProvider> =
                Arc::new(MemoryCatalogProvider::new());
            base_ctx.register_catalog(catalog_name, Arc::clone(&sentinel));

            let derived_ctx = apply_wren_on_ctx(
                &base_ctx,
                Arc::clone(&analyzed_mdl),
                Arc::new(HashMap::default()),
                Mode::Unparse,
            )
            .await?;

            // (1) the base ctx's catalog list still holds the *sentinel*
            // catalog, unchanged in identity/contents — apply must not
            // mutate the shared list.
            let after = base_ctx
                .catalog(catalog_name)
                .expect("sentinel catalog vanished from base ctx");
            assert!(
                Arc::ptr_eq(&sentinel, &after),
                "apply_wren_on_ctx replaced/mutated the base ctx's catalog \
                 for {catalog_name} instead of leaving it untouched"
            );
            assert!(
                sentinel.schema_names().is_empty(),
                "sentinel catalog should remain empty on the base ctx"
            );

            // (2) the derived ctx contains the MDL's model.
            let df = derived_ctx
                .table(TableReference::full(catalog_name, "test", "m"))
                .await?;
            assert!(df.schema().has_column_with_unqualified_name("marker_col"));

            // (3) the derived ctx's view also resolves — view registration
            // awaits `create_logical_plan`, a longer construction window
            // than the model loop above.
            let view_df = derived_ctx
                .table(TableReference::full(catalog_name, "test", "v"))
                .await?;
            assert!(view_df
                .schema()
                .has_column_with_unqualified_name("marker_col"));

            Ok(())
        }

        /// Concurrent calls sharing one base context and catalog key each
        /// observe the marker belonging to their own derived context.
        ///
        /// `N_THREADS` OS threads, each driving its own current-thread tokio
        /// runtime, call `apply_wren_on_ctx` against one shared base context
        /// using the same catalog/schema/model/view name; only the marker
        /// column differs per (thread, iteration) — sharing one name forces
        /// every thread's call to register/replace the same top-level catalog
        /// entry, exercising concurrent replacement of one catalog key.
        /// A `Barrier` synchronizes thread start outside any `.await` point,
        /// never blended with async awaits.
        #[test]
        fn apply_is_isolated_under_concurrent_same_context_calls() -> Result<()> {
            const N_THREADS: usize = 8;
            const ITERATIONS: usize = 200;
            const SHARED_CATALOG: &str = "wren_stress_shared";

            let base_ctx = Arc::new(create_wren_ctx(None, None));
            let barrier = Arc::new(Barrier::new(N_THREADS));

            let handles: Vec<_> = (0..N_THREADS)
                .map(|tid| {
                    let base_ctx = Arc::clone(&base_ctx);
                    let barrier = Arc::clone(&barrier);
                    thread::Builder::new()
                        .stack_size(8 * 1024 * 1024)
                        .spawn(move || -> Result<()> {
                            let rt = tokio::runtime::Builder::new_current_thread()
                                .enable_all()
                                .build()
                                .unwrap();
                            barrier.wait();
                            rt.block_on(async move {
                                for iter in 0..ITERATIONS {
                                    let marker_column = format!("marker_{tid}_{iter}");
                                    let manifest = single_model_with_view_manifest(
                                        SHARED_CATALOG,
                                        &marker_column,
                                    );
                                    let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
                                        manifest,
                                        Arc::new(HashMap::default()),
                                        Mode::Unparse,
                                    )?);
                                    let derived_ctx = apply_wren_on_ctx(
                                        &base_ctx,
                                        Arc::clone(&analyzed_mdl),
                                        Arc::new(HashMap::default()),
                                        Mode::Unparse,
                                    )
                                    .await?;
                                    let df = derived_ctx
                                        .table(TableReference::full(
                                            SHARED_CATALOG,
                                            "test",
                                            "m",
                                        ))
                                        .await?;
                                    assert!(
                                        df.schema()
                                            .has_column_with_unqualified_name(&marker_column),
                                        "thread {tid} iter {iter} did not see its own \
                                         marker column on the shared catalog/schema/model \
                                         name — cross-thread catalog contamination"
                                    );
                                    let view_df = derived_ctx
                                        .table(TableReference::full(
                                            SHARED_CATALOG,
                                            "test",
                                            "v",
                                        ))
                                        .await?;
                                    assert!(
                                        view_df
                                            .schema()
                                            .has_column_with_unqualified_name(&marker_column),
                                        "thread {tid} iter {iter} did not see its own \
                                         marker column via the shared view — cross-thread \
                                         catalog contamination"
                                    );
                                }
                                Ok(())
                            })
                        })
                        .expect("failed to spawn stress thread")
                })
                .collect();

            for handle in handles {
                handle.join().expect("stress thread panicked")?;
            }
            Ok(())
        }

        /// Two-layer contract test — Layer 1: top-level catalog-list
        /// membership and replacement are fixed at apply time. Replacing an
        /// existing catalog or registering a new catalog on the base ctx must
        /// not change the already-derived ctx's private snapshot.
        #[tokio::test]
        async fn top_level_catalog_snapshot_isolated_from_later_base_changes(
        ) -> Result<()> {
            let manifest = single_model_manifest("wren_layer1", "marker_col");
            let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
                manifest,
                Arc::new(HashMap::default()),
                Mode::Unparse,
            )?);
            let base_ctx = create_wren_ctx(None, None);
            let existing_catalog_name = "existing_before_apply";
            let original_catalog: Arc<dyn CatalogProvider> =
                Arc::new(MemoryCatalogProvider::new());
            base_ctx
                .register_catalog(existing_catalog_name, Arc::clone(&original_catalog));

            let derived_ctx = apply_wren_on_ctx(
                &base_ctx,
                Arc::clone(&analyzed_mdl),
                Arc::new(HashMap::default()),
                Mode::Unparse,
            )
            .await?;

            let replacement_catalog: Arc<dyn CatalogProvider> =
                Arc::new(MemoryCatalogProvider::new());
            base_ctx.register_catalog(
                existing_catalog_name,
                Arc::clone(&replacement_catalog),
            );

            let base_catalog = base_ctx
                .catalog(existing_catalog_name)
                .expect("replacement catalog missing from base ctx");
            let derived_catalog = derived_ctx
                .catalog(existing_catalog_name)
                .expect("snapshot catalog missing from derived ctx");
            assert!(
                Arc::ptr_eq(&base_catalog, &replacement_catalog),
                "the base ctx must expose the replacement catalog"
            );
            assert!(
                Arc::ptr_eq(&derived_catalog, &original_catalog),
                "the derived ctx must retain the catalog captured at apply time"
            );

            // A catalog registered on the base ctx after apply is a
            // top-level addition that postdates the private-list snapshot.
            base_ctx.register_catalog(
                "new_after_apply",
                Arc::new(MemoryCatalogProvider::new()),
            );

            assert!(base_ctx.catalog("new_after_apply").is_some());
            assert!(
                derived_ctx.catalog("new_after_apply").is_none(),
                "a top-level catalog registered on the base ctx after apply \
                 must not leak into the already-derived ctx's private list"
            );

            Ok(())
        }

        /// Two-layer contract test — Layer 2: internals of a catalog that
        /// already existed at apply time are live-shared. Registering a new
        /// table into an *existing* physical catalog/schema after apply
        /// *is* visible from the derived ctx, because `clone_catalog_list`
        /// Arc-clones the provider whose inner DashMap is shared.
        #[tokio::test]
        async fn table_added_to_pre_existing_catalog_after_apply_is_visible_from_derived_ctx(
        ) -> Result<()> {
            use datafusion::arrow::datatypes::{DataType, Field, Schema};
            use datafusion::catalog::MemorySchemaProvider;
            use datafusion::datasource::empty::EmptyTable;

            let existing_catalog_name = "existing_at_apply";
            let existing_schema_name = "s";

            let base_ctx = create_wren_ctx(None, None);
            let existing_catalog = Arc::new(MemoryCatalogProvider::new());
            let existing_schema = Arc::new(MemorySchemaProvider::new());
            existing_catalog.register_schema(
                existing_schema_name,
                Arc::clone(&existing_schema)
                    as Arc<dyn datafusion::catalog::SchemaProvider>,
            )?;
            base_ctx.register_catalog(existing_catalog_name, existing_catalog);

            let manifest = single_model_manifest("wren_layer2", "marker_col");
            let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
                manifest,
                Arc::new(HashMap::default()),
                Mode::Unparse,
            )?);
            let derived_ctx = apply_wren_on_ctx(
                &base_ctx,
                Arc::clone(&analyzed_mdl),
                Arc::new(HashMap::default()),
                Mode::Unparse,
            )
            .await?;

            // Mutate the pre-existing schema's DashMap *after* apply.
            let post_apply_table = Arc::new(EmptyTable::new(Arc::new(Schema::new(
                vec![Field::new("c1", DataType::Int32, true)],
            ))));
            existing_schema.register_table("t2".to_string(), post_apply_table)?;

            let derived_schema = derived_ctx
                .catalog(existing_catalog_name)
                .expect("pre-existing catalog missing from derived ctx")
                .schema(existing_schema_name)
                .expect("pre-existing schema missing from derived ctx");
            assert!(
                derived_schema.table_names().contains(&"t2".to_string()),
                "a table registered into a catalog that existed at apply \
                 time must be visible from the derived ctx (live-shared \
                 provider internals)"
            );

            Ok(())
        }
    }

    /// A derived context keeps one `ModelAnalyzeRule` instance for its whole
    /// lifetime, so concurrent `optimize()` calls share it — the RLAC
    /// cycle-detection stack must therefore be per-invocation state.
    ///
    /// This stress test widens the race window but remains probabilistic;
    /// a passing run does not prove the absence of shared invocation state.
    mod analyzer_concurrency {
        use super::*;
        use datafusion::common::plan_err;
        use std::sync::Barrier;
        use std::thread;

        /// Acyclic chain: `customer`'s RLAC subquery selects from `allowed`,
        /// so planning holds the cycle stack across the nested analysis — a
        /// wide enough window for concurrent invocations to collide.
        fn rlac_chain_manifest() -> Manifest {
            ManifestBuilder::new()
                .catalog("wren")
                .schema("test")
                .model(
                    ModelBuilder::new("customer")
                        .table_reference("customer_remote")
                        .column(ColumnBuilder::new("c_custkey", "int").build())
                        .add_row_level_access_control(
                            "by_allowed",
                            vec![SessionProperty::new_required("session_user")],
                            "c_custkey IN (SELECT allowed_id FROM allowed WHERE allowed_user = @session_user)",
                        )
                        .build(),
                )
                .model(
                    ModelBuilder::new("allowed")
                        .table_reference("allowed_remote")
                        .column(ColumnBuilder::new("allowed_id", "int").build())
                        .column(ColumnBuilder::new("allowed_user", "string").build())
                        .build(),
                )
                .build()
        }

        /// Valid (acyclic) queries planned concurrently on one shared
        /// derived context must never report a spurious RLAC cycle.
        ///
        /// Derive once and share — mirrors wren-core-py's long-lived
        /// exec_ctx. Drive plans through `SessionState::optimize`: the
        /// Analyzer only runs there, and `transform_sql_with_ctx` builds
        /// fresh rule instances per call — either shortcut would make the
        /// race unobservable.
        #[test]
        fn concurrent_valid_rlac_queries_never_report_spurious_cycle() -> Result<()> {
            const N_THREADS: usize = 8;
            const ITERATIONS: usize = 50;
            const SQL: &str = "SELECT c_custkey FROM wren.test.customer";

            let base_ctx = create_wren_ctx(None, None);
            let analyzed_mdl = Arc::new(AnalyzedWrenMDL::analyze(
                rlac_chain_manifest(),
                Arc::new(HashMap::default()),
                Mode::LocalRuntime,
            )?);
            let headers = Arc::new(build_headers(&[(
                "session_user".to_string(),
                Some("'alice'".to_string()),
            )]));

            let setup_rt = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap();
            let derived_ctx = Arc::new(setup_rt.block_on(apply_wren_on_ctx(
                &base_ctx,
                Arc::clone(&analyzed_mdl),
                headers,
                Mode::LocalRuntime,
            ))?);

            // Serial sanity check: the fixture must plan cleanly without
            // concurrency, so any failure below is attributable to it.
            setup_rt.block_on(async {
                let state = derived_ctx.state();
                let plan = state.create_logical_plan(SQL).await?;
                state.optimize(&plan).map(|_| ())
            })?;

            let barrier = Arc::new(Barrier::new(N_THREADS));
            let handles: Vec<_> = (0..N_THREADS)
                .map(|tid| {
                    let ctx = Arc::clone(&derived_ctx);
                    let barrier = Arc::clone(&barrier);
                    thread::Builder::new()
                        // 8 MiB matches CI's RUST_MIN_STACK and this file's
                        // convention for plan-analysis tests (see
                        // test_multiple_relationship_calculated_columns):
                        // stack-heavy debug planning can exceed Rust's
                        // platform-dependent thread default and obscure the
                        // concurrency check.
                        .stack_size(8 * 1024 * 1024)
                        .spawn(move || -> Result<()> {
                            let rt = tokio::runtime::Builder::new_current_thread()
                                .enable_all()
                                .build()
                                .unwrap();
                            barrier.wait();
                            rt.block_on(async move {
                                for iter in 0..ITERATIONS {
                                    let state = ctx.state();
                                    let plan = state.create_logical_plan(SQL).await?;
                                    // Propagate optimizer failures through
                                    // the thread's `Result`: a panic reaches
                                    // `join()` as `Box<dyn Any>` and loses
                                    // this diagnostic context.
                                    if let Err(e) = state.optimize(&plan) {
                                        return plan_err!(
                                            "thread {tid} iter {iter}: valid \
                                             acyclic RLAC query failed under \
                                             same-context concurrency: {e}"
                                        );
                                    }
                                }
                                Ok(())
                            })
                        })
                        .expect("failed to spawn analyzer stress thread")
                })
                .collect();

            for handle in handles {
                handle.join().expect("analyzer stress thread panicked")?;
            }
            Ok(())
        }
    }
}
