/*
 * Licensed to the Apache Software Foundation (ASF) under one
 * or more contributor license agreements.  See the NOTICE file
 * distributed with this work for additional information
 * regarding copyright ownership.  The ASF licenses this file
 * to you under the Apache License, Version 2.0 (the
 * "License"); you may not use this file except in compliance
 * with the License.  You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing,
 * software distributed under the License is distributed on an
 * "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
 * KIND, either express or implied.  See the License for the
 * specific language governing permissions and limitations
 * under the License.
 */
use crate::mdl::dialect::inner_dialect::{get_inner_dialect, InnerDialect};
use crate::mdl::manifest::DataSource;
use datafusion::arrow::datatypes::DataType;
use datafusion::common::tree_node::{Transformed, TransformedResult, TreeNode};
use datafusion::common::{internal_err, plan_err, Result};
use datafusion::logical_expr::expr::NullTreatment;
use datafusion::logical_expr::sqlparser::keywords::ALL_KEYWORDS;
use datafusion::logical_expr::{
    ColumnarValue, Expr, LogicalPlan, ScalarFunctionArgs, ScalarUDF, ScalarUDFImpl,
    Signature, Volatility,
};
use datafusion::scalar::ScalarValue;
use datafusion::sql::sqlparser::ast::{self, WindowFrameBound};
use datafusion::sql::sqlparser::tokenizer::Span;
use datafusion::sql::unparser::dialect::{
    CharacterLengthStyle, DateFieldExtractStyle, Dialect, IntervalStyle,
};
use datafusion::sql::unparser::Unparser;
use regex::Regex;

#[derive(Debug, PartialEq, Eq, Hash)]
struct WindowNullTreatment(Signature);

const WINDOW_NULL_TREATMENT: &str = "__wren_window_null_treatment";

impl ScalarUDFImpl for WindowNullTreatment {
    fn name(&self) -> &str {
        WINDOW_NULL_TREATMENT
    }

    // DataFusion matches projection columns to window expressions by schema name.
    fn schema_name(&self, args: &[Expr]) -> Result<String> {
        let Some(arg) = args.first() else {
            return internal_err!("WindowNullTreatment expects one argument");
        };
        Ok(arg.schema_name().to_string())
    }

    fn signature(&self) -> &Signature {
        &self.0
    }

    fn return_type(&self, arg_types: &[DataType]) -> Result<DataType> {
        let Some(arg_type) = arg_types.first() else {
            return internal_err!("WindowNullTreatment expects one argument type");
        };
        Ok(arg_type.clone())
    }

    fn invoke_with_args(&self, _: ScalarFunctionArgs) -> Result<ColumnarValue> {
        internal_err!("WindowNullTreatment is only used during SQL generation")
    }
}

enum NullTreatmentAction {
    InArgs(ast::NullTreatment),
    AfterArgs(ast::NullTreatment),
    AppendBoolTrue,
    Omit,
}

/// WrenDialect is a dialect for Wren engine. Handle the identifier quote style based on the
/// original Datafusion Dialect implementation but with more strict rules.
/// If the identifier isn't lowercase, it will be quoted.
pub struct WrenDialect {
    inner_dialect: Box<dyn InnerDialect>,
    data_source: DataSource,
}

impl Dialect for WrenDialect {
    fn identifier_quote_style(&self, identifier: &str) -> Option<char> {
        if let Some(quote) = self.inner_dialect.identifier_quote_style(identifier) {
            return Some(quote);
        }

        let identifier_regex = Regex::new(r"^[a-zA-Z_][a-zA-Z0-9_]*$").unwrap();
        if ALL_KEYWORDS.contains(&identifier.to_uppercase().as_str())
            || !identifier_regex.is_match(identifier)
            || non_lowercase(identifier)
        {
            Some('"')
        } else {
            None
        }
    }

    fn interval_style(&self) -> IntervalStyle {
        IntervalStyle::MySQL
    }

    fn scalar_function_to_sql_overrides(
        &self,
        unparser: &Unparser<'_>,
        func_name: &str,
        args: &[Expr],
    ) -> Result<Option<ast::Expr>> {
        if let (WINDOW_NULL_TREATMENT, [expr @ Expr::WindowFunction(window)]) =
            (func_name, args)
        {
            let Some(treatment) = window.params.null_treatment else {
                return internal_err!("Expected window null treatment");
            };
            let action = self.resolve_null_treatment(window.fun.name(), treatment)?;
            let ast::Expr::Function(mut function) = unparser.expr_to_sql(expr)? else {
                return internal_err!("Expected window function");
            };
            let ast::FunctionArguments::List(args) = &mut function.args else {
                return internal_err!("Expected window function arguments");
            };
            match action {
                NullTreatmentAction::InArgs(treatment) => {
                    args.clauses
                        .push(ast::FunctionArgumentClause::IgnoreOrRespectNulls(
                            treatment,
                        ));
                }
                NullTreatmentAction::AfterArgs(treatment) => {
                    function.null_treatment = Some(treatment);
                }
                NullTreatmentAction::AppendBoolTrue => {
                    args.args.push(ast::FunctionArg::Unnamed(
                        ast::FunctionArgExpr::Expr(ast::Expr::value(
                            ast::Value::Boolean(true),
                        )),
                    ));
                }
                NullTreatmentAction::Omit => {}
            }
            return Ok(Some(ast::Expr::Function(function)));
        }

        if let Some(function) = self
            .inner_dialect
            .scalar_function_to_sql_overrides(unparser, func_name, args)?
        {
            return Ok(Some(function));
        }

        match func_name {
            "date_part" => {
                date_part_to_sql(unparser, self.date_field_extract_style(), args)
            }
            "character_length" => {
                character_length_to_sql(unparser, self.character_length_style(), args)
            }
            _ => Ok(None),
        }
    }

