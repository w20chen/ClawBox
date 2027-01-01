# Full1280 论文对照实验

使用同一提交、同一套模板和 [Paper12 输入](../configs/experiments/full1280/paper12/README.md)。从同一套输入生成六组。生成器检查两个 6A 集群、原生模型计时、1,280 个既定到达时间和无额外在途会话上限。

| 沙箱策略 | 原生 GPU 调度 | ThunderAgent | ThunderAgent 加 CPU 反馈 |
| --- | --- | --- | --- |
| 常驻 | A 朴素基线 | B | C |
| 预测换出 | D | E | F 完整策略 |

A、B、C 保留两个 VM、工具预测、监测和正常准入。D、E、F 根据 GPU 返回预测安排换出和预恢复，按预计下次使用时间安排压缩快照的冷热位置。C、F 将工具进度和恢复预测发送给 GPU，辅助 KV 块替换、暂停排序和空闲预留借用。A 与 F 比较总体效果，同列比较沙箱策略，B 与 C、E 与 F 分别比较 CPU 反馈。

固定窗口启用 `mechanisms.runtime.proactive_memory_reclaim` 时，六组在开窗前均从空闲 Cube 沙箱池请求一次文件缓存回收。若池内还有进程，等待原任务清理后再以新 ID 运行。核对 `pre_window_cache_reclaim` 的请求量、前后实占字节与状态，另比对开窗实占。部分回收可能留下组间差异，开窗前回收量不计入换出收益。窗内验证通过、跨窗才清理成功的会话按原 `session_complete` 时间计数，`measurement_cleanup_settled` 列出补计位置。按时交付另取主机收到完整答复的时间。

六组使用相同的物理预算、水位和静态启动留量。选点和最终放行都按尚未兑现的恢复需求估算额外余量。等待模型的普通常驻 VM 不计入恢复需求。已换出 VM 按保存前占用、同类虚机近期就绪占用及预计返回时间估算。恢复时已有的内存承诺不重复收取，恢复后按实测占用扣减，对剩余缺页增长短时保护。每个计算节点的额外估计上限仍为 64 GiB，无额外物理分配。检查 `session_placement.candidates` 的 `creation_bytes`、`startup_headroom_bytes`、`return_headroom_bytes` 和 `operation_headroom_bytes`，并对照 `creation_admission` 的最终判定。启动数、在途数和完成数分别报告。

D、E、F 的新建队头受内存阻塞时，先计算本节点实际缺口，包括紧急空闲底线以及触发高水位后回到低水位的距离。本地已满足时再看全局缺口。优先选择能长时间释放更多有用内存且保存和恢复成本低的 Tool。仅合并预测释放区间重叠的候选。每节点最多并行处理两个独立会话，共用原有的 8 个快照传输槽。已开始的换出只减少后续回收计划量。任一虚机释放后即可重新测量，实际满足准入条件才放行。按需恢复优先，队头失效或模型即将返回时取消尚未开始的操作。

在 `sandbox_paused.victim_selection` 中检查 `order`。通常按单位成本可释放的内存与时间的乘积排序，记录为 `released_byte_seconds_per_cost`。本地缺口超过所有单台候选 Tool 时，若已有实测数据，则按工作线程每秒能释放的本地内存及可复用时间占比排序，记录为 `local_bytes_per_worker_second`。按容量和首次或重复保存分别估算连带换出 Runtime 的释放量和耗时。保留 Runtime 记零，缺测不计。核对 `gap_bytes`、`estimated_bytes`、`expected_runtime_local_bytes` 和 `in_flight_bytes`。历史估计仅用于排序和筛选。若预计首次保存 Runtime 比选中的 Tool 释放更多本地内存，则再实测该 Runtime 的本地匿名页。只有本地恢复、非共享、按剩余缺口截断后释放量更大，且单位保存时间与单位往返时间的预计收益都更高时，才单独保存 Runtime 并保留 Tool。用 `primary_role` 和 `retained_tool_local_bytes` 核对。下次工具准入重新验证 SSH 身份。仅把主保存对象的实测值计入换出中的字节数。同批主保存对象都在换出且仍不足时，若仅有本节点预算阻塞且没有进度请求排队，可用共享池空余额度迁移另一台空闲 VM 一次。查看 `creation_gap_during_checkpoint`。

