use std::collections::{HashMap, HashSet};
use std::fmt::Display;
use std::sync::Arc;

use datafusion::common::TableReference;
use datafusion::common::{internal_err, plan_err, Column};
use datafusion::error::Result;
use petgraph::Graph;

use crate::logical_plan::utils::from_qualified_name;
use crate::mdl::{utils, WrenMDL};

use super::manifest::{Cube, JoinType, Model, Relationship};
use super::utils::{
    collect_identifiers, collect_join_keys, qualify_name_from_column_name, quoted,
    to_expr_queue,
};
use crate::mdl::Dataset;

pub struct Lineage {
    pub source_columns_map: HashMap<Column, HashSet<Column>>,
    pub required_fields_map: HashMap<Column, HashSet<Column>>,
    /// The same fields as [Lineage::required_fields_map], each with the relation alias it is read through.
    pub relation_fields_map: HashMap<Column, HashSet<RelationField>>,
    pub required_dataset_topo: HashMap<Column, Graph<RelationNode, DatasetLink>>,
    /// Per model, the models its calculated fields reach through more than one relationship path; see
    /// [RelationScope].
    pub(crate) relation_alias_conflicts: HashMap<String, Arc<HashSet<String>>>,
}

impl Lineage {
    pub fn new(mdl: &WrenMDL) -> Result<Self> {
        let source_columns_map = Lineage::collect_source_columns(mdl)?;
        let relation_alias_conflicts = mdl
            .manifest
            .models
            .iter()
            .map(|model| {
                Ok((
                    model.name().to_string(),
                    Arc::new(relation_alias_conflicts(mdl, model.name())?),
                ))
            })
            .collect::<Result<HashMap<_, _>>>()?;
        let RequiredInfo {
            required_fields_map,
            relation_fields_map,
            required_dataset_topo,
        } = Lineage::collect_required_fields(
            mdl,
            &source_columns_map,
            &relation_alias_conflicts,
        )?;
        Ok(Lineage {
            source_columns_map,
            required_fields_map,
            relation_fields_map,
            required_dataset_topo,
            relation_alias_conflicts,
        })
    }

    fn collect_source_columns(mdl: &WrenMDL) -> Result<HashMap<Column, HashSet<Column>>> {
        let mut source_columns_map = HashMap::new();

        for model in mdl.manifest.models.iter() {
            // Use physical columns for both the normal column and the calculated column
            for column in model.get_physical_columns(false) {
                if column.is_calculated {
                    let expr: &String = match column.expression {
                        Some(ref exp) => exp,
                        None => {
                            return plan_err!(
                                "calculated field should have expression: {}",
                                column.name()
                            )
                        }
                    };
                    let source_columns = collect_identifiers(expr)?;
                    let qualified_name =
                        from_qualified_name(mdl, model.name(), column.name());
                    // Insert the column even when its expression reads no column
                    // (a literal), so the lineage still analyzes it.
                    let sources = source_columns_map
                        .entry(qualified_name)
                        .or_insert(HashSet::new());
                    source_columns.iter().for_each(|source_column| {
                        sources.insert(Column::new(
                            Some(TableReference::full(
                                mdl.catalog(),
                                mdl.schema(),
                                model.name(),
                            )),
                            &source_column.name,
                        ));
                    });
                // relationship columns are not a physical column
                } else if column.relationship.is_none() {
                    let qualified_name =
                        from_qualified_name(mdl, model.name(), column.name());
                    source_columns_map.insert(qualified_name, HashSet::new());
                }
            }
        }
        Ok(source_columns_map)
    }
    fn collect_required_fields(
        mdl: &WrenMDL,
        source_columns_map: &HashMap<Column, HashSet<Column>>,
        relation_alias_conflicts: &HashMap<String, Arc<HashSet<String>>>,
    ) -> Result<RequiredInfo> {
        let mut required_fields_map: HashMap<Column, HashSet<Column>> = HashMap::new();
        let mut relation_fields_map: HashMap<Column, HashSet<RelationField>> =
            HashMap::new();
        let mut required_dataset_topo: HashMap<Column, Graph<RelationNode, DatasetLink>> =
            HashMap::new();
        let mut pending_fields = Vec::new();
        for (column, source_columns) in source_columns_map.iter() {
            let Some(relation) = column.clone().relation else {
                return internal_err!("relation not found: {}", column);
            };
            let current_relation = match relation {
                TableReference::Bare { table } => {
                    TableReference::full(mdl.catalog(), mdl.schema(), table)
                }
                TableReference::Partial { schema, table } => {
                    TableReference::full(mdl.catalog(), schema, table)
                }
                TableReference::Full {
                    catalog,
                    schema,
                    table,
                } => TableReference::full(catalog, schema, table),
            };

            let Some(column_ref) = mdl.get_column_reference(column) else {
                return internal_err!("column not found: {}", column);
            };

            // Only analyze the calculated field and the relationship field
            if !column_ref.column.is_calculated
                || column_ref.column.relationship.is_some()
            {
                continue;
            }

            let mut directed_graph: Graph<RelationNode, DatasetLink> = Graph::new();
            let root = RelationScope::root(
                column_ref.dataset.name(),
                relation_alias_conflicts
                    .get(column_ref.dataset.name())
                    .cloned()
                    .unwrap_or_default(),
            );
            let root_vertex = directed_graph.add_node(RelationNode::new(
                column_ref.dataset.clone(),
                root.alias.clone(),
                vec![],
            ));
            let mut node_index_map = HashMap::from([(root.alias.clone(), root_vertex)]);

            // The joins are planned in the order their relationships are first walked, so walk the source
            // columns in a fixed order rather than the set's.
            let mut source_columns: Vec<_> = source_columns.iter().collect();
            source_columns.sort_by_key(|c| c.flat_name());
            for source_column in source_columns {
                let mut expr_parts = to_expr_queue(source_column.clone());
                let mut relation_ref = current_relation.clone();
                let mut scope = root.clone();
                let mut left_vertex = root_vertex;
                while let Some(ident) = expr_parts.pop_front() {
                    let Some(source_column_ref) = mdl.get_column_reference(&Column::new(
                        Some(relation_ref.clone()),
                        ident.clone(),
                    )) else {
                        return plan_err!("source column not found: {}", ident);
                    };
                    match source_column_ref.dataset {
                        Dataset::Model(_) => {
                            if let Some(rs) =
                                source_column_ref.column.relationship.clone()
                            {
                                let Some(rs_rf) = mdl.get_relationship(&rs) else {
                                    return plan_err!(
                                        "relationship not found: {}",
                                        source_column
                                    );
                                };
                                let Some(related_model_name) = rs_rf
                                    .models
                                    .iter()
                                    .find(|m| m != &relation_ref.table())
                                    .cloned()
                                else {
                                    return plan_err!(
                                        "self relationship is not supported: {}",
                                        source_column
                                    );
                                };
                                if related_model_name != source_column_ref.column.r#type {
                                    return plan_err!(
                                        "invalid relationship type: {}",
                                        source_column
                                    );
                                }
                                let target = scope.step(mdl, &ident, &related_model_name);

                                for ident in collect_identifiers(&rs_rf.condition)? {
                                    let field = Column::from_qualified_name(format!(
                                        "{}.{}.{}",
                                        quoted(mdl.catalog()),
                                        quoted(mdl.schema()),
                                        qualify_name_from_column_name(&ident)
                                    ));
                                    let alias = [&scope, &target]
                                        .into_iter()
                                        .find(|s| {
                                            field
                                                .relation
                                                .as_ref()
                                                .is_some_and(|r| r.table() == s.model)
                                        })
                                        .map(|s| s.alias.clone());
                                    if let Some(alias) = alias {
                                        relation_fields_map
                                            .entry(column.clone())
                                            .or_default()
                                            .insert(RelationField::new(
                                                alias,
                                                field.clone(),
                                            ));
                                    }
                                    required_fields_map
                                        .entry(column.clone())
                                        .or_default()
                                        .insert(field);
                                }

                                let Some(related_model) =
                                    mdl.get_model(&related_model_name)
                                else {
                                    return plan_err!(
                                        "model not found: {}",
                                        related_model_name
                                    );
                                };
                                let right_vertex = *node_index_map
                                    .entry(target.alias.clone())
                                    .or_insert_with(|| {
                                        directed_graph.add_node(RelationNode::new(
                                            Dataset::Model(Arc::clone(&related_model)),
                                            target.alias.clone(),
                                            target.path.clone(),
                                        ))
                                    });
                                directed_graph[right_vertex]
                                    .ensure_same_path(&root.model, &target.path)?;
                                if directed_graph
                                    .find_edge(left_vertex, right_vertex)
                                    .is_none()
                                {
                                    let link = get_dataset_link_revers_if_need(
                                        source_column_ref.dataset.clone(),
                                        rs_rf,
                                    );
                                    let link = link.through_aliases(&scope, &target)?;
                                    directed_graph.add_edge(
                                        left_vertex,
                                        right_vertex,
                                        link,
                                    );
                                }

                                relation_ref = TableReference::full(
                                    mdl.catalog(),
                                    mdl.schema(),
                                    related_model_name,
                                );
                                scope = target;
                                left_vertex = right_vertex;
                            } else {
                                if !expr_parts.is_empty() {
                                    return plan_err!(
                                        "invalid relationship chain: {}",
                                        source_column
                                    );
                                }
                                let value = Column::new(
                                    Some(relation_ref.clone()),
                                    source_column_ref.column.name(),
                                );
                                if source_column_ref.column.is_calculated {
                                    pending_fields.push((
                                        value.clone(),
                                        scope.alias.clone(),
                                        column,
                                    ));
                                }
                                relation_fields_map
                                    .entry(column.clone())
                                    .or_default()
                                    .insert(RelationField::new(
                                        scope.alias.clone(),
                                        value.clone(),
                                    ));
                                required_fields_map
                                    .entry(column.clone())
                                    .or_default()
                                    .insert(value);
                            }
                        }
                    }
                }
            }
            if !utils::is_dag(&directed_graph) {
                return plan_err!("cyclic dependency detected: {}", column);
            }
            // A calculated column whose expression reads no column (a literal such
            // as `'online'`) still needs an entry: it requires no field.
            required_fields_map.entry(column.clone()).or_default();
            relation_fields_map.entry(column.clone()).or_default();
            required_dataset_topo.insert(column.clone(), directed_graph);
        }