    fn unnest_as_table_factor(&self) -> bool {
        self.inner_dialect.unnest_as_table_factor()
    }

    fn col_alias_overrides(&self, alias: &str) -> Result<Option<String>> {
        self.inner_dialect.col_alias_overrides(alias)
    }

    fn window_func_support_window_frame(
        &self,
        func_name: &str,
        start_bound: &WindowFrameBound,
        end_bound: &WindowFrameBound,
    ) -> bool {
        // Do not drop UNBOUNDED PRECEDING .. CURRENT ROW here. That bound pair
        // is the default RANGE frame, but it is also a legal explicit ROWS or
        // GROUPS frame. The unparser only passes bounds, so omitting the frame
        // here silently changes ROWS into the engine's RANGE default (issue 2745).
        // Default RANGE frames are stripped on the planned AST instead.
        self.inner_dialect.window_func_support_window_frame(
            func_name,
            start_bound,
            end_bound,
        )
    }

    fn date_field_extract_style(&self) -> DateFieldExtractStyle {
        if let Some(style) = self.inner_dialect.date_field_extract_style() {
            style
        } else {
            DateFieldExtractStyle::DatePart
        }
    }
}

impl Default for WrenDialect {
    fn default() -> Self {
        WrenDialect::new(&DataSource::default())
    }
}

impl WrenDialect {
    pub fn new(data_source: &DataSource) -> Self {
        Self {
            inner_dialect: get_inner_dialect(data_source),
            data_source: *data_source,
        }
    }

    fn resolve_null_treatment(
        &self,
        func_name: &str,
        treatment: NullTreatment,
    ) -> Result<NullTreatmentAction> {
        use NullTreatmentAction::{AfterArgs, AppendBoolTrue, InArgs, Omit};

        let treatment = match treatment {
            NullTreatment::IgnoreNulls => ast::NullTreatment::IgnoreNulls,
            NullTreatment::RespectNulls => ast::NullTreatment::RespectNulls,
        };
        match self.data_source {
            DataSource::BigQuery
                if func_name.eq_ignore_ascii_case("lead")
                    || func_name.eq_ignore_ascii_case("lag") =>
            {
                match treatment {
                    ast::NullTreatment::IgnoreNulls => plan_err!(
                        "BigQuery does not support IGNORE NULLS for {func_name}"
                    ),
                    ast::NullTreatment::RespectNulls => Ok(Omit),
                }
            }
            DataSource::BigQuery
            | DataSource::DuckDB
            | DataSource::LocalFile
            | DataSource::S3File
            | DataSource::GcsFile
            | DataSource::MinioFile => Ok(InArgs(treatment)),
            DataSource::StarRocks => match treatment {
                ast::NullTreatment::IgnoreNulls => Ok(AfterArgs(treatment)),
                ast::NullTreatment::RespectNulls => Ok(Omit),
            },
            DataSource::Doris => match treatment {
                ast::NullTreatment::RespectNulls => Ok(Omit),
                ast::NullTreatment::IgnoreNulls
                    if func_name.eq_ignore_ascii_case("first_value")
                        || func_name.eq_ignore_ascii_case("last_value") =>
                {
                    Ok(AppendBoolTrue)
                }
                ast::NullTreatment::IgnoreNulls => {
                    plan_err!("Doris does not support IGNORE NULLS for {func_name}")
                }
            },
            DataSource::Postgres | DataSource::MySQL => match treatment {
                ast::NullTreatment::IgnoreNulls => plan_err!(
                    "{} does not support IGNORE NULLS in window functions",
                    self.data_source
                ),
                ast::NullTreatment::RespectNulls => Ok(Omit),
            },
            DataSource::Clickhouse
            | DataSource::Canner
            | DataSource::Trino
            | DataSource::MSSQL
            | DataSource::Pinot
            | DataSource::Snowflake
            | DataSource::Datafusion
            | DataSource::Oracle
            | DataSource::Athena
            | DataSource::Redshift
            | DataSource::Databricks
            | DataSource::Spark => Ok(AfterArgs(treatment)),
        }
    }