六组都在共享内存迁回本地前检查是否仍能容纳一个正在等待的新建请求，含额定容量、各项余量和已承诺的增长。请求跨节点重新选点的间隙也会保留这项检查。空间不足就暂缓迁回。用 `shared_memory_returned.reservation_released` 区分迁回和真正释放共享预约。新建和恢复的线程状态由同一个只读辅助进程批量读取，仍逐次核验 vCPU 亲和性与内存归属。用 `verify_cgroup_s` 和 `runtime_memory_placement` 核对。

每节点分别取最近 32 次观测的中位数。checkpoint 或 restore 达到 0.95 秒，或恢复准入等待达到 1 秒时，普通新建回收降至单个，已有操作正常结束。缓解后再允许并行。整窗是否达标仍须用原始事件验收。

恢复余量以待恢复各 VM 的保存、恢复、就绪和排队耗时分位数之和为一个周期。无有效预测或一个周期内返回时全额预留，之后线性降至两个周期时为零。预热时 SSH 连接失败可再试一次，身份不符立即拒绝。

C、F 在当前轮解码期间就优先保留提示末端的 Mamba 状态块。解码完成后，在收到工具或恢复信息前过渡保护最多 2 秒，随后按 CPU 反馈处理。下一轮回到引擎时，匹配的空闲块优先保留 2 秒。若原生索引确认本地命中至少一半输入，则延续到首次成功分配或取消。此类请求可在普通 GPU 等候队列中排到冷请求之前，不能越过同类请求、被抢占的请求或已等 10 秒的请求。

在混合引擎上，若还没有工具反馈或工具批次已完成，替换时还会考虑近期用过的前缀。解码后最多保留这层较弱的偏好 10 秒。明确的远期恢复预测会清除它，Runtime 就绪时重新计 5 秒，工具批次完成后至少覆盖末个工具返回起的 5 秒。有效的交接预测、未完成的工具批次和已经排队的请求仍各用原规则。扫描内先取普通块，不足时取这批近期块，最后才取解码边界或即将返回的前缀。用 `recent_handoff_blocks_bypassed` 核对实际绕开的块次，并分时间间隔检查本地命中。该计数不能直接当作命中或节省量。

引擎先处理已经持有 KV 块的请求。同一个调度步内，每次查看普通队首时都重新判断预填充水位。留量取 `scan_blocks` 与缓存池块数三分之一向下取整的较小值，Paper12 默认是 256 块。有活跃的混合模型提示边界、队首正常等待且空闲不超过两倍留量时，水位提高到至少该留量。抢占恢复使用原生水位，运行队列为空时原生分配器忽略水位。队首等待 10 秒后不再允许新续轮插到它前面。调度步结束时恢复原水位。

这项调整沿用 C、F 的 `cpu_kv.reorder_kv`，不改变缓存容量、沙箱准入或任务到达。`regular_head_checks` 记录提高水位的普通队首检查次数，`return_watermark_steps` 记录退出时水位仍提高的调度步数。一次调度可检查多个请求。结合 `decode_boundaries_bypassed`、`return_promotions`、`queued_returns`、`queued_blocks_bypassed`、本地命中率、调度等待、首 token 和任务延迟判断收益。更新 Python 包后用新 ID 重新做资格验证，无需重建原生库或模板。

混合模型的前缀复用还需要状态块。C、F 在本轮结束后只读查询引擎已有的前缀索引，补齐已经归还空闲队列的状态块，不增加引用和预留。各集群 `thunderagent.json` 的 `engine_lifetime_counts` 内，`hybrid_prefixes_extended` 和 `hybrid_blocks_added` 分别记录补齐的前缀数和额外块数。它们覆盖引擎整个生命周期，实际复用量以原生命中统计为准。

