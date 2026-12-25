# 当前修复收敛与启动开销

不再扩大两个月的历史搜索。保留已验证的快照冷热调度、原生 GC 合并、VMM 控制 CPU 预留和真实内存回收记账；后续围绕当前代码及可复现瓶颈修复。

**目前尚未满足额外开销低于 10% 的目标。** 以下区分已经测量的版本、已经通过功能验证的修复和仍待整套负载验证的部署方案。

## 最近一次短实验

运行代码 `284efe2`，包含响应记账优先锁和轻量阶段计时。保留共享 SSD、原始 1280 个到达任务及其时间序列；外部 `ref` 任务未被本次操作终止。

实验目录：`/data/clawbox-overhead-validation-20261225`。实际分析前缀为 883.026789 秒；通过官方 abort 结束。对照是 `a3e5903` 的相同时间前缀，不是隔离外部负载的因果 A/B。

| 指标 | a3e5903 | 284efe2 |
|---|---:|---:|
| 校验完成的任务 | 134 | 136 |
| 窗口内明确任务失败 | 0 | 0 |
| 完成任务的额外开销占比 | 18.13% | 17.20% |
| 双方均完成且未记录回放偏差的 66 个相同任务：额外开销 | 72.67 秒 / 19.14% | 70.22 秒 / 18.31% |

新版本 checkpoint：648 次，平均 1.188 秒、P95 2.130 秒、最大 5.770 秒；restore：641 次，平均 0.999 秒、P95 2.298 秒、最大 4.361 秒。需求触发后的 restore wait：320 次，平均 1.528 秒、P95 10.733 秒、最大 21.519 秒。checkpoint 与模型等待的时间重叠率为 95.91%，restore 为 37.81%。重叠率不等于因果延迟收益；仍存在未完全隐藏的恢复等待。

额外开销口径保持为 dispatch 到 final response，扣除 LLM、完整 Tool operation、真实资源 Queue、VM operation 的时间区间并集。锁竞争和控制处理没有改名计入 Queue。完成任务存在截止筛选偏差，旧的“未记录偏差”也不构成负载完全正确的证明。

66 个配对任务中，额外开销约 19.96 秒来自 SSH 启动预热，35.01 秒仍在 Agent 运行期间的其余间隙；Tool admission、completion、model response 分别约 4.01、1.65、3.36 秒。剩余开销不能仅靠 checkpoint 优化解释。

## 采用的修复

1. `ed10f04`：GPU 预测变化触发的全域压力扫描改用已有的内存域合并入口。同域保留一个正在执行的扫描及最后一次更新；不同域独立。阻塞首个扫描后注入 100 个会话更新的回归，旧入口产生 102 个活动键，新入口产生 2 个，完成时没有丢掉最后的更新。整套负载性能收益仍待验证。
2. `1c8f519`：运行时回放核查不再要求失败输出字符串相同。保持调用 ID、原始命令、原生 execution ID、超时和信号检查；相同测试工作量允许断言结果变化。缺解释器、依赖安装失败、原来执行的测试未执行属于实际负载问题；证据不足的变化单列为 `replay_workload_unverified`，不自动认证为正确。
3. `768808e`：移除包缓存服务中已经失效的 `127.0.0.1:8118` 代理；启动检查核验容器配置和实际镜像上游。默认使用 `http://193.124.7.2:3141/root/replay/+simple/`，上游为清华 PyPI 镜像，保留旧索引和旧容器用于审计。约 13.9 MB 的同一 ARM NumPy wheel 通过新缓存首次下载 0.944 秒、命中缓存 0.022 秒，SHA256 一致；此前直接上游曾耗时 1106 秒。
4. `a653dff`：官方清理后检查任务日志中的精确 VM ID，处理已退出 API 清单但仍存活的 native shim。仅检查本机 Cube VM cgroup；给正常退出留出时间；使用带 PID 身份检查的信号操作，保留不属于本次任务的进程。已补齐 threaded cgroup 不支持读取 `cgroup.procs` 的情况。真实子进程回归和目标机 cgroup 检查通过。

对旧短实验的 83 个失败 Tool span 重新核查：16 个有输出变化但负载证据匹配，41 个有实际负载问题，26 个证据不足。大量实际问题来自包安装失败。上述分类只覆盖检查到的失败 span，不意味着所有成功 span 都已证明与记录负载等价。

## 消除每个 VM 的重复初始化

确认的部署问题：`execution.tool_runtime_overlay` 每次启动都会删除模板中预热的 guest collector，再安装同一补丁包。新采集器第一次执行命令时重新初始化 BPF。最近实验中 280 条已保存的身份探针记录，`collector_begin_seconds` 平均 9.45 秒，最大 71.14 秒；超出 30 秒后外层重试又进一步放大等待。

选择的方案是把**完全相同、SHA256 固定的补丁包**固化进任务镜像，并在模板制作时预热。准备好新模板和共享内存证据后，候选配置取消逐 VM overlay 安装。保留真实原生 SSH 身份核查和工具采集，不通过跳过命令或重分类时间降低额外开销。

固化包 SHA256：`288c8a5412e5e080bb4c71036dbe3009e4a6d7fd24dc5a1bb797de4af5d9e0b8`。
验证镜像：`127.0.0.1:5000/clawbox/collector-prewarmed@sha256:7cca043d91b55e1ef1db9aa9981a3252cb1e5a3558172523dbd1e2b6c872b560`。

