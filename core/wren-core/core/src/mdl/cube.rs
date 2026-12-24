//! SQL generation from `CubeQuery` to plain `SELECT … GROUP BY` SQL.
//!
//! This is a Rust port of the reference Python `cube.py` implementation.
//! Output strings should match the Python implementation 1:1 so existing
//! integration tests can be re-used. One deliberate exception: filters
//! parenthesize dimension expressions that are not plain column references
//! (see `filter_operand`).

use std::borrow::Cow;
use std::collections::{HashMap, HashSet, VecDeque};
use std::ops::{ControlFlow, Range};
use std::sync::LazyLock;

use datafusion::common::{plan_err, Result};
use datafusion::sql::sqlparser::ast::{visit_expressions, Expr};
use datafusion::sql::sqlparser::dialect::GenericDialect;
use datafusion::sql::sqlparser::parser::Parser;
use datafusion::sql::sqlparser::tokenizer::{Location, Token};
use regex::Regex;
use serde::{Deserialize, Serialize};

use crate::mdl::manifest::{Cube, CubeDimension, Manifest, Measure, TimeDimension};

/// A structured cube query — the input to [`cube_query_to_sql`].
///
/// Every field satisfies [`Default`], so callers should use struct-update
/// syntax (`..Default::default()`) and only name the fields they care about.
/// New optional fields can then be added without breaking downstream code.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CubeQuery {
    pub cube: String,
    pub measures: Vec<String>,
    #[serde(default)]
    pub dimensions: Vec<String>,
    #[serde(default)]
    pub time_dimensions: Vec<TimeDimensionFilter>,
    #[serde(default)]
    pub filters: Vec<CubeFilter>,
    #[serde(default)]
    pub order_by: Vec<CubeOrderBy>,
    #[serde(default)]
    pub limit: Option<usize>,
    #[serde(default)]
    pub offset: Option<usize>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct CubeOrderBy {
    pub member: String,
    pub direction: SortDirection,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum SortDirection {
    Asc,
    Desc,
}

impl std::fmt::Display for SortDirection {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            SortDirection::Asc => "ASC",
            SortDirection::Desc => "DESC",
        })
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TimeDimensionFilter {
    pub dimension: String,
    pub granularity: Granularity,
    #[serde(default, deserialize_with = "deserialize_date_range")]
    pub date_range: Option<(String, String)>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Granularity {
    Year,
    Quarter,
    Month,
    Week,
    Day,
    Hour,
    Minute,
}

impl std::fmt::Display for Granularity {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let s = match self {
            Granularity::Year => "year",
            Granularity::Quarter => "quarter",
            Granularity::Month => "month",
            Granularity::Week => "week",
            Granularity::Day => "day",
            Granularity::Hour => "hour",
            Granularity::Minute => "minute",
        };
        f.write_str(s)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CubeFilter {
    pub dimension: String,
    pub operator: FilterOperator,
    #[serde(default)]
    pub value: Option<FilterValue>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FilterOperator {
    Eq,
    Neq,
    In,
    NotIn,
    Gt,
    Gte,
    Lt,
    Lte,
    Contains,
    StartsWith,
    IsNull,
    IsNotNull,
}

/// A JSON-typed filter value. Mirrors the Pydantic `Any | None` shape in saas.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(untagged)]
pub enum FilterValue {
    Bool(bool),
    Number(f64),
    String(String),
    List(Vec<FilterValue>),
}

fn deserialize_date_range<'de, D>(
    deserializer: D,
) -> std::result::Result<Option<(String, String)>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let opt: Option<Vec<String>> = Option::deserialize(deserializer)?;
    match opt {
        None => Ok(None),
        Some(v) if v.len() == 2 => Ok(Some((v[0].clone(), v[1].clone()))),
        Some(v) => Err(serde::de::Error::custom(format!(
            "dateRange must have exactly 2 elements, got {}",
            v.len()
        ))),
    }
}

/// Translate a [`CubeQuery`] into a SQL string.
///
/// The generated SQL references the cube's `base_object` by name so that
/// wren-core MDL analysis can resolve the underlying model or view.
pub fn cube_query_to_sql(query: &CubeQuery, manifest: &Manifest) -> Result<String> {
    let cube = find_cube(&query.cube, manifest)?;

    let measure_map: HashMap<&str, &Measure> = cube
        .measures
        .iter()
        .map(|m| (m.name.as_str(), m.as_ref()))
        .collect();
    let dimension_map: HashMap<&str, &CubeDimension> = cube
        .dimensions
        .iter()
        .map(|d| (d.name.as_str(), d.as_ref()))
        .collect();
    let time_dim_map: HashMap<&str, &TimeDimension> = cube
        .time_dimensions
        .iter()
        .map(|td| (td.name.as_str(), td.as_ref()))
        .collect();

    validate_query(query, &measure_map, &dimension_map, &time_dim_map)?;
    let resolved_exprs = resolve_measures(&query.measures, &measure_map)?;

    build_sql(query, cube, &resolved_exprs, &dimension_map, &time_dim_map)
}

fn find_cube<'a>(cube_name: &str, manifest: &'a Manifest) -> Result<&'a Cube> {
    if let Some(c) = manifest.cubes.iter().find(|c| c.name == cube_name) {
        return Ok(c.as_ref());
    }
    let known: Vec<&str> = manifest.cubes.iter().map(|c| c.name.as_str()).collect();
    plan_err!(
        "Cube '{}' not found in manifest. Known cubes: [{}]",
        cube_name,
        known.join(", ")
    )
}

fn validate_query(
    query: &CubeQuery,
    measure_map: &HashMap<&str, &Measure>,
    dimension_map: &HashMap<&str, &CubeDimension>,
    time_dim_map: &HashMap<&str, &TimeDimension>,
) -> Result<()> {
    if query.measures.is_empty()
        && query.dimensions.is_empty()
        && query.time_dimensions.is_empty()
    {
        return plan_err!(
            "Cube query for '{}' must include at least one measure, dimension, or time dimension",
            query.cube
        );
    }
    for name in &query.measures {
        if !measure_map.contains_key(name.as_str()) {
            return plan_err!("Unknown measure '{}' in cube '{}'", name, query.cube);
        }
    }
    for name in &query.dimensions {
        if !dimension_map.contains_key(name.as_str())
            && !time_dim_map.contains_key(name.as_str())
        {
            return plan_err!("Unknown dimension '{}' in cube '{}'", name, query.cube);
        }
    }
    for td_filter in &query.time_dimensions {
        if !time_dim_map.contains_key(td_filter.dimension.as_str()) {
            return plan_err!(
                "Unknown time dimension '{}' in cube '{}'",
                td_filter.dimension,
                query.cube
            );
        }
    }
    for f in &query.filters {
        if !dimension_map.contains_key(f.dimension.as_str())
            && !time_dim_map.contains_key(f.dimension.as_str())
        {
            return plan_err!(
                "Unknown filter dimension '{}' in cube '{}'",
                f.dimension,
                query.cube
            );
        }
    }
    let selected_members: HashSet<&str> = query
        .measures
        .iter()
        .chain(&query.dimensions)
        .map(String::as_str)
        .chain(query.time_dimensions.iter().map(|td| td.dimension.as_str()))
        .collect();
    let mut ordered_members = HashSet::new();
    for item in &query.order_by {
        if !selected_members.contains(item.member.as_str()) {
            return plan_err!(
                "Cannot order by member '{}': member is not selected by the query",
                item.member
            );
        }
        if !ordered_members.insert(item.member.as_str()) {
            return plan_err!("Cannot order by member '{}' more than once", item.member);
        }
    }
    Ok(())
}

