//! Migration PyO3 wrappers: schema diff computation and SQL generation.

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;

/// Compute diff between two schema snapshots (JSON)
///
/// Args:
///     old_json: Old schema snapshot as JSON string
///     new_json: New schema snapshot as JSON string
///
/// Returns:
///     JSON string with list of migration operations
#[pyfunction]
pub(crate) fn migration_compute_diff(old_json: &str, new_json: &str) -> PyResult<String> {
    use oxyde_migrate::{compute_diff, Snapshot};

    let old = Snapshot::from_json(old_json)
        .map_err(|e| PyErr::new::<PyValueError, _>(format!("Failed to parse old snapshot: {e}")))?;

    let new = Snapshot::from_json(new_json)
        .map_err(|e| PyErr::new::<PyValueError, _>(format!("Failed to parse new snapshot: {e}")))?;

    let ops =
        compute_diff(&old, &new).map_err(|e| PyErr::new::<PyValueError, _>(format!("{e}")))?;

    serde_json::to_string(&ops)
        .map_err(|e| PyErr::new::<PyValueError, _>(format!("Failed to serialize operations: {e}")))
}

/// Validate a model snapshot and return its sorted extension requirements.
#[pyfunction]
pub(crate) fn migration_validate_schema(snapshot_json: &str) -> PyResult<Vec<String>> {
    let snapshot = oxyde_migrate::Snapshot::from_json(snapshot_json)
        .map_err(|e| PyValueError::new_err(e.to_string()))?;
    snapshot
        .validate_model_schema()
        .map_err(|e| PyValueError::new_err(e.to_string()))?;
    Ok(snapshot
        .required_extensions()
        .into_iter()
        .map(String::from)
        .collect())
}

/// Validate a PostgreSQL extension name using the shared contract.
#[pyfunction]
pub(crate) fn migration_validate_extension_name(name: &str) -> PyResult<()> {
    oxyde_codec::ExtensionName::try_from(name.to_string())
        .map(|_| ())
        .map_err(PyValueError::new_err)
}

/// Infer a filesystem-safe migration name from serialized operations.
#[pyfunction]
pub(crate) fn migration_infer_name(operations_json: &str) -> PyResult<String> {
    let ops: Vec<oxyde_codec::MigrationOp> = serde_json::from_str(operations_json)
        .map_err(|e| PyValueError::new_err(format!("Failed to parse operations: {e}")))?;
    Ok(oxyde_migrate::infer_migration_name(&ops))
}

/// Convert migration operations to SQL statements
///
/// Operations are rendered in the supplied order. Callers are responsible for
/// supplying dependency-safe operation ordering.
///
/// Args:
///     operations_json: JSON string with list of migration operations
///
/// Returns:
///     List of SQL statements
#[pyfunction]
pub(crate) fn migration_to_sql(operations_json: &str, dialect: &str) -> PyResult<Vec<String>> {
    use oxyde_codec::MigrationOp;
    use oxyde_sql::{Dialect, Migration};

    let ops: Vec<MigrationOp> = serde_json::from_str(operations_json)
        .map_err(|e| PyErr::new::<PyValueError, _>(format!("Failed to parse operations: {e}")))?;

    let dialect_enum = match dialect {
        "postgres" => Dialect::Postgres,
        _ => {
            return Err(PyErr::new::<PyValueError, _>(format!(
                "Invalid dialect: {dialect}"
            )))
        }
    };

    let migration = Migration {
        name: String::new(),
        operations: ops,
    };
    migration
        .to_sql(dialect_enum)
        .map_err(|e| PyErr::new::<PyRuntimeError, _>(format!("Migration error: {e}")))
}

/// Validated once, then shared by all insert builders for this model.
#[pyclass(frozen, module = "oxyde._oxyde_core")]
pub(crate) struct ModelKeys {
    table: String,
    keys: oxyde_codec::UniqueKeys,
}

