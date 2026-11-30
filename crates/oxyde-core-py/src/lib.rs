//! PyO3 Python extension module exposing Rust core to Python.
//!
//! This crate builds the `oxyde._oxyde_core` Python module that provides the bridge
//! between Python's ORM layer and Rust's database execution layer.
//!
//! # Module Name
//!
//! Compiled as `_oxyde_core.cpython-*.so` and imported as:
//! ```python
//! import oxyde._oxyde_core
//! ```
//!
//! # Architecture
//!
//! ```text
//! Python Query → IR dict → msgpack → Rust → SQL → DB
//!                                         ↓
//! Python models ← Pydantic ← native rows
//! ```
//!
//! # Exposed Functions
//!
//! ## Pool Management
//! - `init_pool(name, url, settings)` → Coroutine
//! - `init_pool_overwrite(name, url, settings)` → Coroutine
//! - `close_pool(name)` → Coroutine
//! - `close_all_pools()` → Coroutine
//!
//! ## Notifications
//! - `listen(pool_name, channels)` → Coroutine[ListenerHandle]
//!
//! ## Query Execution
//! - `execute(pool_name, ir_bytes)` → Coroutine[bytes]
//! - `execute_in_transaction(pool_name, tx_id, ir_bytes)` → Coroutine[bytes]
//! - `execute_rows(pool_name, ir_bytes)` → Coroutine[ResultRows]
//! - `execute_rows_in_transaction(pool_name, tx_id, ir_bytes)` → Coroutine[ResultRows]
//! - `serialize_column_values(values, columns, fallback, registry, builtins, map_first=True)` → dict
//!
//! ## Transactions
//! - `begin_transaction(pool_name)` → Coroutine[int]
//! - `commit_transaction(tx_id)` → Coroutine
//! - `rollback_transaction(tx_id)` → Coroutine
//! - `create_savepoint(tx_id, name)` → Coroutine
//! - `rollback_to_savepoint(tx_id, name)` → Coroutine
//! - `release_savepoint(tx_id, name)` → Coroutine
//!
//! ## Debug/Introspection
//! - `render_sql(pool_name, ir_bytes)` → Coroutine[(str, list)]
//! - `render_sql_debug(ir_bytes, dialect)` → (str, list)
//! - `explain(pool_name, ir_bytes, analyze, format)` → Coroutine
//!
//! ## Migrations
//! - `migration_compute_diff(old_json, new_json)` → str
//! - `migration_to_sql(operations_json, dialect)` → list[str]
//! - `migration_validate_schema(snapshot_json)` → list[str] (raises `ValueError`)
//! - `migration_validate_extension_name(name)` → None (raises `ValueError`)
//! - `migration_infer_name(operations_json)` → str
//!
//! # Async Integration
//!
//! Uses `pyo3_asyncio::tokio` to expose Rust async functions as Python coroutines.
//! All async functions return awaitable objects compatible with asyncio.
//!
//! # Validation Strategy
//!
//! - **Write path**: Pydantic validates in Python before Rust receives data
//! - **Read path**: Rust returns raw data, Python validates with Pydantic
//! - **Rust layer**: Only validates IR structure, not data values
//!
//! # ABI Version
//!
//! `__abi_version__ = 5` exposed for Python-side compatibility checking.

// Use mimalloc as global allocator if feature enabled
#[cfg(feature = "mimalloc")]
#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

// Use jemalloc as global allocator if feature enabled
#[cfg(feature = "jemalloc")]
#[global_allocator]
static GLOBAL: tikv_jemallocator::Jemalloc = tikv_jemallocator::Jemalloc;

mod convert;
mod errors;
mod execute;
mod listener;
mod migration;
mod pool;
mod prefetch;
mod result_rows;
mod serialize;
mod types;

use pyo3::prelude::*;

/// ABI version for compatibility checking
const ABI_VERSION: u32 = 5;