/// Inline derived measure expressions by substituting referenced measure names.
///
/// Only the transitive closure of `requested` is resolved, so a cycle among
/// measures that the current query never references will not fail the query.
/// Only identifier expressions are references: literals, comments, function names,
/// and qualified physical columns must retain their original SQL.
fn resolve_measures(
    requested: &[String],
    measure_map: &HashMap<&str, &Measure>,
) -> Result<HashMap<String, String>> {
    // Transitive closure of requested measures. Unknown names in `requested`
    // are skipped here (validate_query has already rejected them upstream).
    let mut needed: HashSet<&str> = HashSet::new();
    let mut queue: VecDeque<&str> = VecDeque::new();
    let mut references = HashMap::new();
    for name in requested {
        if let Some((&key, _)) = measure_map.get_key_value(name.as_str()) {
            if needed.insert(key) {
                queue.push_back(key);
            }
        }
    }
    while let Some(name) = queue.pop_front() {
        let expr = &measure_map[name].expression;
        let refs = find_measure_refs(expr, measure_map, name)?;
        for (dep, _) in &refs {
            if needed.insert(*dep) {
                queue.push_back(*dep);
            }
        }
        references.insert(name, refs);
    }

    let mut resolved: HashMap<String, String> = HashMap::new();
    let mut remaining: Vec<&str> = needed.iter().copied().collect();

    while !remaining.is_empty() {
        let mut progressed = false;
        let mut next_remaining: Vec<&str> = Vec::new();

        for &name in &remaining {
            let expr = &measure_map[name].expression;
            let refs = &references[name];

            if refs.iter().all(|(dep, _)| resolved.contains_key(*dep)) {
                // Substitute original source ranges once. This preserves formatting
                // and never reinterprets literals or identifiers in inserted SQL.
                let mut resolved_expr = String::new();
                let mut offset = 0;
                for (dep, range) in refs {
                    resolved_expr.push_str(&expr[offset..range.start]);
                    resolved_expr.push('(');
                    resolved_expr.push_str(&resolved[*dep]);
                    resolved_expr.push(')');
                    offset = range.end;
                }
                resolved_expr.push_str(&expr[offset..]);
                resolved.insert(name.to_string(), resolved_expr);
                progressed = true;
            } else {
                next_remaining.push(name);
            }
        }

        remaining = next_remaining;
        if !progressed && !remaining.is_empty() {
            return plan_err!(
                "Cannot resolve measure dependencies — possible cycle: {:?}",
                remaining
            );
        }
    }

    Ok(resolved)
}

/// Find references to other measures as source-ordered, half-open UTF-8 ranges.
/// Quoted identifiers use their parsed names; literals, comments, qualified
/// columns, function names, and `self_name` are excluded.
/// Reference discovery requires a complete parse, including end of input.
/// Unparsed dialect-specific SQL is preserved if no other measure name occurs
/// as a whole word; otherwise returns a planning error for ambiguous references.
fn find_measure_refs<'a>(
    expr: &str,
    measure_map: &HashMap<&'a str, &Measure>,
    self_name: &str,
) -> Result<Vec<(&'a str, Range<usize>)>> {
    let parse_result =
        Parser::new(&GenericDialect {})
            .try_with_sql(expr)
            .and_then(|mut parser| {
                let parsed = parser.parse_expr()?;
                parser.expect_token(&Token::EOF)?;
                Ok(parsed)
            });
    let parsed = match parse_result {
        Ok(parsed) => parsed,
        Err(e) => {
            // Preserve dialect syntax that needs no substitution. If another
            // name occurs anywhere, even in a literal or comment, we cannot
            // safely decide whether it is a reference without parsing.
            let possible_reference = measure_map.keys().any(|&name| {
                name != self_name
                    && Regex::new(&format!(r"\b{}\b", regex::escape(name)))
                        .map_or(true, |pattern| pattern.is_match(expr))
            });
            if !possible_reference {
                return Ok(Vec::new());
            }
            return plan_err!("Error parsing measure '{self_name}': {e}");
        }
    };
    let mut refs = Vec::new();
    let _ = visit_expressions(&parsed, |node| {
        if let Expr::Identifier(id) = node {
            if let Some((&name, _)) = measure_map.get_key_value(id.value.as_str()) {
                if name != self_name {
                    refs.push((
                        name,
                        sql_offset(expr, id.span.start)..sql_offset(expr, id.span.end),
                    ));
                }
            }
        }
        ControlFlow::<()>::Continue(())
    });
    refs.sort_by_key(|(_, range)| range.start);
    Ok(refs)
}

/// Convert a sqlparser location from `sql` to its UTF-8 byte offset.
/// Locations are one-based line/character positions, including the end of input.
/// Only `\n` advances the line number; a preceding `\r` counts as a character.
fn sql_offset(sql: &str, location: Location) -> usize {
    let line_start: usize = sql
        .split_inclusive('\n')
        .take(location.line as usize - 1)
        .map(str::len)
        .sum();
    sql[line_start..]
        .char_indices()
        .nth(location.column as usize - 1)
        .map_or(sql.len(), |(offset, _)| line_start + offset)
}

fn build_sql(
    query: &CubeQuery,
    cube: &Cube,
    resolved_exprs: &HashMap<String, String>,
    dimension_map: &HashMap<&str, &CubeDimension>,
    time_dim_map: &HashMap<&str, &TimeDimension>,
) -> Result<String> {
    let mut select_parts: Vec<String> = Vec::new();
    let mut group_ordinals: Vec<String> = Vec::new();
    let mut selected_ordinals: HashMap<String, usize> = HashMap::new();
    let mut default_time_order: Option<usize> = None;
    let mut pos: usize = 1;

    // 1. Time dimensions (appear first; drive default ORDER BY)
    for td_filter in &query.time_dimensions {
        let td = time_dim_map[td_filter.dimension.as_str()];
        let alias = format!("{}__{}", td_filter.dimension, td_filter.granularity);
        let expr = format!("DATE_TRUNC('{}', {})", td_filter.granularity, td.expression);
        select_parts.push(format!("{expr} AS {alias}"));
        group_ordinals.push(pos.to_string());
        selected_ordinals
            .entry(td_filter.dimension.clone())
            .or_insert(pos);
        default_time_order.get_or_insert(pos);
        pos += 1;
    }

    // 2. Regular dimensions (may include time dimension names — check both maps)
    for dim_name in &query.dimensions {
        let expr = resolve_dim_expr(dim_name, dimension_map, time_dim_map);
        select_parts.push(format!("{expr} AS {dim_name}"));
        group_ordinals.push(pos.to_string());
        selected_ordinals.entry(dim_name.clone()).or_insert(pos);
        pos += 1;
    }

    // 3. Measures (not grouped)
    for measure_name in &query.measures {
        let expr = &resolved_exprs[measure_name];
        select_parts.push(format!("{expr} AS {measure_name}"));
        selected_ordinals.entry(measure_name.clone()).or_insert(pos);
        pos += 1;
    }

    let mut sql = format!(
        "SELECT {} FROM {}",
        select_parts.join(", "),
        cube.base_object
    );

    // 4. WHERE: date-range predicates + dimension filters
    let mut where_parts: Vec<String> = Vec::new();
    for td_filter in &query.time_dimensions {
        if let Some((start, end)) = &td_filter.date_range {
            let col = &time_dim_map[td_filter.dimension.as_str()].expression;
            where_parts.push(format!("{col} >= {}", quote_string(start)));
            where_parts.push(format!("{col} < {}", quote_string(end)));
        }
    }
    for f in &query.filters {
        let col_expr = resolve_dim_expr(&f.dimension, dimension_map, time_dim_map);
        where_parts.push(filter_to_sql(f, &filter_operand(&col_expr))?);
    }
    if !where_parts.is_empty() {
        sql.push_str(&format!(" WHERE {}", where_parts.join(" AND ")));
    }

    // 5. GROUP BY / ORDER BY
    let order_parts: Vec<String> = if query.order_by.is_empty() {
        default_time_order
            .map(|ordinal| ordinal.to_string())
            .into_iter()
            .collect()
    } else {
        query
            .order_by
            .iter()
            .map(|item| format!("{} {}", selected_ordinals[&item.member], item.direction))
            .collect()
    };
    if !group_ordinals.is_empty() {
        sql.push_str(&format!(" GROUP BY {}", group_ordinals.join(", ")));
    }
    if !order_parts.is_empty() {
        sql.push_str(&format!(" ORDER BY {}", order_parts.join(", ")));
    }

    // 6. LIMIT / OFFSET
    if let Some(limit) = query.limit {
        sql.push_str(&format!(" LIMIT {limit}"));
    }
    if let Some(offset) = query.offset {
        sql.push_str(&format!(" OFFSET {offset}"));
    }

    Ok(sql)
}

