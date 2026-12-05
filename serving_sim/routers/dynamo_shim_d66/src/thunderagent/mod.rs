//! ThunderAgent's request classifier, from dynamo d66ae1a lib/router-plugins/builtin/src/thunderagent: config.rs and
//! request_classifier/{mod,scheduler,capacity}.rs are copies, unchanged but for the clock (std::time::Instant ->
//! tokio::time::Instant in mod.rs and scheduler.rs, so the program timers read the router's virtual clock) and the
//! `mod probe;` line (request_classifier/probe.rs, the shim's). Its worker selector runs from the crate itself.

mod config;
pub(crate) mod request_classifier;

use config::{ConfigError, ThunderAgentConfig};

const THUNDERAGENT_CLASSIFIER_TYPE: &str = "thunderagent";
