//! Simulator CPU routines; scheduler, store and router calls retain their original implementations.
mod events;
mod xqa;

use pyo3::exceptions::{PyIndexError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyFloat, PyInt, PyList, PySet, PyTuple};

fn encode(value: &Bound<'_, PyAny>) -> PyResult<(f64, i8)> {
    if value.is_none() {
        return Ok((f64::NAN, 2));
    }
    if value.is_instance_of::<PyBool>() {
        return Err(PyTypeError::new_err("boolean step value"));
    }
    if value.is_instance_of::<PyFloat>() {
        return Ok((value.extract()?, 1));
    }
    if value.is_instance_of::<PyInt>() {
        return integer(value);
    }
    let numpy = value.py().import("numpy")?;
    if value.is_instance(&numpy.getattr("bool_")?)? {
        return Err(PyTypeError::new_err("boolean step value"));
    }
    if value.is_instance(&numpy.getattr("floating")?)? {
        return Ok((value.extract()?, 1));
    }
    if value.is_instance(&numpy.getattr("integer")?)? {
        return integer(value);
    }
    Err(PyTypeError::new_err(format!("step value of kind {}", value.get_type().name()?)))
}

fn integer(value: &Bound<'_, PyAny>) -> PyResult<(f64, i8)> {
    if value.ge(-(1i64 << 53))? && value.le(1i64 << 53)? {
        Ok((value.extract()?, 0))
    } else {
        Err(PyValueError::new_err(format!("step value {value} is not exactly representable")))
    }
}

fn index(i: isize, len: usize) -> PyResult<usize> {
    let j = if i < 0 { len as isize + i } else { i };
    if j < 0 || j as usize >= len {
        Err(PyIndexError::new_err("step log index out of range"))
    } else {
        Ok(j as usize)
    }
}

#[pyclass]
struct StepLog {
    #[pyo3(get)]
    width: usize,
    /// Rows before `base` were forgotten (`forget_before`); indices stay absolute.
    #[pyo3(get)]
    base: usize,
    values: Vec<Vec<f64>>,
    kinds: Vec<Vec<i8>>,
}

impl StepLog {
    /// Position in the kept columns of absolute row `i` (negative: from the end).
    fn local(&self, i: isize) -> PyResult<usize> {
        let kept = self.kinds[0].len();
        if i < 0 {
            return index(i, kept);
        }
        let i = i as usize;
        if i < self.base || i >= self.base + kept {
            return Err(PyIndexError::new_err(format!("step row {i} outside kept rows {}..{}", self.base, self.base + kept)));
        }
        Ok(i - self.base)
    }
}

#[pymethods]
impl StepLog {
    #[new]
    fn new(width: usize) -> Self {
        Self { width, base: 0, values: vec![Vec::new(); width], kinds: vec![Vec::new(); width] }
    }

    /// Rows ever appended, including forgotten ones.
    fn __len__(&self) -> PyResult<usize> {
        Ok(self.base + self.kinds.first().ok_or_else(|| PyIndexError::new_err("empty step log columns"))?.len())
    }

    /// Drop rows before absolute index `i` (a long-running service keeps only rows still read or updated).
    fn forget_before(&mut self, i: usize) {
        let n = i.saturating_sub(self.base).min(self.kinds[0].len());
        for c in 0..self.width {
            self.values[c].drain(..n);
            self.kinds[c].drain(..n);
        }
        self.base += n;
    }

    fn append(&mut self, row: &Bound<'_, PyList>) -> PyResult<usize> {
        if row.len() > self.width {
            return Err(PyValueError::new_err(format!("row of {} values for a log of width {}", row.len(), self.width)));
        }
        let i = self.__len__()?;
        for c in 0..self.width {
            let (x, k) = if c < row.len() { encode(&row.get_item(c)?)? } else { (f64::NAN, 2) };
            self.values[c].push(x);
            self.kinds[c].push(k);
        }
        Ok(i)
    }

    fn set(&mut self, i: isize, column: isize, value: &Bound<'_, PyAny>) -> PyResult<()> {
        let (x, k) = encode(value)?;
        let c = index(column, self.width)?;
        let i = self.local(i)?;
        self.values[c][i] = x;
        self.kinds[c][i] = k;
        Ok(())
    }

