//! Dynamo d66ae1a's KV router (the session stack's frontend) under the simulator's virtual clock
//! (serving_sim/routers/dynamo.py).
//!
//! Real code: everything routing-relevant is `dynamo-kv-router` at d66ae1a, built from the source checkout
//! (lib/kv-router, path dependency, the checkout's Cargo.lock): the selection core each frontend KvRouter embeds
//! (SelectionServiceBuilder, the partition's LocalScheduler, queue and active-sequence accounting, the worker
//! catalog), the frontend's primary indexer (ThreadPoolIndexer<ConcurrentRadixTreeCompressed>,
//! router_event_threads 4, executed inline by the pinned threading patch) and lower-tier indexers, the event normalizer, the request-classifier host
//! (RequestLifecycle and its delivery task), the session-affinity table and the conditional-disaggregation policy;
//! and `dynamo-custom-policy-builtin` (lib/router-plugins/builtin) for ThunderAgent's worker selector. Copied
//! files: dynamo-llm's request_lease.rs and publisher/{batching,dedup}.rs (kv_router/); the builtin default policy
//! (builtin_default/, plus a seeded constructor); ThunderAgent's classifier (thunderagent/, its clock moved to
//! tokio's).
//!
//! Adapter (this file): the call sequence dynamo-llm wraps around those parts (RoutingHost, KvRouter,
//! EmbeddedSelection, the prefill router's conditional path), each step citing the d66ae1a lines it follows; time.
//!
//! Time: each Router owns a current-thread tokio runtime whose clock is paused at the router's creation (sim t = 0).
//! Every call the deployed router makes at a wall time runs after `sleep_until(epoch + t)`: paused tokio advances
//! through the timers due before t in order (the request-lease reaper, ThunderAgent's scheduler tick, the affinity
//! reaper), so they fire at their virtual times, and `tokio::time::Instant::now()` inside the crates reads the
//! virtual clock. KV events are applied without lag, outside the runtime (as in the 1.5.0 shim).
//!
//! A route runs as a task on that runtime, as the frontend runs a request: with ThunderAgent a classified request
//! can wait in its classify future (a paused program) until a scheduler tick releases it. After every call the
//! runtime is run until every route task has finished or waits in a classify future (`settle`).

use std::collections::{HashMap, HashSet};
use std::fmt;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll, Wake, Waker};
use std::time::Duration;

use parking_lot::Mutex;
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use tokio::task::JoinHandle;
use tokio::time::Instant;
use tokio_util::sync::CancellationToken;

use dynamo_kv_router::conditional_disagg::{
    ConditionalDisaggDecisionInput, ConditionalDisaggPolicy, make_conditional_disagg_policy,
};
use dynamo_kv_router::identity::RoutingPartitionId;
use dynamo_kv_router::indexer::LowerTierIndexers;
use dynamo_kv_router::multi_worker_sequence::active_request_expiry_duration;
use dynamo_kv_router::plugins::RouterPluginRegistry;
use dynamo_kv_router::plugins::request_classifier::{
    ClassifyEvent, ClassifyFuture, ClassifyRequest, RequestClassifier, RequestClassifierContext,
    RequestClassifierWorker,
};
use dynamo_kv_router::protocols::{
    KvCacheEventData, RouterEvent, RoutingConstraints, WorkerAffinityTarget, WorkerId, WorkerWithDpRank,
};
use dynamo_kv_router::scheduling::RequestLifecycle;
use dynamo_kv_router::sequences::ReplicaWorkerPolicy;
use dynamo_kv_router::services::indexer::backend::Indexer;
use dynamo_kv_router::services::indexer::registry::WorkerRegistry;
use dynamo_kv_router::services::selection::affinity::{
    AffinityLease, Hold, SessionAffinity, SessionAffinityConfig, SessionAffinityMode,
};
use dynamo_kv_router::services::selection::{
    CatalogReconciler, HostCache, HostEligibility, HostLoad, HostReplication, HostTelemetry, KvEventIngress,
    KvIndexSource, PromptView, Selected, SelectionAdmission, SelectionHost, SelectionOperation,
    SelectionOutcome, SelectionPartition, SelectionService, SelectionServiceBuilder, SessionBinding,
    WorkerRequest,
};
use dynamo_kv_router::{
    ConcurrentRadixTreeCompressed, DEFAULT_ROUTING_GROUP, KvRouterConfig, RouterConfigOverride, SessionContext,
    ThreadPoolIndexer, WorkerInputs, WorkerSelector, WorkerType,
};

#[allow(dead_code, unused_imports)]
mod builtin_default;
mod kv_router;
#[allow(dead_code)]
mod thunderagent;

use kv_router::publisher::WorkerPublisher;
use kv_router::request_lease::{RequestAttemptLease, RequestLeaseManager};
use thunderagent::request_classifier::probe::{self, Probe};

const MODEL_NAME: &str = "Qwen/Qwen3-32B-FP8";
/// Yields between checks in `settle`; a check passes only when no route task is runnable.
const SETTLE_YIELDS: usize = 8;

/// The worker's runtime config as the catalog and classifier read it (ModelRuntimeConfig, one DP rank).
#[derive(Clone, Copy, Debug)]
struct WorkerConfig {
    total_kv_blocks: u64,
    max_num_batched_tokens: u64,
}

/// lib/llm/src/kv_router/indexer/ingress.rs:150-160 RuntimeIngress: the frontend builds its index and feeds it from
/// the event plane; the partition takes that index.
struct SimIngress(Indexer);

#[async_trait::async_trait]
impl KvEventIngress for SimIngress {
    fn open(&self, _registry: &WorkerRegistry, _key: &RoutingPartitionId, _block_size: u32) -> Indexer {
        self.0.clone()
    }
}

/// What the route tasks share: the classify futures that wait (a paused program), when each began and ended.
#[derive(Default)]
struct Flow {
    /// Request ids whose classify future returned Pending and has not been woken since.
    parked: HashSet<String>,
    /// First Pending poll of each classify future that waited, and its release.
    waited: HashMap<String, Instant>,
    deferrals: Vec<(String, Instant, Instant)>,
    /// When the classifier's scheduler loop started (its first classify future's first poll, mod.rs:220-232).
    first_classify: Option<Instant>,
    /// Route tasks in completion order.
    done: Vec<String>,
}

