//! The simulator's event heap and dispatcher; callbacks still invoke the original components.
use std::cmp::Ordering;
use std::collections::BinaryHeap;
use pyo3::class::gc::{PyTraverseError, PyVisit};
use pyo3::exceptions::{PyIndexError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

type EventTuple = (f64, u64, String, Py<PyAny>);

struct Event {
    t: f64,
    sequence: u64,
    kind: String,
    object: Py<PyAny>,
}

impl PartialEq for Event {
    fn eq(&self, other: &Self) -> bool { self.t == other.t && self.sequence == other.sequence }
}
impl Eq for Event {}
impl PartialOrd for Event {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> { Some(self.cmp(other)) }
}
impl Ord for Event {
    fn cmp(&self, other: &Self) -> Ordering {
        other.t.partial_cmp(&self.t).unwrap().then_with(|| other.sequence.cmp(&self.sequence))
    }
}

#[pyclass]
pub struct EventHeap {
    heap: BinaryHeap<Event>,
    sequence: u64,
}

impl EventHeap {
    fn tuple(event: &Event, py: Python<'_>) -> EventTuple {
        (event.t, event.sequence, event.kind.clone(), event.object.clone_ref(py))
    }
}

#[pymethods]
impl EventHeap {
    #[new]
    fn new() -> Self { Self { heap: BinaryHeap::new(), sequence: 0 } }

    fn push(&mut self, t: f64, kind: String, object: Py<PyAny>) {
        self.sequence += 1;
        self.heap.push(Event { t, sequence: self.sequence, kind, object });
    }

    fn pop(&mut self) -> PyResult<EventTuple> {
        let event = self.heap.pop().ok_or_else(|| PyIndexError::new_err("index out of range"))?;
        Ok((event.t, event.sequence, event.kind, event.object))
    }

    fn __len__(&self) -> usize { self.heap.len() }

    fn __getitem__(&self, py: Python<'_>, i: isize) -> PyResult<EventTuple> {
        let i = super::index(i, self.heap.len())?;
        Ok(Self::tuple(&self.heap.as_slice()[i], py))
    }

    fn __iter__<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        PyList::new(py, self.heap.iter().map(|event| Self::tuple(event, py)))?.call_method0("__iter__")
    }

    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        for event in &self.heap { visit.call(&event.object)?; }
        Ok(())
    }

    fn __clear__(&mut self) { self.heap.clear(); }
}

fn attr<'py>(object: &Bound<'py, PyAny>, name: &str) -> PyResult<Bound<'py, PyAny>> {
    object.py().import("builtins")?.getattr("getattr")?.call1((object, name, object.py().None()))
}

fn observes(sim: &Bound<'_, PyAny>, kind: &str, object: &Bound<'_, PyAny>) -> PyResult<bool> {
    if kind == "deliver" || (kind == "timer" && object.eq(sim.getattr("_decode_pool_tick")?)?) { return Ok(false); }
    if kind == "call" {
        let engine = attr(object, "__self__")?;
        if engine.hasattr("decode_span")? && object.eq(engine.getattr("_resume")?)? { return Ok(false); }
    }
    Ok(true)
}

#[pyfunction]
pub fn observes_decode(sim: &Bound<'_, PyAny>, kind: &str, object: &Bound<'_, PyAny>) -> PyResult<bool> {
    observes(sim, kind, object)
}

#[pyfunction]
pub fn push(sim: &Bound<'_, PyAny>, t: f64, kind: String, object: Py<PyAny>) -> PyResult<()> {
    let py = sim.py();
    let now: f64 = sim.getattr("t")?.extract()?;
    if t < now {
        return Err(PyRuntimeError::new_err(format!("event {kind} pushed at {t:?} before the clock {now:?}")));
    }
    if kind == "timer" {
        let timers: i64 = sim.getattr("timers")?.extract()?;
        sim.setattr("timers", timers + 1)?;
    }
    let heap = sim.getattr("events")?;
    heap.extract::<PyRefMut<'_, EventHeap>>()?.push(t, kind.clone(), object.clone_ref(py));
    if !sim.getattr("_decode_horizon")?.is_none() && observes(sim, &kind, object.bind(py))? {
        sim.setattr("_decode_horizon", py.None())?;
    }
    Ok(())
}

#[pyfunction]
pub fn decode_horizon(sim: &Bound<'_, PyAny>) -> PyResult<f64> {
    let cached = sim.getattr("_decode_horizon")?;
    if !cached.is_none() { return cached.extract(); }
    let stop = sim.getattr("stop_s")?;
    let mut end: f64 = if stop.is_none() { f64::INFINITY } else { stop.extract()? };
    let heap = sim.getattr("events")?;
    let heap = heap.extract::<PyRef<'_, EventHeap>>()?;
    for event in &heap.heap {
        if event.t < end && observes(sim, &event.kind, event.object.bind(sim.py()))? { end = event.t; }
    }
    sim.setattr("_decode_horizon", end)?;
    Ok(end)
}

#[pyfunction]
pub fn process_event(sim: &Bound<'_, PyAny>, t: f64, kind: &str, object: &Bound<'_, PyAny>) -> PyResult<()> {
    let py = sim.py();
    let cfg = sim.getattr("cfg")?;
    let cfg = cfg.downcast::<PyDict>()?;
    py.import("serving_sim.engine.validity")?.getattr("current")?.call_method1(
        "set", (cfg.get_item("validity")?.unwrap_or_else(|| py.None().into_bound(py)),))?;
    if t < sim.getattr("t")?.extract::<f64>()? {
        return Err(PyRuntimeError::new_err("cannot advance simulation into the past"));
    }
    sim.setattr("t", t)?;
    let spans = sim.getattr("decode_spans")?;
    if spans.is_truthy()? {
        let engine = if kind == "call" { attr(object, "__self__")? } else { py.None().into_bound(py) };
        let span = attr(&engine, "decode_span")?;
        let resume = !span.is_none() && object.eq(engine.getattr("_resume")?)?;
        if resume && span.getattr("mode")?.extract::<String>()? != "off"
            && span.call_method1("tick", (t,))?.is_truthy()? { return Ok(()); }
        // A card's engine step reads and writes only its own card's deferred state (decode_span), and its own
        // span is inactive when tick declines: other cards' spans continue.
        if !resume && !(kind == "deliver" || (kind == "timer" && object.eq(sim.getattr("_decode_pool_tick")?)?)) {
            sim.setattr("_decode_horizon", py.None())?;
            for active in spans.try_iter()? { active?.call_method0("flush")?; }
        }
    }
    let census = sim.getattr("census")?;
    if !census.is_none() { census.call_method1("advance", (t,))?; }
    match kind {
        "offer" => { sim.call_method1("offer", (object,))?; }
        "engine_wake" => { object.get_item(0)?.call_method0("on_wake")?; }
        "response" => {
            if !(sim.getattr("drained")?.is_truthy()? && !object.getattr("session")?.getattr("measured")?.is_truthy()?) {
                sim.call_method1("on_response", (object,))?;
            }
        }
        "session_start" => {
            if !(sim.getattr("drained")?.is_truthy()? && !object.getattr("measured")?.is_truthy()?) {
                sim.call_method1("send_call", (object,))?;
            }
        }
        "tool_done" => { sim.call_method1("on_tool_done", (object,))?; }
        "call" | "storage" | "deliver" => { object.call0()?; }
        "timer" => {
            let timers: i64 = sim.getattr("timers")?.extract()?;
            sim.setattr("timers", timers - 1)?;
            object.call0()?;
        }
        _ => return Err(PyValueError::new_err(kind.to_owned())),
    }
    Ok(())
}
