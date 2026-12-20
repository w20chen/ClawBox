//! Shim addition, not upstream: the classifier built for one router (classifier_provider and its factory,
//! mod.rs:44-59) with access for program counts and explicit client teardown.

use super::*;

/// ANALYSIS (serving_sim switch `ta_oracle`): each session's remaining work as the simulator's workload knows it, an
/// oracle no deployed router has. None (the default) is upstream. When set, scheduler.rs orders pause candidates by
/// it (most remaining paused first) and paused programs within a resume group by it (least remaining first), in
/// place of their current token totals; capacities, groups and packing are unchanged. Process-wide: one run per
/// process, cleared when a router is built.
pub(crate) static ORACLE: parking_lot::Mutex<Option<std::collections::HashMap<String, u64>>> = parking_lot::const_mutex(None);

/// The oracle key of `session_id` when the oracle is on (it must know every program's session).
pub(crate) fn oracle_work(oracle: &Option<std::collections::HashMap<String, u64>>, session_id: &str) -> Option<usize> {
    oracle.as_ref().map(|m| *m.get(session_id).expect("ta_oracle: a program without remaining work") as usize)
}

/// ANALYSIS (serving_sim switches `ta_resume_merge_first_step`, `ta_resume_no_backfill`): (merge, no_backfill), each
/// false (upstream) unless set. merge: a program on its first step gets no resume group of its own (scheduler.rs
/// resume_group: Reasoning 0, else 2, as a continuing program); no_backfill: within a scheduler tick nothing resumes
/// past a program earlier in resume order that cannot: selection stops at the first paused program over the summed (or
/// its pin's) free capacity, and when packing (largest first, as upstream) places no worker for a selected program,
/// that program and every later one in resume order are dropped and the rest packed again; upstream skips such a
/// program for later, smaller ones. The 1,800 s forced resume is unchanged and ignores the order. Process-wide,
/// cleared when a router is built.
pub(crate) static RESUME_RULES: parking_lot::Mutex<(bool, bool)> = parking_lot::const_mutex((false, false));

pub(crate) struct Probe(Arc<Inner>);

impl Probe {
    pub(crate) fn cpu_return(&self, session: String, remaining: std::time::Duration,
                            valid_for: std::time::Duration, horizon: std::time::Duration, lend: bool) -> bool {
        self.0.state.lock().cpu_return(session, remaining, valid_for, horizon, lend, Instant::now())
    }

    pub(crate) fn release_program(&self, session_id: &str) -> bool {
        self.0.state.lock().remove_program(session_id).is_some()
    }

    /// Each program's session id and whether it is paused.
    pub(crate) fn paused_programs(&self) -> Vec<(String, bool)> {
        self.0
            .state
            .lock()
            .programs
            .iter()
            .map(|(session, program)| {
                (session.clone(), program.lifecycle == scheduler::ProgramLifecycle::Paused)
            })
            .collect()
    }
}

/// The router's classifier for `config`'s `request_classifier` (type thunderagent) and `context`.
pub(crate) fn build(
    config: &dynamo_kv_router::KvRouterConfig,
    context: RequestClassifierContext,
) -> (Box<dyn RequestClassifier>, Probe) {
    let classifier = config
        .request_classifier_config()
        .expect("router policy config")
        .expect("a request_classifier is configured");
    assert_eq!(classifier.classifier_type(), super::super::THUNDERAGENT_CLASSIFIER_TYPE);
    // RequestClassifierParameters::deserialize (kv-router plugins/request_classifier/registry.rs:34-37)
    let parameters: ThunderAgentConfig =
        serde_yaml::from_value(classifier.parameters().clone()).expect("ThunderAgent parameters");
    parameters.validate().expect("ThunderAgent parameters");
    let classifier = ThunderAgentClassifier::new(parameters, capacity_provider(context))
        .expect("validated above");
    let probe = Probe(Arc::clone(&classifier.inner));
    (Box::new(classifier), probe)
}

/// The scheduler loop's interval with the launcher's parameters (none: ThunderAgentConfig::default).
pub(crate) fn scheduler_interval_s() -> f64 {
    ThunderAgentConfig::default().scheduler_interval_seconds
}