        // resolve pending fields
        while let Some((value, alias, source_column)) = pending_fields.pop() {
            consume_pending_relation_field(
                mdl,
                &mut relation_fields_map,
                &value,
                &alias,
                source_column,
                &mut HashSet::new(),
            )?;
            consume_pending_field(
                mdl,
                &mut required_fields_map,
                value,
                source_column,
                &mut HashSet::new(),
            )?;
        }

        Ok(RequiredInfo {
            required_fields_map,
            relation_fields_map,
            required_dataset_topo,
        })
    }
}

/// A calculated field reached again while its own fields are being resolved reads itself. Its relationship
/// path can still be acyclic, as `a.total = b.a.total` joins `a` again under the alias of the path `b.a`.
fn enter_pending_field(expanding: &mut HashSet<Column>, value: &Column) -> Result<()> {
    if !expanding.insert(value.clone()) {
        return plan_err!("cyclic dependency detected: {}", value);
    }
    Ok(())
}

fn consume_pending_field(
    mdl: &WrenMDL,
    required_fields_map: &mut HashMap<Column, HashSet<Column>>,
    value: Column,
    source_column: &Column,
    expanding: &mut HashSet<Column>,
) -> Result<()> {
    enter_pending_field(expanding, &value)?;
    let Some(fields) = required_fields_map.get_mut(&value) else {
        return plan_err!("pending field not found: {}", value);
    };
    for field in fields.clone() {
        let Some(source_column_ref) = mdl.get_column_reference(&field) else {
            return plan_err!("source column not found: {}", field);
        };
        if source_column_ref.column.is_calculated {
            consume_pending_field(mdl, required_fields_map, field, &value, expanding)?;
        } else {
            required_fields_map
                .entry(source_column.clone())
                .or_default()
                .insert(field);
        }
    }
    expanding.remove(&value);
    Ok(())
}

/// Mirrors [consume_pending_field] for [Lineage::relation_fields_map]: a calculated field read through `alias`
/// brings its own source fields, and those of its own model are read through the same alias.
fn consume_pending_relation_field(
    mdl: &WrenMDL,
    relation_fields_map: &mut HashMap<Column, HashSet<RelationField>>,
    value: &Column,
    alias: &str,
    source_column: &Column,
    expanding: &mut HashSet<Column>,
) -> Result<()> {
    enter_pending_field(expanding, value)?;
    let Some(fields) = relation_fields_map.get(value).cloned() else {
        return plan_err!("pending field not found: {}", value);
    };
    let value_model = value.relation.as_ref().map(|r| r.table());
    for field in fields {
        let Some(source_column_ref) = mdl.get_column_reference(&field.column) else {
            return plan_err!("source column not found: {}", field.column);
        };
        // A field of the pending field's own model is read through the alias the pending field is read
        // through. An alias equal to a model's name always means that model joined under its own name:
        // RelationScope::step never gives a path an alias that names a model.
        let field_alias = if Some(field.alias.as_str()) == value_model {
            alias.to_string()
        } else {
            field.alias.clone()
        };
        if source_column_ref.column.is_calculated {
            consume_pending_relation_field(
                mdl,
                relation_fields_map,
                &field.column,
                &field_alias,
                value,
                expanding,
            )?;
        } else {
            relation_fields_map
                .entry(source_column.clone())
                .or_default()
                .insert(RelationField::new(field_alias, field.column));
        }
    }
    expanding.remove(value);
    Ok(())
}

struct RequiredInfo {
    required_fields_map: HashMap<Column, HashSet<Column>>,
    relation_fields_map: HashMap<Column, HashSet<RelationField>>,
    required_dataset_topo: HashMap<Column, Graph<RelationNode, DatasetLink>>,
}

/// A field a calculated field needs, and the relation alias it is read through.
#[derive(PartialEq, Eq, Hash, Debug, Clone)]
pub struct RelationField {
    pub alias: String,
    /// Qualified by the model the field belongs to.
    pub column: Column,
}

impl RelationField {
    fn new(alias: String, column: Column) -> Self {
        Self { alias, column }
    }
}

/// A dataset joined into a calculated field's plan, under the alias of the relationship path that reaches it.
#[derive(PartialEq, Eq, Hash, Debug, Clone)]
pub struct RelationNode {
    pub dataset: Dataset,
    pub alias: String,
    /// The relationship columns from the calculated field's model to the dataset; empty for that model.
    pub path: Vec<String>,
}

impl RelationNode {
    pub fn new(dataset: Dataset, alias: String, path: Vec<String>) -> Self {
        Self {
            dataset,
            alias,
            path,
        }
    }