/// The waker a classify future registers: waking it marks the request runnable before waking its task.
struct Unpark {
    request_id: String,
    flow: Arc<Mutex<Flow>>,
    task: Waker,
}

impl Wake for Unpark {
    fn wake(self: Arc<Self>) {
        self.wake_by_ref();
    }
    fn wake_by_ref(self: &Arc<Self>) {
        self.flow.lock().parked.remove(&self.request_id);
        self.task.wake_by_ref();
    }
}

/// A classify future, watched: whether it waits, and when it is released.
struct Watched {
    inner: ClassifyFuture,
    request_id: Option<String>,
    flow: Arc<Mutex<Flow>>,
    polled: bool,
}

impl Future for Watched {
    type Output = <ClassifyFuture as Future>::Output;

    fn poll(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Self::Output> {
        let this = &mut *self;
        let Some(id) = this.request_id.clone() else {
            return this.inner.as_mut().poll(cx);
        };
        if !this.polled {
            this.polled = true;
            this.flow.lock().first_classify.get_or_insert_with(Instant::now);
        }
        let waker = Waker::from(Arc::new(Unpark {
            request_id: id.clone(),
            flow: Arc::clone(&this.flow),
            task: cx.waker().clone(),
        }));
        let poll = this.inner.as_mut().poll(&mut Context::from_waker(&waker));
        let mut flow = this.flow.lock();
        match &poll {
            Poll::Pending => {
                flow.parked.insert(id.clone());
                flow.waited.entry(id).or_insert_with(Instant::now);
            }
            Poll::Ready(_) => {
                flow.parked.remove(&id);
                if let Some(since) = flow.waited.remove(&id) {
                    flow.deferrals.push((id, since, Instant::now()));
                }
            }
        }
        poll
    }
}

/// The installed classifier, behind a watch on its classify futures.
struct WatchedClassifier {
    inner: Box<dyn RequestClassifier>,
    flow: Arc<Mutex<Flow>>,
}

#[async_trait::async_trait]
impl RequestClassifier for WatchedClassifier {
    fn classify(&mut self, request: ClassifyRequest) -> ClassifyFuture {
        let request_id = request
            .session_context()
            .and(request.request_id().map(str::to_owned));
        Box::pin(Watched {
            inner: self.inner.classify(request),
            request_id,
            flow: Arc::clone(&self.flow),
            polled: false,
        })
    }

    async fn on_event(&mut self, event: ClassifyEvent) {
        self.inner.on_event(event).await;
    }
}

/// ThunderAgent's own log lines (target "thunderagent"), at the level the launcher sets (DYN_LOG
/// info,thunderagent=debug): its forced-resume warnings and its state after each changed scheduler tick.
type Lines = Arc<Mutex<Vec<(Instant, String, Vec<(String, u64)>)>>>;

struct Capture(Lines);

struct FieldVisitor<'a>(&'a mut String, &'a mut Vec<(String, u64)>);

impl tracing::field::Visit for FieldVisitor<'_> {
    fn record_debug(&mut self, field: &tracing::field::Field, value: &dyn fmt::Debug) {
        if field.name() == "message" {
            *self.0 = format!("{value:?}");
        }
    }
    fn record_u64(&mut self, field: &tracing::field::Field, value: u64) {
        self.1.push((field.name().to_owned(), value));
    }
    fn record_i64(&mut self, field: &tracing::field::Field, value: i64) {
        self.1.push((field.name().to_owned(), value as u64));
    }
}