/// Python module definition
#[pymodule(name = "_oxyde_core", gil_used = false)]
fn oxyde_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__abi_version__", ABI_VERSION)?;

    m.add_function(wrap_pyfunction!(pool::init_pool, m)?)?;
    m.add_function(wrap_pyfunction!(pool::init_pool_overwrite, m)?)?;
    m.add_function(wrap_pyfunction!(pool::close_pool, m)?)?;
    m.add_function(wrap_pyfunction!(pool::close_all_pools, m)?)?;
    m.add_function(wrap_pyfunction!(listener::listen, m)?)?;
    m.add_function(wrap_pyfunction!(execute::execute, m)?)?;
    m.add_function(wrap_pyfunction!(execute::execute_rows, m)?)?;
    m.add_function(wrap_pyfunction!(execute::execute_rows_in_transaction, m)?)?;
    m.add_class::<result_rows::ResultRows>()?;
    m.add_function(wrap_pyfunction!(prefetch::prefetch_distinct, m)?)?;
    m.add_function(wrap_pyfunction!(prefetch::prefetch_reverse, m)?)?;
    m.add_function(wrap_pyfunction!(prefetch::prefetch_many, m)?)?;
    m.add_function(wrap_pyfunction!(serialize::serialize_column_values, m)?)?;
    m.add_function(wrap_pyfunction!(serialize::serialize_filter_list, m)?)?;
    m.add_function(wrap_pyfunction!(pool::begin_transaction, m)?)?;
    m.add_function(wrap_pyfunction!(pool::commit_transaction, m)?)?;
    m.add_function(wrap_pyfunction!(pool::rollback_transaction, m)?)?;
    m.add_function(wrap_pyfunction!(pool::create_savepoint, m)?)?;
    m.add_function(wrap_pyfunction!(pool::rollback_to_savepoint, m)?)?;
    m.add_function(wrap_pyfunction!(pool::release_savepoint, m)?)?;
    m.add_function(wrap_pyfunction!(pool::pool_backend, m)?)?;
    m.add_function(wrap_pyfunction!(execute::execute_in_transaction, m)?)?;
    m.add_function(wrap_pyfunction!(execute::render_sql, m)?)?;
    m.add_function(wrap_pyfunction!(execute::render_sql_debug, m)?)?;
    m.add_function(wrap_pyfunction!(execute::explain, m)?)?;

    // Migration functions
    m.add_class::<migration::SchemaReplay>()?;
    m.add_class::<migration::ModelKeys>()?;
    m.add_function(wrap_pyfunction!(migration::migration_compute_diff, m)?)?;
    m.add_function(wrap_pyfunction!(migration::migration_to_sql, m)?)?;
    m.add_function(wrap_pyfunction!(migration::migration_validate_schema, m)?)?;
    m.add_function(wrap_pyfunction!(
        migration::migration_validate_extension_name,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(migration::migration_infer_name, m)?)?;

    // Exception classes (constraint classification comes from the driver)
    m.add("DatabaseError", m.py().get_type::<errors::DatabaseError>())?;
    m.add(
        "_ListenerFailed",
        m.py().get_type::<errors::_ListenerFailed>(),
    )?;
    m.add(
        "UnsupportedServerVersionError",
        m.py().get_type::<errors::UnsupportedServerVersionError>(),
    )?;
    m.add(
        "IntegrityError",
        m.py().get_type::<errors::IntegrityError>(),
    )?;
    m.add(
        "UniqueViolationError",
        m.py().get_type::<errors::UniqueViolationError>(),
    )?;
    m.add(
        "ForeignKeyViolationError",
        m.py().get_type::<errors::ForeignKeyViolationError>(),
    )?;
    m.add(
        "NotNullViolationError",
        m.py().get_type::<errors::NotNullViolationError>(),
    )?;
    m.add(
        "CheckViolationError",
        m.py().get_type::<errors::CheckViolationError>(),
    )?;

    Ok(())
}