fn resolve_dim_expr(
    dim_name: &str,
    dimension_map: &HashMap<&str, &CubeDimension>,
    time_dim_map: &HashMap<&str, &TimeDimension>,
) -> String {
    if let Some(dim) = dimension_map.get(dim_name) {
        dim.expression.clone()
    } else {
        time_dim_map[dim_name].expression.clone()
    }
}

/// A column reference: identifiers, optionally quoted, separated by dots.
static COLUMN_REFERENCE: LazyLock<Regex> = LazyLock::new(|| {
    let identifier = r#"(?:[\p{L}_][\p{L}\p{N}_$]*|"(?:[^"]|"")*"|`[^`]*`|\[[^\]]*\])"#;
    Regex::new(&format!(r"^\s*{identifier}(?:\.{identifier})*\s*$")).unwrap()
});

/// Render a dimension expression as the left operand of a filter operator.
///
/// Anything but a column reference is parenthesized. Otherwise
/// `health < 50 OR usage_drop` filtered with `eq true` would read as
/// `health < 50 OR (usage_drop = TRUE)`, and its `OR` would also escape the
/// `AND` that joins it to the other filters and date ranges.
fn filter_operand(expr: &str) -> Cow<'_, str> {
    if COLUMN_REFERENCE.is_match(expr) {
        return Cow::Borrowed(expr);
    }
    // A trailing line comment must not swallow the closing parenthesis. An
    // unneeded newline (e.g. for `'--'` inside a literal) is harmless.
    let end = if expr.contains("--") || expr.contains('#') {
        "\n"
    } else {
        ""
    };
    Cow::Owned(format!("({expr}{end})"))
}

fn filter_to_sql(f: &CubeFilter, col_expr: &str) -> Result<String> {
    match f.operator {
        FilterOperator::IsNull => Ok(format!("{col_expr} IS NULL")),
        FilterOperator::IsNotNull => Ok(format!("{col_expr} IS NOT NULL")),
        FilterOperator::Eq => Ok(format!(
            "{col_expr} = {}",
            scalar_filter_value(&f.value, "eq")?
        )),
        FilterOperator::Neq => Ok(format!(
            "{col_expr} <> {}",
            scalar_filter_value(&f.value, "neq")?
        )),
        FilterOperator::Gt => Ok(format!(
            "{col_expr} > {}",
            scalar_filter_value(&f.value, "gt")?
        )),
        FilterOperator::Gte => Ok(format!(
            "{col_expr} >= {}",
            scalar_filter_value(&f.value, "gte")?
        )),
        FilterOperator::Lt => Ok(format!(
            "{col_expr} < {}",
            scalar_filter_value(&f.value, "lt")?
        )),
        FilterOperator::Lte => Ok(format!(
            "{col_expr} <= {}",
            scalar_filter_value(&f.value, "lte")?
        )),
        FilterOperator::In => match &f.value {
            Some(FilterValue::List(items)) if !items.is_empty() => {
                let vals: Vec<String> = items
                    .iter()
                    .map(|v| quote_value(&Some(v.clone())))
                    .collect();
                Ok(format!("{col_expr} IN ({})", vals.join(", ")))
            }
            Some(FilterValue::List(_)) => {
                plan_err!("IN filter requires a non-empty list value")
            }
            _ => plan_err!("IN filter requires a list value"),
        },
        FilterOperator::NotIn => match &f.value {
            Some(FilterValue::List(items)) if !items.is_empty() => {
                let vals: Vec<String> = items
                    .iter()
                    .map(|v| quote_value(&Some(v.clone())))
                    .collect();
                Ok(format!("{col_expr} NOT IN ({})", vals.join(", ")))
            }
            Some(FilterValue::List(_)) => {
                plan_err!("NOT IN filter requires a non-empty list value")
            }
            _ => plan_err!("NOT IN filter requires a list value"),
        },
        FilterOperator::Contains => {
            let raw = raw_string_value(&f.value)?;
            let quoted = quote_string(&format!("%{raw}%"));
            Ok(format!("{col_expr} LIKE {quoted}"))
        }
        FilterOperator::StartsWith => {
            let raw = raw_string_value(&f.value)?;
            let quoted = quote_string(&format!("{raw}%"));
            Ok(format!("{col_expr} LIKE {quoted}"))
        }
    }
}

/// Render a scalar filter value as SQL, rejecting missing values and lists.
/// Scalar operators (eq, neq, gt, …) require a single concrete value — without
/// this guard, an omitted value would silently produce `col = NULL` instead of
/// the intended comparison.
fn scalar_filter_value(val: &Option<FilterValue>, op: &str) -> Result<String> {
    match val {
        None => plan_err!("'{}' filter requires a value", op),
        Some(FilterValue::List(_)) => {
            plan_err!("'{}' filter requires a scalar value, not a list", op)
        }
        Some(_) => Ok(quote_value(val)),
    }
}

/// Render a filter value as a SQL literal, matching saas `_quote_value`.
pub fn quote_value(val: &Option<FilterValue>) -> String {
    match val {
        None => "NULL".to_string(),
        Some(FilterValue::Bool(true)) => "TRUE".to_string(),
        Some(FilterValue::Bool(false)) => "FALSE".to_string(),
        Some(FilterValue::Number(n)) => format_number(*n),
        Some(FilterValue::String(s)) => quote_string(s),
        // Nested lists fall back to a SQL NULL — saas would str() the list
        // here, which produces broken SQL anyway. Returning NULL matches the
        // "unsupported" semantics without leaking Python repr into SQL.
        Some(FilterValue::List(_)) => "NULL".to_string(),
    }
}

fn quote_string(s: &str) -> String {
    let escaped = s.replace('\'', "''");
    format!("'{escaped}'")
}

/// Format a number the way Python's `str(int|float)` would for whole-number
/// floats: `42.0` → `"42"`, `3.14` → `"3.14"`.
fn format_number(n: f64) -> String {
    if n.is_finite() && n.fract() == 0.0 && n.abs() < 1e16 {
        format!("{}", n as i64)
    } else {
        n.to_string()
    }
}

