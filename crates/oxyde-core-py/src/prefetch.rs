//! Associate hydrated relation rows in batches on the calling Python thread.

use crate::convert::{DECIMAL_TYPE, UUID_TYPE};
use pyo3::exceptions::{PyRecursionError, PyTypeError};
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBool, PyDict, PyFloat, PyFrozenSet, PyInt, PyList, PyString, PyTuple, PyType};

static MAPPING_TYPE: PyOnceLock<Py<PyType>> = PyOnceLock::new();
static NAN_KEY: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

#[derive(Clone, Copy)]
struct KeyColumn<'a, 'py> {
    field: &'a Bound<'py, PyString>,
    position: Option<usize>,
    matches: Option<&'a Bound<'py, PyList>>,
}

impl<'a, 'py> KeyColumn<'a, 'py> {
    fn attr(field: &'a Bound<'py, PyString>) -> Self {
        Self {
            field,
            position: None,
            matches: None,
        }
    }

    fn read(self, row: &Bound<'py, PyAny>, index: usize) -> PyResult<Option<Bound<'py, PyAny>>> {
        let value = if let Some(matches) = self.matches {
            Some(matches.get_item(index)?)
        } else {
            match self.position {
                Some(i) => Some(row.cast::<PyTuple>()?.get_item(i)?),
                None => row.getattr_opt(self.field)?,
            }
        };
        Ok(value.filter(|key| !key.is_none()))
    }

    fn key<R>(
        self,
        value: &Bound<'py, PyAny>,
        f: impl FnOnce(&Bound<'py, PyAny>) -> PyResult<R>,
    ) -> PyResult<R> {
        let result = match normalized(value, 0) {
            Ok(key) => f(key.as_ref().unwrap_or(value)),
            Err(err) => Err(err),
        };
        result.map_err(|err| {
            if !err.is_instance_of::<PyTypeError>(value.py()) {
                return err;
            }
            let py = value.py();
            let make_error = || -> PyResult<PyErr> {
                let field = self.field.to_str()?;
                let ty = value.get_type().name()?;
                let message = format!("Unsupported prefetch key for {field:?}: {ty}");
                let kind = py
                    .import("oxyde.exceptions")?
                    .getattr("FieldLookupError")?
                    .cast_into::<PyType>()?;
                Ok(PyErr::from_type(kind, (message,)))
            };
            match make_error() {
                Ok(error) => {
                    error.set_cause(py, Some(err));
                    error
                }
                Err(err) => err,
            }
        })
    }
}

// Keep native Python hashes and equality for scalar values. Container keys
// only need a hashable view, since the original object is also a SQL bind.
fn normalized<'py>(value: &Bound<'py, PyAny>, depth: usize) -> PyResult<Option<Bound<'py, PyAny>>> {
    if value.is_exact_instance_of::<PyInt>()
        || value.is_exact_instance_of::<PyString>()
        || value.is_none()
    {
        return Ok(None);
    }
    let py = value.py();
    if depth >= 256 {
        return Err(PyRecursionError::new_err(
            "prefetch key is nested too deeply",
        ));
    }
    if value.is_instance_of::<PyList>() || value.is_instance_of::<PyTuple>() {
        let mut elements = Vec::new();
        for item in value.try_iter()? {
            let item = item?;
            elements.push(normalized(&item, depth + 1)?.unwrap_or(item));
        }
        return Ok(Some(PyTuple::new(py, elements)?.into_any()));
    }
    if value.is_instance_of::<PyBool>() {
        // PostgreSQL JSON booleans and numbers are distinct.
        return Ok(Some(
            PyTuple::new(py, [py.get_type::<PyBool>().into_any(), value.clone()])?.into_any(),
        ));
    }
    if let Ok(float) = value.cast::<PyFloat>() {
        return if float.value().is_nan() {
            nan_key(py).map(Some)
        } else {
            Ok(None)
        };
    }
    if value.get_type().is(UUID_TYPE.import(py, "uuid", "UUID")?) {
        return Ok(None);
    }
    if value.is_instance(DECIMAL_TYPE.import(py, "decimal", "Decimal")?)? {
        return if value
            .call_method0(pyo3::intern!(py, "is_nan"))?
            .is_truthy()?
        {
            nan_key(py).map(Some)
        } else {
            Ok(None)
        };
    }
    if value.is_instance(MAPPING_TYPE.import(py, "collections.abc", "Mapping")?)? {
        let mut entries = Vec::new();
        for entry in value.call_method0(pyo3::intern!(py, "items"))?.try_iter()? {
            let (key, item): (Bound<'py, PyAny>, Bound<'py, PyAny>) = entry?.extract()?;
            let item = normalized(&item, depth + 1)?.unwrap_or(item);
            entries.push(PyTuple::new(py, [key, item])?);
        }
        let contents = PyFrozenSet::new(py, entries)?.into_any();
        return Ok(Some(
            PyTuple::new(py, [py.get_type::<PyDict>().into_any(), contents])?.into_any(),
        ));
    }
    Ok(None)
}