    /// An alias names one join, so two paths that come out with the same alias cannot both be planned: fail
    /// instead of joining one for the other. Path aliases are hashes (see [relation_path_alias]), so this guards
    /// against a hash collision rather than any pair of names. `root` is the model the paths start from.
    pub(crate) fn ensure_same_path(&self, root: &str, path: &[String]) -> Result<()> {
        if self.path != path {
            let qualified = |path: &[String]| {
                std::iter::once(root)
                    .chain(path.iter().map(String::as_str))
                    .collect::<Vec<_>>()
                    .join(".")
            };
            return plan_err!(
                "relationship paths {} and {} are both joined as {}; rename a relationship column of {}",
                qualified(&self.path),
                qualified(path),
                self.alias,
                root
            );
        }
        Ok(())
    }
}

/// Where a relationship path from a calculated field's model ends: the model reached and the alias it is joined
/// under.
///
/// A path joins each model under the model's own name while every relationship column on it is named after the
/// model it reaches, which is how the plan has always named them. Once a column is named otherwise (a second
/// relationship to the same model, say), the rest of the path is joined under an alias of its own, so each
/// relationship gets its own join. See [relation_path_alias] for how that alias is made.
///
/// Joining a model under its own name works only while one path reaches it: a model that the same model's
/// calculated fields reach along two paths named after their models (`profile` and `customer.profile` from
/// `orders`), or that a path leads back to the model itself, is joined under a path alias in every case.
#[derive(Debug, Clone)]
pub(crate) struct RelationScope {
    pub alias: String,
    pub model: String,
    /// The model the path starts from.
    root: String,
    path: Vec<String>,
    conflicts: Arc<HashSet<String>>,
}

impl RelationScope {
    /// `conflicts` are the models `model` reaches along more than one path, from [Lineage::relation_alias_conflicts].
    pub(crate) fn root(model: &str, conflicts: Arc<HashSet<String>>) -> Self {
        Self {
            alias: model.to_string(),
            model: model.to_string(),
            root: model.to_string(),
            path: vec![],
            conflicts,
        }
    }

    pub(crate) fn is_aliased(&self) -> bool {
        self.alias != self.model
    }

    /// The scope reached through the relationship column `column`, which points at `target`.
    pub(crate) fn step(&self, mdl: &WrenMDL, column: &str, target: &str) -> Self {
        let mut path = self.path.clone();
        path.push(column.to_string());
        let alias =
            if !self.is_aliased() && column == target && !self.conflicts.contains(target)
            {
                target.to_string()
            } else {
                relation_path_alias(mdl, &self.root, &path)
            };
        Self {
            alias,
            model: target.to_string(),
            root: self.root.clone(),
            path,
            conflicts: Arc::clone(&self.conflicts),
        }
    }

    /// The name a column of this scope's model takes once joined: under an alias it is prefixed with the alias,
    /// so the same column reached through two relationships stays two columns.
    pub(crate) fn column_name(&self, column: &str) -> String {
        aliased_column_name(&self.alias, &self.model, column)
    }
}

const RELATION_PATH_ALIAS_PREFIX: &str = "__rel_";
const RELATION_PATH_ALIAS_DIGITS: usize = 13;

/// The alias a relationship path from `root` is joined under when it is not joined under its model's name:
/// `__rel_` and 13 base-36 digits of a hash of `root` and `path`, 19 bytes whatever the path. A path alias
/// once was the path itself, which grows with every step (and three bytes a character for CJK names), while
/// Postgres truncates identifiers past 63 bytes and Oracle before 12.2 refuses them past 30.
///
/// The alias depends on the root and the path only, so every place that walks a path names it alike without
/// sharing state: the lineage of each calculated field, the merged graph of a model's calculated fields, and
/// the rewrite of a calculated field's expression. A numbered alias would need a table of every path of the
/// model, and adding a calculated field would renumber the joins of the others. The root is hashed too, so
/// paths of two models stay apart where a nested calculated field brings its own aliases along.
///
/// The hash is FNV-1a, written out here so the alias is the same on every run and every Rust version. Two
/// paths that hashed alike would meet in [RelationNode::ensure_same_path] and fail rather than share a join.
/// An alias never equals a model or view name, which would shadow that dataset joined under its own name, nor
/// a `__relation__N` subquery alias, which has no `_` after `__rel`.
fn relation_path_alias(mdl: &WrenMDL, root: &str, path: &[String]) -> String {
    (0u64..)
        .map(|salt| {
            let mut hash = Fnv1a::default();
            hash.write(&salt.to_le_bytes());
            for part in std::iter::once(root).chain(path.iter().map(String::as_str)) {
                hash.write(&(part.len() as u64).to_le_bytes());
                hash.write(part.as_bytes());
            }
            format!(
                "{RELATION_PATH_ALIAS_PREFIX}{}",
                base36(hash.finish(), RELATION_PATH_ALIAS_DIGITS)
            )
        })
        .find(|alias| mdl.get_model(alias).is_none() && mdl.get_view(alias).is_none())
        .expect("an unbounded salt finds an alias no dataset is named")
}

struct Fnv1a(u64);

impl Default for Fnv1a {
    fn default() -> Self {
        Self(0xcbf2_9ce4_8422_2325)
    }
}

impl Fnv1a {
    fn write(&mut self, bytes: &[u8]) {
        for byte in bytes {
            self.0 ^= u64::from(*byte);
            self.0 = self.0.wrapping_mul(0x0100_0000_01b3);
        }
    }

    fn finish(&self) -> u64 {
        self.0
    }
}

/// `value` in base 36, zero-padded to `width` digits.
fn base36(mut value: u64, width: usize) -> String {
    const DIGITS: &[u8; 36] = b"0123456789abcdefghijklmnopqrstuvwxyz";
    let mut digits = vec![b'0'; width];
    for digit in digits.iter_mut().rev() {
        *digit = DIGITS[(value % 36) as usize];
        value /= 36;
    }
    debug_assert_eq!(value, 0, "{width} base-36 digits hold a u64");
    String::from_utf8(digits).expect("base-36 digits are ASCII")
}

/// The models that `model`'s calculated fields reach along more than one path of relationship columns named
/// after their models, and `model` itself when such a path leads back to it.
fn relation_alias_conflicts(mdl: &WrenMDL, model: &str) -> Result<HashSet<String>> {
    let Some(root) = mdl.get_model(model) else {
        return Ok(HashSet::new());
    };
    let mut paths: HashMap<String, HashSet<Vec<String>>> = HashMap::new();
    for column in root.get_physical_columns(false) {
        let Some(expression) =
            column.expression.as_ref().filter(|_| column.is_calculated)
        else {
            continue;
        };
        for source_column in collect_identifiers(expression)? {
            let mut current = root.name().to_string();
            let mut path = vec![];
            for ident in to_expr_queue(source_column) {
                let Some(target) = mdl
                    .get_model(&current)
                    .and_then(|m| m.get_column(&ident))
                    .and_then(|c| c.relationship.clone())
                    .and_then(|r| mdl.get_relationship(&r))
                    .and_then(|r| r.models.iter().find(|m| **m != current).cloned())
                else {
                    break;
                };
                if ident != target {
                    break;
                }
                path.push(ident);
                paths
                    .entry(target.clone())
                    .or_default()
                    .insert(path.clone());
                current = target;
            }
        }
    }
    Ok(paths
        .into_iter()
        .filter(|(target, paths)| paths.len() > 1 || target == model)
        .map(|(target, _)| target)
        .collect())
}