fn raw_string_value(val: &Option<FilterValue>) -> Result<String> {
    match val {
        Some(FilterValue::String(s)) => Ok(s.clone()),
        Some(FilterValue::Number(n)) => Ok(format_number(*n)),
        Some(FilterValue::Bool(true)) => Ok("True".to_string()),
        Some(FilterValue::Bool(false)) => Ok("False".to_string()),
        _ => plan_err!("Expected scalar value for LIKE filter"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mdl::builder::{
        ColumnBuilder, CubeBuilder, CubeDimensionBuilder, ManifestBuilder,
        MeasureBuilder, ModelBuilder, TimeDimensionBuilder,
    };

    fn orders_manifest() -> Manifest {
        ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("amount", "double").build())
                    .column(ColumnBuilder::new("status", "varchar").build())
                    .column(ColumnBuilder::new("created_at", "timestamp").build())
                    .build(),
            )
            .cube(
                CubeBuilder::new("OrdersCube", "orders")
                    .measure(
                        MeasureBuilder::new("revenue", "SUM(amount)", "number").build(),
                    )
                    .measure(
                        MeasureBuilder::new("order_count", "COUNT(*)", "number").build(),
                    )
                    .measure(
                        MeasureBuilder::new(
                            "avg_order_value",
                            "revenue / order_count",
                            "number",
                        )
                        .build(),
                    )
                    .dimension(
                        CubeDimensionBuilder::new("status", "status", "string").build(),
                    )
                    .dimension(
                        CubeDimensionBuilder::new(
                            "customer_country",
                            "customer.country",
                            "string",
                        )
                        .build(),
                    )
                    .time_dimension(
                        TimeDimensionBuilder::new(
                            "created_at",
                            "created_at",
                            "timestamp",
                        )
                        .build(),
                    )
                    .build(),
            )
            .build()
    }

    fn query(cube: &str) -> CubeQuery {
        CubeQuery {
            cube: cube.to_string(),
            ..Default::default()
        }
    }

    fn s(v: &str) -> Option<FilterValue> {
        Some(FilterValue::String(v.to_string()))
    }

    fn n(v: f64) -> Option<FilterValue> {
        Some(FilterValue::Number(v))
    }

    fn list(items: Vec<FilterValue>) -> Option<FilterValue> {
        Some(FilterValue::List(items))
    }

    // ── SELECT / FROM ────────────────────────────────────────────────────────

    #[test]
    fn test_measures_only() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string(), "order_count".to_string()];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert_eq!(
            sql,
            "SELECT SUM(amount) AS revenue, COUNT(*) AS order_count FROM orders"
        );
    }

    #[test]
    fn test_measures_and_dimensions() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.dimensions = vec!["status".to_string()];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert_eq!(
            sql,
            "SELECT status AS status, SUM(amount) AS revenue FROM orders GROUP BY 1"
        );
    }

    #[test]
    fn test_cube_query_order_by_json_uses_selected_output_ordinals() {
        let query: CubeQuery = serde_json::from_str(
            r#"{
                "cube": "OrdersCube",
                "measures": ["revenue"],
                "dimensions": ["status"],
                "orderBy": [
                    {"member": "revenue", "direction": "desc"},
                    {"member": "status", "direction": "asc"}
                ],
                "limit": 5
            }"#,
        )
        .unwrap();

        assert_eq!(
            cube_query_to_sql(&query, &orders_manifest()).unwrap(),
            "SELECT status AS status, SUM(amount) AS revenue FROM orders GROUP BY 1 ORDER BY 2 DESC, 1 ASC LIMIT 5"
        );
    }

    #[test]
    fn test_cube_query_order_by_rejects_unselected_member() {
        let query: CubeQuery = serde_json::from_str(
            r#"{
                "cube": "OrdersCube",
                "measures": ["revenue"],
                "orderBy": [{"member": "order_count", "direction": "desc"}]
            }"#,
        )
        .unwrap();

        let err = cube_query_to_sql(&query, &orders_manifest())
            .unwrap_err()
            .to_string();
        assert!(
            err.contains(
                "Cannot order by member 'order_count': member is not selected by the query"
            ),
            "err={err}"
        );
    }

    #[test]
    fn test_cube_query_order_by_rejects_duplicate_members() {
        let query: CubeQuery = serde_json::from_str(
            r#"{
                "cube": "OrdersCube",
                "measures": ["revenue"],
                "orderBy": [
                    {"member": "revenue", "direction": "desc"},
                    {"member": "revenue", "direction": "asc"}
                ]
            }"#,
        )
        .unwrap();

        let err = cube_query_to_sql(&query, &orders_manifest())
            .unwrap_err()
            .to_string();
        assert!(
            err.contains("Cannot order by member 'revenue' more than once"),
            "err={err}"
        );
    }

    #[test]
    fn test_cube_query_order_by_json_rejects_invalid_shapes_and_directions() {
        for json in [
            r#"{"cube":"OrdersCube","measures":["revenue"],"orderBy":null}"#,
            r#"{"cube":"OrdersCube","measures":["revenue"],"orderBy":{}}"#,
            r#"{"cube":"OrdersCube","measures":["revenue"],"orderBy":[{"member":"revenue","direction":"ASC"}]}"#,
            r#"{"cube":"OrdersCube","measures":["revenue"],"orderBy":[{"member":"revenue","direction":"sideways"}]}"#,
            r#"{"cube":"OrdersCube","measures":["revenue"],"orderBy":[{"member":"revenue","direction":"desc","expression":"1; DROP TABLE orders"}]}"#,
        ] {
            assert!(
                serde_json::from_str::<CubeQuery>(json).is_err(),
                "json={json}"
            );
        }
    }

    #[test]
    fn test_dimension_expression_used_not_name() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.dimensions = vec!["customer_country".to_string()];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(
            sql.contains("customer.country AS customer_country"),
            "sql={sql}"
        );
    }

    // ── TIME DIMENSIONS ──────────────────────────────────────────────────────

    #[test]
    fn test_time_dimension_date_trunc() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.time_dimensions = vec![TimeDimensionFilter {
            dimension: "created_at".to_string(),
            granularity: Granularity::Month,
            date_range: None,
        }];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(
            sql.contains("DATE_TRUNC('month', created_at) AS created_at__month"),
            "sql={sql}"
        );
        assert!(sql.contains("GROUP BY 1"), "sql={sql}");
        assert!(sql.contains("ORDER BY 1"), "sql={sql}");
    }

    #[test]
    fn test_cube_query_explicit_order_replaces_default_time_order() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.time_dimensions = vec![TimeDimensionFilter {
            dimension: "created_at".to_string(),
            granularity: Granularity::Month,
            date_range: None,
        }];
        q.order_by = vec![CubeOrderBy {
            member: "revenue".to_string(),
            direction: SortDirection::Desc,
        }];

        assert_eq!(
            cube_query_to_sql(&q, &orders_manifest()).unwrap(),
            "SELECT DATE_TRUNC('month', created_at) AS created_at__month, SUM(amount) AS revenue FROM orders GROUP BY 1 ORDER BY 2 DESC"
        );
    }

    #[test]
    fn test_cube_query_explicit_order_of_time_dimension_uses_its_output_ordinal() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.time_dimensions = vec![TimeDimensionFilter {
            dimension: "created_at".to_string(),
            granularity: Granularity::Month,
            date_range: None,
        }];
        q.order_by = vec![CubeOrderBy {
            member: "created_at".to_string(),
            direction: SortDirection::Desc,
        }];

        assert_eq!(
            cube_query_to_sql(&q, &orders_manifest()).unwrap(),
            "SELECT DATE_TRUNC('month', created_at) AS created_at__month, SUM(amount) AS revenue FROM orders GROUP BY 1 ORDER BY 1 DESC"
        );
    }

    #[test]
    fn test_cube_query_missing_and_empty_order_by_preserve_identical_legacy_sql() {
        let absent: CubeQuery = serde_json::from_str(
            r#"{
                "cube":"OrdersCube","measures":["revenue"],
                "timeDimensions":[{"dimension":"created_at","granularity":"month"}]
            }"#,
        )
        .unwrap();
        let empty: CubeQuery = serde_json::from_str(
            r#"{
                "cube":"OrdersCube","measures":["revenue"],
                "timeDimensions":[{"dimension":"created_at","granularity":"month"}],
                "orderBy":[]
            }"#,
        )
        .unwrap();
        let expected = "SELECT DATE_TRUNC('month', created_at) AS created_at__month, SUM(amount) AS revenue FROM orders GROUP BY 1 ORDER BY 1";

        let absent_sql = cube_query_to_sql(&absent, &orders_manifest()).unwrap();
        let empty_sql = cube_query_to_sql(&empty, &orders_manifest()).unwrap();
        assert_eq!(absent_sql, expected);
        assert_eq!(empty_sql, expected);
        assert_eq!(absent_sql, empty_sql);
    }

    #[test]
    fn test_time_dimension_with_date_range() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.time_dimensions = vec![TimeDimensionFilter {
            dimension: "created_at".to_string(),
            granularity: Granularity::Month,
            date_range: Some(("2024-01-01".to_string(), "2025-01-01".to_string())),
        }];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("created_at >= '2024-01-01'"), "sql={sql}");
        assert!(sql.contains("created_at < '2025-01-01'"), "sql={sql}");
    }

    #[test]
    fn test_time_dimension_without_date_range_no_where() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.time_dimensions = vec![TimeDimensionFilter {
            dimension: "created_at".to_string(),
            granularity: Granularity::Day,
            date_range: None,
        }];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(!sql.contains("WHERE"), "sql={sql}");
    }

    #[test]
    fn test_select_order_time_dims_first() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.dimensions = vec!["status".to_string()];
        q.time_dimensions = vec![TimeDimensionFilter {
            dimension: "created_at".to_string(),
            granularity: Granularity::Month,
            date_range: None,
        }];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        let td_idx = sql.find("created_at__month").expect("time dim missing");
        let dim_idx = sql.find("status AS status").expect("dim missing");
        assert!(td_idx < dim_idx, "sql={sql}");
    }

    // ── DERIVED MEASURES ─────────────────────────────────────────────────────

    fn derived_measure_sql(measures: &[(&str, &str)], requested: &str) -> Result<String> {
        let mut cube = CubeBuilder::new("TestCube", "orders");
        for (name, expression) in measures {
            cube = cube.measure(MeasureBuilder::new(name, expression, "number").build());
        }
        let manifest = ManifestBuilder::new().cube(cube.build()).build();
        let mut q = query("TestCube");
        q.measures = vec![requested.to_string()];
        cube_query_to_sql(&q, &manifest)
    }

    #[tokio::test]
    async fn test_derived_measure_preserves_string_literal_results() {
        let sql = derived_measure_sql(
            &[
                ("revenue", "SUM(amount)"),
                (
                    "revenue_rows",
                    "SUM(CASE WHEN status = 'revenue' THEN 1 ELSE 0 END)",
                ),
            ],
            "revenue_rows",
        )
        .unwrap();
        let ctx = datafusion::prelude::SessionContext::new();
        ctx.sql(
            "CREATE TABLE orders AS SELECT 10 AS amount, 'revenue' AS status \
             UNION ALL SELECT 20, 'revenue' UNION ALL SELECT 30, 'other'",
        )
        .await
        .unwrap()
        .collect()
        .await
        .unwrap();
        let batches = ctx.sql(&sql).await.unwrap().collect().await.unwrap();
        let result = batches[0]
            .column(0)
            .as_any()
            .downcast_ref::<datafusion::arrow::array::Int64Array>()
            .unwrap();
        assert_eq!(result.value(0), 2, "sql={sql}");
    }

    #[test]
    fn test_derived_measure_preserves_literal_and_comment_source() {
        let expression = concat!(
            "CASE WHEN status IN ('revenue', 'revenue''s', $$revenue$$, '收益\r\nrevenue') ",
            "THEN revenue /* 收益:\r\norder_count */\r\n",
            "ELSE order_count -- revenue\r\nEND"
        );
        let sql = derived_measure_sql(
            &[
                ("revenue", "SUM(amount)"),
                ("order_count", "COUNT(*)"),
                ("derived", expression),
            ],
            "derived",
        )
        .unwrap();
        let expected = concat!(
            "CASE WHEN status IN ('revenue', 'revenue''s', $$revenue$$, '收益\r\nrevenue') ",
            "THEN (SUM(amount)) /* 收益:\r\norder_count */\r\n",
            "ELSE (COUNT(*)) -- revenue\r\nEND"
        );
        assert_eq!(sql, format!("SELECT {expected} AS derived FROM orders"));
    }

    #[test]
    fn test_derived_measure_resolves_quoted_identifiers() {
        let sql = derived_measure_sql(
            &[
                ("revenue", "SUM(amount)"),
                ("rev\"enue", "COUNT(*)"),
                ("derived", "\"revenue\" + \"rev\"\"enue\" + `revenue`"),
            ],
            "derived",
        )
        .unwrap();
        assert_eq!(
            sql,
            "SELECT (SUM(amount)) + (COUNT(*)) + (SUM(amount)) AS derived FROM orders"
        );
    }

    #[test]
    fn test_derived_measure_does_not_replace_qualified_columns_or_function_names() {
        let expression = "SUM(orders.revenue) + revenue(amount)";
        let sql = derived_measure_sql(
            &[("revenue", "SUM(amount)"), ("derived", expression)],
            "derived",
        )
        .unwrap();
        assert_eq!(sql, format!("SELECT {expression} AS derived FROM orders"));
    }

    #[test]
    fn test_derived_measure_literal_does_not_create_dependency_cycle() {
        let sql = derived_measure_sql(&[("a", "'b'"), ("b", "a + 1")], "b").unwrap();
        assert_eq!(sql, "SELECT ('b') + 1 AS b FROM orders");
        let err =
            derived_measure_sql(&[("a", "b + 1"), ("b", "a + 1")], "a").unwrap_err();
        assert!(err.to_string().contains("possible cycle"), "err={err}");
    }

    #[test]
    fn test_derived_measure_preserves_unparsed_dialect_expression() {
        for (expression, other_name) in [
            ("SUM(amount) # mysql comment\n", "order_count"),
            ("SUM(amount DIV 2)", "order_count"),
            // The self name is not a dependency, and other names must match
            // whole words: `amount` must not match `amount_total`.
            ("SUM(amount_total DIV 2) # revenue\n", "amount"),
            // A measure name is literal text, not regex syntax.
            ("SUM(aaab DIV 2)", "a+b"),
        ] {
            let sql = derived_measure_sql(
                &[(other_name, "COUNT(*)"), ("revenue", expression)],
                "revenue",
            )
            .unwrap();
            assert_eq!(sql, format!("SELECT {expression} AS revenue FROM orders"));
        }

        // An opaque base expression can still be inlined into a parsed one.
        let sql = derived_measure_sql(
            &[("base", "SUM(amount DIV 2)"), ("derived", "base + 1")],
            "derived",
        )
        .unwrap();
        assert_eq!(sql, "SELECT (SUM(amount DIV 2)) + 1 AS derived FROM orders");
    }

    #[test]
    fn test_derived_measure_rejects_ambiguous_unparsed_expression() {
        for expression in [
            "revenue DIV 2",
            "SUM(amount DIV 2) + 'revenue'",
            "SUM(amount) # revenue\n",
        ] {
            let err = derived_measure_sql(
                &[("revenue", "SUM(amount)"), ("derived", expression)],
                "derived",
            )
            .unwrap_err();
            assert!(
                err.to_string().contains("Error parsing measure 'derived'"),
                "expression={expression:?}, err={err}"
            );
        }
    }

    #[test]
    fn test_derived_measure_rejects_references_in_trailing_dialect_clause() {
        for expression in [
            "MAX(amount) KEEP (DENSE_RANK LAST ORDER BY revenue)",
            "order_count STRAIGHT_JOIN revenue",
        ] {
            let err = derived_measure_sql(
                &[
                    ("revenue", "SUM(amount)"),
                    ("order_count", "COUNT(*)"),
                    ("derived", expression),
                ],
                "derived",
            )
            .unwrap_err();
            assert!(
                err.to_string().contains("Error parsing measure 'derived'"),
                "expression={expression:?}, err={err}"
            );
        }
    }

    #[test]
    fn test_derived_measure_preserves_trailing_dialect_clause_without_references() {
        let expression = "MAX(amount) KEEP (DENSE_RANK LAST ORDER BY created_at)";
        let sql = derived_measure_sql(
            &[("revenue", "SUM(amount)"), ("latest_amount", expression)],
            "latest_amount",
        )
        .unwrap();
        assert_eq!(
            sql,
            format!("SELECT {expression} AS latest_amount FROM orders")
        );

        // Whitespace and ordinary SQL comments do not leave unparsed tokens.
        let expression = "revenue /* trailing comment */ -- revenue\r\n ";
        let sql = derived_measure_sql(
            &[("revenue", "SUM(amount)"), ("derived", expression)],
            "derived",
        )
        .unwrap();
        assert_eq!(
            sql,
            "SELECT (SUM(amount)) /* trailing comment */ -- revenue\r\n  AS derived FROM orders"
        );
    }

    #[test]
    fn test_derived_measure_inlined() {
        let mut q = query("OrdersCube");
        q.measures = vec!["avg_order_value".to_string()];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("(SUM(amount))"), "sql={sql}");
        assert!(sql.contains("(COUNT(*))"), "sql={sql}");
        assert!(sql.contains("AS avg_order_value"), "sql={sql}");
    }

    #[test]
    fn test_derived_measure_preserves_dollar_sign() {
        // Regression: regex replacement must not expand `$1`-style sequences
        // in the resolved expression — Postgres parameter placeholders and
        // dollar-quoted strings would otherwise be silently corrupted.
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("amount", "double").build())
                    .build(),
            )
            .cube(
                CubeBuilder::new("DollarCube", "orders")
                    .measure(
                        MeasureBuilder::new("base", "fn($1, $$tag$$)", "number").build(),
                    )
                    .measure(MeasureBuilder::new("derived", "base + 1", "number").build())
                    .build(),
            )
            .build();
        let mut q = query("DollarCube");
        q.measures = vec!["derived".to_string()];
        let sql = cube_query_to_sql(&q, &manifest).unwrap();
        assert!(sql.contains("(fn($1, $$tag$$))"), "sql={sql}");
    }

    #[test]
    fn test_resolve_measures_ignores_unrequested_cycle() {
        // Cycle in measures a/b should not fail a query that only asks for a
        // separate, well-formed measure. resolve_measures walks the transitive
        // closure of the requested measures, so unrelated cycles are skipped.
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("amount", "double").build())
                    .build(),
            )
            .cube(
                CubeBuilder::new("PartiallyBrokenCube", "orders")
                    .measure(
                        MeasureBuilder::new("standalone", "SUM(amount)", "number")
                            .build(),
                    )
                    .measure(MeasureBuilder::new("a", "b + 1", "number").build())
                    .measure(MeasureBuilder::new("b", "a + 1", "number").build())
                    .build(),
            )
            .build();
        let mut q = query("PartiallyBrokenCube");
        q.measures = vec!["standalone".to_string()];
        let sql = cube_query_to_sql(&q, &manifest).unwrap();
        assert!(sql.contains("SUM(amount) AS standalone"), "sql={sql}");
    }

    #[test]
    fn test_derived_measure_alongside_base() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string(), "avg_order_value".to_string()];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("SUM(amount) AS revenue"), "sql={sql}");
        assert!(sql.contains("AS avg_order_value"), "sql={sql}");
    }

    // ── FILTERS ──────────────────────────────────────────────────────────────

    fn filter(dim: &str, op: FilterOperator, value: Option<FilterValue>) -> CubeFilter {
        CubeFilter {
            dimension: dim.to_string(),
            operator: op,
            value,
        }
    }

    #[test]
    fn test_filter_eq() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter("status", FilterOperator::Eq, s("completed"))];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("WHERE status = 'completed'"), "sql={sql}");
    }

    #[test]
    fn test_filter_neq() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter("status", FilterOperator::Neq, s("cancelled"))];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("status <> 'cancelled'"), "sql={sql}");
    }

    #[test]
    fn test_filter_in() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter(
            "status",
            FilterOperator::In,
            list(vec![
                FilterValue::String("a".to_string()),
                FilterValue::String("b".to_string()),
            ]),
        )];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("status IN ('a', 'b')"), "sql={sql}");
    }

    #[test]
    fn test_filter_not_in() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter(
            "status",
            FilterOperator::NotIn,
            list(vec![FilterValue::String("x".to_string())]),
        )];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("status NOT IN ('x')"), "sql={sql}");
    }

    #[test]
    fn test_filter_is_null() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter("status", FilterOperator::IsNull, None)];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("status IS NULL"), "sql={sql}");
    }

    #[test]
    fn test_filter_is_not_null() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter("status", FilterOperator::IsNotNull, None)];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("status IS NOT NULL"), "sql={sql}");
    }

    #[test]
    fn test_filter_contains() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter("status", FilterOperator::Contains, s("comp"))];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("status LIKE '%comp%'"), "sql={sql}");
    }

    #[test]
    fn test_filter_starts_with() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter("status", FilterOperator::StartsWith, s("comp"))];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("status LIKE 'comp%'"), "sql={sql}");
    }

    #[test]
    fn test_filter_numeric_value() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter("status", FilterOperator::Gt, n(100.0))];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("status > 100"), "sql={sql}");
    }

    #[test]
    fn test_filter_uses_dimension_expression() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter("customer_country", FilterOperator::Eq, s("US"))];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("customer.country = 'US'"), "sql={sql}");
    }

    #[test]
    fn test_multiple_filters_joined_with_and() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![
            filter("status", FilterOperator::Eq, s("completed")),
            filter("status", FilterOperator::Neq, s("cancelled")),
        ];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains(" AND "), "sql={sql}");
    }

    // ── Filters on compound dimension expressions ────────────────────────────

    /// Total ARR per output row for `filters`, executed on four accounts:
    ///
    /// | id | region | health | usage_drop | arr | snap       |
    /// |----|--------|--------|------------|-----|------------|
    /// | 1  | EMEA   | 30     | false      | 100 | 2026-01-31 |
    /// | 2  | EMEA   | 90     | true       | 200 | 2026-02-28 |
    /// | 3  | AMER   | 20     | false      | 400 | 2026-03-31 |
    /// | 4  | AMER   | 95     | false      | 800 | 2026-03-31 |
    ///
    /// Accounts 1, 2 and 3 are `at_risk`; account 4 is not.
    async fn account_totals(
        filters: Vec<CubeFilter>,
        month_range: Option<(&str, &str)>,
    ) -> Vec<Option<i64>> {
        let sql = accounts_sql(filters, month_range);
        let ctx = datafusion::prelude::SessionContext::new();
        ctx.sql(
            "CREATE TABLE accounts AS \
             SELECT 'EMEA' AS region, 30 AS health, false AS usage_drop, \
                    100 AS arr, DATE '2026-01-31' AS snap \
             UNION ALL SELECT 'EMEA', 90, true, 200, DATE '2026-02-28' \
             UNION ALL SELECT 'AMER', 20, false, 400, DATE '2026-03-31' \
             UNION ALL SELECT 'AMER', 95, false, 800, DATE '2026-03-31'",
        )
        .await
        .unwrap()
        .collect()
        .await
        .unwrap();
        let batches = ctx.sql(&sql).await.unwrap().collect().await.unwrap();
        batches
            .iter()
            .flat_map(|batch| {
                batch
                    .column_by_name("total")
                    .unwrap()
                    .as_any()
                    .downcast_ref::<datafusion::arrow::array::Int64Array>()
                    .unwrap()
                    .iter()
                    .collect::<Vec<_>>()
            })
            .collect()
    }

    fn accounts_sql(
        filters: Vec<CubeFilter>,
        month_range: Option<(&str, &str)>,
    ) -> String {
        let mut cube = CubeBuilder::new("accounts_cube", "accounts")
            .measure(MeasureBuilder::new("total", "SUM(arr)", "bigint").build())
            .time_dimension(TimeDimensionBuilder::new("snap", "snap", "date").build());
        for (name, expression) in [
            ("region", "region"),
            ("at_risk", "health < 50 OR usage_drop"),
            ("at_risk_split", "(health < 50) OR (usage_drop)"),
            ("low_health", "health < 50"),
            ("low_health_noted", "health < 50 -- red band"),
            ("low_health_hash", "health < 50 # red band"),
            ("qualified", "accounts.region"),
            ("quoted", "\"accounts\".\"re\"\"gion\""),
            ("backticked", "`accounts`.`region`"),
            ("bracketed", "[accounts].[region]"),
            ("region_noted", "region -- sales region"),
        ] {
            cube = cube.dimension(
                CubeDimensionBuilder::new(name, expression, "varchar").build(),
            );
        }
        let manifest = ManifestBuilder::new().cube(cube.build()).build();
        let mut q = query("accounts_cube");
        q.measures = vec!["total".to_string()];
        q.filters = filters;
        if let Some((start, end)) = month_range {
            q.time_dimensions = vec![TimeDimensionFilter {
                dimension: "snap".to_string(),
                granularity: Granularity::Month,
                date_range: Some((start.to_string(), end.to_string())),
            }];
        }
        cube_query_to_sql(&q, &manifest).unwrap()
    }

    fn eq_bool(dim: &str, value: bool) -> CubeFilter {
        filter(dim, FilterOperator::Eq, Some(FilterValue::Bool(value)))
    }

    #[tokio::test]
    async fn test_or_dimension_filter_keeps_other_filters() {
        // Account 3 is the only AMER account at risk.
        for dim in ["at_risk", "at_risk_split"] {
            let filters = vec![
                filter("region", FilterOperator::Eq, s("AMER")),
                eq_bool(dim, true),
            ];
            assert_eq!(account_totals(filters, None).await, [Some(400)], "{dim}");
        }
    }

    #[tokio::test]
    async fn test_or_dimension_filter_keeps_date_range() {
        // One row, for March: account 2 is at risk too, but in February.
        let totals = account_totals(
            vec![eq_bool("at_risk", true)],
            Some(("2026-03-01", "2026-04-01")),
        )
        .await;
        assert_eq!(totals, [Some(400)]);
    }

    #[tokio::test]
    async fn test_or_dimension_filter_eq_false() {
        // Only account 4 is not at risk.
        let totals = account_totals(vec![eq_bool("at_risk", false)], None).await;
        assert_eq!(totals, [Some(800)]);
    }

    #[tokio::test]
    async fn test_comparison_dimension_filter_eq_false() {
        // Accounts 2 and 4. DuckDB rejects the chained `health < 50 = FALSE`,
        // so check the SQL as well as the DataFusion result.
        let filters = vec![eq_bool("low_health", false)];
        assert_eq!(
            accounts_sql(filters.clone(), None),
            "SELECT SUM(arr) AS total FROM accounts WHERE (health < 50) = FALSE"
        );
        assert_eq!(account_totals(filters, None).await, [Some(1000)]);
    }

    #[tokio::test]
    async fn test_filter_on_expression_ending_in_line_comment() {
        // AMER accounts with health >= 50: account 4. The comment must swallow
        // neither the operator nor the filter that follows.
        let filters = vec![
            eq_bool("low_health_noted", false),
            filter("region_noted", FilterOperator::Eq, s("AMER")),
        ];
        assert_eq!(account_totals(filters, None).await, [Some(800)]);
        // DataFusion has no `#` comments (MySQL does), so check the SQL only.
        assert_eq!(
            accounts_sql(vec![eq_bool("low_health_hash", false)], None),
            "SELECT SUM(arr) AS total FROM accounts \
             WHERE (health < 50 # red band\n) = FALSE"
        );
    }

    #[test]
    fn test_every_filter_operator_groups_compound_expression() {
        let one = || Some(FilterValue::Bool(true));
        for (operator, value, expected) in [
            (FilterOperator::Eq, one(), "= TRUE"),
            (FilterOperator::Neq, one(), "<> TRUE"),
            (FilterOperator::Gt, one(), "> TRUE"),
            (FilterOperator::Gte, one(), ">= TRUE"),
            (FilterOperator::Lt, one(), "< TRUE"),
            (FilterOperator::Lte, one(), "<= TRUE"),
            (
                FilterOperator::In,
                list(vec![FilterValue::Bool(true)]),
                "IN (TRUE)",
            ),
            (
                FilterOperator::NotIn,
                list(vec![FilterValue::Bool(true)]),
                "NOT IN (TRUE)",
            ),
            (FilterOperator::Contains, s("x"), "LIKE '%x%'"),
            (FilterOperator::StartsWith, s("x"), "LIKE 'x%'"),
            (FilterOperator::IsNull, None, "IS NULL"),
            (FilterOperator::IsNotNull, None, "IS NOT NULL"),
        ] {
            assert_eq!(
                accounts_sql(vec![filter("at_risk", operator, value)], None),
                format!(
                    "SELECT SUM(arr) AS total FROM accounts \
                     WHERE (health < 50 OR usage_drop) {expected}"
                )
            );
        }
    }

    #[test]
    fn test_filter_on_column_reference_is_not_parenthesized() {
        for (dim, column) in [
            ("region", "region"),
            ("qualified", "accounts.region"),
            ("quoted", "\"accounts\".\"re\"\"gion\""),
            ("backticked", "`accounts`.`region`"),
            ("bracketed", "[accounts].[region]"),
        ] {
            assert_eq!(
                accounts_sql(
                    vec![filter(dim, FilterOperator::Eq, s("AMER"))],
                    Some(("2026-03-01", "2026-04-01")),
                ),
                format!(
                    "SELECT DATE_TRUNC('month', snap) AS snap__month, \
                     SUM(arr) AS total FROM accounts \
                     WHERE snap >= '2026-03-01' AND snap < '2026-04-01' \
                     AND {column} = 'AMER' GROUP BY 1 ORDER BY 1"
                )
            );
        }
    }

    // ── TIME DIMENSION NAME IN dto.dimensions ────────────────────────────────

    #[test]
    fn test_time_dim_name_in_dimensions_no_keyerror() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.dimensions = vec!["created_at".to_string()];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("created_at AS created_at"), "sql={sql}");
        assert!(sql.contains("GROUP BY 1"), "sql={sql}");
    }

    // ── LIMIT / OFFSET ───────────────────────────────────────────────────────

    #[test]
    fn test_limit() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.limit = Some(50);
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.ends_with("LIMIT 50"), "sql={sql}");
    }

    #[test]
    fn test_offset() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.limit = Some(10);
        q.offset = Some(20);
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        assert!(sql.contains("LIMIT 10 OFFSET 20"), "sql={sql}");
    }

    // ── VALIDATION ERRORS ────────────────────────────────────────────────────

    #[test]
    fn test_unknown_cube() {
        let mut q = query("NoSuchCube");
        q.measures = vec!["revenue".to_string()];
        let err = cube_query_to_sql(&q, &orders_manifest()).unwrap_err();
        assert!(err.to_string().contains("not found"), "err={err}");
    }

    #[test]
    fn test_unknown_measure() {
        let mut q = query("OrdersCube");
        q.measures = vec!["no_such_measure".to_string()];
        let err = cube_query_to_sql(&q, &orders_manifest()).unwrap_err();
        assert!(err.to_string().contains("Unknown measure"), "err={err}");
    }

    #[test]
    fn test_unknown_dimension() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.dimensions = vec!["no_dim".to_string()];
        let err = cube_query_to_sql(&q, &orders_manifest()).unwrap_err();
        assert!(err.to_string().contains("Unknown dimension"), "err={err}");
    }

    #[test]
    fn test_unknown_time_dimension() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.time_dimensions = vec![TimeDimensionFilter {
            dimension: "no_td".to_string(),
            granularity: Granularity::Day,
            date_range: None,
        }];
        let err = cube_query_to_sql(&q, &orders_manifest()).unwrap_err();
        assert!(
            err.to_string().contains("Unknown time dimension"),
            "err={err}"
        );
    }

    #[test]
    fn test_unknown_filter_dimension() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter("ghost", FilterOperator::Eq, s("x"))];
        let err = cube_query_to_sql(&q, &orders_manifest()).unwrap_err();
        assert!(
            err.to_string().contains("Unknown filter dimension"),
            "err={err}"
        );
    }

    #[test]
    fn test_empty_projection_rejected() {
        // No measures, no dimensions, no time dimensions → invalid `SELECT  FROM`.
        let q = query("OrdersCube");
        let err = cube_query_to_sql(&q, &orders_manifest()).unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains("at least one measure"), "err={msg}");
    }

    #[test]
    fn test_scalar_filter_without_value_rejected() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter("status", FilterOperator::Eq, None)];
        let err = cube_query_to_sql(&q, &orders_manifest()).unwrap_err();
        assert!(err.to_string().contains("requires a value"), "err={err}");
    }

    #[test]
    fn test_scalar_filter_with_list_value_rejected() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter(
            "status",
            FilterOperator::Eq,
            list(vec![FilterValue::String("a".to_string())]),
        )];
        let err = cube_query_to_sql(&q, &orders_manifest()).unwrap_err();
        assert!(
            err.to_string().contains("requires a scalar value"),
            "err={err}"
        );
    }

    #[test]
    fn test_in_filter_with_empty_list_rejected() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter("status", FilterOperator::In, list(vec![]))];
        let err = cube_query_to_sql(&q, &orders_manifest()).unwrap_err();
        assert!(
            err.to_string().contains("non-empty list value"),
            "err={err}"
        );
    }

    #[test]
    fn test_not_in_filter_with_empty_list_rejected() {
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.filters = vec![filter("status", FilterOperator::NotIn, list(vec![]))];
        let err = cube_query_to_sql(&q, &orders_manifest()).unwrap_err();
        assert!(
            err.to_string().contains("non-empty list value"),
            "err={err}"
        );
    }

    #[test]
    fn test_date_range_bounds_escaped() {
        // dateRange bounds must be quoted via quote_string to defeat injection.
        let mut q = query("OrdersCube");
        q.measures = vec!["revenue".to_string()];
        q.time_dimensions = vec![TimeDimensionFilter {
            dimension: "created_at".to_string(),
            granularity: Granularity::Day,
            date_range: Some((
                "2024-01-01' OR '1'='1".to_string(),
                "2025-01-01".to_string(),
            )),
        }];
        let sql = cube_query_to_sql(&q, &orders_manifest()).unwrap();
        // The embedded single quote should be doubled, not left to break out.
        assert!(
            sql.contains("created_at >= '2024-01-01'' OR ''1''=''1'"),
            "sql={sql}"
        );
        assert!(!sql.contains("created_at >= '2024-01-01' OR "), "sql={sql}");
    }

    // ── quote_value ──────────────────────────────────────────────────────────

    #[test]
    fn test_quote_value() {
        assert_eq!(quote_value(&s("hello")), "'hello'");
        assert_eq!(quote_value(&s("it's")), "'it''s'");
        assert_eq!(quote_value(&n(42.0)), "42");
        assert_eq!(quote_value(&n(2.5)), "2.5");
        assert_eq!(quote_value(&Some(FilterValue::Bool(true))), "TRUE");
        assert_eq!(quote_value(&Some(FilterValue::Bool(false))), "FALSE");
        assert_eq!(quote_value(&None), "NULL");
    }

    // ── JSON deserialization ─────────────────────────────────────────────────

    #[test]
    fn test_deserialize_camel_case() {
        let json = r#"{
            "cube": "OrdersCube",
            "measures": ["revenue"],
            "timeDimensions": [{
                "dimension": "created_at",
                "granularity": "month",
                "dateRange": ["2024-01-01", "2024-12-31"]
            }]
        }"#;
        let q: CubeQuery = serde_json::from_str(json).unwrap();
        assert_eq!(q.cube, "OrdersCube");
        assert_eq!(q.measures, vec!["revenue"]);
        assert_eq!(q.time_dimensions.len(), 1);
        assert_eq!(q.time_dimensions[0].granularity, Granularity::Month);
        assert_eq!(
            q.time_dimensions[0].date_range,
            Some(("2024-01-01".to_string(), "2024-12-31".to_string()))
        );
    }

    #[test]
    fn test_deserialize_date_range_wrong_length_fails() {
        let json = r#"{
            "cube": "x",
            "measures": ["m"],
            "timeDimensions": [{
                "dimension": "d",
                "granularity": "day",
                "dateRange": ["only-one"]
            }]
        }"#;
        let err = serde_json::from_str::<CubeQuery>(json).unwrap_err();
        assert!(err.to_string().contains("exactly 2 elements"), "err={err}");
    }
}