六组都按同一套 NUMA 选点和内存准入检查启动任务。CPU 利用率参与选点，不因 GPU 的首个 token 延迟而延后创建。在途任务从 `agent_runnable` 计到 `session_complete`，包括换出的任务。报告时间加权均值、峰值和最后五分钟均值，同时列出启动和完成数。

单台 Tool 都无法填补本地缺口且已观测 Runtime 释放量时，用剩余缺口除以候选中最高的预计释放速率，得到 `gap_worker_seconds`。排序时，预计能保持释放的时间越短，相对这个缺口所需工时的折扣越大。准入依旧核对实占。将 `expected_release_seconds` 与同代实际释放时长对照，另查不足一秒的配对。

启用 SSH 复用时，恢复探针用新连接核验主机密钥和任务身份。桥接也就绪后，同一端点代次的工具才可复用该连接。固定窗口截止时关闭预恢复队列，批量销毁虚机前最多等 8 秒让在途操作退出。`snapshot_preparation_drain` 给出等待前后的在途数和耗时。截窗后操作不计入窗内产出，异常仍保留。使用新代码需新运行 ID 和独立资格，无需改模板或重训。

换出组在保存 Runtime 前，按最新预测再次判断是否值得保存。首次要求剩余时间大于 Runtime 保存时间、两台 VM 的预恢复提前量和 1 秒释放时间之和。重复保存时优先按较早的 P25 返回预测判断，所需释放时间取 1 秒和 Runtime 预计往返时间中的较大值。预测缺失或过期时保留 Runtime。提前量包括恢复准入、恢复服务、重连和安全余量。仅 P25 预测让两台 VM 需要开始准备而 Tool 单独恢复还来得及时，先恢复 Runtime，再按新预测决定 Tool 的启动时机。用 `runtime_checkpoint_decision` 核对决定，按角色报告实际释放时间和恢复是否及时。Tool 的就绪估计用桥接和 SSH 身份验证均成功的 `tool_route_ready`，单次 VM 恢复时延仍按原事件计算。

