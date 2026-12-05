// Mooncake Store v0.3.13.post1's master (WrappedMasterService, the object the mooncake_master binary serves its RPCs
// from) under the simulator's virtual clock, as a C library for serving_sim/engine/kv_pool/mooncake.py (ctypes).
//
// Real code, built from the tag's source checkout (CMakeLists.txt): the whole master, mooncake_store_master and its
// libraries, and master.cpp itself (main renamed), so the master's configuration is the binary's own: its gflags with
// their defaults, the deployment's argv parsed by gflags, LoadConfigFromCmdline, WrappedMasterServiceConfig. Every
// call below is the RPC the deployed client makes, on the WrappedMasterService the binary registers
// (master.cpp:1643-1660, RegisterRpcService): allocation, the offset allocator, replica and lease state, eviction.
//
// Adapter (this file):
//  * Time. Every std::chrono::system_clock::now() and steady_clock::now() call inside the linked Mooncake code is
//    redirected at link time (-Wl,--wrap, CMakeLists.txt) to the virtual clock that mc_set_time sets: the system
//    clock reads kEpoch + t, the steady clock t. No source line changes.
//  * Randomness. std::random_device (the seed of mooncake::threadLocalRandomEngine, random.h, which the "random"
//    allocation strategy draws from) is redirected the same way to a generator seeded by mc_create's seed, so a
//    run is reproducible.
//  * Background threads. MasterService's constructor starts its threads (master_service.cpp:475-511); mc_create
//    stops and joins them at once as its destructor does (~MasterService), so nothing runs on wall time. The one
//    whose work bears on a pool of memory segments, the eviction thread, runs as mc_tick: one iteration of
//    EvictionThreadFunc's loop (master_service.cpp:9053-9122, copied below with its line numbers), which the
//    simulator calls every kEvictionThreadSleepMs (10 ms) of virtual time. The others: the client monitor (client
//    TTL expiry: the simulated clients never die), task cleanup, job dispatch and dynamic replication admission
//    (off by default), the replica cleanup worker (segment unmounts only).
//  * Clients. One client per card (its UUID, its segment), as each vLLM worker's MooncakeDistributedStore mounts
//    its global_segment_size in embedded mode (vLLM 0.31.0 distributed/mooncake_store.py setup_mooncake_store).
//    The RPC sequence of each client call is the client's (client_service.cpp, cited per function).
#include <gflags/gflags.h>
#include <glog/logging.h>

#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstring>
#include <memory>
#include <random>
#include <string>
#include <vector>

#include "master_config.h"
#include "master_metric_manager.h"
#include "master_service.h"
#include "rpc_service.h"
#include "storage/distributed/dfs_global_allocator.h"
#include "types.h"

// master.cpp, compiled into this library with main renamed (CMakeLists.txt)
void LoadConfigFromCmdline(mooncake::MasterConfig& master_config, bool conf_set);

namespace {

// -- the virtual clock and the seeded random_device (link-time wraps) ------------------------------------------------
// 2026-10-15 00:00:00 UTC: a fixed wall-clock origin, so a lease or a timeout never compares against the real date.
constexpr int64_t kEpochNs = 1791936000LL * 1000000000LL;
std::atomic<int64_t> g_now_ns{0};
std::mt19937 g_random_device_engine{0};

}  // namespace

extern "C" {
std::chrono::system_clock::time_point __wrap__ZNSt6chrono3_V212system_clock3nowEv() noexcept {
    return std::chrono::system_clock::time_point(std::chrono::nanoseconds(kEpochNs + g_now_ns.load()));
}
std::chrono::steady_clock::time_point __wrap__ZNSt6chrono3_V212steady_clock3nowEv() noexcept {
    return std::chrono::steady_clock::time_point(std::chrono::nanoseconds(g_now_ns.load()));
}
unsigned int __wrap__ZNSt13random_device9_M_getvalEv(void*) { return g_random_device_engine(); }
}

// Private members the adapter reaches without editing a header: the explicit-instantiation access idiom (an explicit
// instantiation's template arguments are not access-checked, [temp.spec.general]/6).
template <typename Tag, typename Tag::type M>
struct Rob {
    friend typename Tag::type get(Tag) { return M; }
};
struct WrappedServiceTag {
    using type = mooncake::MasterService mooncake::WrappedMasterService::*;
    friend type get(WrappedServiceTag);
};
template struct Rob<WrappedServiceTag, &mooncake::WrappedMasterService::master_service_>;

namespace mooncake::benchmarks {

// MasterService befriends this class name for its eviction benchmark (master_service.h:152); the adapter takes the
// name for the same access, and the benchmark's own file is not linked.
class BatchEvictBench {
   public:
    struct EvictionLoopState {
        std::chrono::system_clock::time_point last_discard_time;
        std::chrono::steady_clock::time_point next_dfs_eviction_time;
    };

