//! Materialize Rust query results on the calling Python thread.

use std::{collections::HashMap, sync::Arc};

use crate::convert::{cell_to_py, CellConverter};
use oxyde_driver::{Cell, RelationReferences, RelationRows, RowSet};
use pyo3::exceptions::{PyIndexError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple};

type PyRelation<'py> = (Vec<String>, Bound<'py, PyList>, Bound<'py, PyList>);
type PyNestedRelation<'py> = (
    Vec<String>,
    Bound<'py, PyList>,
    Bound<'py, PyList>,
    JoinRefs,
);

#[pyclass(frozen, module = "oxyde._oxyde_core")]
struct JoinRefs {
    refs: Arc<RelationReferences>,
    root_count: usize,
}

#[pymethods]
impl JoinRefs {
    fn by_root<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        PyList::new(py, self.refs.by_root(self.root_count))
    }
}

#[pyclass(frozen, module = "oxyde._oxyde_core")]
pub(crate) struct ResultRows(pub RowSet);

#[pymethods]
impl ResultRows {
    #[getter]
    fn columns(&self) -> Vec<String> {
        self.0.columns.clone()
    }

    fn __len__(&self) -> usize {
        self.0.rows.len()
    }

    fn dicts<'py>(
        &self,
        py: Python<'py>,
        keys: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyList>> {
        let keys: Vec<Bound<'py, PyString>> = keys.extract()?;
        let keys: Vec<_> = keys
            .into_iter()
            .take(self.0.columns.len())
            .enumerate()
            .collect();
        dict_rows(py, &self.0.rows, &self.0.kinds, &keys)
    }

    fn project_dicts<'py>(
        &self,
        py: Python<'py>,
        keys: Vec<Option<Bound<'py, PyString>>>,
    ) -> PyResult<Bound<'py, PyList>> {
        if keys.len() != self.0.columns.len() {
            return Err(PyValueError::new_err(
                "projection width must match result columns",
            ));
        }
        let selected: Vec<_> = keys
            .into_iter()
            .enumerate()
            .filter_map(|(i, key)| key.map(|key| (i, key)))
            .collect();
        dict_rows(py, &self.0.rows, &self.0.kinds, &selected)
    }

    fn joined_dicts<'py>(
        &self,
        py: Python<'py>,
        keys: Vec<Bound<'py, PyString>>,
    ) -> PyResult<Bound<'py, PyList>> {
        let keys: Vec<_> = keys
            .into_iter()
            .take(self.0.columns.len())
            .enumerate()
            .collect();
        let mut positions = HashMap::new();
        let mut joins = Vec::with_capacity(self.0.relations.len());
        for relation in &self.0.relations {
            let (refs, parent_prefix) = relation.refs.indexed();
            let parent = parent_prefix.map(|prefix| positions[prefix]);
            positions.insert(relation.prefix.as_str(), joins.len());

            let keys: Vec<_> = relation
                .columns
                .iter()
                .enumerate()
                .map(|(i, key)| (i, PyString::new(py, &format!("{}__{key}", relation.prefix))))
                .collect();
            let missing = PyDict::new(py);
            for (_, key) in &keys {
                missing.set_item(key, py.None())?;
            }
            let mut converter = CellConverter::default();
            let dicts = relation
                .rows
                .iter()
                .map(|row| dict_row(py, row, &relation.kinds, &keys, &mut converter))
                .collect::<PyResult<Vec<_>>>()?;
            joins.push((refs, parent, dicts, missing));
        }

        let mut row_refs: Vec<Option<u32>> = vec![None; joins.len()];
        let mut converter = CellConverter::default();
        let output = PyList::empty(py);
        for (root, row) in self.0.rows.iter().enumerate() {
            let dict = dict_row(py, row, &self.0.kinds, &keys, &mut converter)?;
            // Relations are in parent-first order. Reuse the reference
            // resolved for the parent of this row instead of walking its path.
            for (i, (refs, parent, dicts, missing)) in joins.iter().enumerate() {
                let reference = match parent {
                    Some(parent) => row_refs[*parent].and_then(|index| refs[index as usize]),
                    None => refs[root],
                };
                row_refs[i] = reference;
                let related = reference.map_or(missing, |index| &dicts[index as usize]);
                dict.update(related.as_mapping())?;
            }
            output.append(dict)?;
        }
        Ok(output)
    }

    fn tuples<'py>(
        &self,
        py: Python<'py>,
        indices: &Bound<'py, PyList>,
    ) -> PyResult<Bound<'py, PyList>> {
        let indices: Vec<Option<usize>> = indices.extract()?;
        for index in indices.iter().flatten() {
            self.check_index(*index)?;
        }
        let mut converter = CellConverter::default();
        let rows = PyList::empty(py);
        let mut values = Vec::with_capacity(indices.len());
        for row in &self.0.rows {
            for index in &indices {
                values.push(match index {
                    Some(index) => cell_to_py(
                        py,
                        &mut converter,
                        &row[*index],
                        self.0.kinds[*index].is_some(),
                    )?,
                    None => py.None().into_bound(py),
                });
            }
            rows.append(PyTuple::new(py, values.drain(..))?)?;
        }
        Ok(rows)
    }

    fn column<'py>(&self, py: Python<'py>, index: usize) -> PyResult<Bound<'py, PyList>> {
        self.check_index(index)?;
        let mut converter = CellConverter::default();
        let values = PyList::empty(py);
        let native = self.0.kinds[index].is_some();
        for row in &self.0.rows {
            values.append(cell_to_py(py, &mut converter, &row[index], native)?)?;
        }
        Ok(values)
    }

    fn relation<'py>(&self, py: Python<'py>, prefix: &str) -> PyResult<Option<PyRelation<'py>>> {
        let Some(relation) = self.find_relation(prefix) else {
            return Ok(None);
        };
        Ok(Some((
            relation.columns.clone(),
            relation_dicts(py, relation)?,
            PyList::new(py, relation.refs.by_root(self.0.rows.len()))?,
        )))
    }

    fn nested_relation<'py>(
        &self,
        py: Python<'py>,
        prefix: &str,
        parent_prefix: &str,
    ) -> PyResult<Option<PyNestedRelation<'py>>> {
        let Some(relation) = self.find_relation(prefix) else {
            return Ok(None);
        };
        let Some(by_parent) = relation.refs.by_parent(parent_prefix) else {
            return Ok(None);
        };
        Ok(Some((
            relation.columns.clone(),
            relation_dicts(py, relation)?,
            PyList::new(py, by_parent.iter().copied())?,
            JoinRefs {
                refs: Arc::clone(&relation.refs),
                root_count: self.0.rows.len(),
            },
        )))
    }

    #[getter]
    fn relation_prefixes(&self) -> Vec<&str> {
        self.0
            .relations
            .iter()
            .map(|relation| relation.prefix.as_str())
            .collect()
    }
}