/// The most bytes a column renamed by [aliased_column_name] takes, as many as a relation alias may: Oracle
/// before 12.2 refuses identifiers past 30 bytes, and Postgres truncates them past 63, which made two renamed
/// columns that differ only past the 63rd byte one ambiguous column.
pub(crate) const RELATION_COLUMN_NAME_LIMIT: usize = 30;
const RELATION_COLUMN_HASH_DIGITS: usize = RELATION_COLUMN_NAME_LIMIT
    - RELATION_PATH_ALIAS_PREFIX.len()
    - RELATION_PATH_ALIAS_DIGITS
    - 2;

/// See [RelationScope::column_name]. Under an alias, a column is renamed `<alias>__<column>` when that is shorter
/// than [RELATION_COLUMN_NAME_LIMIT], and `<alias>__` and base-36 digits of a hash of the column otherwise, which
/// is exactly the limit. The two forms differ in length, so they never meet; two columns of one model that hash
/// alike are refused by [aliased_column_names].
///
/// The name depends on the alias and the column only, so the lineage, the planner and the rewrite of an
/// expression name a column alike without sharing state. The model's own name of a renamed column is read back
/// from the map [aliased_column_names] builds, never from the renamed column itself.
pub(crate) fn aliased_column_name(alias: &str, model: &str, column: &str) -> String {
    if alias == model {
        return column.to_string();
    }
    let readable = format!("{alias}__{column}");
    if readable.len() < RELATION_COLUMN_NAME_LIMIT {
        return readable;
    }
    let mut hash = Fnv1a::default();
    hash.write(column.as_bytes());
    let digits = base36(
        hash.finish() % 36u64.pow(RELATION_COLUMN_HASH_DIGITS as u32),
        RELATION_COLUMN_HASH_DIGITS,
    );
    debug_assert_eq!(
        alias.len() + 2 + digits.len(),
        RELATION_COLUMN_NAME_LIMIT,
        "{alias} is not a relation path alias"
    );
    format!("{alias}__{digits}")
}

/// The names `columns` of `model` take joined under `alias`, each with the model's own name of it, in the
/// order given. Fails if two columns would take one name.
pub(crate) fn aliased_column_names<'a>(
    alias: &str,
    model: &str,
    columns: impl IntoIterator<Item = &'a str>,
) -> Result<Vec<(String, &'a str)>> {
    let mut seen: HashMap<String, &str> = HashMap::new();
    columns
        .into_iter()
        .map(|column| {
            let name = aliased_column_name(alias, model, column);
            if let Some(other) = seen.insert(name.clone(), column) {
                if other != column {
                    return plan_err!(
                        "Columns '{other}' and '{column}' of model '{model}' are both named '{name}' when joined as '{alias}'"
                    );
                }
            }
            Ok((name, column))
        })
        .collect()
}

#[derive(PartialEq, Eq, Hash, Debug, Clone)]
pub struct DatasetLink {
    pub join_type: JoinType,
    pub condition: String,
}

impl DatasetLink {
    fn new(join_type: JoinType, condition: String) -> Self {
        DatasetLink {
            join_type,
            condition,
        }
    }
}

impl DatasetLink {
    /// The link with its condition written against the aliases its two ends are joined under.
    fn through_aliases(
        self,
        source: &RelationScope,
        target: &RelationScope,
    ) -> Result<Self> {
        if !source.is_aliased() && !target.is_aliased() {
            return Ok(self);
        }
        let alias_key = |column: &Column| -> Result<String> {
            let Some((table, name)) = column.name.rsplit_once('.') else {
                return plan_err!("join key must be qualified: {}", column.name);
            };
            // The two ends are different models: a self relationship is refused before a link is made.
            let Some(scope) = [target, source].into_iter().find(|s| s.model == table)
            else {
                return plan_err!(
                    "join key {} is not of {} or {}",
                    column.name,
                    source.model,
                    target.model
                );
            };
            Ok(format!(
                "{}.{}",
                quoted(&scope.alias),
                quoted(&scope.column_name(name))
            ))
        };
        // A condition that is not a conjunction of equalities is kept as written: the join that needs it
        // parses it again when planned and reports it there, so a field no query reads does not fail analysis.
        let Ok(keys) = collect_join_keys(&self.condition) else {
            return Ok(self);
        };
        let condition = keys
            .iter()
            .map(|(l, r)| Ok(format!("{} = {}", alias_key(l)?, alias_key(r)?)))
            .collect::<Result<Vec<_>>>()?
            .join(" AND ");
        Ok(DatasetLink::new(self.join_type, condition))
    }
}

impl Display for DatasetLink {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} ON {}", self.join_type, self.condition)
    }
}

/// Validate every cube in the manifest:
/// 1. `base_object` must point to an existing Model or View.
/// 2. Derived-measure expressions must not form a cycle.
/// 3. Every level in each hierarchy must reference a defined dimension or time_dimension.
pub(super) fn validate_cubes(mdl: &WrenMDL) -> Result<()> {
    for cube in mdl.manifest.cubes.iter() {
        let base_model = mdl.get_model(&cube.base_object);
        if base_model.is_none() && mdl.get_view(&cube.base_object).is_none() {
            return plan_err!(
                "Cube '{}': baseObject '{}' is not a defined Model or View",
                cube.name,
                cube.base_object
            );
        }

        validate_measure_cycles(cube, base_model.as_deref())?;

        let all_dim_names: HashSet<&str> = cube
            .dimensions
            .iter()
            .map(|d| d.name.as_str())
            .chain(cube.time_dimensions.iter().map(|td| td.name.as_str()))
            .collect();
        for (hierarchy_name, levels) in &cube.hierarchies {
            for level in levels {
                if !all_dim_names.contains(level.as_str()) {
                    return plan_err!(
                        "Cube '{}': hierarchy '{}' references unknown dimension '{}'",
                        cube.name,
                        hierarchy_name,
                        level
                    );
                }
            }
        }
    }
    Ok(())
}

/// `base_model` is the cube's base model, or `None` when the base object is a view.
fn validate_measure_cycles(cube: &Cube, base_model: Option<&Model>) -> Result<()> {
    let mut graph: Graph<&str, ()> = Graph::new();
    let mut node_map: HashMap<&str, _> = HashMap::new();
    for measure in cube.measures.iter() {
        let idx = graph.add_node(measure.name.as_str());
        node_map.insert(measure.name.as_str(), idx);
    }

    let measure_names: HashSet<&str> = node_map.keys().copied().collect();

    for measure in cube.measures.iter() {
        let identifiers = collect_identifiers(&measure.expression)?;
        for ident in &identifiers {
            // A measure's own name inside its expression reads the base object's
            // column, as `cube::find_measure_refs` resolves it at query time. Views
            // declare no columns, so the reference is assumed to be a view column.
            let reads_base_column = ident.name == measure.name
                && base_model.is_none_or(|model| model.get_column(&ident.name).is_some());
            if measure_names.contains(ident.name.as_str()) && !reads_base_column {
                let from = node_map[measure.name.as_str()];
                let to = node_map[ident.name.as_str()];
                graph.add_edge(from, to, ());
            }
        }
    }

    if !utils::is_dag(&graph) {
        return plan_err!(
            "Cube '{}': circular dependency detected in measure expressions",
            cube.name
        );
    }
    Ok(())
}

fn get_dataset_link_revers_if_need(
    source: Dataset,
    rs: Arc<Relationship>,
) -> DatasetLink {
    let join_type = if rs.models[0] == source.name() {
        rs.join_type
    } else {
        match rs.join_type {
            JoinType::OneToMany => JoinType::ManyToOne,
            JoinType::ManyToOne => JoinType::OneToMany,
            _ => rs.join_type,
        }
    };
    DatasetLink::new(join_type, rs.condition.clone())
}

