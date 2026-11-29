use super::{make_object_name, spec_has_enum, FieldDef, IndexDef, MigrateError, Result, TableDef};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

#[must_use]
pub fn primary_key_name(table: &str) -> String {
    make_object_name(table, None, "pkey")
}

/// Column names are ordered for DDL and unordered for unique-index inference.
pub fn validate_key_columns(columns: &[String]) -> Result<()> {
    let mut seen = BTreeSet::new();
    if columns.is_empty()
        || columns
            .iter()
            .any(|c| c.is_empty() || c.contains('\0') || !seen.insert(c))
    {
        return Err(MigrateError::SnapshotError(format!(
            "expected nonempty, distinct primary key columns, got {columns:?}"
        )));
    }
    Ok(())
}

pub fn validate_model_key<'a>(
    table: &str,
    key: &[String],
    fields: impl Iterator<Item = (&'a str, bool)>,
) -> Result<()> {
    validate_key_columns(key)?;
    let fields: Vec<_> = fields.collect();
    for name in key {
        if !fields.iter().any(|(col, _)| col == name) {
            return Err(MigrateError::SnapshotError(format!(
                "unknown primary key column {name:?} on table {table:?}"
            )));
        }
    }
    let mut identities = fields.iter().filter(|(_, identity)| *identity);
    if let Some((id, _)) = identities.next() {
        if identities.next().is_some() || !key.iter().any(|c| c == id) {
            return Err(MigrateError::SnapshotError(format!("table {table} requires at most one scalar identity and it must belong to its primary key")));
        }
    }
    Ok(())
}

#[derive(Debug, Clone)]
pub struct UniqueKeys(BTreeSet<BTreeSet<String>>);

impl UniqueKeys {
    pub fn from_columns<'a>(
        key: &[String],
        fields: impl Iterator<Item = (&'a str, bool)>,
        indexes: &[IndexDef],
    ) -> Self {
        let mut known = BTreeSet::new();
        let mut sets = BTreeSet::new();
        for (name, unique) in fields {
            known.insert(name);
            if unique {
                sets.insert(BTreeSet::from([name.to_owned()]));
            }
        }
        if !key.is_empty() {
            sets.insert(key.iter().cloned().collect());
        }
        for index in indexes {
            if index.unique
                && index
                    .where_clause
                    .as_deref()
                    .is_none_or(|s| s.trim().is_empty())
            {
                let columns: Vec<_> = index.leading_columns().map(str::to_owned).collect();
                if !columns.is_empty()
                    && columns.len() == index.fields.len()
                    && columns.iter().all(|c| known.contains(c.as_str()))
                {
                    sets.insert(columns.into_iter().collect());
                }
            }
        }
        Self(sets)
    }

    #[must_use]
    pub fn accepts(&self, columns: &[String]) -> bool {
        let set = columns.iter().cloned().collect::<BTreeSet<_>>();
        set.len() == columns.len() && self.0.contains(&set)
    }

    #[must_use]
    pub fn columns(&self) -> Vec<Vec<String>> {
        self.0.iter().map(|s| s.iter().cloned().collect()).collect()
    }
}

impl TableDef {
    #[must_use]
    pub fn effective_key(&self) -> Vec<String> {
        self.primary_key.clone().unwrap_or_else(|| {
            self.fields
                .iter()
                .filter(|f| f.primary_key)
                .map(|f| f.name.clone())
                .collect()
        })
    }

    pub fn validate_key(&self, columns: &[String]) -> Result<()> {
        validate_key_columns(columns)?;
        for name in columns {
            if !self.fields.iter().any(|f| &f.name == name) {
                return Err(MigrateError::SnapshotError(format!(
                    "unknown primary key column {name:?} on table {:?}",
                    self.name
                )));
            }
        }
        Ok(())
    }

    /// Preserve scalar identity (and therefore serial type) when only the
    /// physical constraint changes. An empty override suppresses inference.
    pub fn set_database_key(&mut self, columns: Vec<String>) {
        let inferred = self
            .fields
            .iter()
            .filter(|f| f.primary_key)
            .map(|f| &f.name);
        self.primary_key = (!inferred.eq(columns.iter())).then_some(columns);
    }

