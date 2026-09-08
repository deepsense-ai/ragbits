//! Thin PyO3 binding over redb: byte-keyed tables, explicit transactions, nothing else.
//!
//! All policy — key encoding, value serialization, module namespaces, schema versioning —
//! lives in the pure-Python layer of this wheel (`python/rb2/db/`). This module only makes
//! redb's mechanics safe to hold from Python:
//!
//! - every file-touching call releases the GIL (`py.allow_threads`), so a thread blocked on
//!   redb's single writer can never deadlock against Python code running inside the current
//!   write transaction;
//! - transactions are owned handles; dropping an uncommitted `WriteTxn` aborts it (that IS the
//!   rollback path);
//! - `range` returns a materialized list — a lazy cursor would pin a redb iterator across
//!   Python frames.

// redb's error enums are as large as they are; boxing them in every closure buys nothing here.
#![allow(clippy::result_large_err)]

mod analytics;

use std::ops::Bound as RangeBound;
use std::sync::{Arc, Mutex, RwLock};

use pyo3::create_exception;
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use redb::{ReadableTable, ReadableTableMetadata, TableDefinition, TableError, TableHandle};

create_exception!(_native, StorageError, PyRuntimeError);

type Bytes = Vec<u8>;
type Pair = (Bytes, Bytes);

fn table_def(name: &str) -> TableDefinition<'_, &'static [u8], &'static [u8]> {
    TableDefinition::new(name)
}

fn storage_err(err: impl std::fmt::Display) -> PyErr {
    StorageError::new_err(err.to_string())
}

fn closed_err() -> PyErr {
    StorageError::new_err("transaction is closed")
}

fn bounds<'a>(
    lo: Option<&'a [u8]>,
    hi: Option<&'a [u8]>,
) -> (RangeBound<&'a [u8]>, RangeBound<&'a [u8]>) {
    (
        lo.map_or(RangeBound::Unbounded, RangeBound::Included),
        hi.map_or(RangeBound::Unbounded, RangeBound::Excluded),
    )
}

fn collect_range<T: ReadableTable<&'static [u8], &'static [u8]>>(
    table: &T,
    lo: Option<&[u8]>,
    hi: Option<&[u8]>,
    reverse: bool,
    limit: Option<usize>,
) -> Result<Vec<Pair>, redb::StorageError> {
    let iter = table.range::<&[u8]>(bounds(lo, hi))?;
    let mut out = Vec::new();
    let limit = limit.unwrap_or(usize::MAX);
    type Item<'a> = (redb::AccessGuard<'a, &'static [u8]>, redb::AccessGuard<'a, &'static [u8]>);
    let mut push =
        |item: Result<Item<'_>, redb::StorageError>| -> Result<bool, redb::StorageError> {
            let (k, v) = item?;
            out.push((k.value().to_vec(), v.value().to_vec()));
            Ok(out.len() >= limit)
        };
    if reverse {
        for item in iter.rev() {
            if push(item)? {
                break;
            }
        }
    } else {
        for item in iter {
            if push(item)? {
                break;
            }
        }
    }
    Ok(out)
}

fn to_py_pairs(py: Python<'_>, pairs: Vec<Pair>) -> Vec<(Py<PyBytes>, Py<PyBytes>)> {
    pairs
        .into_iter()
        .map(|(k, v)| (PyBytes::new(py, &k).unbind(), PyBytes::new(py, &v).unbind()))
        .collect()
}

/// One redb database file. Cheap to clone handles out of; thread-safe.
#[pyclass(frozen)]
struct Database {
    inner: Arc<RwLock<redb::Database>>,
}

#[pymethods]
impl Database {
    /// Open (creating if missing) the database file. Fails if another process holds the file.
    #[staticmethod]
    fn open(py: Python<'_>, path: &str) -> PyResult<Self> {
        let db = py.allow_threads(|| redb::Database::create(path)).map_err(storage_err)?;
        Ok(Self { inner: Arc::new(RwLock::new(db)) })
    }

    fn begin_read(&self, py: Python<'_>) -> PyResult<ReadTxn> {
        let inner = Arc::clone(&self.inner);
        let txn = py.allow_threads(|| inner.read().unwrap().begin_read()).map_err(storage_err)?;
        Ok(ReadTxn { txn: Mutex::new(Some(txn)) })
    }

    /// Blocks until redb's single write slot is free. The GIL is released while waiting.
    fn begin_write(&self, py: Python<'_>) -> PyResult<WriteTxn> {
        let inner = Arc::clone(&self.inner);
        let txn = py.allow_threads(|| inner.read().unwrap().begin_write()).map_err(storage_err)?;
        Ok(WriteTxn { txn: Mutex::new(Some(txn)) })
    }

    /// Reclaim free space. Fails if any transaction is open.
    fn compact(&self, py: Python<'_>) -> PyResult<bool> {
        let inner = Arc::clone(&self.inner);
        py.allow_threads(|| inner.write().unwrap().compact()).map_err(storage_err)
    }
}

