# Full 1280 对照实验

从同一份已经准备并通过输入核验的 Paper12 配置派生每组实验。只维护一份默认配置。生成器要求两组 `6A` 引擎、共享 SSD、CPU-KV、冷热分层、1280 个既定到达时间，禁止额外设置在途任务数上限。默认观测 900 秒，正式实验用 `--seconds 3600`。

```bash
python -m scripts.prepare_full1280_ablation \
  --baseline "$prepared/baseline.yaml" --workload "$prepared/workload.yaml" \
  --variant cold --seconds 900 --output "$trial/inputs"
```

新目录下的 `ablation.json` 记录输入和输出摘要。只生成配置，启动前仍要按实验流程核验模板共享、主机配置和资格回执。为各组分配独立运行目录。用 GPU 服务的两个实际输出目录复查引擎数、策略和反馈计数。

| 组 | 对照 | 研究问题 |
|---|---|---|
| `full` | 共同起点 | 保留默认 CPU-KV、按 ETA 预热和短期返回 Tool 的热层增量 |
| `resident` | `full` | 关闭换出和相关恢复操作，保留预测式 Tool 准入、共享借用和 CPU-KV，检验换出系统对吞吐与延迟的净影响 |
| `no-cpu-feedback` | `full` | 关闭 CPU 至 GPU 的反馈和相应的 ETA 平滑，保留 GPU 至 CPU 的模型响应预测 |
| `cold` | `full` | 所有私有增量落在 SSD，继续采集缺页历史，其他机制一致 |
| `warm-target` | `full` | 保留返回预测，给直接写入的热层快照设置 128 MiB 放置目标。已有依赖、在写预留与本次估计合计超出目标时，直接写 SSD。对照实际驻留、内存收支和响应延迟，物理池容量保持不变 |
| `demand` | `cold` | 只在实际需求出现时恢复，仍用模型响应预测选择换出对象 |
| `prefetch-small`、`prefetch` | `cold` | 分别给每次恢复 1、4 MiB 的读块与装页预算，保留缺页历史 |
| `cold-no-history` | `cold` | 不采集原始增量的恢复缺页历史 |
| `encode-ssd` | `cold-no-history` | 保持 SSD 放置、关闭缺页历史与页预取，单独启用预测式后台压缩 |
| `predictive` | `encode-ssd` | 在同样的编码策略上增加按预计恢复发起时间择层和迁移 |

`tool_warm` 要求 ETA 预热。用 `cold` 对照 `demand` 可保持两侧的存储方式相同。压缩对象可能在 SSD、共享内存和本地压缩层之间迁移，因此 `predictive` 与 `cold-no-history` 的差值包含放置成本。还应检查编码跳过原因、编码占用 CPU 时间、每个新增对象的实际字节比、解码与等候时间。没有编码样本时，不据此判断压缩收益。

用 `python -m clawbox.experiments.full1280_audit` 分析每个 arm 的事件日志。比较完成量、明确失败和负载缺证情况，再看共同完成任务的额外开销、恢复排队、响应至可用延迟以及提前驻留。等待与 VM 操作重叠只能说明时间关系。CPU-KV 的收益需结合关闭反馈后的实际吞吐、延迟、KV 行为及原生调度器接受次数判断。计时和历史对照详见[启动开销与换出核查](dec25-overhead-convergence.zh-CN.md)。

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

### 长窗口的负载变化

先用同一版本的 `full1280_audit` 为基准组生成报告，分析另一组时传入 `--reference` 指向该报告。`before_first_checkpoint` 取两组中更早的首次换出开始时刻，以各自窗口起点为零，统计此前已派发和已进入可运行状态的会话数，包含未完成者。两组都没有记录换出时该项为 `null`。若首次换出前进度已明显分化，要先检查节点起始水位、负载和派发，不能把后续差值全部归给换出。

`post_window_failures` 单列观察窗结束后记录的水位控制器、策略执行、快照准备和编码失败及其距窗尾的秒数。指定较短的 `--seconds` 时，这些事件可能仍处在原实验的测量期。此项用于定位时间，完整性检查仍以整次运行和清理回执为准。

```bash
python -m scripts.report_full1280_windows "$trial/report.json" \
  --width 900 --owner PennyLaneAI --out "$trial/windows.json"
```

输入为前述 `full1280_audit` 的报告，事件路径可以用 `--events` 指定。只分析已到截止点且实际派发数量与计划相符的窗口。每段按事件发生时间统计完成量和 Agent 工具吞吐，最后一段含截止点。以资源准入至工具完成之间的时间段计算平均同时使用工具的会话数，未结束的截到会话终点或观察期末，同会话并行工具不重复计数。这一指标包括工具进程等待和控制时间，不能折算为 CPU 使用率。`owner_tool_mean` 按 case ID 双下划线前的仓库所有者分组。没有事件的计数可按零读取。

`mean_time_to_final_or_cutoff_s` 对所有派发会话计算从派发到最终响应的平均秒数，无响应者只计至截止。仅比较输入、派发和测量时长相同且没有明确失败的实验。这一指标保留未完成任务已经花掉的时间，无法推断它们将来的完成时间。