#[cfg(test)]
mod test {
    use datafusion::common::TableReference;
    use datafusion::common::{Column, Spans};
    use datafusion::error::Result;
    use std::collections::{HashMap, HashSet};
    use std::sync::Arc;

    use crate::mdl::builder::{
        ColumnBuilder, CubeBuilder, CubeDimensionBuilder, ManifestBuilder,
        MeasureBuilder, ModelBuilder, RelationshipBuilder, TimeDimensionBuilder,
        ViewBuilder,
    };
    use crate::mdl::context::Mode;
    use crate::mdl::lineage::{relation_path_alias, Lineage, RelationNode};
    use crate::mdl::manifest::JoinType;
    use crate::mdl::AnalyzedWrenMDL;
    use crate::mdl::Dataset;
    use crate::mdl::WrenMDL;

    #[test]
    fn test_collect_source_columns() -> Result<()> {
        let manifest = ManifestBuilder::new()
            .model(
                model_a()
                    .column(
                        ColumnBuilder::new("a1_concat_native", "varchar")
                            .expression("a1 || a2")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("a1_concat_id", "varchar")
                            .expression("a1 || id")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("a1_concat_b1", "varchar")
                            .expression("a1 || b.b1")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("a1_concat_c1", "varchar")
                            .expression("a1 || b.c.c1")
                            .build(),
                    )
                    .column(ColumnBuilder::new_relationship("b", "b", "a_b").build())
                    .build(),
            )
            .model(
                model_b()
                    .column(ColumnBuilder::new_relationship("c", "c", "b_c").build())
                    .column(
                        ColumnBuilder::new_calculated("c1", "varchar")
                            .expression("c.c1")
                            .build(),
                    )
                    .build(),
            )
            .model(model_c().build())
            .relationship(
                RelationshipBuilder::new("a_b")
                    .model("a")
                    .model("b")
                    .join_type(JoinType::OneToOne)
                    .condition("a.a1 = b.a1")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("b_c")
                    .model("b")
                    .model("c")
                    .join_type(JoinType::OneToOne)
                    .condition("b.b1 = c.b1")
                    .build(),
            )
            .build();

        let wren_mdl = WrenMDL::new(manifest);
        let lineage = Lineage::new(&wren_mdl)?;
        assert_eq!(lineage.source_columns_map.len(), 13);
        assert_eq!(
            lineage
                .source_columns_map
                .get(&Column::from_qualified_name("wrenai.public.a.a1_concat_id"))
                .unwrap()
                .len(),
            2
        );
        let a1_concat_b1 = lineage
            .source_columns_map
            .get(&Column::from_qualified_name("wrenai.public.a.a1_concat_b1"))
            .unwrap();
        assert_eq!(a1_concat_b1.len(), 2);
        assert!(a1_concat_b1.contains(&Column {
            relation: Some(TableReference::full("wrenai", "public", "a")),
            name: "b.b1".to_string(),
            spans: Spans::new(),
        }));

        let a1_concat_c1 = lineage
            .source_columns_map
            .get(&Column::from_qualified_name("wrenai.public.a.a1_concat_c1"))
            .unwrap();
        assert_eq!(a1_concat_c1.len(), 2);
        assert!(a1_concat_c1.contains(&Column {
            relation: Some(TableReference::full("wrenai", "public", "a")),
            name: "b.c.c1".to_string(),
            spans: Spans::new(),
        }));
        Ok(())
    }

