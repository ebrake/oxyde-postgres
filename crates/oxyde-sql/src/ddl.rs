//! DDL generation using sea-query builders + migration statement ordering.
//!
//! Type mapping is spec-driven (`spec_sql::resolve_spec_type`): semantic kind
//! from `ColumnTypeSpec`, verbatim user DDL from `FieldDef.db_type`. DDL
//! structure (CREATE/ALTER/DROP TABLE, indexes, foreign keys) uses sea-query
//! for dialect-specific syntax and identifier quoting.

mod hypertable;
mod primary_key;

fn ident(value: &str) -> String {
    format!("\"{}\"", value.replace('"', "\"\""))
}

fn literal(value: &str) -> String {
    format!("E'{}'", value.replace('\\', "\\\\").replace('\'', "''"))
}

fn do_block(body: &str) -> String {
    // A quoted identifier may itself contain the chosen dollar delimiter.
    let mut tag = "$$".to_owned();
    while body.contains(&tag) {
        tag.insert(1, 'k');
    }
    format!("DO {tag}\n{body}\n{tag}")
}

use sea_query::{
    Alias, ColumnDef as SeaColumnDef, Expr, ForeignKey as SeaForeignKey,
    ForeignKeyAction as SeaFkAction, Index as SeaIndex, IndexColumn, IndexType, IntoIden,
    PostgresQueryBuilder, Table as SeaTable,
};
use serde::{Deserialize, Serialize};

use crate::utils::{compile_scalar, ColumnTypes, ExprTypes};
use crate::Dialect;
use oxyde_codec::migration::ForeignKeyAction;
use oxyde_codec::{FieldDef, ForeignKeyDef, IndexDef, IndexKey, MigrateError, MigrationOp};

type Result<T> = std::result::Result<T, MigrateError>;

/// Migration file: a named list of operations.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Migration {
    pub name: String,
    pub operations: Vec<MigrationOp>,
}

impl Migration {
    /// Generate SQL statements for this migration.
    ///
    /// Operations are rendered in authored order. Statements emitted by one
    /// operation remain contiguous and in renderer order. Callers are
    /// responsible for supplying dependency-safe operation ordering.
    pub fn to_sql(&self, dialect: Dialect) -> Result<Vec<String>> {
        let mut all_sql = Vec::new();
        for op in &self.operations {
            all_sql.extend(op.to_sql(dialect)?);
        }
        Ok(all_sql)
    }
}

/// Build SQL string from a sea-query schema statement for the given dialect.
macro_rules! build_sql {
    ($stmt:expr, $dialect:expr) => {
        match $dialect {
            Dialect::Postgres => $stmt.build(PostgresQueryBuilder),
        }
    };
}

// ── sea-query helpers ───────────────────────────────────────────────────────

/// Convert `FieldDef` to sea-query `ColumnDef` with dialect-appropriate type and constraints.
fn field_to_column_def(field: &FieldDef, dialect: Dialect, key: Option<&[String]>) -> SeaColumnDef {
    let sql_type = crate::spec_sql::resolve_spec_type(
        &field.column_type,
        field.db_type.as_deref(),
        dialect,
        field.primary_key,
    );
    let mut col = SeaColumnDef::new(Alias::new(&field.name));
    col.custom(Alias::new(sql_type));

    // sea-query's .extra() renders before .primary_key(), so for this case
    // we emit both keywords via .extra() and skip .primary_key().

    let inline_pk = key.is_none() && field.primary_key;
    if inline_pk {
        col.primary_key();
    }

    if field.auto_increment {
        match dialect {
            Dialect::Postgres => {} // SERIAL type handles auto-increment
        }
    }

    if !inline_pk && (!field.nullable || key.is_some_and(|k| k.contains(&field.name))) {
        col.not_null();
    }

    if key.map_or(field.unique && !field.primary_key, |k| {
        field.independent_unique(k)
    }) {
        if field.nulls_not_distinct {
            col.extra(unique_clause(field));
        } else {
            col.unique_key();
        }
    }

    if let Some(default) = &field.default {
        col.default(Expr::cust(default.clone()));
    }

    col
}

fn unique_clause(field: &FieldDef) -> &'static str {
    if field.nulls_not_distinct {
        "UNIQUE NULLS NOT DISTINCT"
    } else {
        "UNIQUE"
    }
}