    fn extend(&mut self, rows: &Bound<'_, PyList>) -> PyResult<()> {
        for row in rows.iter() {
            if row.len()? != self.width {
                return Err(PyValueError::new_err("span rows must contain every step column"));
            }
        }
        for c in 0..self.width {
            let encoded: Vec<_> = rows.iter().map(|row| encode(&row.get_item(c)?)).collect::<PyResult<_>>()?;
            self.values[c].extend(encoded.iter().map(|v| v.0));
            self.kinds[c].extend(encoded.iter().map(|v| v.1));
        }
        Ok(())
    }

    #[pyo3(signature = (start=0))]
    fn rows(slf: PyRef<'_, Self>, start: isize) -> PyResult<StepRows> {
        let end = slf.__len__()? as isize;
        Ok(StepRows { log: slf.into(), cursor: start, end })
    }

    fn nbytes(&self) -> usize {
        self.values.iter().map(|v| v.len() * 8).sum::<usize>() + self.kinds.iter().map(Vec::len).sum::<usize>()
    }

    // Export snapshots only when writing tables; hot append/set paths stay in Rust.
    #[getter]
    fn values<'py>(&self, py: Python<'py>) -> PyResult<Vec<Bound<'py, PyAny>>> {
        let memoryview = py.import("builtins")?.getattr("memoryview")?;
        self.values.iter().map(|col| {
            let bytes: Vec<u8> = col.iter().flat_map(|x| x.to_ne_bytes()).collect();
            memoryview.call1((PyBytes::new(py, &bytes),))?.call_method1("cast", ("d",))
        }).collect()
    }

    #[getter]
    fn kinds<'py>(&self, py: Python<'py>) -> PyResult<Vec<Bound<'py, PyAny>>> {
        let memoryview = py.import("builtins")?.getattr("memoryview")?;
        self.kinds.iter().map(|col| {
            let bytes: Vec<u8> = col.iter().map(|x| *x as u8).collect();
            memoryview.call1((PyBytes::new(py, &bytes),))?.call_method1("cast", ("b",))
        }).collect()
    }
}

#[pyclass]
struct StepRows {
    log: Py<StepLog>,
    cursor: isize,
    end: isize,
}

#[pymethods]
impl StepRows {
    fn __iter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> { slf }

    fn __next__<'py>(&mut self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyTuple>>> {
        if self.cursor >= self.end { return Ok(None); }
        let log = self.log.borrow(py);
        let i = log.local(self.cursor)?;
        self.cursor += 1;
        let mut row = Vec::<Py<PyAny>>::with_capacity(log.width);
        for c in 0..log.width {
            row.push(match log.kinds[c][i] {
                0 => (log.values[c][i] as i64).into_pyobject(py)?.into_any().unbind(),
                1 => log.values[c][i].into_pyobject(py)?.into_any().unbind(),
                _ => py.None(),
            });
        }
        Ok(Some(PyTuple::new(py, row)?))
    }
}

/// Owns the signed 32-bit output arrays of one Mooncake C call.
#[pyclass]
struct Int32Buffers {
    values: Vec<Vec<i32>>,
}

#[pymethods]
impl Int32Buffers {
    #[new]
    fn new(n: usize, outs: usize) -> Self { Self { values: vec![vec![0; n]; outs] } }

    // The caller keeps this owner alive until the synchronous C call returns.
    #[getter]
    fn addresses(&mut self) -> Vec<usize> {
        self.values.iter_mut().map(|row| row.as_mut_ptr() as usize).collect()
    }

    fn rows<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        let rows = self.values.iter().map(|row| PyList::new(py, row.iter().copied()))
            .collect::<PyResult<Vec<_>>>()?;
        PyList::new(py, rows)
    }
}

#[pyfunction]
fn mooncake_keys<'py>(py: Python<'py>, keys: Vec<String>, width: usize) -> PyResult<Bound<'py, PyBytes>> {
    let mut bytes = Vec::with_capacity(keys.len() * width);
    for key in keys {
        if key.len() > width {
            let repr = key.into_pyobject(py)?.repr()?;
            return Err(PyValueError::new_err(format!("Mooncake key longer than {width} bytes: {repr}")));
        }
        let end = bytes.len() + width;
        bytes.extend_from_slice(key.as_bytes());
        bytes.resize(end, b' ');
    }
    Ok(PyBytes::new(py, &bytes))
}