在已经部署的 kunpeng 上从仓库根目录执行。先核对 [环境与资源](guide.md#full1280-paper-comparison-on-kunpeng)。下面生成 900 秒筛选输入。正式组将 `seconds` 改为 3600，重新生成各组输入，使用新目录和运行 ID。每次生成均在 `ablation.json` 保存输入和输出摘要。

```bash
set -eu
profile=configs/experiments/full1280/paper12
seconds=900
trial=$(mktemp -d /data/clawbox-paper12-XXXXXXXX)
for arm in A B C D E F
do
  python -m scripts.prepare_full1280_ablation \
    --baseline "$profile/baseline.yaml" --workload "$profile/workload.yaml" \
    --variant "$arm" --seconds "$seconds" --output "$trial/$arm"
done
```

每次只选择一组。上一组完成并查验清理回执后，依次换成其余组别（如 `arm=A`） 执行同一段命令。各组分别做 128 路真实 VM 资格，不复用另一组的回执。已安装同版原生库、模板、运行时和路由器时，只切换组别无需重建镜像、应用主机设置或训练。

```bash
arm=F
id="$(basename "$trial")-$arm"
input="$trial/$arm"
export CLAWBOX_NOFILE_LIMIT=65536 CLAWBOX_POLICY_PORT=18110 CLAWBOX_MODEL_GATEWAY_PORT=18111
std="$HOME/.config/clawbox/standards/creation-145-20261108"
inputs=(--baseline "$input/baseline.yaml" --workload "$input/workload.yaml")
host=(--host-config "$profile/host.yaml" --creation-standard "$std/manifest.json")
cli=(bash scripts/clawbox --sudo --output-root "$input/results" experiment)
"${cli[@]}" validate "${inputs[@]}"
"${cli[@]}" qualify "${inputs[@]}" "${host[@]}" --concurrency 128 --receipt "$input/qualification.json"
"${cli[@]}" preflight "${inputs[@]}" "${host[@]}" --qualification "$input/qualification.json"
"${cli[@]}" run --cleanup-timeout-seconds 1200 "${inputs[@]}" "${host[@]}" \
  --qualification "$input/qualification.json" --run-id "$id"
```

固定窗口截止时仍有未完成会话，命令可能返回非零。先核实原因、全部派发、主机与实验 OOM、清理状态，再报告完成、失败、截止未完成和回放缺证。A 和 F 的总差异反映联合策略的效果。单独归因于换出、压缩或预取，需要额外核对同提交、其余设置一致的研究对照。核查实际编码量、等待时间、冷热迁移、预取读量和故障回退。没有相关样本时，不推断机制收益。

用 `python -m clawbox.experiments.full1280_audit` 分析每组的完整事件日志。D、E、F 验收时追加 `--require-swap-p50`。检查 `swap.latency_gate` 下全体完整操作和同代配对操作的换出、恢复单次 p50，四项均须严格小于 1 秒。样本为空、计时缺失或未达到标准时，命令先写报告再返回非零。A、B、C 不启用此选项。全部执行都保留，另查 p95、缺失、失败、未配对及跨窗操作。

```bash
mapfile -t logs < <(find "$input/results/$id/attempts" -path '*/events/*.jsonl' -type f)
test "${#logs[@]}" -eq 1
gate=()
case "$arm" in D|E|F) gate=(--require-swap-p50) ;; esac
python -m clawbox.experiments.full1280_audit "${logs[0]}" --seconds "$seconds" \
  --out "$input/report.json" "${gate[@]}"
```

比较完成量、明确失败和负载缺证情况，再看共同完成任务的额外开销、恢复排队、响应至可用延迟以及提前驻留。等待与 VM 操作重叠只能说明时间关系。CPU-KV 的收益需结合关闭反馈后的实际吞吐、延迟、KV 行为及原生调度器接受次数判断。计时和历史对照详见[启动开销与换出核查](dec25-overhead-convergence.zh-CN.md)。

指定 `--gpu-root` 后，在 `gpu.clusters[]` 中分三步核查协同。使用新运行 ID，无需重建镜像或训练。

1. `runtime_signals` 按程序和轮次配对 Runtime 预测与可用通知。检查到达时模型是否已结束、本轮是否有工具，以及预测在扣除传输耗时后是否还满足远期条件。重复或缺失配对单列。`finish_to_ready_seconds` 从模型结束算起，提前完成记 0。
2. `lifetime_counts` 和 `thunderagent.engine_lifetime_counts` 分别来自路由器和各引擎，覆盖服务全周期。不要用接收或应用预测的次数代替实际调度次数。
3. 服务关闭后，各集群的 `output/thunderagent.json` 保存原生路由器的转换、等待和日志。`thunderagent.cpu_yield_decisions` 是窗口内为已等待的 GPU 请求让出保留容量的决策次数。`cpu_yielded_programs` 是这些决策涉及的程序累计数，同一程序可多次计入。它们没有测量物理 KV 字节或暂停排序的全部影响。`closed_wait_seconds` 只包含起止均在窗口内的等待，另报关闭时仍被阻塞的请求数。旧运行没有路由器记录时，报告为 `null`。

`swap.memory_balance` 用 GiB·秒估计快照的内存收支。用已有两类采样即可重算，无需重跑。仅对窗内完整的换出和恢复配对，从换出完成算到恢复开始。分别用该 VM 所在节点和所有节点的匿名内存下降量乘以间隔，保留负值。未配对项单列，不推算后续收益。

- `backing_gib_s` 累计整个窗口的 WARM 挂载点分配增量、本地编码对象和托管 SSD 对象的驻留缓存。WARM 扣除实验前已有分配，最低计零。它已含直接写入、保留的依赖和共享编码对象。已提交量仅供核对，不重复加上共享对象、被固定的子集、借用内存或磁盘分配量。
- `anon.after_backing_gib_s` 用所有节点的匿名释放量扣除上述成本。`local_anon` 只给本地释放记收益，仍扣全部成本。`after_reservation_gib_s` 再扣编码工作区的预留上限，预留不代表实际占用。两类采样各按相邻时刻梯形积分，窗口两端沿用最近样本。检查样本数、首尾空白和最大间隔。缺字段、不足两个不同采样时刻或配对缺测时，相应结果为 `null`。
- 此估计要求专用 WARM 挂载点，不含原始 SSD 文件的页缓存，也无法捕捉所有采样间的短时峰值。它不能替代整机内存测量或同压力下的全驻留吞吐对照。

报告中 `storage` 按观测窗口内的实际事件汇总。窗口末尾提交的工作可能在窗口外才完成。比较时应同时给出提交、跳过、完成、失败和取消样本数。

- `zstd.stored_to_increment` 用已提交的 zstd 对象实际分配字节总和除以对应私有增量的数据字节总和。分母排除稀疏空洞和原始对象。没有可用分母时记为 null。索引和块对齐会令小对象的比值超过 1。
- `objects` 和 `transitions` 分别记录初始放置与后续迁移。原生冷热增量的直接写入另见 `swap.by_role_tier`。编码线程 CPU 时间与恢复或清理等待编码的时间分别见 `encode_cpu_seconds` 和 `wait_seconds`。
- `movement` 分列已发布和放弃的目标对象分配字节、CPU 秒与耗时。只有 `measured` 覆盖的事件有字节和时间记录。分配量不含读取源文件的 I/O。`aborted_moves` 区分读者抢先和预测改变。`cancelled_by_reason`、`cancelled_cpu_seconds` 可核对取消编码的原因和已花费的线程时间。
- `prefetch_planned_bytes` 统计要装入的页面，`prefetch_planned_read_bytes` 统计按层和文件偏移去重的读块预算。每块按 64 KiB 或文件尾块实际长度扣除，同一块被新层切开的多个范围连续下发。预算不含元数据和按需缺页。按 Runtime 和 Tool 分别核对 `restore_faults` 的实际读取字节、缺页次数和服务时间。`prefetch_sampled` 只计算后续采样覆盖页面的命中和未命中，未采到的页面无法判断是否浪费。无样本时命中率为空。

用 `--gpu-root "$arm/gpu-service"` 同时分析两个模拟集群的输出。报告按各集群的时钟原点对齐测量窗口，限实时倍率、无变速预热的实验。窗口内发送的请求按是否在截止前结束分组。调度等待、首 token 延迟、KV 命中和抢占统计只使用窗口内发送且完成的请求。KV 比例按 prompt token 加权。服务进程整个生命周期的反馈计数另列在 `lifetime_counts`，可能包含收尾阶段的反馈。CPU 侧 `agent_tools.per_second` 仅计窗口内明确标为 `agent-tool` 的 `tool_completed` 事件，排除后台维护。

用 `--native-phases "$trial/candidate-native-phases.jsonl"` 复查原生快照长尾。使用同一次实验独占 Cube 服务期间采集、覆盖收尾阶段的日志。`native.phases` 以各阶段开始时刻落在窗口内为准。每个阶段的 `seconds` 包括失败和跨窗结束的耗时，`ok_in_window` 仅包含截止前成功的耗时。各阶段嵌套，耗时不能相加。`checkpoint_requests` 按 prepare 和 total 的请求 ID 并集计数。`exceptions` 追踪失败、跨窗结束和单边记录，缺失的结束记录没有耗时。两个阶段均未落盘的请求不能由该日志识别，应结合上层调用日志复核。

### Runtime 恢复时间预测

在 D、E、F 组，若预测未能及时恢复 Tool，且模型已明确返回需要沙箱的工具调用，Runtime 恢复驻留后即可并行申请恢复 Tool。该操作共用原有 8 个准备槽位和 64 GiB 预算。资源不足时保留原有的按需恢复。工具执行仍须经过准入、桥接检查和严格的 SSH 身份校验。用同一请求的 `response_tool_restore_started` 和 `response_tool_restore_ready` 核对，单列 `timings.ssh_identity_response`。这段时间可以和中继重连、响应交付及 Agent 处理重叠，不能算作模型返回前已就绪。

按会话和请求去重统计 `affected_responses`。换出过程中模型可能已返回，记录保存结果时等待列表会变空。报告优先采用换出决策时的请求列表，缺少该列表时采用保存事件的请求列表。`affected_from_claim_only` 统计只靠决策记录找回且有响应计时的请求，`affected_missing_response_timing` 另列缺少窗内响应计时的请求。跨版本比较需要用同一版分析器重算两组原始事件。

用 `runtime_relay_in_time / runtime_relay_matched` 衡量 Runtime 在模型响应前完成重连和进程检查的比例。分母要求发生 Runtime 换出，有响应计时、响应接收和重连记录。将分母与 `affected_runtime_responses` 比较以核对覆盖范围。`affected_ready_in_time` 要求整对 VM 提前就绪，口径更严格。`timings.ssh_identity_prewarm` 和 `timings.ssh_identity_admission` 分别统计在预恢复和工具请求期间成功完成的 SSH 身份检查，单位为秒，排除初始启动。检查可与桥接服务准备重叠。

预恢复在普通内存水位下排队，模型返回后可以使用按需恢复的预留空间。用同一个历史分布估算两者会把提前等待错算到模型返回之后。900 秒中位数预测对照中，按模型返回时间复核的 45 次返回后启动的恢复，平均预测 8.60 秒，实测 0.97 秒。该对照使用修复前实现。

预测器按发起时的准入类型分别记录从申请到 Runtime relay 和进程身份验证完成的总耗时。预恢复转为按需恢复时，完整耗时记入预恢复历史，只有提升票据后到就绪的部分进入按需历史。预恢复排队不会单独提高按需恢复的预测分位。保留按节点、容量、模板、编码和存储层区分的样本窗口。没有按需样本且已有预恢复历史时，排队分量回到配置的初值。初始化估计与各阶段的观测成本仍单独记录。

报告中的 `runtime_eta_by_admission` 按发布预测时的类型统计，旧日志缺少标记时归入 `unspecified`。该项只计窗口内配对到 relay 重连的预测。用 `response_to_runtime_ready_affected` 观察模型返回后实际暴露的延迟，用 `restore_wait_after_demand` 观察其中的准入等待。三项起止点不同，不能相加。

`runtime_queue_eta` 单独检验排队分量，单位为秒。它要求同一会话的一次预测与同请求的 relay 重连之间恰好有一次 Runtime 恢复，且三个事件均在窗内、单调时钟严格递增。重叠预测、缺失或重复恢复均不配对。按发布时的预恢复或需求恢复分组，比较 `seconds.queue` 与实际的 `materialization_reservation_wait_seconds`。`error` 为预测减实测，正值表示高估。`unmatched` 分列未匹配的预测、恢复和重连数。

### 执行证据和遥测

用 `--tool-artifacts "$arm/tool-artifacts"` 读取同一轮的原生 `validation.json`。逐个核对完成会话的时间线、策略层和 Runtime 记录的操作数量，以及回执中的唯一执行 ID、关联率、重复和路由错误。这些计数包括维护调用。窗口内 Agent 工具吞吐另按执行范围计算。

- `matched_unflagged` 要求回执有效、计数匹配、没有回放缺证或有害差异、没有预检拒绝或 Runtime 请求失败。这里不要求输出字符串一致。
- `without_reported_loss_or_recovery` 进一步要求没有报告采样损失、ID 恢复或维护采集降级，且需要 Runtime 轨迹的操作和豁免操作合计与总数相等。该子集可能偏向简单任务。零损失计数无法证明所有遥测都完整。
- 原始会话计数、异常和额外时间仍然保留。缺失回执和无法匹配的回执分别列出。采样损失计数没有直接对应的失败命令数，不可从吞吐中直接扣除。

### 排队和提前驻留

`completed.extra_share` 按所有完成会话的总额外秒数除以总 E2E 秒数。另看每任务比例的分布、平均额外秒数和去掉排队时间后的比例 `extra_share_excluding_queue`，防止排队加长掩盖额外成本。`mean_extra_between` 按相邻的模型等待和工具操作定位剩余间隙，剔除其中的资源排队和 VM 操作，分母含该类间隙为零的任务。首尾边界使用 dispatch 和 final response。这些位置只能说明时间花在哪两次操作之间，无法确定根因。

`early_residency` 从 `gpu_pair_prewarm_ready` 计至 CPU 收到对应模型响应、会话结束或截止，取最早时间。单个会话的重叠区间求并，记录同时提前就绪的沙箱对数、峰值、时间加权均值和截止值。这包括尚未收到响应的时间。它无法反映只有 Runtime 就绪的阶段、恢复过程或实际驻留字节。已返回的受影响请求另看 `prewarm_ready_lead`。

旧版每次控制回调只保留最后 8192 条计时明细。长时间等待放置可能挤掉较早的排队证据，导致 Queue 被低估、额外时间被高估。旧实验保留原始计量，另列 `queue_evidence.affected_completed_positions` 和排除这类会话后的 `without_reported_truncation`。不要把整个放置耗时充作排队。新版继续限制明细长度，另行保留资源等待区间、锁区间和控制阶段累计值。即使有明细溢出，只要资源等待区间记录完整，仍标记 `resource_queue_accounting_complete`。锁重获时间从资源等待中扣除。

### 按任务原始耗时计算服务达标

从仓库根目录运行。使用生成这组输入的可信工作负载目录。命令按 `gpu-provenance.json` 校验每份原始轨迹的摘要和案例，仅读取报告与已有事件。多个同负载报告可放在同一条命令里。复算时换一个输出文件名。

```bash
bundle=/data/clawbox-swap-optimization-20261225/continuation-20261226/pytest-env-v1/gpu-bundle
python -m scripts.report_full1280_trace_slo "$trial/report.json" \
  --bundle "$bundle" --out "$trial/trace-slo.json"
```

以计划到达为起点，主机收到最终回复为终点，计入启动排队。每次投递的时限为该案例原始轨迹 `summary.elapsed_s` 的 3 倍。相同案例多次到达分别计数。用 `final_response_observed.observed_unix_s`，即使事件写入较晚也按主机实际收到的时刻判定。原始耗时仅用于离线评价。

`on_time` 包括提前完成且截止时间仍在窗口外的回复。除以观测分钟数得到 `goodput_per_min`。仅在截止时间已到的同一批任务中计算 `due_met / due`，得到 `due_fraction`。未启动或未答复的到期任务仍在分母内。超时答复、到期无回复、未到期无回复分别记为 `late`、`overdue`、`pending`。执行标记不改变计数。会话完成量另按 `session_complete` 核对。

### 长窗口的负载变化

先用同一版本的 `full1280_audit` 为基准组生成报告，分析另一组时传入 `--reference` 指向该报告。`before_first_checkpoint` 取两组中更早的首次换出开始时刻，以各自窗口起点为零，统计此前已派发和已进入可运行状态的会话数，包含未完成者。两组都没有记录换出时该项为 `null`。若首次换出前进度已明显分化，要先检查节点起始水位、负载和派发，不能把后续差值全部归给换出。

`post_window_failures` 单列观察窗结束后记录的水位控制器、策略执行、快照准备和编码失败及其距窗尾的秒数。指定较短的 `--seconds` 时，这些事件可能仍处在原实验的测量期。此项用于定位时间，完整性检查仍以整次运行和清理回执为准。

```bash
python -m scripts.report_full1280_windows "$trial/report.json" \
  --width 900 --owner PennyLaneAI --out "$trial/windows.json"
```

输入为前述 `full1280_audit` 的报告，事件路径可以用 `--events` 指定。只分析已到截止点且实际派发数量与计划相符的窗口。每段按事件发生时间统计完成量和 Agent 工具吞吐，最后一段含截止点。以资源准入至工具完成之间的时间段计算平均同时使用工具的会话数，未结束的截到会话终点或观察期末，同会话并行工具不重复计数。这一指标包括工具进程等待和控制时间，不能折算为 CPU 使用率。`owner_tool_mean` 按 case ID 双下划线前的仓库所有者分组。没有事件的计数可按零读取。

`mean_time_to_final_or_cutoff_s` 对所有派发会话计算从派发到最终响应的平均秒数，无响应者只计至截止。仅比较输入、派发和测量时长相同且没有明确失败的实验。这一指标保留未完成任务已经花掉的时间，无法推断它们将来的完成时间。