三个试点任务模板已准备完成，原始任务工作区和依赖层保留。Coffea 的同任务双 VM 功能对照：逐 VM overlay 的首次 SSH 检查为 6.242 秒，固化模板为 0.388 秒；双方执行身份、eBPF 资源采样、checkpoint/restore、取消操作均通过，探针采集丢失均为零。独立 PennyLane SSH 启动对照也观察到约 6.35 秒到 0.49 秒的变化。这些是少量功能和启动对照，不是整套 1280 任务的性能验收。

PennyLane 原始依赖安装命令在新镜像与修复后的缓存上成功完成，pytest 和 PennyLane 均能导入。没有把只修复安装的探针当作完整源码修改、测试数量或整条 trace 回放的证明。

另外，`apt-get update && apt-get install -y python3-venv` 在旧实验、新模板和旧 overlay 对照中均记录到 42 次 argv 读取失败；命令执行成功，但这部分 clause 采集不可视为完整数据。这是保留的历史限制，不能报告为整套系统零采集丢失，也没有据此改动 BPF 或放宽采集有效性判断。

## 验证与发布边界

本轮相关 Linux 回归已通过，覆盖 Cube 生命周期、响应顺序、策略合并、回放分类、控制计时和监督清理；清理路径另外执行了目标机真实 cgroup 检查和进程退出测试。Windows 的一组完整 Worker 测试因缺少 `jsonschema_rs` 未运行成功，对应测试已在 Linux 通过。

尚未验证：合并压力扫描与固化模板组合后的密集负载开销、超过短窗口的重任务、历史 PennyLane 退出 137 的完整重现与根因。未依据这些短实验宣布所有失败路径已修完，也未承诺额外开销已经低于 10%。

后台流程已于 2026-12-25 21:19:34（北京时间）通过 `nohup` 启动，初始 PID 为 `3825603`，目录为 `/data/clawbox-prewarmed-20261225`。运行代码固定为 `a653dff`，清单核验 754 个文件无差异。执行顺序为：更新 502 个任务模板、重新准备 CPU/GPU 回放清单、重做模板共享证据、执行 128 并发能力检查，再运行原始 1280 任务到达序列的前 600 秒。当前启动记录表示模板准备已开始，不表示实验阶段或性能验收已完成。

模板准备使用 8 个并发 worker、每批 16 个任务、512 GiB 剩余磁盘空间下限。首批 16 个替换模板准备期间，根文件系统可用空间约从 3853.5 GiB 降至 3570 GiB；按此规模保留整套重复副本会超过现有空间。因此采用逐个替换：新模板 READY、镜像摘要和内核绑定匹配后，通过现有 Cube API 退役对应旧模板；API 检查活跃引用并清理底层资产，不直接删除后端文件。退役前保存原始任务、新旧模板完整回执，并实际读取校验新旧 registry manifest 的 SHA256；保留已发布的不可变镜像。另只移除本次构建且已确认推送、模板 READY 的本地镜像标签。

刷新和退役分别使用独立锁及状态文件，避免并发改写同一状态；准备过程可在失败原因解决后继续。各前置阶段失败即停止，不混用旧资格凭据。候选配置在独立目录生成，避免再增加一套长期并存的仓库配置。迁移期间旧回放清单保留已退役的模板 ID 用于审查，不能直接拿旧清单启动新实验；后续使用流程生成的新 baseline/workload。恢复旧部署需要从保留的镜像重新注册模板并重做绑定凭据，不能声称旧配置仍可直接回退。

重新准备回放清单调用现有 `prepare_serving_sim` 流程，核验原始 format-5 和 CPU replay 的 SHA256，并重新绑定替换后的模板及预测输入。三个试点的重新准备已通过：`trace_id`、GPU trace SHA256、模型调用数和记录时长与原清单相同。整个任务清单只允许模板、镜像及对应部署元数据变化；到达序列、命令、任务工作区和资源额度不变。

后台流程、输入核验和报告脚本位于上述目录的 `pipeline.sh`、`prepare-inputs.py`、`watch.py`、`finalize.py`，其 SHA256 保存在 `pipeline-scripts.sha256`。磁盘替换策略和脚本 SHA256 见 `retirement-policy.json`，逐模板退役回执见 `template-retirement/`，后台跟随日志见 `retirement-follow.log`。进度查看 `status.log` 与 `full/collector-update-state.json`；正式短实验 ID 为 `paper12-shared-prewarmed-20261225`。结束后写入 `short-comparison.json` 和 `goal-assessment.json`，与 `284efe2` 相同 600 秒前缀比较；无已知负载问题的子集排除 harmful 和 unverified 两类事件。结果不会自动宣告版本验收或提升正式配置。

主要证据：上述目录的 `source-verification.json`、`regression-tests.log`、`native-cleanup-tests.log`、`pilot-*-smoke.json`、`*-dependency-ssh.json`、`dependency-comparison.json`、`pilot-input-check/input-verification.json`、`launch-receipt.json`；上一轮目录的 `short-comparison.json`、`extra-breakdown.json`、`warmup-cache-audit.json`、`warmup-bridge-audit.json`、`owned-orphan-cleanup.json`。保留紧凑证据和必要原始日志。