    #[must_use]
    pub fn unique_keys(&self) -> UniqueKeys {
        UniqueKeys::from_columns(
            &self.effective_key(),
            self.fields.iter().map(|f| (f.name.as_str(), f.unique)),
            &self.indexes,
        )
    }
}

impl FieldDef {
    #[must_use]
    pub fn storage_requires_not_null(&self) -> bool {
        if self.creates_sequence() {
            return true;
        }
        let Some(typ) = self.db_type.as_deref() else {
            return false;
        };
        if spec_has_enum(&self.column_type) {
            return false;
        }
        let tokens = top_level_tokens(typ);
        [
            &["NOT", "NULL"][..],
            &["GENERATED", "ALWAYS", "AS", "IDENTITY"],
            &["GENERATED", "BY", "DEFAULT", "AS", "IDENTITY"],
        ]
        .into_iter()
        .any(|clause| {
            tokens.windows(clause.len()).any(|window| {
                window
                    .iter()
                    .zip(clause)
                    .all(|(token, keyword)| token.eq_ignore_ascii_case(keyword.as_bytes()))
            })
        })
    }

    #[must_use]
    pub fn physically_nullable(&self, key: &[String]) -> bool {
        self.nullable && !key.contains(&self.name) && !self.storage_requires_not_null()
    }

    #[must_use]
    pub fn independent_unique(&self, key: &[String]) -> bool {
        self.unique && key != std::slice::from_ref(&self.name)
    }
}

fn identifier_start(byte: u8) -> bool {
    byte.is_ascii_alphabetic() || byte == b'_' || !byte.is_ascii()
}

fn identifier_part(byte: u8) -> bool {
    identifier_start(byte) || byte.is_ascii_digit()
}

fn quoted_end(mut input: &[u8], quote: u8, escapes: bool) -> &[u8] {
    while let Some((&byte, tail)) = input.split_first() {
        input = tail;
        if byte == quote {
            if !input.starts_with(&[quote]) {
                return input;
            }
            input = &input[1..];
        } else if byte == b'\\' && escapes && !input.is_empty() {
            input = &input[1..];
        }
    }
    input
}

fn block_comment_end(mut input: &[u8]) -> &[u8] {
    let mut depth = 1;
    while !input.is_empty() {
        if input.starts_with(b"/*") {
            depth += 1;
            input = &input[2..];
        } else if input.starts_with(b"*/") {
            depth -= 1;
            input = &input[2..];
            if depth == 0 {
                break;
            }
        } else {
            input = &input[1..];
        }
    }
    input
}

fn dollar_quote_end(input: &[u8]) -> Option<&[u8]> {
    let tag = &input[1..];
    let end = if tag.starts_with(b"$") {
        1
    } else if tag.first().copied().is_some_and(identifier_start) {
        tag.iter().position(|&byte| !identifier_part(byte))? + 1
    } else {
        return None;
    };
    if input.get(end) != Some(&b'$') {
        return None;
    }
    let (delimiter, tail) = input.split_at(end + 1);
    Some(
        tail.windows(delimiter.len())
            .position(|window| window == delimiter)
            .map_or(&[][..], |start| &tail[start + delimiter.len()..]),
    )
}

// We only need consecutive unquoted keywords outside expressions. Punctuation
// and quoted text break a keyword run, and comments behave as whitespace.
fn top_level_tokens(sql: &str) -> Vec<&[u8]> {
    let mut input = sql.as_bytes();
    let mut depth = 0usize;
    let mut tokens = Vec::new();
    while let Some((&byte, tail)) = input.split_first() {
        if byte.is_ascii_whitespace() {
            input = tail;
            continue;
        }
        if input.starts_with(b"--") {
            input = input
                .iter()
                .position(|&c| c == b'\n' || c == b'\r')
                .map_or(&[][..], |end| &input[end..]);
            continue;
        }
        if input.starts_with(b"/*") {
            input = block_comment_end(&input[2..]);
            continue;
        }
        let at_top = depth == 0;
        let mut token = &[][..];
        input = match byte {
            b'(' | b'[' => {
                depth += 1;
                tail
            }
            b')' | b']' => {
                depth = depth.saturating_sub(1);
                tail
            }
            b'\'' | b'"' => quoted_end(tail, byte, false),
            b'e' | b'E' if tail.starts_with(b"'") => quoted_end(&tail[1..], b'\'', true),
            b'$' => dollar_quote_end(input).unwrap_or(tail),
            byte if identifier_start(byte) => {
                let end = input
                    .iter()
                    .position(|&c| !identifier_part(c) && c != b'$')
                    .unwrap_or(input.len());
                let (word, rest) = input.split_at(end);
                token = word;
                rest
            }
            _ => tail,
        };
        if at_top {
            tokens.push(token);
        }
    }
    tokens
}