    #[test]
    fn test_case_sensitive() -> Result<()> {
        let manifest = ManifestBuilder::new()
            .model(
                model_a_upper_case()
                    .column(
                        ColumnBuilder::new("A1_concat_native", "varchar")
                            .expression("A1 || A2")
                            .build(),
                    )
                    .build(),
            )
            .model(
                model_b()
                    .column(ColumnBuilder::new_relationship("A", "A", "a_b").build())
                    .column(
                        ColumnBuilder::new_calculated("a_id", "varchar")
                            .expression(r#""A"."Id""#)
                            .build(),
                    )
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("a_b")
                    .model("A")
                    .model("b")
                    .join_type(JoinType::OneToOne)
                    .condition(r#""A"."A1" = b.a1"#)
                    .build(),
            )
            .build();
        let wren_mdl = WrenMDL::new(manifest);
        let lineage = Lineage::new(&wren_mdl)?;
        assert_eq!(lineage.source_columns_map.len(), 7);
        assert!(lineage
            .source_columns_map
            .contains_key(&Column::from_qualified_name(r#"wrenai.public."A"."A1""#)));

        assert!(lineage
            .source_columns_map
            .contains_key(&Column::from_qualified_name(
                r#"wrenai.public."A"."A1_concat_native""#
            )));

        let a1_concat_c1 = lineage
            .required_fields_map
            .get(&Column::from_qualified_name("wrenai.public.b.a_id"))
            .unwrap();
        let expected: HashSet<Column> = HashSet::from([
            Column::from_qualified_name(r#"wrenai.public."A"."A1""#),
            Column::from_qualified_name(r#"wrenai.public."A"."Id""#),
            Column::from_qualified_name("wrenai.public.b.a1"),
        ]);
        assert_eq!(a1_concat_c1.len(), 3);
        assert_eq!(a1_concat_c1, &expected);

        Ok(())
    }

    #[test]
    fn test_collect_required_fields() -> Result<()> {
        let manifest = ManifestBuilder::new()
            .model(
                model_a()
                    .column(
                        ColumnBuilder::new("a1_concat_native", "varchar")
                            .expression("a1 || a2")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("a1_concat_id", "varchar")
                            .expression("a1 || id")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("a1_concat_b1", "varchar")
                            .expression("a1 || b.b1")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("a1_concat_c1", "varchar")
                            .expression("a1 || b.c.c1")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("b_c1", "varchar")
                            .expression("b.c1")
                            .build(),
                    )
                    .column(ColumnBuilder::new_relationship("b", "b", "a_b").build())
                    .build(),
            )
            .model(
                model_b()
                    .column(ColumnBuilder::new_relationship("c", "c", "b_c").build())
                    .column(ColumnBuilder::new_relationship("a", "a", "a_b").build())
                    .column(
                        ColumnBuilder::new_calculated("c1", "varchar")
                            .expression("c.c1")
                            .build(),
                    )
                    .column(
                        ColumnBuilder::new_calculated("a_id_concat_c1", "varchar")
                            .expression("a.id || c.c1")
                            .build(),
                    )
                    .build(),
            )
            .model(model_c().build())
            .relationship(
                RelationshipBuilder::new("a_b")
                    .model("a")
                    .model("b")
                    .join_type(JoinType::OneToOne)
                    .condition("a.a1 = b.a1")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("b_c")
                    .model("b")
                    .model("c")
                    .join_type(JoinType::OneToOne)
                    .condition("b.b1 = c.b1")
                    .build(),
            )
            .build();
        let wren_mdl = WrenMDL::new(manifest);
        let lineage = Lineage::new(&wren_mdl)?;
        assert_eq!(lineage.required_fields_map.len(), 6);
        assert_eq!(
            lineage
                .required_fields_map
                .get(&Column::from_qualified_name("wrenai.public.a.a1_concat_id"))
                .unwrap()
                .len(),
            2
        );

        let a1_concat_b1 = lineage
            .required_fields_map
            .get(&Column::from_qualified_name("wrenai.public.a.a1_concat_b1"))
            .unwrap();
        let expected: HashSet<Column> = HashSet::from([
            Column::from_qualified_name("wrenai.public.a.a1"),
            Column::from_qualified_name("wrenai.public.b.a1"),
            Column::from_qualified_name("wrenai.public.b.b1"),
        ]);
        assert_eq!(a1_concat_b1.len(), 3);
        assert_eq!(a1_concat_b1, &expected);

        let a1_concat_c1 = lineage
            .required_fields_map
            .get(&Column::from_qualified_name("wrenai.public.a.a1_concat_c1"))
            .unwrap();
        let expected: HashSet<Column> = HashSet::from([
            Column::from_qualified_name("wrenai.public.a.a1"),
            Column::from_qualified_name("wrenai.public.b.a1"),
            Column::from_qualified_name("wrenai.public.b.b1"),
            Column::from_qualified_name("wrenai.public.c.b1"),
            Column::from_qualified_name("wrenai.public.c.c1"),
        ]);
        assert_eq!(a1_concat_c1.len(), 5);
        assert_eq!(a1_concat_c1, &expected);

        let c1 = lineage
            .required_fields_map
            .get(&Column::from_qualified_name("wrenai.public.b.c1"))
            .unwrap();
        let expected: HashSet<Column> = HashSet::from([
            Column::from_qualified_name("wrenai.public.b.b1"),
            Column::from_qualified_name("wrenai.public.c.b1"),
            Column::from_qualified_name("wrenai.public.c.c1"),
        ]);
        assert_eq!(c1.len(), 3);
        assert_eq!(c1, &expected);

        let a_id_concat_c1 = lineage
            .required_fields_map
            .get(&Column::from_qualified_name(
                "wrenai.public.b.a_id_concat_c1",
            ))
            .unwrap();
        let expected: HashSet<Column> = HashSet::from([
            Column::from_qualified_name("wrenai.public.a.id"),
            Column::from_qualified_name("wrenai.public.a.a1"),
            Column::from_qualified_name("wrenai.public.b.a1"),
            Column::from_qualified_name("wrenai.public.b.b1"),
            Column::from_qualified_name("wrenai.public.c.b1"),
            Column::from_qualified_name("wrenai.public.c.c1"),
        ]);
        assert_eq!(a_id_concat_c1.len(), 6);
        assert_eq!(a_id_concat_c1, &expected);

        let a_b_c1 = lineage
            .required_fields_map
            .get(&Column::from_qualified_name("wrenai.public.a.b_c1"))
            .unwrap();

        let expected: HashSet<Column> = HashSet::from([
            Column::from_qualified_name("wrenai.public.a.a1"),
            Column::from_qualified_name("wrenai.public.b.a1"),
            Column::from_qualified_name("wrenai.public.b.b1"),
            Column::from_qualified_name("wrenai.public.b.c1"),
            Column::from_qualified_name("wrenai.public.c.b1"),
            Column::from_qualified_name("wrenai.public.c.c1"),
        ]);

        assert_eq!(a_b_c1, &expected);

        Ok(())
    }

    #[test]
    fn test_relation_path_alias_is_short_and_depends_on_root_and_path() {
        let wren_mdl =
            WrenMDL::new(ManifestBuilder::new().model(model_a().build()).build());
        let path =
            |parts: &[&str]| parts.iter().map(|p| p.to_string()).collect::<Vec<_>>();
        let deep = path(&["客戶檔案"; 12]);
        let alias = relation_path_alias(&wren_mdl, "a", &deep);
        assert_eq!(alias.len(), 19, "{alias}");
        assert!(alias.starts_with("__rel_"), "{alias}");
        assert_eq!(alias, relation_path_alias(&wren_mdl, "a", &deep));
        // The same columns from another root, or joined differently, are other paths.
        assert_ne!(alias, relation_path_alias(&wren_mdl, "b", &deep));
        assert_ne!(
            relation_path_alias(&wren_mdl, "a", &path(&["x__y"])),
            relation_path_alias(&wren_mdl, "a", &path(&["x", "y"]))
        );
        assert_ne!(
            relation_path_alias(&wren_mdl, "a", &path(&["ab", "c"])),
            relation_path_alias(&wren_mdl, "a", &path(&["a", "bc"]))
        );
    }

    #[test]
    fn test_relation_path_alias_never_names_a_dataset() {
        let path = vec!["b".to_string()];
        let empty = WrenMDL::new(ManifestBuilder::new().model(model_a().build()).build());
        let taken = relation_path_alias(&empty, "a", &path);
        let wren_mdl = WrenMDL::new(
            ManifestBuilder::new()
                .model(model_a().build())
                .model(
                    ModelBuilder::new(&taken)
                        .table_reference("t")
                        .column(ColumnBuilder::new("id", "varchar").build())
                        .build(),
                )
                .build(),
        );
        let alias = relation_path_alias(&wren_mdl, "a", &path);
        assert_ne!(alias, taken);
        assert_eq!(alias.len(), taken.len(), "{alias}");
    }

    #[test]
    fn test_paths_sharing_an_alias_fail() {
        // Path aliases are hashes, so only a collision gives two paths one alias: it fails rather than joining
        // one path for the other.
        let wren_mdl =
            WrenMDL::new(ManifestBuilder::new().model(model_a().build()).build());
        let model = wren_mdl.get_model("a").unwrap();
        let node = RelationNode::new(
            Dataset::Model(model),
            "__rel_0000000000000".to_string(),
            vec!["b".to_string()],
        );
        node.ensure_same_path("a", &["b".to_string()]).unwrap();
        let err = node.ensure_same_path("a", &["c".to_string()]).unwrap_err();
        assert!(
            err.to_string().contains(
                "relationship paths a.b and a.c are both joined as __rel_0000000000000"
            ),
            "{err}"
        );
    }

    #[test]
    fn test_self_relationship_is_a_plan_error() {
        // Both ends are model a, so neither end can be told apart in the condition: refuse it rather than panic.
        let manifest = ManifestBuilder::new()
            .model(
                model_a()
                    .column(ColumnBuilder::new_relationship("parent", "a", "a_a").build())
                    .column(
                        ColumnBuilder::new("parent_a1", "varchar")
                            .calculated(true)
                            .expression("parent.a1")
                            .build(),
                    )
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("a_a")
                    .model("a")
                    .model("a")
                    .join_type(JoinType::ManyToOne)
                    .condition("a.a1 = a.id")
                    .build(),
            )
            .build();
        let wren_mdl = WrenMDL::new(manifest);
        let Err(err) = crate::mdl::lineage::Lineage::new(&wren_mdl) else {
            panic!("a self relationship should not be analyzed");
        };
        assert!(
            err.to_string()
                .contains("self relationship is not supported"),
            "{err}"
        );
    }

    /// `a` and `b` point at each other, through relationship columns named after the models they reach.
    fn reciprocal_manifest(calculated: (&str, &str)) -> crate::mdl::manifest::Manifest {
        ManifestBuilder::new()
            .model(
                model_a()
                    .column(ColumnBuilder::new_relationship("b", "b", "a_b").build())
                    .column(
                        ColumnBuilder::new(calculated.0, "varchar")
                            .calculated(true)
                            .expression(calculated.1)
                            .build(),
                    )
                    .build(),
            )
            .model(
                model_b()
                    .column(ColumnBuilder::new_relationship("a", "a", "a_b").build())
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("a_b")
                    .model("a")
                    .model("b")
                    .join_type(JoinType::OneToOne)
                    .condition("a.id = b.a1")
                    .build(),
            )
            .build()
    }

    #[test]
    fn test_calculated_field_reading_itself_through_relationships_is_a_plan_error() {
        // b.a joins a under its own alias, so the join graph has no cycle, but total still reads itself.
        let wren_mdl = WrenMDL::new(reciprocal_manifest(("total", "b.a.total")));
        let Err(err) = crate::mdl::lineage::Lineage::new(&wren_mdl) else {
            panic!("a calculated field reading itself should not be analyzed");
        };
        assert!(
            err.to_string().contains("cyclic dependency detected"),
            "{err}"
        );
    }

    #[test]
    fn test_calculated_field_through_a_path_back_to_its_model() -> Result<()> {
        let wren_mdl = WrenMDL::new(reciprocal_manifest(("back_a1", "b.a.a1")));
        let lineage = crate::mdl::lineage::Lineage::new(&wren_mdl)?;
        let back_a1 = Column::from_qualified_name("wrenai.public.a.back_a1");
        assert!(
            lineage.relation_fields_map.contains_key(&back_a1),
            "{:?}",
            lineage.relation_fields_map.keys()
        );
        Ok(())
    }

    #[test]
    fn test_unsupported_join_condition_is_not_checked_until_planned() -> Result<()> {
        // buyer is not named after b, so its path is aliased and the condition is rewritten to the alias. The
        // condition is not a conjunction of equalities; the join that needs it reports that when planned.
        let manifest = ManifestBuilder::new()
            .model(
                model_a()
                    .column(ColumnBuilder::new_relationship("buyer", "b", "a_b").build())
                    .column(
                        ColumnBuilder::new("buyer_b1", "varchar")
                            .calculated(true)
                            .expression("buyer.b1")
                            .build(),
                    )
                    .build(),
            )
            .model(model_b().build())
            .relationship(
                RelationshipBuilder::new("a_b")
                    .model("a")
                    .model("b")
                    .join_type(JoinType::ManyToOne)
                    .condition("a.a1 = b.a1 OR a.id = b.id")
                    .build(),
            )
            .build();
        crate::mdl::lineage::Lineage::new(&WrenMDL::new(manifest))?;
        Ok(())
    }

    #[test]
    fn test_required_dataset_topo() -> Result<()> {
        let manifest = ManifestBuilder::new()
            .model(
                model_a()
                    .column(ColumnBuilder::new_relationship("b", "b", "a_b").build())
                    .column(
                        ColumnBuilder::new("c1", "varchar")
                            .calculated(true)
                            .expression("b.c.c1")
                            .build(),
                    )
                    .build(),
            )
            .model(
                model_b()
                    .column(ColumnBuilder::new("c", "c").relationship("b_c").build())
                    .column(
                        ColumnBuilder::new("c1", "varchar")
                            .calculated(true)
                            .expression("c.c1")
                            .build(),
                    )
                    .build(),
            )
            .model(model_c().build())
            .relationship(
                RelationshipBuilder::new("a_b")
                    .model("a")
                    .model("b")
                    .join_type(JoinType::OneToOne)
                    .condition("a.a1 = b.a1")
                    .build(),
            )
            .relationship(
                RelationshipBuilder::new("b_c")
                    .model("b")
                    .model("c")
                    .join_type(JoinType::OneToOne)
                    .condition("b.b1 = c.b1")
                    .build(),
            )
            .build();
        let wren_mdl = WrenMDL::new(manifest);
        let lineage = crate::mdl::lineage::Lineage::new(&wren_mdl)?;
        assert_eq!(lineage.required_dataset_topo.len(), 2);
        let customer_name = lineage
            .required_dataset_topo
            .get(&Column::from_qualified_name("wrenai.public.a.c1"))
            .unwrap();
        assert_eq!(customer_name.node_count(), 3);
        assert_eq!(customer_name.edge_count(), 2);
        let mut iter = customer_name.node_indices();
        let first = iter.next().unwrap();
        let source = &customer_name.node_weight(first).unwrap().dataset;
        assert_eq!(source, &Dataset::Model(wren_mdl.get_model("a").unwrap()));

        let second = iter.next().unwrap();
        let target = &customer_name.node_weight(second).unwrap().dataset;
        assert_eq!(target, &Dataset::Model(wren_mdl.get_model("b").unwrap()));
        let first_edge = customer_name.find_edge(first, second).unwrap();
        let edge = customer_name.edge_weight(first_edge).unwrap();
        assert_eq!(edge.join_type, JoinType::OneToOne);
        assert_eq!(edge.condition, "a.a1 = b.a1");

        let third = iter.next().unwrap();
        let target = &customer_name.node_weight(third).unwrap().dataset;
        assert_eq!(target, &Dataset::Model(wren_mdl.get_model("c").unwrap()));
        let second_edge = customer_name.find_edge(second, third).unwrap();
        let edge = customer_name.edge_weight(second_edge).unwrap();
        assert_eq!(edge.join_type, JoinType::OneToOne);
        assert_eq!(edge.condition, "b.b1 = c.b1");
        Ok(())
    }

    fn model_a() -> ModelBuilder {
        ModelBuilder::new("a")
            .table_reference("a")
            .column(ColumnBuilder::new("id", "varchar").build())
            .column(ColumnBuilder::new("a1", "varchar").build())
            .primary_key("id")
    }

    fn model_a_upper_case() -> ModelBuilder {
        ModelBuilder::new("A")
            .table_reference("a")
            .column(ColumnBuilder::new("Id", "varchar").build())
            .column(ColumnBuilder::new("A1", "varchar").build())
            .primary_key("Id")
    }

    fn model_b() -> ModelBuilder {
        ModelBuilder::new("b")
            .table_reference("b")
            .column(ColumnBuilder::new("id", "varchar").build())
            .column(ColumnBuilder::new("b1", "varchar").build())
            .column(ColumnBuilder::new("a1", "varchar").build())
            .primary_key("id")
    }

    fn model_c() -> ModelBuilder {
        ModelBuilder::new("c")
            .table_reference("c")
            .column(ColumnBuilder::new("id", "varchar").build())
            .column(ColumnBuilder::new("c1", "varchar").build())
            .column(ColumnBuilder::new("b1", "varchar").build())
            .primary_key("id")
    }

    #[test]
    fn test_validate_cube_valid() {
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("o_totalprice", "double").build())
                    .column(ColumnBuilder::new("o_orderstatus", "varchar").build())
                    .column(ColumnBuilder::new("o_orderdate", "date").build())
                    .build(),
            )
            .cube(
                CubeBuilder::new("order_metrics", "orders")
                    .measure(
                        MeasureBuilder::new("revenue", "SUM(o_totalprice)", "DOUBLE")
                            .build(),
                    )
                    .dimension(
                        CubeDimensionBuilder::new("status", "o_orderstatus", "VARCHAR")
                            .build(),
                    )
                    .time_dimension(
                        TimeDimensionBuilder::new("created_at", "o_orderdate", "DATE")
                            .build(),
                    )
                    .hierarchy("time_drill", vec!["created_at"])
                    .build(),
            )
            .build();
        if let Err(err) = AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        ) {
            panic!("expected Ok, got error: {err}");
        }
    }

    #[test]
    fn test_validate_cube_bad_base_object() {
        let manifest = ManifestBuilder::new()
            .cube(
                CubeBuilder::new("bad_cube", "nonexistent_model")
                    .measure(MeasureBuilder::new("count", "COUNT(*)", "BIGINT").build())
                    .build(),
            )
            .build();
        let result = AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        );
        let Err(err) = result else {
            panic!("expected error for unknown baseObject");
        };
        assert!(
            err.to_string().contains("not a defined Model or View"),
            "unexpected error: {err}"
        );
    }

    #[test]
    fn test_validate_cube_measure_cycle() {
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("amount", "double").build())
                    .build(),
            )
            .cube(
                CubeBuilder::new("cycle_cube", "orders")
                    .measure(MeasureBuilder::new("a", "b + 1", "DOUBLE").build())
                    .measure(MeasureBuilder::new("b", "a + 1", "DOUBLE").build())
                    .build(),
            )
            .build();
        let result = AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        );
        let Err(err) = result else {
            panic!("expected error for measure cycle");
        };
        assert!(
            err.to_string().contains("circular dependency"),
            "unexpected error: {err}"
        );
    }

