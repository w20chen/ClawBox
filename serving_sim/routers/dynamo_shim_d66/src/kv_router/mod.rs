//! dynamo-llm d66ae1a's `kv_router` module, as far as the copied files reach into it: request_lease.rs and
//! publisher/{batching,dedup}.rs are copies of lib/llm/src/kv_router/; the rest of this file is the adapter.

/// lib/llm/src/kv_router/indexer/mod.rs:27 re-exports the kv-router type.
pub(crate) mod indexer {
    pub(crate) use dynamo_kv_router::services::indexer::recording::ApproximateRequestLease;
}

#[allow(dead_code)]
pub(crate) mod request_lease;

pub(crate) mod publisher {
    #[allow(dead_code)]
    pub(crate) mod batching;
    #[allow(dead_code)]
    pub(crate) mod dedup;

    use std::sync::atomic::{AtomicU64, Ordering};

    use dynamo_kv_router::protocols::{
        KvCacheEvent, KvCacheEventData, PlacementEvent, RouterEvent, WorkerId, WorkerWithDpRank,
    };
    use dynamo_kv_router::zmq_wire::{ZmqEventNormalizer, decode_event_batch};

    use batching::BatchingState;
    use dedup::{EventDedupFilter, EventDedupPolicy};

    /// publisher/mod.rs:65 DEFAULT_MAX_BATCH_BLOCKS.
    const DEFAULT_MAX_BATCH_BLOCKS: usize = 128;

    /// One engine's KV event publisher (zmq_listener.rs + event_processor.rs), the vLLM worker's: no image or
    /// video token id (a text model), batching_timeout_ms None (publisher/mod.rs:64 DEFAULT_BATCHING_TIMEOUT_MS,
    /// which components/src/dynamo/vllm/main.py:517-526 does not override).
    pub(crate) struct WorkerPublisher {
        normalizer: ZmqEventNormalizer,
        next_event_id: AtomicU64,
        batching: BatchingState,
        dedup: EventDedupFilter,
    }

    impl WorkerPublisher {
        pub(crate) fn new(block_size: u32) -> Self {
            Self {
                normalizer: ZmqEventNormalizer::new(block_size),
                next_event_id: AtomicU64::new(0),
                batching: BatchingState::new(DEFAULT_MAX_BATCH_BLOCKS),
                dedup: EventDedupFilter::new(),
            }
        }

        /// One msgpack KVEventBatch: zmq_listener.rs:118-160 (decode, preprocess, assign the event id, convert),
        /// then event_processor.rs:46-156 with timeout_ms None (coalesce, dedup, flush at the native-list
        /// boundary). Returns the router events in publish order.
        pub(crate) fn process(&mut self, worker: WorkerId, payload: &[u8]) -> Vec<RouterEvent> {
            let batch = decode_event_batch(payload).expect("KV event batch");
            let dp_rank = batch.data_parallel_rank.unwrap_or(0).cast_unsigned();
            let wdr = WorkerWithDpRank::new(worker, dp_rank);
            let mut events: Vec<PlacementEvent> = Vec::with_capacity(batch.events.len());
            for raw_event in batch.events {
                let Ok(raw_event) = self.normalizer.preprocess_with_reason(raw_event, wdr) else {
                    continue;
                };
                let event_id = self.next_event_id.fetch_add(1, Ordering::SeqCst);
                if let Some(event) = self.normalizer.normalize_preprocessed(raw_event, event_id, wdr) {
                    events.push(event);
                }
            }
            let mut output: Vec<RouterEvent> = Vec::new();
            let none = None;
            let WorkerPublisher { batching, dedup, .. } = self;
            futures::executor::block_on(async {
                for placement_event in events {
                    let storage_tier = placement_event.placement.tier;
                    let residency_domain = placement_event.placement.residency_domain;
                    match &placement_event.event.data {
                        KvCacheEventData::Removed(_) | KvCacheEventData::Stored(_) => {
                            batching.push(placement_event, &none, worker, dedup, &mut output).await;
                        }
                        KvCacheEventData::Cleared => {
                            batching.flush(&none, worker, dedup, &mut output).await;
                            let event = placement_event.event;
                            dedup.clear_rank_domain(
                                event.dp_rank,
                                residency_domain,
                                EventDedupPolicy::RefCounted,
                            );
                            let applied = sinks::emit(
                                &none,
                                worker,
                                storage_tier,
                                residency_domain,
                                KvCacheEvent {
                                    event_id: batching.next_publish_id,
                                    data: KvCacheEventData::Cleared,
                                    dp_rank: event.dp_rank,
                                },
                                None,
                                &mut output,
                            )
                            .await;
                            assert!(applied);
                            batching.next_publish_id += 1;
                        }
                    }
                }
                if batching.has_pending() {
                    batching.flush(&none, worker, dedup, &mut output).await;
                }
            });
            output
        }
    }

    pub(crate) mod sinks {
        use std::sync::Arc;

        use dynamo_kv_router::indexer::{KvRouterError, LocalKvIndexer};
        use dynamo_kv_router::protocols::{KvCacheEvent, ResidencyDomain, RouterEvent, StorageTier};

        /// publisher/sinks.rs:150-160. The deployed vLLM worker keeps a worker-local indexer
        /// (components/src/dynamo/vllm/args.py:59 enable_local_indexer True); `emit` publishes every event
        /// whether or not that indexer applied it, so the router's stream is the same without one.
        pub(crate) async fn admit_local_event(
            local_indexer: Option<&LocalKvIndexer>,
            event: &RouterEvent,
        ) -> Result<(), KvRouterError> {
            let Some(local_indexer) = local_indexer else {
                return Ok(());
            };
            local_indexer.apply_event_with_buffer(event.clone()).await
        }

        /// publisher/sinks.rs:162-189.
        pub(crate) async fn emit(
            local_indexer: &Option<Arc<LocalKvIndexer>>,
            worker_id: u64,
            storage_tier: StorageTier,
            residency_domain: ResidencyDomain,
            event: KvCacheEvent,
            session_id: Option<String>,
            output: &mut Vec<RouterEvent>,
        ) -> bool {
            let mut router_event =
                RouterEvent::with_residency_domain(worker_id, event, storage_tier, residency_domain);
            router_event.session_id = session_id;
            let applied = match admit_local_event(local_indexer.as_deref(), &router_event).await {
                Ok(()) => true,
                Err(error) => {
                    tracing::warn!(worker_id, %error, "Failed to apply event to local indexer");
                    false
                }
            };
            output.push(router_event);
            applied
        }
    }
}