fn read_only_get(
    txn: &redb::ReadTransaction,
    table: &str,
    key: &[u8],
) -> Result<Option<Bytes>, PyErr> {
    match txn.open_table(table_def(table)) {
        Ok(t) => Ok(t.get(key).map_err(storage_err)?.map(|g| g.value().to_vec())),
        // A table nobody has written yet is an empty table, not an error.
        Err(TableError::TableDoesNotExist(_)) => Ok(None),
        Err(e) => Err(storage_err(e)),
    }
}

fn read_only_range(
    txn: &redb::ReadTransaction,
    table: &str,
    lo: Option<&[u8]>,
    hi: Option<&[u8]>,
    reverse: bool,
    limit: Option<usize>,
) -> Result<Vec<Pair>, PyErr> {
    match txn.open_table(table_def(table)) {
        Ok(t) => collect_range(&t, lo, hi, reverse, limit).map_err(storage_err),
        Err(TableError::TableDoesNotExist(_)) => Ok(Vec::new()),
        Err(e) => Err(storage_err(e)),
    }
}

/// Run `f` against the transaction held in `slot`, GIL released, and put it back afterwards.
///
/// Take-and-return (rather than borrowing under the lock) keeps the closure `Send` without
/// requiring the transaction type to be `Sync` — redb's `WriteTransaction` is `Send` only.
/// Because both txn types are `Send`, the pyclasses need no `unsendable` marker: a handle that
/// leaks into another thread via a traceback frame is simply dropped there (aborting it),
/// instead of pyo3 leaking the object with a warning.
fn with_txn<T: Send, R: Send>(
    slot: &Mutex<Option<T>>,
    py: Python<'_>,
    f: impl FnOnce(&T) -> Result<R, PyErr> + Send,
) -> PyResult<R> {
    let mut guard = slot.lock().unwrap();
    let txn = guard.take().ok_or_else(closed_err)?;
    let (txn, result) = py.allow_threads(move || {
        let r = f(&txn);
        (txn, r)
    });
    *guard = Some(txn);
    result
}

/// MVCC snapshot. Never blocks writers and is never blocked by them.
#[pyclass]
struct ReadTxn {
    txn: Mutex<Option<redb::ReadTransaction>>,
}

#[pymethods]
impl ReadTxn {
    fn get(&self, py: Python<'_>, table: &str, key: &[u8]) -> PyResult<Option<Py<PyBytes>>> {
        let out = with_txn(&self.txn, py, |txn| read_only_get(txn, table, key))?;
        Ok(out.map(|v| PyBytes::new(py, &v).unbind()))
    }

    #[pyo3(signature = (table, lo=None, hi=None, reverse=false, limit=None))]
    fn range(
        &self,
        py: Python<'_>,
        table: &str,
        lo: Option<&[u8]>,
        hi: Option<&[u8]>,
        reverse: bool,
        limit: Option<usize>,
    ) -> PyResult<Vec<(Py<PyBytes>, Py<PyBytes>)>> {
        let pairs =
            with_txn(&self.txn, py, |txn| read_only_range(txn, table, lo, hi, reverse, limit))?;
        Ok(to_py_pairs(py, pairs))
    }

    fn list_tables(&self, py: Python<'_>) -> PyResult<Vec<String>> {
        with_txn(&self.txn, py, |txn| {
            let tables = txn.list_tables().map_err(storage_err)?;
            Ok(tables.map(|t| t.name().to_string()).collect())
        })
    }

    /// Entry count from the table's own metadata — no scan, so it stays cheap on a table too
    /// large to read. A table nobody has written yet is empty, not an error (as for `get`).
    fn len(&self, py: Python<'_>, table: &str) -> PyResult<u64> {
        with_txn(&self.txn, py, |txn| match txn.open_table(table_def(table)) {
            Ok(t) => t.len().map_err(storage_err),
            Err(TableError::TableDoesNotExist(_)) => Ok(0),
            Err(e) => Err(storage_err(e)),
        })
    }

    fn close(&self) {
        self.txn.lock().unwrap().take();
    }
}

/// The one exclusive writer. Drop without commit() == abort (rollback).
#[pyclass]
struct WriteTxn {
    txn: Mutex<Option<redb::WriteTransaction>>,
}

#[pymethods]
impl WriteTxn {
    fn get(&self, py: Python<'_>, table: &str, key: &[u8]) -> PyResult<Option<Py<PyBytes>>> {
        let out: Option<Bytes> = with_txn(&self.txn, py, |txn| {
            let t = txn.open_table(table_def(table)).map_err(storage_err)?;
            let value = t.get(key).map_err(storage_err)?.map(|g| g.value().to_vec());
            Ok(value)
        })?;
        Ok(out.map(|v| PyBytes::new(py, &v).unbind()))
    }

    #[pyo3(signature = (table, lo=None, hi=None, reverse=false, limit=None))]
    fn range(
        &self,
        py: Python<'_>,
        table: &str,
        lo: Option<&[u8]>,
        hi: Option<&[u8]>,
        reverse: bool,
        limit: Option<usize>,
    ) -> PyResult<Vec<(Py<PyBytes>, Py<PyBytes>)>> {
        let pairs: Vec<Pair> = with_txn(&self.txn, py, |txn| {
            let t = txn.open_table(table_def(table)).map_err(storage_err)?;
            collect_range(&t, lo, hi, reverse, limit).map_err(storage_err)
        })?;
        Ok(to_py_pairs(py, pairs))
    }

