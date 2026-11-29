use super::{ident, literal, Result};
use oxyde_codec::{unique_constraint_name, validate_key_columns, KeyEffects};
use std::fmt::Write;

fn unique_catalog(table: &str, column: &str) -> String {
    let relation = literal(&ident(table));
    let column = literal(column);
    format!(
        "FROM pg_catalog.pg_constraint c
  JOIN pg_catalog.pg_attribute a ON a.attrelid = c.conrelid
  JOIN pg_catalog.pg_index i ON i.indexrelid = c.conindid
  WHERE c.conrelid = {relation}::regclass AND c.contype = 'u'
    AND a.attname = {column}::name AND a.attnum > 0 AND NOT a.attisdropped
    AND c.conkey = ARRAY[a.attnum] AND i.indnatts = 1 AND NOT c.condeferrable"
    )
}

/// A pre-composite-key ALTER could create a named UNIQUE on the scalar PK.
/// Only that exact name and shape identify the optional legacy constraint.
pub(super) fn reconcile_legacy_unique(table: &str, column: &str, desired: Option<bool>) -> String {
    let relation = ident(table);
    let constraint = unique_constraint_name(table, column);
    let catalog = unique_catalog(table, column);
    let lookup = format!(
        "  SELECT i.indnullsnotdistinct INTO legacy_policy\n  {catalog} AND c.conname = {}::name;\n",
        literal(&constraint),
    );
    let drop = format!(
        "ALTER TABLE {relation} DROP CONSTRAINT {} RESTRICT;",
        ident(&constraint)
    );
    if let Some(policy) = desired {
        let clause = if policy {
            "UNIQUE NULLS NOT DISTINCT"
        } else {
            "UNIQUE"
        };
        format!(
            "{lookup}  IF legacy_policy IS DISTINCT FROM {policy} THEN
    IF legacy_policy IS NOT NULL THEN
      {drop}
    END IF;
    ALTER TABLE {relation} ADD {clause} ({});
  END IF;
",
            ident(column)
        )
    } else {
        format!("{lookup}  IF legacy_policy IS NOT NULL THEN\n    {drop}\n  END IF;\n")
    }
}

/// Resolve an ORM column UNIQUE under the table lock held by the caller.
/// A renamed constraint or one with a PostgreSQL-generated suffix can lack
/// the conventional name. Avoid guessing when multiple candidates remain.
pub(super) fn drop_unique(table: &str, column: &str, nulls_not_distinct: Option<bool>) -> String {
    let relation = literal(&ident(table));
    let column_name = literal(column);
    let preferred = literal(&unique_constraint_name(table, column));
    let catalog = unique_catalog(table, column);
    let nulls = nulls_not_distinct.map_or_else(String::new, |flag| {
        format!(" AND i.indnullsnotdistinct = {flag}")
    });
    format!(
        "  SELECT array_agg(c.conname) INTO unique_names
  {catalog}{nulls};
  IF {preferred}::name = ANY(unique_names) THEN
    unique_name := {preferred}::name;
  ELSIF cardinality(unique_names) = 1 THEN
    unique_name := unique_names[1];
  ELSE
    RAISE EXCEPTION 'Expected one tracked UNIQUE constraint for %.% (found %)',
      {relation}::regclass, {column_name}, coalesce(cardinality(unique_names), 0);
  END IF;
  EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I RESTRICT', {relation}::regclass, unique_name);
"
    )
}

pub(super) fn relax_nullability(table: &str, columns: &[String]) -> String {
    let relation = ident(table);
    let regclass = literal(&relation);
    let mut body = String::new();
    for col in columns {
        writeln!(body, "  IF EXISTS (SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid = {regclass}::regclass AND attname = {}::name AND attidentity = '') THEN
    ALTER TABLE {relation} ALTER COLUMN {} DROP NOT NULL;
  END IF;", literal(col), ident(col)).unwrap();
    }
    body
}

/// Each returned block is one statement on one connection. Names in mutable
/// catalog state are quoted by PostgreSQL; static names are quoted here.
pub(super) fn alter(
    table: &str,
    target: Option<&[String]>,
    effects: Option<&KeyEffects>,
) -> Result<Vec<String>> {
    if let Some(columns) = target {
        validate_key_columns(columns)?;
    }
    let relation = ident(table);
    let regclass = literal(&relation);
    let columns = target.unwrap_or_default();
    let expected = columns
        .iter()
        .map(|c| literal(c))
        .collect::<Vec<_>>()
        .join(", ");
    let mut body = format!(
        "DECLARE
  actual_name name;
  actual_columns name[];
  legacy_policy boolean;
  unique_names name[];
  unique_name name;
BEGIN
  LOCK TABLE {relation} IN ACCESS EXCLUSIVE MODE;
  SELECT c.conname, ARRAY(
    SELECT a.attname
    FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, pos)
    JOIN pg_catalog.pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
    ORDER BY k.pos
  ) INTO actual_name, actual_columns
  FROM pg_catalog.pg_constraint c
  WHERE c.conrelid = {regclass}::regclass AND c.contype = 'p';
  IF coalesce(actual_columns, ARRAY[]::name[]) = ARRAY[{expected}]::name[] THEN
    RETURN;
  END IF;
  IF actual_name IS NOT NULL THEN
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I RESTRICT', {regclass}::regclass, actual_name);
  END IF;
"
    );
    if let Some(effects) = effects {
        for col in &effects.drop_unique {
            body.push_str(&drop_unique(
                table,
                col,
                effects.drop_unique_null_policies.get(col).copied(),
            ));
        }
        body.push_str(&relax_nullability(table, &effects.relax_nullability));
        for (keys, policy) in [
            (&effects.add_unique, false),
            (&effects.add_unique_nulls_not_distinct, true),
        ] {
            for col in keys {
                body.push_str(&reconcile_legacy_unique(table, col, Some(policy)));
            }
        }
    }
    if target.is_some() {
        let key = columns
            .iter()
            .map(|c| ident(c))
            .collect::<Vec<_>>()
            .join(", ");
        writeln!(body, "  ALTER TABLE {relation} ADD PRIMARY KEY ({key});").unwrap();
    }
    body.push_str("END;");
    Ok(vec![super::do_block(&body)])
}