/// Parse FK action string to sea-query `ForeignKeyAction`.
fn parse_fk_action(action: Option<&str>) -> SeaFkAction {
    match ForeignKeyAction::parse(action) {
        ForeignKeyAction::Cascade => SeaFkAction::Cascade,
        ForeignKeyAction::SetNull => SeaFkAction::SetNull,
        ForeignKeyAction::SetDefault => SeaFkAction::SetDefault,
        ForeignKeyAction::Restrict => SeaFkAction::Restrict,
        ForeignKeyAction::NoAction => SeaFkAction::NoAction,
    }
}

/// Build a sea-query `ForeignKeyCreateStatement` from `ForeignKeyDef`.
fn build_fk_stmt(table: &str, fk: &ForeignKeyDef) -> sea_query::ForeignKeyCreateStatement {
    let mut stmt = SeaForeignKey::create();
    stmt.name(&fk.name)
        .from_tbl(Alias::new(table))
        .to_tbl(Alias::new(&fk.ref_table))
        .on_delete(parse_fk_action(fk.on_delete.as_deref()))
        .on_update(parse_fk_action(fk.on_update.as_deref()));
    for col in &fk.columns {
        stmt.from_col(Alias::new(col));
    }
    for col in &fk.ref_columns {
        stmt.to_col(Alias::new(col));
    }
    stmt
}

/// One index key as a sea-query index column.
///
/// Array column types are persisted on expression keys so array literals use
/// PostgreSQL arrays. Other literals are typed by PostgreSQL from context.
/// Schema statements are built into a `String`, which inlines every value:
/// CREATE INDEX never carries `$n` placeholders.
fn index_column(key: &IndexKey) -> Result<IndexColumn> {
    let column = match key {
        IndexKey::Column { name, .. } => IndexColumn::from(Alias::new(name)),
        IndexKey::Expr {
            expr, column_types, ..
        } => {
            // Keys keep their types ordered; expression compilation takes a
            // plain map. Schema rendering is not a hot path.
            let types: ColumnTypes = column_types
                .iter()
                .map(|(name, spec)| (name.clone(), spec.clone()))
                .collect();
            let compiled =
                compile_scalar(expr, None, ExprTypes::from(Some(&types))).map_err(|e| {
                    MigrateError::MigrationError(format!("invalid index expression: {e}"))
                })?;
            IndexColumn::from(compiled)
        }
    };
    Ok(match key.opclass() {
        Some(opclass) => column.with_operator_class(Alias::new(opclass)),
        None => column,
    })
}

/// Build CREATE INDEX SQL for an index on a table.
fn build_create_index(table: &str, index: &IndexDef, dialect: Dialect) -> Result<String> {
    if index.nulls_not_distinct && !index.unique {
        return Err(MigrateError::MigrationError(
            "NULLS NOT DISTINCT requires a unique index".into(),
        ));
    }
    let mut stmt = SeaIndex::create();
    stmt.name(&index.name).table(Alias::new(table));

    if index.unique {
        stmt.unique();
    }
    if index.nulls_not_distinct {
        stmt.nulls_not_distinct();
    }

    for key in &index.fields {
        stmt.col(index_column(key)?);
    }

    // Index method (USING btree/hash/gin/gist) — Postgres only
    {
        if let Some(method) = &index.method {
            stmt.index_type(IndexType::Custom(Alias::new(method).into_iden()));
        }
    }

    let mut sql = build_sql!(stmt, dialect);

    if let Some(predicate) = index.normalized_where_clause() {
        sql.push_str(" WHERE ");
        sql.push_str(predicate);
    }

    Ok(sql)
}

// ── MigrationOp::to_sql ────────────────────────────────────────────────────

/// SQL rendering for `MigrationOp` (the type itself lives in oxyde-codec).
pub trait MigrationOpExt {
    fn to_sql(&self, dialect: Dialect) -> Result<Vec<String>>;
}

