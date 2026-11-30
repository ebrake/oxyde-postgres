use super::{do_block, ident, literal, Result};
use oxyde_codec::{HypertableDef, MigrateError};

const VERSION_CHECK: &str = r"SELECT e.extversion, n.nspname INTO installed, ext_schema
  FROM pg_catalog.pg_extension e JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace
  WHERE e.extname = 'timescaledb';
  IF installed IS NULL OR NOT coalesce((regexp_match(installed, '^([0-9]+)[.]([0-9]+)'))::int[] >= ARRAY[2,23], false) THEN
    RAISE EXCEPTION 'TimescaleDB 2.23.0 or newer is required (installed: %)', coalesce(installed, 'absent');
  END IF;";

pub(super) fn preflight() -> String {
    do_block(&format!(
        "DECLARE installed text; ext_schema name; BEGIN\n  {VERSION_CHECK}\nEND;"
    ))
}

pub(super) fn convert(table: &str, def: &HypertableDef) -> Result<String> {
    if table.is_empty()
        || def.time_column.is_empty()
        || table.contains('\0')
        || def.time_column.contains('\0')
    {
        return Err(MigrateError::MigrationError(
            "expected a table and a dimension column".into(),
        ));
    }
    let relation = ident(table);
    let regclass = literal(&relation);
    let column = literal(&def.time_column);
    let migrate_data = def.migrate_data;
    Ok(do_block(&format!(
        r"DECLARE
  installed text;
  ext_schema name;
  rel regclass;
  dimension_col text := {column};
  rel_schema name;
  rel_name name;
  dimensions text[];
BEGIN
  {VERSION_CHECK}
  LOCK TABLE {relation} IN ACCESS EXCLUSIVE MODE;
  rel := {regclass}::regclass;
  SELECT n.nspname, c.relname INTO STRICT rel_schema, rel_name
  FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace WHERE c.oid = rel;
  IF NOT EXISTS (
    SELECT 1 FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_constraint k
      ON k.conrelid = a.attrelid AND k.contype = 'p' AND a.attnum = ANY(k.conkey)
    WHERE a.attrelid = rel AND a.attname = dimension_col AND a.attnotnull AND a.attgenerated = ''
      AND a.atttypid IN ('date'::regtype, 'timestamp'::regtype, 'timestamptz'::regtype,
                         'int2'::regtype, 'int4'::regtype, 'int8'::regtype)
  ) THEN
    RAISE EXCEPTION 'Hypertable %.% requires a NOT NULL date, timestamp, or integer primary key column %', rel_schema, rel_name, dimension_col;
  END IF;
  SELECT array_agg(d.dimension_type || ':' || d.column_name ORDER BY d.dimension_number) INTO dimensions
  FROM timescaledb_information.dimensions d
  WHERE d.hypertable_schema = rel_schema AND d.hypertable_name = rel_name;
  IF dimensions IS NOT NULL THEN
    IF dimensions <> ARRAY['Time:' || dimension_col] THEN
      RAISE EXCEPTION 'Hypertable %.% has dimensions %, expected one time dimension on %', rel_schema, rel_name, dimensions, dimension_col;
    END IF;
    RETURN;
  END IF;
  EXECUTE format('SELECT %I.create_hypertable($1, %I.by_range($2), migrate_data => $3, if_not_exists => TRUE, create_default_indexes => FALSE)', ext_schema, ext_schema)
    USING rel, dimension_col::name, {migrate_data};
END;"
    )))
}