impl tracing::Subscriber for Capture {
    fn enabled(&self, metadata: &tracing::Metadata<'_>) -> bool {
        metadata.target() == "thunderagent"
    }
    fn new_span(&self, _: &tracing::span::Attributes<'_>) -> tracing::span::Id {
        tracing::span::Id::from_u64(1)
    }
    fn record(&self, _: &tracing::span::Id, _: &tracing::span::Record<'_>) {}
    fn record_follows_from(&self, _: &tracing::span::Id, _: &tracing::span::Id) {}
    fn event(&self, event: &tracing::Event<'_>) {
        let mut message = String::new();
        let mut fields = Vec::new();
        event.record(&mut FieldVisitor(&mut message, &mut fields));
        self.0.lock().push((Instant::now(), message, fields));
    }
    fn enter(&self, _: &tracing::span::Id) {}
    fn exit(&self, _: &tracing::span::Id) {}
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Phase {
    Aggregated,
    Prefill,
    Decode,
}

/// What a route task shares with the router (dynamo-llm's KvRouter + RoutingHost state).
struct Host {
    service: Arc<SelectionService>,
    key: RoutingPartitionId,
    partition: SelectionPartition,
    config: KvRouterConfig,
    leases: RequestLeaseManager,
    affinity: Option<SessionAffinity>,
    flow: Arc<Mutex<Flow>>,
}

/// One admitted, dispatched request: the state RoutingHost's RequestGuard and the affinity stream own.
struct Admitted {
    worker: WorkerWithDpRank,
    cached_tokens: usize,
    overlap_blocks: u32,
    lease: Option<RequestAttemptLease>,
    lifecycle: Option<Box<RequestLifecycle>>,
    /// Held until the stream ends (AffinityTrackedStream, coordinator.rs:290-315).
    #[allow(dead_code)]
    affinity: Option<AffinityLease>,
    prefill_marked: bool,
}

struct RouteArgs {
    request_id: String,
    tokens: Vec<u32>,
    phase: Phase,
    override_: Option<RouterConfigOverride>,
    planned: Option<WorkerWithDpRank>,
    session: Option<SessionContext>,
}

impl Host {
    /// llm/src/kv_router.rs:1302-1529 find_best_match_details_with_policy_class_inner, as RoutingHost calls it
    /// (routing_host/kv_selection.rs:96-126 select_best_match, :170-345 select_worker_outcome without request
    /// hints): the selection operation on the embedded partition (embedded.rs:385-395 run_selection).
    #[allow(clippy::too_many_arguments)]
    async fn select(
        &self,
        request_id: &str,
        tokens: &[u32],
        override_: Option<RouterConfigOverride>,
        admitted: bool,
        session: Option<SessionContext>,
        affinity_target: Option<WorkerAffinityTarget>,
        pinned_worker: Option<WorkerWithDpRank>,
    ) -> Selected {
        let admission = if admitted {
            SelectionAdmission::Lease { request_id: request_id.to_owned() }
        } else {
            SelectionAdmission::Advisory { request_id: Some(request_id.to_owned()) }
        };
        let run = Box::pin(self.service.core().run_selection(SelectionOperation {
            key: self.key.clone(),
            prompt: PromptView {
                token_ids: Some(tokens),
                mm_routing_info: None,
                block_mm_infos: None,
                block_hashes: None,
                sequence_hashes: None,
                isl_tokens: None,
                lora_name: None,
                cache_namespace: None,
                is_eagle: Some(false),
            },
            router_config_override: override_,
            expected_output_tokens: None,
            priority_jump: 0.0,
            strict_priority: 0,
            policy_class: None,
            session_context: session,
            session: SessionBinding::None,
            affinity_target,
            pinned_worker,
            allowed_worker_ids: None,
            routing_constraints: RoutingConstraints::default(),
            admission,
            track_active_blocks: self.config.router_track_active_blocks,
            return_routing_hashes: false,
            replay_id: None,
        }))
        .await;
        match run.result {
            Ok(SelectionOutcome::Selected(selected)) => selected,
            Ok(SelectionOutcome::QueueRejected { rejection }) => {
                panic!("queue rejected {request_id}: {rejection:?}")
            }
            Err(error) => panic!("selection failed for {request_id}: {error}"),
        }
    }

    /// The soft-affinity target for a session (routing_host.rs:714-780 select_with_session_affinity), with the
    /// hold an admitted request keeps until its stream ends; `query` takes no hold (preview_kv_route).
    async fn session_target(
        &self,
        session: Option<&SessionContext>,
        query: bool,
    ) -> (Option<Hold>, Option<WorkerAffinityTarget>) {
        let (Some(table), Some(session)) = (&self.affinity, session) else {
            return (None, None);
        };
        // affinity_id: X-Dynamo-Session-ID, the header the agent context's session id comes from too
        // (http/service/openai.rs:1105-1111)
        if query {
            return (None, table.query_target(session.session_id(), None).expect("affinity query"));
        }
        // acquire_with_context (session_affinity/coordinator.rs:126-149): try_acquire, waiting out another
        // request's initialization, as SessionAffinity::acquire does
        let hold = table.acquire(session.session_id(), None).await.expect("affinity acquire");
        let target = hold.target();
        (Some(hold), target)
    }

    /// One request through RoutingHost::generate (routing_host.rs:829-917) or, for a prefill, the prefill host's
    /// select_and_dispatch_kv_prefill (kv.rs:648-702): selection under the classifier lifecycle and the session
    /// hold, the booking's lease, dispatch, and the session binding.
    async fn admit(self: Arc<Self>, args: RouteArgs) -> Admitted {
        let RouteArgs { request_id, tokens, phase, override_, planned, session } = args;
        // kv.rs:115-176 select_with_request_lifecycle: decode and aggregated requests own the classifier lifecycle
        let mut lifecycle = match phase {
            Phase::Prefill => None,
            Phase::Aggregated | Phase::Decode => self
                .partition
                .scheduler()
                .begin_request_lifecycle(&request_id)
                .expect("begin_request_lifecycle")
                .map(Box::new),
        };
        let (hold, target) = self.session_target(session.as_ref(), false).await;
        // An explicit placement overrides soft affinity. The original hold is committed
        // below, whose native Soft-mode commit rebinds the session to the dispatch.
        let target = planned
            .map(|w| WorkerAffinityTarget::new(w.worker_id, Some(w.dp_rank)))
            .or(target);
        // kv.rs:36-49: soft mode passes the bound worker as the affinity target, not a pin
        let selected = self
            .select(&request_id, &tokens, override_, true, session, target, planned)
            .await;
        let Selected { response, booking, .. } = selected;
        let worker = response.best_worker;
        if let Some(lifecycle) = lifecycle.as_mut() {
            lifecycle.selected(worker);
        }
        // kv.rs:395-430 track_selection: KvRequestCleanup::new (request_guard.rs:434-460) commits the booking to the
        // request lease (no approximate LRU with KV events), RequestGuard::new_kv_with_cleanup (:612-628) reports
        // the prompt to the lifecycle
        let lease = booking.map(|booking| self.leases.register_local(booking.commit(), None));
        if let Some(lifecycle) = lifecycle.as_mut() {
            lifecycle.observe_context_tokens(tokens.len());
        }
        // kv.rs:569-583 dispatch_selection: RequestGuard::mark_dispatched (request_guard.rs:726-734)
        if let Some(lifecycle) = lifecycle.as_mut() {
            lifecycle.sent(worker);
        }
        // routing_host.rs:610-620 bind_affinity; coordinator.rs:171-184 commit_to_stream
        let affinity = hold.map(|hold| {
            self.affinity
                .as_ref()
                .expect("a hold implies a table")
                .commit(hold, WorkerAffinityTarget::new(worker.worker_id, Some(worker.dp_rank)))
                .expect("affinity commit")
        });
        self.flow.lock().done.push(request_id);
        Admitted {
            worker,
            cached_tokens: response.cached_tokens,
            overlap_blocks: response.effective_overlap_blocks.round() as u32,
            lease,
            lifecycle,
            affinity,
            prefill_marked: false,
        }
    }
}

/// One dynamo-llm KvRouter (llm/src/kv_router.rs:719-929) with its RoutingHost request lifecycles.
#[pyclass(unsendable)]
struct Router {
    rt: tokio::runtime::Runtime,
    epoch: Instant,
    host: Arc<Host>,
    indexer: Indexer,
    subscribe: bool,
    publishers: HashMap<WorkerId, WorkerPublisher>,
    cd_policy: Box<dyn ConditionalDisaggPolicy>,
    probe: Option<Probe>,
    capture: Option<(tracing::Dispatch, Lines)>,
    scores: Option<builtin_default::Scores>,
    picker_rng: Arc<Mutex<fastrand::Rng>>,
    paused: HashMap<String, bool>,
    transitions: Vec<(f64, String, String)>,
    pending: HashMap<String, JoinHandle<Admitted>>,
    requests: HashMap<String, Admitted>,
    cancel: CancellationToken,
}

impl Router {
    /// Sim time t on the router's clock, floored to whole milliseconds: tokio's timer wheel rounds a deadline up
    /// to the next millisecond tick, so a call within the millisecond before a timer would otherwise move the
    /// clock onto the timer's tick and fire it early.
    /// (A time within 1 ns below a millisecond maps to it: the caller's tick times are sums of floats.)
    fn at(&self, t: f64) -> Instant {
        self.epoch + Duration::from_millis((t * 1e3 + 1e-6).floor() as u64)
    }

    fn secs(&self, at: Instant) -> f64 {
        at.duration_since(self.epoch).as_secs_f64()
    }

    /// Run `op` on the runtime at sim time t, then settle; ThunderAgent's log lines go to the capture.
    fn run<T>(&self, t: f64, op: impl Future<Output = T>) -> T {
        let target = self.at(t);
        let go = || {
            self.rt.block_on(async {
                reach(target).await;
                let out = op.await;
                self.settle().await;
                out
            })
        };
        match &self.capture {
            Some((dispatch, _)) => tracing::dispatcher::with_default(dispatch, go),
            None => go(),
        }
    }

    /// Run the runtime until every route task has finished or waits in a classify future that nothing has woken.
    async fn settle(&self) {
        loop {
            for _ in 0..SETTLE_YIELDS {
                tokio::task::yield_now().await;
            }
            let flow = self.host.flow.lock();
            if self
                .pending
                .iter()
                .all(|(id, task)| task.is_finished() || flow.parked.contains(id))
            {
                return;
            }
        }
    }

    /// Program pause and resume transitions since the last call, from ThunderAgent's program table.
    fn observe_programs(&mut self, t: f64) {
        let Some(probe) = &self.probe else {
            return;
        };
        let now: HashMap<String, bool> = probe.paused_programs().into_iter().collect();
        let mut sessions: Vec<&String> = now.keys().collect();
        sessions.sort();
        for session in sessions {
            let paused = now[session];
            let before = self.paused.get(session).copied().unwrap_or(false);
            if paused != before {
                let kind = if paused { "pause" } else { "resume" };
                self.transitions.push((t, kind.to_owned(), session.clone()));
            }
        }
        self.paused = now;
    }

    /// Collect the route tasks that finished, in completion order.
    fn collect_finished(&mut self) -> Vec<String> {
        let done = std::mem::take(&mut self.host.flow.lock().done);
        let mut out = Vec::new();
        for id in done {
            if let Some(task) = self.pending.remove(&id) {
                let admitted = self.rt.block_on(task).expect("route task");
                assert!(self.requests.insert(id.clone(), admitted).is_none());
                out.push(id);
            }
        }
        out
    }

    fn apply_router_event(&self, event: RouterEvent) {
        // lib/kv-router/src/services/indexer/backend.rs:432-518 Indexer::try_apply_event, Concurrent
        let Indexer::Concurrent { primary, lower_tier, .. } = &self.indexer else {
            unreachable!("a subscribing router has a concurrent indexer");
        };
        let targets_primary = event
            .targets_primary()
            .expect("the engines publish worker-domain residency only");
        if matches!(&event.event.data, KvCacheEventData::Cleared) {
            if targets_primary {
                futures::executor::block_on(primary.apply_event_and_wait(event.clone()))
                    .expect("clear on the primary indexer");
            }
            for indexer in lower_tier.all() {
                futures::executor::block_on(indexer.apply_event_and_wait(event.clone()))
                    .expect("clear on a lower-tier indexer");
            }
        } else if targets_primary {
            primary.enqueue_event(event).expect("primary indexer offline");
        } else {
            lower_tier
                .get_or_create(event.storage_tier)
                .enqueue_event(event)
                .expect("lower-tier indexer offline");
        }
    }

    fn admitted(&self, request_id: &str) -> (WorkerId, usize, u32) {
        let a = &self.requests[request_id];
        (a.worker.worker_id, a.cached_tokens, a.overlap_blocks)
    }
}

/// The frontend's KvRouterConfig: `--router-mode kv` with the Python arg defaults
/// (components/src/dynamo/common/configuration/groups/kv_router_args.py, equal to KvRouterConfig::default()),
/// `--router-conditional-disagg` with eff_isl_threshold, `--router-policy-config`, and
/// `--router-kv-overlap-score-credit` when given (kv_router_args.py:326-336; default 1.0).
fn router_config(
    conditional_disagg: bool,
    cd_eff_isl_threshold: usize,
    policy_config: Option<String>,
    overlap_score_credit: Option<f64>,
) -> KvRouterConfig {
    let default = KvRouterConfig::default();
    KvRouterConfig {
        conditional_disagg_enabled: conditional_disagg,
        conditional_disagg_eff_isl_threshold: cd_eff_isl_threshold,
        router_policy_config: policy_config,
        overlap_score_credit: overlap_score_credit.unwrap_or(default.overlap_score_credit),
        ..default
    }
}

#[pymethods]
impl Router {
    /// One KvRouter over `workers` [(worker_id, total_kv_blocks, max_num_batched_tokens)]. `role` is the worker
    /// role of the router's pool: 'prefill', 'decode' or 'aggregated'. `seed` seeds the default policy's
    /// tie-breaking (builtin_default::seeded_policy_for_role) and the thread's fastrand (the no-reuse tracking
    /// hashes). `policy_config`: the `--router-policy-config` file; `affinity`: (TTL s, 'soft'),
    /// `--router-session-affinity-ttl-secs` and `--router-session-affinity-mode`. `record_scores`: keep the builtin
    /// default scorer's per-candidate inputs (take_scores); it changes no decision. `overlap_score_credit`:
    /// `--router-kv-overlap-score-credit` (None: the default).
    #[new]
    #[pyo3(signature = (role, workers, block_size, seed, conditional_disagg, cd_eff_isl_threshold, policy_config=None, affinity=None, record_scores=false, overlap_score_credit=None))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        role: &str,
        workers: Vec<(WorkerId, u64, u64)>,
        block_size: u32,
        seed: u64,
        conditional_disagg: bool,
        cd_eff_isl_threshold: usize,
        policy_config: Option<String>,
        affinity: Option<(u64, String)>,
        record_scores: bool,
        overlap_score_credit: Option<f64>,
    ) -> PyResult<Self> {
        *probe::ORACLE.lock() = None; // ta_oracle is off until set_remaining_work (probe.rs)
        *probe::RESUME_RULES.lock() = (false, false); // upstream resume rules until set_resume_rules (probe.rs)
        let worker_type = match role {
            "prefill" => WorkerType::Prefill,
            "decode" => WorkerType::Decode,
            "aggregated" => WorkerType::Aggregated,
            other => return Err(PyRuntimeError::new_err(format!("role {other}"))),
        };
        let mut config =
            router_config(conditional_disagg, cd_eff_isl_threshold, policy_config, overlap_score_credit);
        if worker_type == WorkerType::Prefill {
            // discovery/watcher.rs:629-630 (prefill_router/activation.rs:333-338 for an advertised config): prefill
            // routing is prompt-side, the prefill router books no active blocks
            config.router_track_active_blocks = false;
        }
        // kv_router.rs:738-742
        config.apply_policy_config().map_err(PyRuntimeError::new_err)?;
        config.validate().map_err(PyRuntimeError::new_err)?;
        fastrand::seed(seed);
        // bindings/python/rust/lib.rs:446-462 (custom-policy build): the builtin catalog, then the router plugins
        // the config selects (lib.rs:409-413 router_plugins)
        let mut registry = RouterPluginRegistry::default()
            .with_default_factory(dynamo_custom_policy_builtin::default_factory());
        dynamo_custom_policy_builtin::register(&mut registry)
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        let plugins = registry
            .resolve_plugins(&config)
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        // the resolved factory dispatches by role (kv-router plugins/registry.rs:182-240): a role with no instance
        // selected gets the default
        let custom = config
            .selected_worker_selection_policy_instance_for(worker_type)
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?
            .is_some();
        let classify = plugins.request_classifier().is_some();
        // RouterPluginBuilder::selection_policy (llm/src/kv_router/plugins.rs:57-62): the resolved factory; the
        // builtin default (this role selects no instance) runs seeded
        let scores: Option<builtin_default::Scores> = (record_scores && !custom).then(Default::default);
        let record = scores.clone();
        let picker_rng = Arc::new(Mutex::new(fastrand::Rng::with_seed(seed)));
        let scorer_rng = Arc::clone(&picker_rng);
        let factory: dynamo_kv_router::WorkerSelectionPolicyFactory = if custom {
            plugins
                .worker_selection()
                .cloned()
                .expect("a custom instance resolves to a factory")
        } else {
            Arc::new(move |config: &KvRouterConfig, role, _partition| {
                builtin_default::seeded_policy_for_role(config.clone(), role, Arc::clone(&scorer_rng), record.clone())
            })
        };
        let key = RoutingPartitionId::new(MODEL_NAME, DEFAULT_ROUTING_GROUP);
        // kv_router.rs:744-750 PreparedSelectionPolicy::prepare: the policy's inputs
        let inputs = <dynamo_kv_router::WorkerSelectionPolicy as WorkerSelector<WorkerConfigView>>::required_worker_inputs(
            &factory(&config, worker_type, key.as_ref()),
        );
        let cache_required = inputs.contains(WorkerInputs::CACHE);
        // kv_router.rs:409-429 KvEventSourceRequirement::derive; ingress.rs:64-77 builds no index without CACHE
        let subscribe = cache_required && config.use_kv_events && !config.use_remote_indexer;
        let indexer = if cache_required {
            // llm/src/kv_router/indexer/mod.rs:194-220 build: KV events, router_event_threads > 1, no side indexer
            // (router_predicted_ttl_secs None), no session prefix index (enable_session_prefix_index false)
            assert!(config.router_event_threads > 1 && config.router_predicted_ttl_secs.is_none());
            // The simulator runs the same indexer inline: under the virtual clock,
            // threads add only nondeterminism. Keep the frontend config unchanged.
            Indexer::Concurrent {
                primary: Arc::new(ThreadPoolIndexer::new(
                    ConcurrentRadixTreeCompressed::new(),
                    0,
                    block_size,
                )),
                lower_tier: LowerTierIndexers::new(0, block_size),
                approx: None,
                primary_records_routing_decisions: false,
                session_updates: None,
            }
        } else {
            Indexer::None
        };
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .start_paused(true)
            .build()
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        let cancel = CancellationToken::new();
        let flow = Arc::new(Mutex::new(Flow::default()));
        let workers_map: HashMap<WorkerId, WorkerConfig> = workers
            .iter()
            .map(|&(id, total_kv_blocks, max_num_batched_tokens)| {
                (id, WorkerConfig { total_kv_blocks, max_num_batched_tokens })
            })
            .collect();
        let affinity = match affinity {
            None => None,
            Some((ttl, mode)) if mode == "soft" => Some(ttl),
            Some((_, mode)) => {
                return Err(PyRuntimeError::new_err(format!("affinity mode {mode} (soft only)")));
            }
        };
        let config_rt = config.clone();
        let cancel_rt = cancel.clone();
        let flow_rt = Arc::clone(&flow);
        let workers_rt = workers_map.clone();
        let indexer_rt = indexer.clone();
        let (epoch, host, probe) = rt.block_on(async move {
            // kv_router.rs:883-912 and embedded.rs:236-301 EmbeddedSelection::start
            let leases = RequestLeaseManager::new(cancel_rt.child_token());
            let available: Arc<HashSet<WorkerId>> = Arc::new(workers_rt.keys().copied().collect());
            let service =
                SelectionServiceBuilder::new(config_rt.clone(), worker_type, RouterPluginRegistry::default())
                    .worker_selection_policy_factory(factory)
                    .host_manages_request_lifecycle()
                    .indexer_threads(1)
                    .host(SelectionHost {
                        load: HostLoad {
                            // router_prefill_load_model none: no estimator
                            prefill_estimator: None,
                            // client.overloaded_instance_ids: no busy thresholds are set (router_args.py)
                            overloaded_workers: Some(Arc::new(|| None)),
                            // client.available_instance_ids: every discovered worker
                            available_workers: Some(Arc::new(move |_request| Some(Arc::clone(&available)))),
                        },
                        cache: HostCache {
                            shared: None,
                            index: KvIndexSource::Owned(Arc::new(SimIngress(indexer_rt))),
                        },
                        eligibility: HostEligibility { lora_worker_filter: None },
                        telemetry: HostTelemetry { scheduler_load: None },
                        // No replica channels: router_replica_sync is off, and the workers' first-token marks
                        // (llm/src/first_token.rs) coincide with the router's own at the sim's first token.
                        replication: HostReplication {
                            channels: None,
                            request_leases: Some(leases.replica_observer()),
                            replica_worker_policy: ReplicaWorkerPolicy::LazyRegister,
                        },
                    })
                    .build()
                    .await
                    .expect("selection service");
            let service = Arc::new(service);
            let partition = service
                .core()
                .ensure_partition(key.clone(), block_size, false)
                .expect("partition");
            // embedded.rs:280-297: the discovered workers, as worker_request_from_runtime_config (:526-570) builds
            // them
            let mut snapshot: Vec<WorkerRequest> = workers_rt
                .iter()
                .map(|(&worker_id, w)| WorkerRequest {
                    worker_id,
                    model_name: MODEL_NAME.to_owned(),
                    routing_group: DEFAULT_ROUTING_GROUP.to_owned(),
                    endpoint: Some(format!("dyn://{worker_id}")),
                    block_size: Some(block_size),
                    data_parallel_start_rank: Some(0),
                    data_parallel_size: Some(1),
                    max_num_batched_tokens: Some(w.max_num_batched_tokens),
                    total_kv_blocks: Some(w.total_kv_blocks),
                    is_eagle: Some(false),
                    ..WorkerRequest::default()
                })
                .collect();
            snapshot.sort_by_key(|w| w.worker_id);
            CatalogReconciler::new(Arc::clone(service.core()))
                .apply(&snapshot)
                .await
                .expect("catalog");
            // kv_router.rs:914
            leases.set_scheduler(partition.scheduler().booking_cleanup());
            // RoutingHost::new_with_load_context (routing_host.rs:386-403): the coordinator wraps the partition's
            // table (embedded.rs:349-363)
            let table = affinity.map(|ttl| {
                partition
                    .session_affinity(
                        SessionAffinityConfig::new(Duration::from_secs(ttl)).with_mode(SessionAffinityMode::Soft),
                    )
                    .expect("affinity table")
            });
            // RouterPluginBuilder::install (plugins.rs:64-70) with request_classifier_context (kv_router.rs:946-968);
            // installed on the decode or aggregated router only
            let probe = (classify && worker_type != WorkerType::Prefill).then(|| {
                let workers_ctx = workers_rt.clone();
                let context = RequestClassifierContext::new(block_size, move || {
                    let mut out: Vec<RequestClassifierWorker> = workers_ctx
                        .iter()
                        .map(|(&id, w)| {
                            RequestClassifierWorker::new(WorkerWithDpRank::new(id, 0), Some(w.total_kv_blocks))
                        })
                        .collect();
                    out.sort_by_key(|w| w.worker());
                    out
                });
                let (classifier, probe) = probe::build(&config_rt, context);
                assert!(partition.scheduler().install_request_classifier(
                    Box::new(WatchedClassifier { inner: classifier, flow: Arc::clone(&flow_rt) }),
                    cancel_rt.child_token(),
                ));
                probe
            });
            tokio::task::yield_now().await;
            let host = Arc::new(Host {
                service,
                key,
                partition,
                config: config_rt,
                leases,
                affinity: table,
                flow: flow_rt,
            });
            (Instant::now(), host, probe)
        });
        let capture = probe.is_some().then(|| {
            let lines: Lines = Arc::new(Mutex::new(Vec::new()));
            (tracing::Dispatch::new(Capture(Arc::clone(&lines))), lines)
        });
        Ok(Self {
            rt,
            epoch,
            host,
            subscribe,
            publishers: workers.iter().map(|&(id, _, _)| (id, WorkerPublisher::new(block_size))).collect(),
            cd_policy: make_conditional_disagg_policy(Some(&config)),
            indexer,
            probe,
            capture,
            scores,
            picker_rng,
            paused: HashMap::new(),
            transitions: Vec::new(),
            pending: HashMap::new(),
            requests: HashMap::new(),
            cancel,
        })
    }

    /// The request lease's scan interval in seconds (DYN_ROUTER_ACTIVE_REQUEST_EXPIRY_SECS or 300).
    #[staticmethod]
    fn lease_scan_s() -> f64 {
        active_request_expiry_duration().as_secs_f64()
    }

    /// The scheduler interval of the classifier the launcher configures (ThunderAgentConfig::default; the
    /// policy YAML sets no parameter).
    #[staticmethod]
    fn classifier_interval_s() -> f64 {
        probe::scheduler_interval_s()
    }

    /// All indexer work is inline and the virtual-clock runtime has no OS workers.
    fn fork_safe(&self) -> bool {
        true
    }

    /// The router's KvRouterConfig (Debug form), for the run log.
    fn config_repr(&self) -> String {
        format!("{:?}", self.host.config)
    }

    /// ANALYSIS (serving_sim switches `ta_resume_merge_first_step`, `ta_resume_no_backfill`; probe.rs RESUME_RULES).
    fn set_resume_rules(&self, merge_first_step: bool, no_backfill: bool) {
        *probe::RESUME_RULES.lock() = (merge_first_step, no_backfill);
    }

    /// ANALYSIS (serving_sim switch `ta_oracle`, probe.rs ORACLE): turn the oracle on and record `session_id`'s
    /// remaining work, before the request that carries it is routed.
    fn set_remaining_work(&self, session_id: String, work: u64) {
        probe::ORACLE.lock().get_or_insert_with(Default::default).insert(session_id, work);
    }

    /// Whether a request classifier is installed (the ThunderAgent policy on this router).
    fn classifies(&self) -> bool {
        self.probe.is_some()
    }

    /// A client terminal notice frees the retained charge without a GPU request.
    fn release_program(&mut self, session_id: &str) -> bool {
        self.paused.remove(session_id);
        self.probe.as_ref().is_some_and(|probe| probe.release_program(session_id))
    }

    /// Online CPU return forecast; affects only Acting pause/resume ordering.
    #[pyo3(signature = (t, session, remaining_s, valid_for_s, horizon_s, lend_reservation=false))]
    fn set_cpu_return(&mut self, t: f64, session: String, remaining_s: f64,
                      valid_for_s: f64, horizon_s: f64, lend_reservation: bool) -> PyResult<bool> {
        if ![t, remaining_s, valid_for_s, horizon_s].iter().all(|x| x.is_finite() && *x >= 0.)
            || valid_for_s == 0. || horizon_s == 0. {
            return Err(pyo3::exceptions::PyValueError::new_err("invalid CPU forecast timing"));
        }
        self.advance(t);
        let _guard = self.rt.enter();
        Ok(self.probe.as_ref().is_some_and(|p| p.cpu_return(session,
            Duration::from_secs_f64(remaining_s), Duration::from_secs_f64(valid_for_s),
            Duration::from_secs_f64(horizon_s), lend_reservation)))
    }

    /// One msgpack KVEventBatch from `worker` (vLLM's ZmqEventPublisher payload) through the worker's publisher
    /// and the router's subscriber, applied before the next lookup. A no-op for a router without a KV index.
    fn publish(&mut self, worker: WorkerId, payload: &[u8]) {
        if !self.subscribe {
            return;
        }
        let output = self
            .publishers
            .get_mut(&worker)
            .expect("unknown worker")
            .process(worker, payload);
        for event in output {
            self.apply_router_event(event);
        }
        let Indexer::Concurrent { primary, lower_tier, .. } = &self.indexer else {
            unreachable!("a subscribing router has a concurrent indexer");
        };
        futures::executor::block_on(primary.flush_and_wait()).expect("primary flush");
        for indexer in lower_tier.all() {
            futures::executor::block_on(indexer.flush_and_wait()).expect("lower-tier flush");
        }
    }

    /// Route `request_id` at sim time t. `phase`: 'aggregated', 'prefill' or 'decode'; `decode_override`: the
    /// decode request after a remote prefill (prefill_router/mod.rs:560-567, build_decode_router_override
    /// :681-698); `pinned`: the previewed worker of a conditional bypass (kv.rs:240-300
    /// plan_kv_route_from_preview); `session`: (X-Dynamo-Session-ID, X-Dynamo-Session-Final). Returns
    /// (worker, cached_tokens, overlap_blocks) when the request was dispatched now, None when it waits in the
    /// classifier (take_released returns it when a tick releases it).
    #[pyo3(signature = (t, request_id, tokens, phase, decode_override=false, pinned=None, session=None))]
    #[allow(clippy::too_many_arguments)]
    fn route(
        &mut self,
        t: f64,
        request_id: String,
        tokens: &[u8],
        phase: &str,
        decode_override: bool,
        pinned: Option<WorkerId>,
        session: Option<(String, bool)>,
    ) -> Option<(WorkerId, usize, u32)> {
        let phase = match phase {
            "aggregated" => Phase::Aggregated,
            "prefill" => Phase::Prefill,
            "decode" => Phase::Decode,
            other => panic!("phase {other}"),
        };
        let override_ = decode_override.then(|| {
            let mut o = RouterConfigOverride::default();
            if !self.host.config.conditional_disagg_enabled {
                o.overlap_score_credit = Some(0.0);
            }
            o.assume_kv_reuse = Some(false);
            o.track_prefill_tokens = Some(false);
            o
        });
        let args = RouteArgs {
            request_id: request_id.clone(),
            tokens: u32_tokens(tokens),
            phase,
            override_,
            planned: pinned.map(|id| WorkerWithDpRank::new(id, 0)),
            session: session.map(|(id, last)| session_context(id, last)),
        };
        let host = Arc::clone(&self.host);
        let target = self.at(t);
        let task = self.rt.block_on(async move {
            reach(target).await;
            tokio::spawn(host.admit(args))
        });
        assert!(self.pending.insert(request_id.clone(), task).is_none());
        self.run(t, async {});
        let finished = self.collect_finished();
        // Only this request can finish here: another held request released now (a tick at exactly this time)
        // would be collected without its caller ever dispatching it.
        assert!(
            finished.iter().all(|id| *id == request_id),
            "route({request_id}) at {t} also finished {finished:?}"
        );
        self.observe_programs(t);
        self.requests.contains_key(&request_id).then(|| self.admitted(&request_id))
    }

    /// The builtin default scorer's rows since the last call (record_scores=True): (worker, cost, device overlap
    /// blocks, host overlap blocks, overlap credit blocks, active prefill tokens, decode cost blocks).
    fn take_scores(&self) -> Vec<(u64, f64, f64, f64, f64, u64, f64)> {
        std::mem::take(&mut *self.scores.as_ref().expect("record_scores is off").lock())
    }

    /// Placement-only advisory: no booking, affinity hold, or picker-RNG consumption.
    /// Session=None scores every card; a session also returns its bound worker, if any.
    /// Retaining RNG state lets an unpinned warm admission reproduce its preview.
    #[pyo3(signature = (t, request_id, tokens, session=None))]
    fn placement_preview(
        &mut self,
        t: f64,
        request_id: String,
        tokens: &[u8],
        session: Option<(String, bool)>,
    ) -> (WorkerId, Option<WorkerId>) {
        assert!(self.scores.is_some() && self.probe.is_none(), "placement requires stock scorer recording");
        let saved_rng = self.picker_rng.lock().clone();
        let tokens = u32_tokens(tokens);
        let session = session.map(|(id, last)| session_context(id, last));
        let host = Arc::clone(&self.host);
        let (selected, bound) = self.run(t, async {
            let (_, target) = host.session_target(session.as_ref(), true).await;
            let bound = target.map(|w| w.worker_id);
            let selected = host.select(&request_id, &tokens, None, false, session, target, None).await;
            (selected, bound)
        });
        *self.picker_rng.lock() = saved_rng;
        (selected.response.best_worker.worker_id, bound)
    }

    /// Requests a classifier released since the last call, in release order: (request_id, worker, cached_tokens,
    /// overlap_blocks).
    fn take_released(&mut self) -> Vec<(String, WorkerId, usize, u32)> {
        let ids = self.collect_finished();
        ids.into_iter()
            .map(|id| {
                let (w, c, o) = self.admitted(&id);
                (id, w, c, o)
            })
            .collect()
    }

    /// Conditional disaggregation at sim time t (prefill_router/conditional_bypass.rs:30-150): the decode host's
    /// preview (kv.rs:197-238 preview_kv_route: query-only, no admission) and the policy, with no busy gate.
    /// Returns (previewed worker, its cached tokens, bypass).
    #[pyo3(signature = (t, request_id, tokens, session=None))]
    fn conditional_bypass(
        &mut self,
        t: f64,
        request_id: String,
        tokens: &[u8],
        session: Option<(String, bool)>,
    ) -> (WorkerId, usize, bool) {
        let tokens = u32_tokens(tokens);
        let session = session.map(|(id, last)| session_context(id, last));
        let host = Arc::clone(&self.host);
        let selected = self.run(t, async {
            let (_, target) = host.session_target(session.as_ref(), true).await;
            host.select(&request_id, &tokens, None, false, session, target, None).await
        });
        let response = selected.response;
        let input = ConditionalDisaggDecisionInput::new(tokens.len(), response.cached_tokens);
        let bypass = self.rt.block_on(self.cd_policy.should_bypass_remote_prefill(input));
        (response.best_worker.worker_id, response.cached_tokens, bypass)
    }

    /// The request's first output token at sim time t: RequestGuard::on_item (request_guard.rs:757-797) for the
    /// first item: lease touch, lifecycle Responding, then mark_prefill_completed_if_booking while the lease is
    /// active. The tokens themselves are counted by `tokens`.
    fn first_token(&mut self, t: f64, request_id: &str) {
        let host = Arc::clone(&self.host);
        let a = self.requests.get_mut(request_id).expect("unknown request");
        if let Some(lease) = &a.lease {
            lease.touch();
        }
        if let Some(lifecycle) = a.lifecycle.as_mut() {
            lifecycle.responding();
        }
        if a.prefill_marked {
            return;
        }
        a.prefill_marked = true;
        let booking = a
            .lease
            .as_ref()
            .filter(|lease| lease.is_active())
            .map(|lease| lease.booking().clone());
        self.run(t, async move {
            if let Some(booking) = booking {
                host.partition
                    .scheduler()
                    .mark_prefill_completed_if_booking(&booking)
                    .await
                    .expect("mark_prefill_completed_if_booking");
            }
        });
    }

    /// Output tokens since the last delivery, per request: on_item's lease touch and lifecycle progress
    /// (request_guard.rs:760-777). The clock does not move. These are additive and read only at a lease scan, a
    /// scheduler tick, a classification or a lifecycle event, so the caller delivers them before its next call.
    fn tokens(&mut self, counts: Vec<(String, usize)>) {
        for (id, n) in counts {
            let a = self.requests.get_mut(&id).expect("unknown request");
            if n > 0
                && let Some(lease) = &a.lease
            {
                lease.touch();
            }
            if let Some(lifecycle) = a.lifecycle.as_mut() {
                lifecycle.responding();
                lifecycle.observe_output_tokens(n);
            }
        }
    }

    /// Advance the clock to sim time t (the timers due by then run), then record program transitions.
    fn advance(&mut self, t: f64) {
        self.run(t, async {});
        self.observe_programs(t);
    }

    /// The request's stream ended at sim time t. `total_tokens`: it finished, and its last item's
    /// completion_usage total (request_guard.rs:767-775) -- RequestGuard::finish (:841-850); None: it was aborted
    /// or dropped -- RequestGuard::abort (:856-875). Then its request lease finishes and the affinity stream drops
    /// its lease (coordinator.rs:301-312). A request still waiting in the classifier is dropped there (its client
    /// went away: the frontend drops the selection future).
    #[pyo3(signature = (t, request_id, total_tokens=None))]
    fn finish(&mut self, t: f64, request_id: &str, total_tokens: Option<usize>) {
        if let Some(task) = self.pending.remove(request_id) {
            assert!(total_tokens.is_none(), "a waiting request cannot finish");
            task.abort();
            self.run(t, async {});
            self.observe_programs(t);
            return;
        }
        let mut a = self.requests.remove(request_id).expect("unknown request");
        if let Some(lifecycle) = a.lifecycle.as_mut() {
            match total_tokens {
                Some(total) => {
                    lifecycle.observe_context_tokens(total);
                    lifecycle.complete();
                }
                None => lifecycle.abort(None),
            }
        }
        self.run(t, async move {
            if let Some(lease) = &a.lease {
                lease.finish().await;
            }
            drop(a);
            tokio::task::yield_now().await;
        });
        self.observe_programs(t);
    }

    /// When the classifier's scheduler loop started (sim s), or None before the first classified request; it
    /// ticks every `classifier_interval_s` from then.
    fn classifier_origin(&self) -> Option<f64> {
        self.host.flow.lock().first_classify.map(|at| self.secs(at))
    }

    /// ThunderAgent's records: program transitions (t, 'pause' | 'resume', session) from its program table; waits
    /// in the classifier (request, since, until); its own log lines (t, message, numeric fields).
    #[allow(clippy::type_complexity)]
    fn ta_records(
        &self,
    ) -> (Vec<(f64, String, String)>, Vec<(String, f64, f64)>, Vec<(f64, String, Vec<(String, u64)>)>) {
        let flow = self.host.flow.lock();
        let deferrals = flow
            .deferrals
            .iter()
            .map(|(id, since, until)| (id.clone(), self.secs(*since), self.secs(*until)))
            .collect();
        let lines = self.capture.as_ref().map_or_else(Vec::new, |(_, lines)| {
            lines
                .lock()
                .iter()
                .map(|(at, message, fields)| (self.secs(*at), message.clone(), fields.clone()))
                .collect()
        });
        (self.transitions.clone(), deferrals, lines)
    }
}

/// llm/src/kv_router.rs:373-397 to_worker_selection_session_context of the request's agent context
/// (protocols/agents.rs:63-77: X-Dynamo-Session-ID, and X-Dynamo-Session-Final only when sent). The input trigger
/// is read only by tests.
fn session_context(session_id: String, last: bool) -> SessionContext {
    SessionContext::new(session_id, None, last.then_some(true), None)
}

/// A worker view for `required_worker_inputs`, which reads no worker.
struct WorkerConfigView;

impl dynamo_kv_router::WorkerConfigLike for WorkerConfigView {
    fn data_parallel_start_rank(&self) -> u32 {
        0
    }
    fn data_parallel_size(&self) -> u32 {
        1
    }
    fn max_num_batched_tokens(&self) -> Option<u64> {
        None
    }
    fn total_kv_blocks(&self) -> Option<u64> {
        None
    }
}

/// Move the paused clock to `target`, then yield once so the timers due by then run before the caller's operation.
async fn reach(target: Instant) {
    tokio::time::sleep_until(target).await;
    tokio::task::yield_now().await;
}

/// The prompt's token ids, little-endian u32 (routers/dynamo.py router_prompt).
fn u32_tokens(bytes: &[u8]) -> Vec<u32> {
    bytes
        .chunks_exact(4)
        .map(|b| u32::from_le_bytes(b.try_into().expect("4 bytes")))
        .collect()
}

impl Drop for Router {
    fn drop(&mut self) {
        self.cancel.cancel();
    }
}

#[pymodule]
fn dynamo_shim_d66(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Router>()?;
    Ok(())
}