    /// Opening a table creates it — this is the only DDL redb has.
    fn open_table(&self, py: Python<'_>, table: &str) -> PyResult<()> {
        with_txn(&self.txn, py, |txn| {
            txn.open_table(table_def(table)).map(|_| ()).map_err(storage_err)
        })
    }

    fn put(&self, py: Python<'_>, table: &str, key: &[u8], value: &[u8]) -> PyResult<()> {
        with_txn(&self.txn, py, |txn| {
            let mut t = txn.open_table(table_def(table)).map_err(storage_err)?;
            t.insert(key, value).map_err(storage_err)?;
            Ok(())
        })
    }

    fn delete(&self, py: Python<'_>, table: &str, key: &[u8]) -> PyResult<bool> {
        with_txn(&self.txn, py, |txn| match txn.open_table(table_def(table)) {
            Ok(mut t) => Ok(t.remove(key).map_err(storage_err)?.is_some()),
            Err(TableError::TableDoesNotExist(_)) => Ok(false),
            Err(e) => Err(storage_err(e)),
        })
    }

    #[pyo3(signature = (table, lo=None, hi=None))]
    fn delete_range(
        &self,
        py: Python<'_>,
        table: &str,
        lo: Option<&[u8]>,
        hi: Option<&[u8]>,
    ) -> PyResult<u64> {
        with_txn(&self.txn, py, |txn| match txn.open_table(table_def(table)) {
            Ok(mut t) => {
                let removed = t
                    .extract_from_if::<&[u8], _>(bounds(lo, hi), |_, _| true)
                    .map_err(storage_err)?;
                let mut n = 0u64;
                for item in removed {
                    item.map_err(storage_err)?;
                    n += 1;
                }
                Ok(n)
            }
            Err(TableError::TableDoesNotExist(_)) => Ok(0),
            Err(e) => Err(storage_err(e)),
        })
    }

    fn delete_table(&self, py: Python<'_>, table: &str) -> PyResult<bool> {
        with_txn(&self.txn, py, |txn| txn.delete_table(table_def(table)).map_err(storage_err))
    }

    fn list_tables(&self, py: Python<'_>) -> PyResult<Vec<String>> {
        with_txn(&self.txn, py, |txn| {
            let tables = txn.list_tables().map_err(storage_err)?;
            Ok(tables.map(|t| t.name().to_string()).collect())
        })
    }

    /// Durable (fsynced) commit. The transaction is unusable afterwards.
    fn commit(&self, py: Python<'_>) -> PyResult<()> {
        let txn = self.txn.lock().unwrap().take().ok_or_else(closed_err)?;
        py.allow_threads(|| txn.commit()).map_err(storage_err)
    }

    /// Explicit rollback. Dropping without commit aborts too; this just makes it visible.
    fn abort(&self, py: Python<'_>) -> PyResult<()> {
        let txn = self.txn.lock().unwrap().take().ok_or_else(closed_err)?;
        py.allow_threads(|| txn.abort()).map_err(storage_err)
    }
}

#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(analytics::analytics_calculate, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::analytics_scan, m)?)?;
    m.add_class::<Database>()?;
    m.add_class::<ReadTxn>()?;
    m.add_class::<WriteTxn>()?;
    m.add("StorageError", m.py().get_type::<StorageError>())?;
    Ok(())
}

#[cfg(test)]
mod tests {
    // Pure-redb semantics the binding relies on; no Python involved.
    const T: redb::TableDefinition<&[u8], &[u8]> = redb::TableDefinition::new("core/t");

    #[test]
    fn drop_without_commit_aborts() {
        let dir = tempfile::tempdir().unwrap();
        let db = redb::Database::create(dir.path().join("x.redb")).unwrap();
        {
            let txn = db.begin_write().unwrap();
            txn.open_table(T).unwrap().insert(b"k".as_slice(), b"v".as_slice()).unwrap();
            // dropped here — no commit
        }
        let txn = db.begin_read().unwrap();
        assert!(txn.open_table(T).is_err()); // table creation rolled back too
    }

    #[test]
    fn mvcc_snapshot_isolation() {
        let dir = tempfile::tempdir().unwrap();
        let db = redb::Database::create(dir.path().join("x.redb")).unwrap();
        let w = db.begin_write().unwrap();
        w.open_table(T).unwrap().insert(b"k".as_slice(), b"1".as_slice()).unwrap();
        w.commit().unwrap();

        let r = db.begin_read().unwrap();
        let w = db.begin_write().unwrap();
        w.open_table(T).unwrap().insert(b"k".as_slice(), b"2".as_slice()).unwrap();
        w.commit().unwrap();
        // The read txn still sees the old value.
        assert_eq!(r.open_table(T).unwrap().get(b"k".as_slice()).unwrap().unwrap().value(), b"1");
    }
}
