//! Integer XQA work and equal-service scheduling; floating reductions remain in NumPy.
use std::cmp::Reverse;
use std::collections::BinaryHeap;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyFloat, PyInt};

fn xqa_valid_bytes(contexts: Vec<i64>, launch: i64, geometry: &Bound<'_, PyDict>) -> PyResult<Vec<i64>> {
    let at = |key: &str| -> PyResult<i64> { geometry.get_item(key)?.unwrap().extract() };
    if contexts.is_empty() || launch < contexts.len() as i64 || contexts.iter().any(|c| *c <= 0) {
        return Err(PyValueError::new_err("XQA requires positive contexts and enough captured rows"));
    }
    let max_len = at("max_seq_len")?;
    if contexts.iter().any(|c| *c > max_len) {
        return Err(PyValueError::new_err("XQA context exceeds its block-table extent"));
    }
    let tile = at("tile_tokens")?;
    let heads = at("kv_heads")?;
    let splits = (at("sm_count")? / (launch as i64 * heads)).max(1).min((max_len + tile - 1) / tile);
    let width = 2 * at("head_dim")? * at("kv_bytes")?;
    let mut weights = Vec::with_capacity(launch as usize * heads as usize * splits as usize);
    for length in contexts {
        let (full, tail) = (length / (tile * splits), length % (tile * splits));
        let pieces: Vec<_> = (0..splits).map(|j| (full * tile + (tail - j * tile).max(0).min(tile)) * width).collect();
        for _ in 0..heads { weights.extend_from_slice(&pieces); }
    }
    weights.resize(launch as usize * heads as usize * splits as usize, 0);
    Ok(weights)
}

fn sharing_segments(weights: Vec<i64>, capacity: i64) -> PyResult<(Vec<i64>, Vec<f64>)> {
    if capacity <= 0 || weights.iter().any(|w| *w < 0) {
        return Err(PyValueError::new_err("positive residency and nonnegative work required"));
    }
    let mut jobs: Vec<_> = weights.into_iter().filter(|w| *w != 0).collect();
    if jobs.len() <= capacity as usize {
        jobs.sort_unstable();
        let mut active = jobs.len() as i64;
        let mut previous = 0;
        let mut i = 0;
        let (mut counts, mut deltas) = (Vec::new(), Vec::new());
        while i < jobs.len() {
            let value = jobs[i];
            counts.push(active);
            deltas.push((value - previous) as f64);
            previous = value;
            while i < jobs.len() && jobs[i] == value { i += 1; active -= 1; }
        }
        return Ok((counts, deltas));
    }
    let capacity = capacity as usize;
    let mut heap: BinaryHeap<_> = jobs[..capacity].iter().map(|w| Reverse(*w)).collect();
    let (mut cursor, mut service) = (capacity, 0);
    let mut segments: Vec<(i64, i64)> = Vec::new();
    while let Some(&Reverse(following)) = heap.peek() {
        let active = heap.len() as i64;
        if let Some(segment) = segments.iter_mut().find(|s| s.0 == active) {
            segment.1 += following - service;
        } else {
            segments.push((active, following - service));
        }
        service = following;
        while heap.peek() == Some(&Reverse(service)) { heap.pop(); }
        while heap.len() < capacity && cursor < jobs.len() {
            heap.push(Reverse(service + jobs[cursor]));
            cursor += 1;
        }
    }
    Ok((segments.iter().map(|s| s.0).collect(), segments.iter().map(|s| s.1 as f64).collect()))
}

#[pyfunction]
pub fn xqa_sharing_us(contexts: Vec<i64>, launch: i64, parameters: &Bound<'_, PyDict>) -> PyResult<f64> {
    let py = parameters.py();
    let weights = xqa_valid_bytes(contexts, launch, parameters)?;
    let sms: i64 = parameters.get_item("sm_count")?.unwrap().extract()?;
    let residency: i64 = parameters.get_item("resident_ctas_per_sm")?.unwrap().extract()?;
    let (counts, deltas) = sharing_segments(weights, sms * residency)?;
    let numpy = py.import("numpy")?;
    let asarray = numpy.getattr("asarray")?;
    let k = asarray.call1((counts, py.get_type::<PyInt>()))?;
    let delta = asarray.call1((deltas, py.get_type::<PyFloat>()))?;
    let operator = py.import("operator")?;
    let inverse = operator.getattr("truediv")?.call1((1, parameters.get_item("cta_bytes_per_us")?.unwrap()))?;
    let sharing = k.call_method1("__truediv__", (parameters.get_item("hbm_bytes_per_us")?.unwrap(),))?;
    let rates = numpy.getattr("maximum")?.call1((inverse, sharing))?;
    let dot = delta.call_method1("__matmul__", (rates,))?;
    let value = py.import("builtins")?.getattr("float")?.call1((dot,))?;
    operator.getattr("add")?.call1((parameters.get_item("launch_us")?.unwrap(), value))?.extract()
}