fn nan_key(py: Python<'_>) -> PyResult<Bound<'_, PyAny>> {
    Ok(NAN_KEY
        .get_or_try_init(py, || {
            Ok::<_, PyErr>(py.import("builtins")?.getattr("object")?.call0()?.unbind())
        })?
        .bind(py)
        .clone())
}

#[pyfunction(name = "_prefetch_distinct", signature = (rows, field, position=None, matched_keys=None))]
pub(crate) fn prefetch_distinct<'py>(
    rows: &Bound<'py, PyList>,
    field: &Bound<'py, PyString>,
    position: Option<usize>,
    matched_keys: Option<&Bound<'py, PyList>>,
) -> PyResult<Bound<'py, PyList>> {
    let column = KeyColumn {
        field,
        position,
        matches: matched_keys,
    };
    let distinct = PyDict::new(rows.py());
    for (index, row) in rows.iter().enumerate() {
        if let Some(value) = column.read(&row, index)? {
            column.key(&value, |key| distinct.set_default(key, &value))?;
        }
    }
    Ok(distinct.values())
}

fn append_group<'py>(
    groups: &Bound<'py, PyDict>,
    column: KeyColumn<'_, 'py>,
    value: &Bound<'py, PyAny>,
    row: &Bound<'py, PyAny>,
) -> PyResult<()> {
    column.key(value, |key| {
        let group = if let Some(list) = groups.get_item(key)? {
            list.cast_into::<PyList>()?
        } else {
            let list = PyList::empty(groups.py());
            groups.set_item(key, &list)?;
            list
        };
        group.append(row)
    })
}

fn parent_groups<'py>(
    parents: &Bound<'py, PyList>,
    field: &Bound<'py, PyString>,
    groups: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyList>> {
    // The caller copies each list when attaching it to the model.
    let empty = PyList::empty(parents.py()).into_any();
    let column = KeyColumn::attr(field);
    let mut attached = Vec::with_capacity(parents.len());
    for parent in parents.iter() {
        let group = match column.read(&parent, 0)? {
            Some(value) => column.key(&value, |key| groups.get_item(key))?,
            None => None,
        };
        attached.push(group.unwrap_or_else(|| empty.clone()));
    }
    PyList::new(parents.py(), attached)
}

#[pyfunction(name = "_prefetch_reverse", signature = (parents, parent_field, children, child_field, nested, matched_keys=None))]
pub(crate) fn prefetch_reverse<'py>(
    parents: &Bound<'py, PyList>,
    parent_field: &Bound<'py, PyString>,
    children: &Bound<'py, PyList>,
    child_field: &Bound<'py, PyString>,
    nested: bool,
    matched_keys: Option<&Bound<'py, PyList>>,
) -> PyResult<(Bound<'py, PyList>, Option<Bound<'py, PyList>>)> {
    let groups = PyDict::new(parents.py());
    let column = KeyColumn {
        field: child_field,
        position: None,
        matches: matched_keys,
    };
    for (index, child) in children.iter().enumerate() {
        if let Some(key) = column.read(&child, index)? {
            append_group(&groups, column, &key, &child)?;
        }
    }
    let nested_groups = nested.then(|| groups.values());
    Ok((
        parent_groups(parents, parent_field, &groups)?,
        nested_groups,
    ))
}

type LinkColumn<'py> = (Bound<'py, PyString>, Option<Bound<'py, PyList>>);

#[pyfunction(name = "_prefetch_many")]
pub(crate) fn prefetch_many<'py>(
    parents: &Bound<'py, PyList>,
    parent_field: &Bound<'py, PyString>,
    links: &Bound<'py, PyList>,
    link_fields: (LinkColumn<'py>, LinkColumn<'py>),
    targets: &Bound<'py, PyList>,
    target_field: &Bound<'py, PyString>,
    projected: bool,
) -> PyResult<Bound<'py, PyList>> {
    let indexed = PyDict::new(parents.py());
    let target_column = KeyColumn::attr(target_field);
    for target in targets.iter() {
        if let Some(value) = target_column.read(&target, 0)? {
            target_column.key(&value, |key| indexed.set_item(key, &target))?;
        }
    }

    let ((source_field, source_matches), (link_target_field, target_matches)) = link_fields;
    let source = KeyColumn {
        field: &source_field,
        position: projected.then_some(0),
        matches: source_matches.as_ref(),
    };
    let target = KeyColumn {
        field: &link_target_field,
        position: projected.then_some(1),
        matches: target_matches.as_ref(),
    };
    let groups = PyDict::new(parents.py());
    for (index, link) in links.iter().enumerate() {
        let (Some(source_value), Some(target_value)) =
            (source.read(&link, index)?, target.read(&link, index)?)
        else {
            continue;
        };
        if let Some(row) = target.key(&target_value, |key| indexed.get_item(key))? {
            append_group(&groups, source, &source_value, &row)?;
        }
    }
    parent_groups(parents, parent_field, &groups)
}
