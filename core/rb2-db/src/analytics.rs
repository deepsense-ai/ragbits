//! Python storage callbacks cross the GIL only for a bounded page or a cancellation check.
use pyo3::{exceptions::PyValueError, prelude::*};
use ragbits_analytics_core::{Page, Reader, RowRead, ScanOptions};
use serde_json::Value;

fn python_error(error: anyhow::Error) -> PyErr {
    match error.downcast::<PyErr>() {
        Ok(error) => error,
        Err(error) => PyValueError::new_err(error.to_string()),
    }
}

#[pyfunction]
pub fn analytics_calculate(py: Python<'_>, operation: String, data: String) -> PyResult<String> {
    py.allow_threads(move || {
        let data = serde_json::from_str(&data)?;
        ragbits_analytics_core::calculate(&operation, data).map(|value| value.to_string())
    })
    .map_err(python_error)
}

struct PythonReader {
    page: Py<PyAny>,
    cancelled: Py<PyAny>,
}
impl Reader for PythonReader {
    fn read_page(
        &self,
        table: &str,
        after: Option<&[Value]>,
        limit: usize,
    ) -> anyhow::Result<Page> {
        Python::with_gil(|py| {
            let raw: String =
                self.page.call1(py, (table, serde_json::to_string(&after)?, limit))?.extract(py)?;
            let rows: Vec<RowRead> = serde_json::from_str(&raw)?;
            let next = (rows.len() == limit).then(|| rows.last().unwrap().key.clone());
            Ok(Page { rows, next })
        })
    }
    fn cancelled(&self) -> anyhow::Result<bool> {
        Python::with_gil(|py| Ok(self.cancelled.call0(py)?.extract(py)?))
    }
}

#[pyfunction]
pub fn analytics_scan(
    py: Python<'_>,
    page: Py<PyAny>,
    cancelled: Py<PyAny>,
    options: String,
    prices: String,
) -> PyResult<String> {
    py.allow_threads(move || {
        let options: Value = serde_json::from_str(&options)?;
        let prices: Vec<ragbits_analytics_core::ModelPrice> = serde_json::from_str(&prices)?;
        let limit = options["limit"].as_u64().map_or(usize::MAX, |value| value as usize);
        let scan_options = ScanOptions {
            limit,
            deadline: options["deadline_seconds"]
                .as_f64()
                .map(|seconds| std::time::Duration::from_secs_f64(seconds.max(0.0))),
            agents: serde_json::from_value(options["agents"].clone())?,
            page_size: options["page_size"].as_u64().unwrap_or(256).max(1) as usize,
        };
        let result =
            ragbits_analytics_core::scan(&PythonReader { page, cancelled }, &prices, scan_options)?;
        Ok(ragbits_analytics_core::facts_payload(&result, limit).to_string())
    })
    .map_err(python_error)
}