/// One fine-grained lookup's candidate keys, already in the master's fixed-width key layout.
#[pyclass]
struct LookupKeys {
    #[pyo3(get)]
    packed: Py<PyBytes>,
    n: usize,
}

#[pymethods]
impl LookupKeys {
    fn __len__(&self) -> usize { self.n }
}

/// The (group, hash) of every candidate in key order, with each group's namespace count.
#[pyclass]
struct LookupMeta {
    hashes: Vec<Py<PyBytes>>,
    groups: Vec<(usize, usize)>,
}

const HEX: &[u8; 16] = b"0123456789abcdef";

#[pyfunction]
fn lookup_candidates<'py>(py: Python<'py>, prefixes: Vec<Option<Vec<String>>>, block_hashes: &Bound<'py, PyAny>,
                          units: usize, width: usize) -> PyResult<(LookupKeys, LookupMeta)> {
    let bytes = py.import("builtins")?.getattr("bytes")?;
    let hashes: Vec<Bound<'py, PyBytes>> = block_hashes.try_iter()?.take(units).map(|h| {
        bytes.call1((h?,))?.downcast_into::<PyBytes>().map_err(Into::into)
    }).collect::<PyResult<_>>()?;
    let groups: Vec<(usize, usize)> = prefixes.iter().enumerate()
        .filter_map(|(g, names)| names.as_ref().map(|names| (g, names.len()))).collect();
    let n = hashes.len() * groups.iter().map(|&(_, count)| count).sum::<usize>();
    let mut packed = Vec::with_capacity(n * width);
    for &(g, _) in &groups {
        for h in &hashes {
            for prefix in prefixes[g].as_ref().unwrap() {
                let end = packed.len() + width;
                packed.extend_from_slice(prefix.as_bytes());
                packed.push(b'@');
                for &b in h.as_bytes() {
                    packed.push(HEX[(b >> 4) as usize]);
                    packed.push(HEX[(b & 15) as usize]);
                }
                if packed.len() > end {
                    return Err(PyValueError::new_err(format!("Mooncake key longer than {width} bytes: {prefix}@...")));
                }
                packed.resize(end, b' ');
            }
        }
    }
    Ok((LookupKeys { packed: PyBytes::new(py, &packed).unbind(), n },
        LookupMeta { hashes: hashes.into_iter().map(Bound::unbind).collect(), groups }))
}

/// The worker's exists_set: every candidate (group, hash) whose keys in all the group's namespaces exist.
#[pyfunction]
fn lookup_existing<'py>(py: Python<'py>, meta: PyRef<'py, LookupMeta>, status: PyRef<'py, Int32Buffers>)
                        -> PyResult<Bound<'py, PySet>> {
    let status = &status.values[0];
    let result = PySet::empty(py)?;
    let mut pos = 0;
    for &(g, count) in &meta.groups {
        for h in &meta.hashes {
            if status[pos..pos + count].iter().all(|&s| s == 1) {
                result.add((g, h.bind(py)))?;
            }
            pos += count;
        }
    }
    Ok(result)
}

#[pymodule]
fn sim_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<StepLog>()?;
    m.add_class::<Int32Buffers>()?;
    m.add_function(wrap_pyfunction!(xqa::xqa_sharing_us, m)?)?;
    m.add_class::<events::EventHeap>()?;
    m.add_function(wrap_pyfunction!(events::push, m)?)?;
    m.add_function(wrap_pyfunction!(events::observes_decode, m)?)?;
    m.add_function(wrap_pyfunction!(events::decode_horizon, m)?)?;
    m.add_function(wrap_pyfunction!(events::process_event, m)?)?;
    m.add_function(wrap_pyfunction!(mooncake_keys, m)?)?;
    m.add_class::<LookupKeys>()?;
    m.add_class::<LookupMeta>()?;
    m.add_function(wrap_pyfunction!(lookup_candidates, m)?)?;
    m.add_function(wrap_pyfunction!(lookup_existing, m)?)?;
    Ok(())
}