impl ResultRows {
    fn find_relation(&self, prefix: &str) -> Option<&RelationRows> {
        self.0
            .relations
            .iter()
            .find(|relation| relation.prefix == prefix)
    }

    fn check_index(&self, index: usize) -> PyResult<()> {
        if index < self.0.columns.len() {
            Ok(())
        } else {
            Err(PyIndexError::new_err("result column index out of range"))
        }
    }
}

fn relation_dicts<'py>(py: Python<'py>, relation: &RelationRows) -> PyResult<Bound<'py, PyList>> {
    let keys: Vec<_> = relation
        .columns
        .iter()
        .enumerate()
        .map(|(i, key)| (i, PyString::new(py, key)))
        .collect();
    dict_rows(py, &relation.rows, &relation.kinds, &keys)
}

fn dict_rows<'py>(
    py: Python<'py>,
    rows: &[Vec<Cell>],
    kinds: &[Option<&str>],
    keys: &[(usize, Bound<'py, PyString>)],
) -> PyResult<Bound<'py, PyList>> {
    let output = PyList::empty(py);
    let mut converter = CellConverter::default();
    for row in rows {
        output.append(dict_row(py, row, kinds, keys, &mut converter)?)?;
    }
    Ok(output)
}

fn dict_row<'py>(
    py: Python<'py>,
    row: &[Cell],
    kinds: &[Option<&str>],
    keys: &[(usize, Bound<'py, PyString>)],
    converter: &mut CellConverter<'py>,
) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(py);
    for (i, key) in keys {
        dict.set_item(
            key,
            cell_to_py(py, converter, &row[*i], kinds[*i].is_some())?,
        )?;
    }
    Ok(dict)
}