    /// DataFusion 55 drops null treatment when building the window Function AST.
    /// Route only affected windows through the scalar dialect hook, keeping each
    /// modifier attached to its expression even if projections reorder or reuse it.
    pub(crate) fn prepare_window_null_treatment(
        &self,
        plan: LogicalPlan,
    ) -> Result<LogicalPlan> {
        plan.transform_with_subqueries(|plan| {
            if !matches!(plan, LogicalPlan::Window(_)) {
                return Ok(Transformed::no(plan));
            }
            plan.map_expressions(|expr| {
                expr.transform_up(|expr| match &expr {
                    Expr::WindowFunction(w) => {
                        let Some(treatment) = w.params.null_treatment else {
                            return Ok(Transformed::no(expr));
                        };
                        if let NullTreatmentAction::Omit =
                            self.resolve_null_treatment(w.fun.name(), treatment)?
                        {
                            return Ok(Transformed::no(expr));
                        }
                        let signature = Signature::any(1, Volatility::Immutable);
                        let wrapper = ScalarUDF::from(WindowNullTreatment(signature));
                        Ok(Transformed::yes(wrapper.call(vec![expr])))
                    }
                    _ => Ok(Transformed::no(expr)),
                })
            })
        })
        .data()
    }
}

fn non_lowercase(sql: &str) -> bool {
    let lowercase = sql.to_lowercase();
    lowercase != sql
}

/// Converts a date_part function to SQL, tailoring it to the supported date field extraction style.
pub(crate) fn date_part_to_sql(
    unparser: &Unparser,
    style: DateFieldExtractStyle,
    date_part_args: &[Expr],
) -> Result<Option<ast::Expr>> {
    match (style, date_part_args.len()) {
        (DateFieldExtractStyle::Extract, 2) => {
            let date_expr = unparser.expr_to_sql(&date_part_args[1])?;
            if let Expr::Literal(ScalarValue::Utf8(Some(field)), _) = &date_part_args[0] {
                let field = match field.to_lowercase().as_str() {
                    "year" => ast::DateTimeField::Year,
                    "month" => ast::DateTimeField::Month,
                    "day" => ast::DateTimeField::Day,
                    "hour" => ast::DateTimeField::Hour,
                    "minute" => ast::DateTimeField::Minute,
                    "second" => ast::DateTimeField::Second,
                    "week" => ast::DateTimeField::Week(None),
                    _ => return Ok(None),
                };

                return Ok(Some(ast::Expr::Extract {
                    field,
                    expr: Box::new(date_expr),
                    syntax: ast::ExtractSyntax::From,
                }));
            }
        }
        (DateFieldExtractStyle::Strftime, 2) => {
            let column = unparser.expr_to_sql(&date_part_args[1])?;

            if let Expr::Literal(ScalarValue::Utf8(Some(field)), _) = &date_part_args[0] {
                let field = match field.to_lowercase().as_str() {
                    "year" => "%Y",
                    "month" => "%m",
                    "day" => "%d",
                    "hour" => "%H",
                    "minute" => "%M",
                    "second" => "%S",
                    "week" => "%U",
                    _ => return Ok(None),
                };

                return Ok(Some(ast::Expr::Function(ast::Function {
                    name: ast::ObjectName::from(vec![ast::Ident {
                        value: "strftime".to_string(),
                        quote_style: None,
                        span: Span::empty(),
                    }]),
                    args: ast::FunctionArguments::List(ast::FunctionArgumentList {
                        duplicate_treatment: None,
                        args: vec![
                            ast::FunctionArg::Unnamed(ast::FunctionArgExpr::Expr(
                                ast::Expr::value(ast::Value::SingleQuotedString(
                                    field.to_string(),
                                )),
                            )),
                            ast::FunctionArg::Unnamed(ast::FunctionArgExpr::Expr(column)),
                        ],
                        clauses: vec![],
                    }),
                    filter: None,
                    null_treatment: None,
                    over: None,
                    within_group: vec![],
                    parameters: ast::FunctionArguments::None,
                    uses_odbc_syntax: false,
                })));
            }
        }
        (DateFieldExtractStyle::DatePart, _) => {
            return Ok(Some(
                unparser.scalar_function_to_sql("date_part", date_part_args)?,
            ));
        }
        _ => {}
    };

    Ok(None)
}

pub(crate) fn character_length_to_sql(
    unparser: &Unparser,
    style: CharacterLengthStyle,
    character_length_args: &[Expr],
) -> Result<Option<ast::Expr>> {
    let func_name = match style {
        CharacterLengthStyle::CharacterLength => "character_length",
        CharacterLengthStyle::Length => "length",
    };

    Ok(Some(unparser.scalar_function_to_sql(
        func_name,
        character_length_args,
    )?))
}