impl MigrationOpExt for MigrationOp {
    /// Generate SQL for this migration operation.
    ///
    /// Returns `Err` for operations not supported by the dialect
    fn to_sql(&self, dialect: Dialect) -> Result<Vec<String>> {
        match self {
            // ExtensionName validation excludes double quotes, so plain quoting is safe.
            MigrationOp::EnsureExtension { name } => {
                let mut commands = vec![format!("CREATE EXTENSION IF NOT EXISTS \"{name}\"")];
                if name.as_str() == "timescaledb" {
                    commands.push(hypertable::preflight());
                }
                Ok(commands)
            }
            MigrationOp::RemoveExtensionRequirement { .. } => Ok(Vec::new()),
            MigrationOp::DropExtension { name } => {
                Ok(vec![format!("DROP EXTENSION \"{name}\" RESTRICT")])
            }
            MigrationOp::CreateEnumType { name, values } => {
                let labels = values
                    .iter()
                    .map(|value| crate::spec_sql::quote_sql_string(value))
                    .collect::<Vec<_>>()
                    .join(", ");
                Ok(vec![format!(
                    "CREATE TYPE {} AS ENUM ({})",
                    crate::utils::bind::quote_pg_type_path(name),
                    labels
                )])
            }

            MigrationOp::DropEnumType { name, values: _ } => Ok(vec![format!(
                "DROP TYPE {}",
                crate::utils::bind::quote_pg_type_path(name)
            )]),

            MigrationOp::AddEnumValue {
                name,
                value,
                fields: _,
            } => Ok(vec![format!(
                "ALTER TYPE {} ADD VALUE IF NOT EXISTS {}",
                crate::utils::bind::quote_pg_type_path(name),
                crate::spec_sql::quote_sql_string(value)
            )]),

            MigrationOp::AlterEnumType { .. } | MigrationOp::SetHypertableState { .. } => {
                Ok(Vec::new())
            }
            MigrationOp::ConvertToHypertable { table, definition } => {
                Ok(vec![hypertable::convert(table, definition)?])
            }

            MigrationOp::CreateTable { table } => {
                table.validate_dimension()?;
                let mut create = SeaTable::create();
                create.table(Alias::new(&table.name));

                for field in &table.fields {
                    create.col(field_to_column_def(
                        field,
                        dialect,
                        table.primary_key.as_deref(),
                    ));
                }
                if let Some(columns) = table.primary_key.as_ref().filter(|k| !k.is_empty()) {
                    table.validate_key(columns)?;
                    let mut constraint = SeaIndex::create();
                    for name in columns {
                        constraint.col(Alias::new(name));
                    }
                    create.primary_key(&mut constraint);
                }

                let mut sql = vec![build_sql!(create, dialect)];

                // Indexes (all dialects)
                for index in &table.indexes {
                    sql.push(build_create_index(&table.name, index, dialect)?);
                }

                // The migration plan must create referenced tables first.
                {
                    for fk in &table.foreign_keys {
                        sql.push(build_sql!(build_fk_stmt(&table.name, fk), dialect));
                    }
                    for check in &table.checks {
                        sql.push(format!(
                            "ALTER TABLE {} ADD CONSTRAINT {} CHECK ({})",
                            table.name, check.name, check.expression
                        ));
                    }
                }

                if let Some(def) = &table.hypertable {
                    sql.push(hypertable::convert(&table.name, def)?);
                }
                Ok(sql)
            }

            MigrationOp::DropTable { name, table: _ } => Ok(vec![build_sql!(
                SeaTable::drop().table(Alias::new(name)),
                dialect
            )]),

            MigrationOp::RenameTable { old_name, new_name } => Ok(vec![build_sql!(
                SeaTable::rename().table(Alias::new(old_name), Alias::new(new_name)),
                dialect
            )]),

            MigrationOp::AlterPrimaryKey {
                table,
                new,
                effects,
                ..
            } => primary_key::alter(table, Some(new), effects.as_ref()),
            MigrationOp::DropPrimaryKey { table, effects, .. } => {
                primary_key::alter(table, None, effects.as_ref())
            }
            MigrationOp::AddColumn {
                table,
                field,
                defer_primary_key,
            } => {
                let col = field_to_column_def(field, dialect, defer_primary_key.then_some(&[][..]));
                Ok(vec![build_sql!(
                    SeaTable::alter().table(Alias::new(table)).add_column(col),
                    dialect
                )])
            }

            MigrationOp::DropColumn {
                table,
                field,
                drop_key_effects,
                ..
            } => {
                let mut sql = vec![build_sql!(
                    SeaTable::alter()
                        .table(Alias::new(table))
                        .drop_column(Alias::new(field)),
                    dialect
                )];
                if let Some(effects) = drop_key_effects {
                    let relax = primary_key::relax_nullability(table, &effects.relax_nullability);
                    if !relax.is_empty() {
                        sql.push(do_block(&format!("BEGIN\n{relax}END;")));
                    }
                }
                Ok(sql)
            }

            MigrationOp::RenameColumn {
                table,
                old_name,
                new_name,
                field_def: _,
            } => Ok(vec![build_sql!(
                SeaTable::alter()
                    .table(Alias::new(table))
                    .rename_column(Alias::new(old_name), Alias::new(new_name)),
                dialect
            )]),

            MigrationOp::AlterColumn {
                legacy_scalar_unique,
                key_columns,
                table,
                old_field,
                new_field,
                ..
            } => {
                let (Some(old_field), Some(new_field)) = (old_field, new_field) else {
                    return Err(MigrateError::MigrationError(
                        "alter_column changes must be resolved against schema state before SQL rendering".into(),
                    ));
                };
                match dialect {
                    Dialect::Postgres => {
                        let mut stmts = Vec::new();
                        let old_sql_type = crate::spec_sql::resolve_spec_type(
                            &old_field.column_type,
                            old_field.db_type.as_deref(),
                            dialect,
                            old_field.primary_key,
                        );
                        let new_sql_type = crate::spec_sql::resolve_spec_type(
                            &new_field.column_type,
                            new_field.db_type.as_deref(),
                            dialect,
                            new_field.primary_key,
                        );

                        let key = key_columns.as_deref().unwrap_or_default();
                        let scalar_key = key == std::slice::from_ref(&old_field.name);
                        let old_unique = old_field.independent_unique(key);
                        let new_unique = new_field.independent_unique(key);
                        let policy_changed =
                            old_field.nulls_not_distinct != new_field.nulls_not_distinct;
                        let historical_change = scalar_key
                            && *legacy_scalar_unique
                            && (old_field.unique != new_field.unique
                                || (old_field.unique && policy_changed));
                        let relation = ident(table);
                        let column = ident(&new_field.name);

                        if scalar_key
                            && old_field.unique
                            && (historical_change || !new_field.unique)
                        {
                            let cleanup =
                                primary_key::reconcile_legacy_unique(table, &old_field.name, None);
                            stmts.push(do_block(&format!(
                                "DECLARE\n  legacy_policy boolean;\nBEGIN\n  LOCK TABLE {relation} IN ACCESS EXCLUSIVE MODE;\n{cleanup}END;"
                            )));
                        }
                        if old_unique && (!new_unique || policy_changed) {
                            let drop = primary_key::drop_unique(
                                table,
                                &new_field.name,
                                Some(old_field.nulls_not_distinct),
                            );
                            stmts.push(do_block(&format!(
                                "DECLARE\n  unique_names name[];\n  unique_name name;\nBEGIN\n  LOCK TABLE {relation} IN ACCESS EXCLUSIVE MODE;\n{drop}END;"
                            )));
                        }

                        let old_storage = old_field.serial_storage_type();
                        let new_storage = new_field.serial_storage_type();
                        let old_serial = old_storage.is_some();
                        let new_serial = new_storage.is_some();
                        let reuse_sequence = new_serial && !old_serial;
                        let restore_serial_default = new_serial
                            && new_field.default.is_none()
                            && (reuse_sequence || old_field.default.is_some());
                        let old_type = old_storage.map_or(old_sql_type.as_str(), |storage| storage);
                        let new_type = new_storage.map_or(new_sql_type.as_str(), |storage| storage);
                        let type_changed = if old_serial || new_serial {
                            !old_type.eq_ignore_ascii_case(new_type.trim())
                        } else {
                            old_type != new_type
                        };
                        let alter_type = type_changed.then(|| {
                            // The text bridge also supports casts with no implicit path.
                            format!(
                                "ALTER TABLE {relation} ALTER COLUMN {column} TYPE {new_type} USING {column}::text::{new_type}"
                            )
                        });
                        if new_serial && (reuse_sequence || type_changed || restore_serial_default)
                        {
                            // A downgrade can restore serial after the upgrade kept its sequence.
                            let regclass = literal(&relation);
                            let column_name = literal(&new_field.name);
                            let error = literal(&format!(
                                "column {table}.{} adds a sequence; use an explicit sequence migration",
                                new_field.name
                            ));
                            let alter_type =
                                alter_type.map_or_else(String::new, |sql| format!("  {sql};\n"));
                            let resize = if type_changed || reuse_sequence {
                                format!("  EXECUTE format('ALTER SEQUENCE %s AS {new_type}', owned_sequence);\n")
                            } else {
                                String::new()
                            };
                            let restore_default = if restore_serial_default {
                                format!(
                                    "  EXECUTE format('ALTER TABLE %s ALTER COLUMN %I SET DEFAULT pg_catalog.nextval(%L::pg_catalog.regclass)', {regclass}::regclass, {column_name}, owned_sequence);\n"
                                )
                            } else {
                                String::new()
                            };
                            let body = format!(
                                "DECLARE
  owned_sequence regclass := pg_catalog.pg_get_serial_sequence({regclass}, ({column_name}::name)::text)::regclass;
BEGIN
  IF owned_sequence IS NULL THEN
    RAISE EXCEPTION '%', {error};
  END IF;
{alter_type}{resize}{restore_default}END;"
                            );
                            stmts.push(do_block(&body));
                        } else if let Some(alter_type) = alter_type {
                            stmts.push(alter_type);
                        }

                        // PostgreSQL permits explicit nullability changes on a non-key serial.
                        let nullable = |field: &FieldDef, serial| {
                            if serial && !key.contains(&field.name) {
                                field.nullable
                            } else {
                                field.physically_nullable(key)
                            }
                        };
                        let old_nullable = nullable(old_field, old_serial);
                        let new_nullable = nullable(new_field, new_serial);
                        if old_nullable != new_nullable {
                            let null_action = if new_nullable {
                                "DROP NOT NULL"
                            } else {
                                "SET NOT NULL"
                            };
                            stmts.push(format!(
                                "ALTER TABLE {relation} ALTER COLUMN {column} {null_action}"
                            ));
                        }

                        if !restore_serial_default
                            && (reuse_sequence || old_field.default != new_field.default)
                        {
                            if let Some(default) = &new_field.default {
                                stmts.push(format!(
                                    "ALTER TABLE {relation} ALTER COLUMN {column} SET DEFAULT {default}"
                                ));
                            } else {
                                stmts.push(format!(
                                    "ALTER TABLE {relation} ALTER COLUMN {column} DROP DEFAULT"
                                ));
                            }
                        }

                        if historical_change && new_field.unique {
                            let name =
                                ident(&oxyde_codec::unique_constraint_name(table, &new_field.name));
                            stmts.push(format!(
                                "ALTER TABLE {relation} ADD CONSTRAINT {name} {} ({column})",
                                unique_clause(new_field),
                            ));
                        } else if new_unique && (!old_unique || policy_changed) {
                            stmts.push(format!(
                                "ALTER TABLE {relation} ADD {} ({column})",
                                unique_clause(new_field),
                            ));
                        }

                        Ok(stmts)
                    }
                }
            }

            MigrationOp::CreateIndex { table, index } => {
                Ok(vec![build_create_index(table, index, dialect)?])
            }

            MigrationOp::DropIndex {
                table,
                name,
                index_def: _,
            } => {
                let mut stmt = SeaIndex::drop();
                stmt.name(name).table(Alias::new(table));
                Ok(vec![build_sql!(stmt, dialect)])
            }

            MigrationOp::AddForeignKey { table, fk } => {
                Ok(vec![build_sql!(build_fk_stmt(table, fk), dialect)])
            }

            MigrationOp::DropForeignKey {
                table,
                name,
                fk_def: _,
            } => {
                let mut stmt = SeaForeignKey::drop();
                stmt.name(name).table(Alias::new(table));
                Ok(vec![build_sql!(stmt, dialect)])
            }

            MigrationOp::AddCheck { table, check } => Ok(vec![format!(
                "ALTER TABLE {} ADD CONSTRAINT {} CHECK ({})",
                table, check.name, check.expression
            )]),

            MigrationOp::DropCheck {
                table,
                name,
                check_def: _,
            } => Ok(match dialect {
                Dialect::Postgres => {
                    vec![format!("ALTER TABLE {} DROP CONSTRAINT {}", table, name)]
                }
            }),
        }
    }
}