    #[test]
    fn test_validate_cube_measure_self_reference() {
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("amount", "double").build())
                    .build(),
            )
            .cube(
                CubeBuilder::new("self_ref_cube", "orders")
                    .measure(
                        MeasureBuilder::new("revenue", "revenue * 1.1", "DOUBLE").build(),
                    )
                    .build(),
            )
            .build();
        let result = AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        );
        let Err(err) = result else {
            panic!("expected error for self-referential measure");
        };
        assert!(
            err.to_string().contains("circular dependency"),
            "unexpected error: {err}"
        );
    }

    #[test]
    fn test_validate_cube_measure_named_like_base_column() {
        // Issue #2916: `amount` inside measure `amount` reads the base model's
        // column, as the query-time expander in `cube.rs` resolves it.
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
                    .dimension(
                        CubeDimensionBuilder::new("order_id", "order_id", "INTEGER")
                            .build(),
                    )
                    .build(),
            )
            .build();
        if let Err(err) = AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        ) {
            panic!("expected Ok, got error: {err}");
        }
    }

    #[test]
    fn test_validate_cube_measure_named_like_base_column_reads_other_measure() {
        // `amount` reads the base column; `order_count` is an edge to another
        // measure that does not lead back, so there is no cycle.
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
                        MeasureBuilder::new("order_count", "COUNT(order_id)", "BIGINT")
                            .build(),
                    )
                    .measure(
                        MeasureBuilder::new(
                            "amount",
                            "SUM(amount) + order_count",
                            "DOUBLE",
                        )
                        .build(),
                    )
                    .build(),
            )
            .build();
        if let Err(err) = AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        ) {
            panic!("expected Ok, got error: {err}");
        }
    }

    #[test]
    fn test_validate_cube_measure_named_like_base_column_in_cycle() {
        // `amount` inside measure `amount` reads the base column, but `amount` also
        // reads measure `doubled`, which reads measure `amount`, so this is a cycle.
        // `doubled` is a base column too: only a measure's own name reads the column.
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("amount", "double").build())
                    .column(ColumnBuilder::new("doubled", "double").build())
                    .build(),
            )
            .cube(
                CubeBuilder::new("cycle_cube", "orders")
                    .measure(
                        MeasureBuilder::new("amount", "SUM(amount) + doubled", "DOUBLE")
                            .build(),
                    )
                    .measure(
                        MeasureBuilder::new("doubled", "amount * 2", "DOUBLE").build(),
                    )
                    .build(),
            )
            .build();
        let result = AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        );
        let Err(err) = result else {
            panic!("expected error for measure cycle");
        };
        assert!(
            err.to_string().contains("circular dependency"),
            "unexpected error: {err}"
        );
    }

    #[test]
    fn test_validate_cube_measure_cycle_named_like_base_columns() {
        // Only a measure's reference to its own name reads the base column; a
        // reference to another measure is still an edge, so this is a cycle.
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("a", "double").build())
                    .column(ColumnBuilder::new("b", "double").build())
                    .build(),
            )
            .cube(
                CubeBuilder::new("cycle_cube", "orders")
                    .measure(MeasureBuilder::new("a", "b + 1", "DOUBLE").build())
                    .measure(MeasureBuilder::new("b", "a + 1", "DOUBLE").build())
                    .build(),
            )
            .build();
        let result = AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        );
        let Err(err) = result else {
            panic!("expected error for measure cycle");
        };
        assert!(
            err.to_string().contains("circular dependency"),
            "unexpected error: {err}"
        );
    }

    #[test]
    fn test_validate_cube_on_view_measure_named_like_column() {
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("amount", "double").build())
                    .build(),
            )
            .view(
                ViewBuilder::new("orders_view")
                    .statement("SELECT amount FROM orders")
                    .build(),
            )
            .cube(
                CubeBuilder::new("view_metrics", "orders_view")
                    .measure(
                        MeasureBuilder::new("amount", "SUM(amount)", "DOUBLE").build(),
                    )
                    .build(),
            )
            .build();
        if let Err(err) = AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        ) {
            panic!("expected Ok, got error: {err}");
        }
    }

    #[test]
    fn test_validate_cube_on_view_measure_cycle() {
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("amount", "double").build())
                    .build(),
            )
            .view(
                ViewBuilder::new("orders_view")
                    .statement("SELECT amount FROM orders")
                    .build(),
            )
            .cube(
                CubeBuilder::new("view_cycle", "orders_view")
                    .measure(MeasureBuilder::new("a", "b + 1", "DOUBLE").build())
                    .measure(MeasureBuilder::new("b", "a + 1", "DOUBLE").build())
                    .build(),
            )
            .build();
        let result = AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        );
        let Err(err) = result else {
            panic!("expected error for measure cycle");
        };
        assert!(
            err.to_string().contains("circular dependency"),
            "unexpected error: {err}"
        );
    }

    #[test]
    fn test_validate_cube_on_view_measure_named_like_column_in_cycle() {
        // On a view, `amount` inside measure `amount` reads the view column, but
        // `amount` and `doubled` still read each other, so this is a cycle.
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("amount", "double").build())
                    .build(),
            )
            .view(
                ViewBuilder::new("orders_view")
                    .statement("SELECT amount FROM orders")
                    .build(),
            )
            .cube(
                CubeBuilder::new("view_cycle", "orders_view")
                    .measure(
                        MeasureBuilder::new("amount", "SUM(amount) + doubled", "DOUBLE")
                            .build(),
                    )
                    .measure(
                        MeasureBuilder::new("doubled", "amount * 2", "DOUBLE").build(),
                    )
                    .build(),
            )
            .build();
        let result = AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        );
        let Err(err) = result else {
            panic!("expected error for measure cycle");
        };
        assert!(
            err.to_string().contains("circular dependency"),
            "unexpected error: {err}"
        );
    }

    #[test]
    fn test_validate_cube_bad_hierarchy() {
        let manifest = ManifestBuilder::new()
            .model(
                ModelBuilder::new("orders")
                    .table_reference("orders")
                    .column(ColumnBuilder::new("status_col", "varchar").build())
                    .build(),
            )
            .cube(
                CubeBuilder::new("bad_hier", "orders")
                    .measure(MeasureBuilder::new("count", "COUNT(*)", "BIGINT").build())
                    .dimension(
                        CubeDimensionBuilder::new("status", "status_col", "VARCHAR")
                            .build(),
                    )
                    .hierarchy("drill", vec!["status", "nonexistent_dim"])
                    .build(),
            )
            .build();
        let result = AnalyzedWrenMDL::analyze(
            manifest,
            Arc::new(HashMap::default()),
            Mode::Unparse,
        );
        let Err(err) = result else {
            panic!("expected error for bad hierarchy");
        };
        assert!(
            err.to_string().contains("unknown dimension"),
            "unexpected error: {err}"
        );
    }
}