#[pymethods]
impl ModelKeys {
    #[new]
    #[allow(
        clippy::needless_pass_by_value,
        reason = "PyO3 extracts Python sequences into Vec"
    )]
    #[pyo3(signature = (table, fields, indexes_json, primary_key=None))]
    fn new(
        table: String,
        fields: Vec<(String, bool, bool)>,
        indexes_json: &str,
        primary_key: Option<Vec<String>>,
    ) -> PyResult<Self> {
        let indexes: Vec<oxyde_codec::IndexDef> =
            serde_json::from_str(indexes_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
        let key = if let Some(columns) = primary_key {
            oxyde_codec::validate_model_key(
                &table,
                &columns,
                fields.iter().map(|(n, p, _)| (n.as_str(), *p)),
            )
            .map_err(|e| PyValueError::new_err(e.to_string()))?;
            columns
        } else {
            fields
                .iter()
                .filter(|(_, p, _)| *p)
                .map(|(n, _, _)| n.clone())
                .collect()
        };
        let keys = oxyde_codec::UniqueKeys::from_columns(
            &key,
            fields.iter().map(|(n, _, u)| (n.as_str(), *u)),
            &indexes,
        );
        Ok(Self { table, keys })
    }

    fn columns(&self) -> Vec<Vec<String>> {
        self.keys.columns()
    }

    #[allow(
        clippy::needless_pass_by_value,
        reason = "PyO3 extracts Python sequences into Vec"
    )]
    fn validate_conflict_target(&self, columns: Vec<String>) -> PyResult<()> {
        if !self.keys.accepts(&columns) {
            return Err(PyValueError::new_err(format!(
                "invalid conflict target {columns:?} for {}: declared unique keys are {:?}",
                self.table,
                self.keys.columns()
            )));
        }
        Ok(())
    }
}

/// Stateful, database-free schema replay shared by Python and Rust callers.
#[pyclass(module = "oxyde._oxyde_core")]
pub(crate) struct SchemaReplay {
    state: oxyde_migrate::Snapshot,
    retained_sequences: Option<oxyde_migrate::RetainedSequences>,
}

#[pymethods]
impl SchemaReplay {
    #[new]
    #[pyo3(signature = (track_retained_sequences=false))]
    fn new(track_retained_sequences: bool) -> Self {
        Self {
            state: oxyde_migrate::Snapshot::new(),
            retained_sequences: track_retained_sequences
                .then(oxyde_migrate::RetainedSequences::default),
        }
    }

    fn apply(&mut self, op_json: &str) -> PyResult<()> {
        let op = serde_json::from_str(op_json)
            .map_err(|e| PyValueError::new_err(format!("Failed to parse operation: {e}")))?;
        let result = if let Some(retained) = &mut self.retained_sequences {
            retained.apply_operation(&mut self.state, &op)
        } else {
            oxyde_migrate::apply_operation(&mut self.state, &op)
        };
        result.map_err(|e| PyValueError::new_err(e.to_string()))
    }

    fn validate_hypertables(&self) -> PyResult<()> {
        self.state
            .validate_hypertables()
            .map_err(|e| PyValueError::new_err(e.to_string()))
    }

    fn retained_sequence_columns(&self) -> Vec<(&str, &str)> {
        self.retained_sequences
            .iter()
            .flat_map(oxyde_migrate::RetainedSequences::columns)
            .collect()
    }

    fn resolve(&self, op_json: &str) -> PyResult<String> {
        let op = serde_json::from_str(op_json)
            .map_err(|e| PyValueError::new_err(format!("Failed to parse operation: {e}")))?;
        let op = oxyde_migrate::resolve_operation(&self.state, &op)
            .map_err(|e| PyValueError::new_err(e.to_string()))?;
        serde_json::to_string(&op).map_err(|e| PyValueError::new_err(e.to_string()))
    }

    fn has_table(&self, table: &str) -> bool {
        self.state.tables.contains_key(table)
    }

    fn field_json(&self, table: &str, column: &str) -> PyResult<Option<String>> {
        self.state
            .tables
            .get(table)
            .and_then(|table| table.fields.iter().find(|field| field.name == column))
            .map(serde_json::to_string)
            .transpose()
            .map_err(|e| PyValueError::new_err(e.to_string()))
    }

    fn snapshot_json(&self) -> PyResult<String> {
        self.state
            .to_json()
            .map_err(|e| PyValueError::new_err(e.to_string()))
    }
}