    static void StopThreads(MasterService& m) {
        // ~MasterService (master_service.cpp:600-660): the flags, the wake-ups, the joins
        m.eviction_running_ = false;
        m.client_monitor_running_ = false;
        m.task_cleanup_running_ = false;
        m.job_dispatch_running_ = false;
        m.dynamic_replication_admission_running_ = false;
        m.http_metadata_cleanup_running_ = false;
        m.graceful_unmount_scheduler_.Stop();
        m.replica_cleanup_worker_.Stop();
        m.task_cleanup_cv_.notify_all();
        m.dynamic_replication_admission_cv_.notify_all();
        m.http_metadata_cleanup_cv_.notify_all();
        for (std::thread* t : {&m.eviction_thread_, &m.client_monitor_thread_, &m.task_cleanup_thread_,
                               &m.http_metadata_cleanup_thread_, &m.job_dispatch_thread_,
                               &m.dynamic_replication_admission_thread_}) {
            if (t->joinable()) t->join();
        }
    }

    // EvictionThreadFunc (master_service.cpp:9053-9122): its state before the loop, then one iteration of the loop
    // body without the trailing sleep (the simulator calls it every kEvictionThreadSleepMs).
    static EvictionLoopState StartLoop() {
        return {std::chrono::system_clock::now(), std::chrono::steady_clock::now()};
    }

    static void LoopOnce(MasterService& m, EvictionLoopState& s) {
        const auto now = std::chrono::system_clock::now();
        double used_ratio = m.segment_manager_.GetMemoryUsage().used_ratio();
        if (used_ratio > m.eviction_high_watermark_ratio_ || (m.need_mem_eviction_ && m.eviction_ratio_ > 0.0)) {
            double evict_ratio_target =
                std::max(m.eviction_ratio_, used_ratio - m.eviction_high_watermark_ratio_ + m.eviction_ratio_);
            double evict_ratio_lowerbound =
                std::max(evict_ratio_target * 0.5, used_ratio - m.eviction_high_watermark_ratio_);
            m.BatchEvict(evict_ratio_target, evict_ratio_lowerbound);
            s.last_discard_time = now;
        } else if (now - s.last_discard_time > m.put_start_release_timeout_sec_) {
            {
                std::shared_lock<std::shared_mutex> shared_lock(m.snapshot_mutex_);
                for (size_t i = 0; i < MasterService::kNumShards; i++) {
                    MasterService::MetadataShardAccessorRW shard(&m, i);
                    m.DiscardExpiredProcessingReplicas(shard, now);
                }
                m.ReleaseExpiredDiscardedReplicas(now);
            }
            s.last_discard_time = now;
        }
        if (m.dfs_allocator_ && m.dfs_allocator_->IsEvictionEnabled()) {
            const auto steady_now = std::chrono::steady_clock::now();
            if (steady_now >= s.next_dfs_eviction_time) {
                m.RunDfsEviction();
                s.next_dfs_eviction_time = std::chrono::steady_clock::now() + m.dfs_allocator_->GetEvictionCheckInterval();
            }
        }
        if (m.promotion_candidate_count_.load(std::memory_order_relaxed) > 0) {
            m.RunPromotionCandidateRetry();
        }
    }

    static uint64_t ObjectCount(MasterService& m) {
        uint64_t n = 0;
        for (size_t i = 0; i < MasterService::kNumShards; i++) {
            MasterService::MetadataShardAccessorRW shard(&m, i);
            for (const auto& [tenant_id, tenant_state] : shard->tenants) n += tenant_state.metadata.size();
        }
        return n;
    }

    static double UsedRatio(MasterService& m) { return m.segment_manager_.GetMemoryUsage().used_ratio(); }

    static mooncake::StorageUsage MemoryUsage(MasterService& m) { return m.segment_manager_.GetMemoryUsage(); }
};

}  // namespace mooncake::benchmarks

namespace {

using mooncake::ErrorCode;
using mooncake::benchmarks::BatchEvictBench;

struct Pool {
    std::unique_ptr<mooncake::WrappedMasterService> service;
    mooncake::MasterService* master = nullptr;
    BatchEvictBench::EvictionLoopState loop;
    std::vector<mooncake::UUID> clients;            // card index -> its client's UUID
    std::vector<std::string> endpoints;             // card index -> its segment's transport endpoint
    std::vector<std::string> host_ids;              // one virtual host identity per client
    int64_t evicted_keys0 = 0, evicted_bytes0 = 0;  // the process-wide eviction counters when this master was made
};

std::vector<std::string> Keys(const char* buf, int n, int keylen) {
    std::vector<std::string> keys;
    keys.reserve(n);
    for (int i = 0; i < n; ++i) keys.emplace_back(buf + static_cast<size_t>(i) * keylen, keylen);
    return keys;
}

int Code(ErrorCode e) { return static_cast<int>(e); }      // Mooncake error codes are negative (types.h:279)

// The card whose segment holds a memory replica (-1: none or not memory).
int ReplicaCard(const Pool& p, const std::vector<mooncake::Replica::Descriptor>& replicas) {
    for (const auto& r : replicas) {
        if (!r.is_memory_replica()) continue;
        const auto& ep = r.get_memory_descriptor().buffer_descriptor.transport_endpoint_;
        for (size_t c = 0; c < p.endpoints.size(); ++c)
            if (p.endpoints[c] == ep) return static_cast<int>(c);
    }
    return -1;
}

}  // namespace