/// Other column constraints whose physical representation changes when a
/// column enters/leaves the PK, even when the declared field stays identical.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct KeyEffects {
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub relax_nullability: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub add_unique: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub add_unique_nulls_not_distinct: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub drop_unique: Vec<String>,
    /// Older generated operations have no recorded null policy.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub drop_unique_null_policies: BTreeMap<String, bool>,
}

impl KeyEffects {
    #[must_use]
    pub fn between(fields: &[FieldDef], old: &[String], new: &[String]) -> Self {
        let mut changes = Self::default();
        for f in fields {
            if old.contains(&f.name) && f.physically_nullable(new) {
                changes.relax_nullability.push(f.name.clone());
            }
            match (f.independent_unique(old), f.independent_unique(new)) {
                (false, true) if f.nulls_not_distinct => {
                    changes.add_unique_nulls_not_distinct.push(f.name.clone());
                }
                (false, true) => changes.add_unique.push(f.name.clone()),
                (true, false) => {
                    changes.drop_unique.push(f.name.clone());
                    changes
                        .drop_unique_null_policies
                        .insert(f.name.clone(), f.nulls_not_distinct);
                }
                _ => {}
            }
        }
        changes
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn drop_unique_effects_round_trip_legacy_and_order_policy_keys() {
        let legacy = r#"{"drop_unique":["b","a"]}"#;
        let mut effects: KeyEffects = serde_json::from_str(legacy).unwrap();
        assert_eq!(serde_json::to_string(&effects).unwrap(), legacy);
        effects.drop_unique_null_policies.insert("b".into(), false);
        effects.drop_unique_null_policies.insert("a".into(), true);
        assert_eq!(
            serde_json::to_string(&effects).unwrap(),
            r#"{"drop_unique":["b","a"],"drop_unique_null_policies":{"a":true,"b":false}}"#
        );
    }

    #[test]
    fn raw_column_constraints_are_recognized_outside_nested_sql() {
        for (sql, required) in [
            ("bigint NOT NULL CHECK (amount > 0)", true),
            ("bigint not /* comment /* nested */ */ null", true),
            ("bigint not -- comment\nnull", true),
            ("bigint CHECK (amount IS NOT NULL)", false),
            ("text DEFAULT $doc$not null$doc$", false),
            ("text DEFAULT E'not\\' null NOT NULL'", false),
            ("bigint CONSTRAINT \"NOT NULL\" CHECK (amount > 0)", false),
            ("bigint /* NOT NULL */", false),
        ] {
            let field: FieldDef = serde_json::from_value(serde_json::json!({
                "name": "amount",
                "column_type": {"kind": "big_integer"},
                "db_type": sql,
                "nullable": true,
                "primary_key": false,
                "unique": false,
            }))
            .unwrap();
            assert_eq!(field.storage_requires_not_null(), required, "{sql}");
        }
    }

    #[test]
    fn serial_identity_stays_not_null_when_it_leaves_the_key() {
        let field: FieldDef = serde_json::from_value(serde_json::json!({
            "name": "id",
            "column_type": {"kind": "big_integer"},
            "nullable": true,
            "primary_key": true,
            "unique": false,
        }))
        .unwrap();
        assert!(!field.physically_nullable(&[]));
        let old = ["id".into(), "observed_at".into()];
        let effects = KeyEffects::between(&[field], &old, &[]);
        assert_eq!(effects.relax_nullability, Vec::<String>::new());
    }
}