extern "C" {

// The master as the binary builds it (master.cpp main, 1414-1430 and 1643-1646) from `argv` (the deployment's
// mooncake_master flags; gflags defaults otherwise), with the random_device stream seeded by `seed`.
void* mc_create(int argc, const char** argv, uint32_t seed) {
    g_random_device_engine.seed(seed);
    g_now_ns = 0;
    std::vector<char*> args;
    std::string prog = "mooncake_master";
    args.push_back(prog.data());
    for (int i = 0; i < argc; ++i) args.push_back(const_cast<char*>(argv[i]));
    int n = static_cast<int>(args.size());
    char** a = args.data();
    gflags::ParseCommandLineFlags(&n, &a, false);
    mooncake::MasterConfig master_config;
    LoadConfigFromCmdline(master_config, false);
    mooncake::ViewVersionId version = 0;
    auto* p = new Pool;
    p->service = std::make_unique<mooncake::WrappedMasterService>(
        mooncake::WrappedMasterServiceConfig(master_config, version), nullptr, "");
    p->master = &((*p->service).*get(WrappedServiceTag()));
    BatchEvictBench::StopThreads(*p->master);
    auto& metrics = mooncake::MasterMetricManager::instance();
    p->evicted_keys0 = metrics.get_mem_evicted_key_count();
    p->evicted_bytes0 = metrics.get_mem_evicted_size();
    p->loop = BatchEvictBench::StartLoop();
    return p;
}

void mc_destroy(void* h) { delete static_cast<Pool*>(h); }

void mc_set_time(int64_t t_ns) { g_now_ns = t_ns; }

// A card's client mounts its segment (Client::MountSegment, client_service.cpp:3435-3560: the segment named by the
// client's transport endpoint, with its host id); returns the card index or a negative error code.
int mc_mount(void* h, const char* endpoint, const char* host_id, uint64_t size, const char* protocol) {
    auto* p = static_cast<Pool*>(h);
    int card = static_cast<int>(p->clients.size());
    mooncake::UUID client{0x6d6f6f6e63616b65ULL, static_cast<uint64_t>(card + 1)};
    mooncake::Segment seg;
    seg.id = {0x7365676d656e7400ULL, static_cast<uint64_t>(card + 1)};
    seg.name = endpoint;
    seg.te_endpoint = endpoint;
    seg.base = 0x100000000000ULL * static_cast<uint64_t>(card + 1);      // the master never touches segment memory
    seg.size = size;
    seg.protocol = protocol;
    seg.host_id = host_id;
    auto r = p->service->MountSegment(seg, client);
    if (!r) return Code(r.error());
    p->clients.push_back(client);
    p->endpoints.emplace_back(endpoint);
    p->host_ids.emplace_back(host_id);
    return card;
}

// One iteration of the eviction thread's loop at the current virtual time.
void mc_tick(void* h) {
    auto* p = static_cast<Pool*>(h);
    BatchEvictBench::LoopOnce(*p->master, p->loop);
}

// Client::BatchIsExist (client_service.cpp:3706-3720): BatchExistKey; out[i] 1 present, 0 absent, < 0 the error code.
void mc_exist(void* h, const char* keys, int n, int keylen, int32_t* out) {
    auto* p = static_cast<Pool*>(h);
    auto res = p->service->BatchExistKey(Keys(keys, n, keylen));
    for (int i = 0; i < n; ++i) out[i] = res[i] ? (res[i].value() ? 1 : 0) : Code(res[i].error());
}

// Client::StartBatchPut (client_service.cpp:2328-2480) with Client::AttachHostId (:534-540): BatchPutStart of
// objects of `size` bytes with vLLM's ReplicateConfig() (one replica, no preferred segment) and, when `groups` is
// not null, its group_ids (one per key, keylen-padded like the keys: vLLM's enable_group_semantics); code[i] 0
// allocated (card[i] the replica's segment), 1 the key exists already (the client counts it a success with nothing
// to write, :3078-3081), < 0 the error code (NO_AVAILABLE_HANDLE: no space).
void mc_put_start(void* h, int card, const char* keys, int n, int keylen, uint64_t size, const char* groups,
                  int32_t* code, int32_t* dest) {
    auto* p = static_cast<Pool*>(h);
    mooncake::ReplicateConfig cfg;
    cfg.host_id = p->host_ids.at(card);
    if (groups) cfg.group_ids = Keys(groups, n, keylen);
    std::vector<uint64_t> sizes(n, size);
    auto res = p->service->BatchPutStart(p->clients[card], Keys(keys, n, keylen), sizes, cfg);
    for (int i = 0; i < n; ++i) {
        dest[i] = -1;
        if (res[i]) {
            code[i] = 0;
            dest[i] = ReplicaCard(*p, res[i].value());
        } else if (res[i].error() == ErrorCode::OBJECT_ALREADY_EXISTS) {
            code[i] = 1;
        } else {
            code[i] = Code(res[i].error());
        }
    }
}

// Client::FinalizeBatchPut (client_service.cpp:2739-2900): BatchPutEnd (ReplicaType::ALL) of the keys whose
// transfers completed, or BatchPutRevoke of those that failed; out[i] 0 or < 0 the error code.
void mc_put_end(void* h, int card, const char* keys, int n, int keylen, int revoke, int32_t* out) {
    auto* p = static_cast<Pool*>(h);
    auto k = Keys(keys, n, keylen);
    std::vector<tl::expected<void, ErrorCode>> res;
    if (revoke) {
        res = p->service->BatchPutRevoke(p->clients[card], k, mooncake::ReplicaType::ALL);
    } else {
        std::vector<mooncake::ObjectMeta> metas;
        metas.reserve(n);
        for (auto& key : k) metas.push_back(mooncake::ObjectMeta{key, std::nullopt});
        res = p->service->BatchPutEnd(p->clients[card], metas, mooncake::ReplicaType::ALL);
    }
    for (int i = 0; i < n; ++i) out[i] = res[i] ? 0 : Code(res[i].error());
}

// Client::BatchQuery (client_service.cpp:1225-1260), the first step of Client::BatchGet: BatchGetReplicaList;
// card[i] the segment holding the key's memory replica, or < 0 the error code (OBJECT_NOT_FOUND: evicted).
void mc_get(void* h, const char* keys, int n, int keylen, int32_t* card) {
    auto* p = static_cast<Pool*>(h);
    auto res = p->service->BatchGetReplicaList(Keys(keys, n, keylen));
    for (int i = 0; i < n; ++i) card[i] = res[i] ? ReplicaCard(*p, res[i].value().replicas) : Code(res[i].error());
}

// The pool's memory use as the eviction thread reads it, and the master's object count.
void mc_usage(void* h, double* used_ratio, uint64_t* objects) {
    auto* p = static_cast<Pool*>(h);
    *used_ratio = BatchEvictBench::UsedRatio(*p->master);
    *objects = BatchEvictBench::ObjectCount(*p->master);
}

// The master's own counters (read only): out[0] used bytes and out[1] capacity bytes of the memory segments (what
// used_ratio divides), out[2] the object count, out[3] objects and out[4] bytes evicted from memory by this master
// (BatchEvict's inc_mem_eviction_success, master_service.cpp:10757-10760; MasterMetricManager is process-wide, so
// the values at mc_create are subtracted).
void mc_counters(void* h, uint64_t* out) {
    auto* p = static_cast<Pool*>(h);
    auto usage = BatchEvictBench::MemoryUsage(*p->master);
    auto& metrics = mooncake::MasterMetricManager::instance();
    out[0] = usage.used_bytes;
    out[1] = usage.capacity_bytes;
    out[2] = BatchEvictBench::ObjectCount(*p->master);
    // The metric manager is process-wide: the subtraction is exact with one live master per process (one Pool
    // per run; serve-many forks before any master exists), not with two masters alive at once.
    out[3] = static_cast<uint64_t>(metrics.get_mem_evicted_key_count() - p->evicted_keys0);
    out[4] = static_cast<uint64_t>(metrics.get_mem_evicted_size() - p->evicted_bytes0);
}

int mc_error_code(const char* name) {
    // the ErrorCode values the Python side names (types.h)
    if (!std::strcmp(name, "OBJECT_NOT_FOUND")) return Code(ErrorCode::OBJECT_NOT_FOUND);
    if (!std::strcmp(name, "NO_AVAILABLE_HANDLE")) return Code(ErrorCode::NO_AVAILABLE_HANDLE);
    if (!std::strcmp(name, "OBJECT_ALREADY_EXISTS")) return Code(ErrorCode::OBJECT_ALREADY_EXISTS);
    return 0;
}

}  // extern "C"
