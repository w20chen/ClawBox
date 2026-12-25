# 2026-12-25 收敛版本与已结束实验复核

采用 `e45b44e` 的正确性修复作为基础，保留直接 I/O、快照冷热调度、恢复与迁移互斥、GC 合并和已销毁 VM 的物理内存结算。没有整体回退到 12 月 21–23 日的代码。此次仅移除销毁关键路径上的强制文件缓存回收，修复两个调度/验证遗漏，并统一实际部署配置。

## 本次改动

1. Cubelet 在确认 VM 进程已经退出后，不再同步调用可阻塞的 `memory.reclaim` 才公布 checkpoint 完成。仍等待 cgroup 为空并重置限制；残留文件页继续计入真实物理占用，原有压力回收仍可运行。没有把残留页虚算成空闲内存。
2. 每个计算 NUMA 留出两个 CPU，guest vCPU 使用 `0-77`、`80-157`。原生 VMM/I/O 线程保留原来的 NUMA 亲和性，可使用 `78-79`、`158-159`。总 guest CPU 池从 160 降到 156，降低 2.5%。这项配置在真实 VM 对照后才采用。
3. 按需 restore 被本地空闲内存下限阻塞时，也会唤醒后台回收并重新测量缺口；排在 Tool 后面的 restore 不再因只有 FIFO 标签而漏掉这个信号。维持 FIFO 和已有的有界绕行，不把 speculative prewarm 或全局压力当成本地缺口，不提前抵扣 victim 预计释放量。
4. `placement.arbitration_wait` 明确计为 Queue，并在关闭详细计时时继续保留。它此前是实际的信号量等待，却被遗漏在 Queue 区间之外。
5. 不训练 KB 的文件操作，如果 eBPF 采集完整、身份一致、无丢失、命令树有效，只因静态命令模型未匹配 shell helper，不再把整个任务判为失败。该观测仍然是 `eligible_for_kb=false`，没有放宽真实 collector 故障、丢失或 ID 错配的检查。

默认入口仍是 `configs/experiments/full1280/paper12/`，已切换到本轮实际使用的共享 SSD、`resume_policy=home`。peer SSD 代码和显式启用时的校准/验证约束保留，但不再作为默认部署。`tool_warm=30s`、amortized Runtime checkpoint、ETA prewarm、初始排队估计 4 秒、LOW/HIGH=448/480 GiB、100 GiB WARM、CPU/GPU 协同配置保持原值。4 秒是无匹配历史样本时的预测初值，不是人工等待或超时。

## 已结束的一小时实验

运行目录 `/data/clawbox-paper12-1h-20261225-0740`，代码 `e45b44e`。北京时间 15:46:06–16:46:06，结束清理验证通过。509 个任务完成、2 个明确失败、769 个在截止时未结束；汇总中的 771 个 failed 包含这 769 个截止任务，不是 771 个新 bug。外部 `ref` 任务按要求保留。

下表比较双方相同的前 3,600 秒。主机外部占用和实际任务构成不同，因此是观察比较，不是隔离了提交因果关系的 A/B。P95 使用排序下标 `floor((n-1)*0.95)`；仅计窗口内结束的操作。

| 操作 | 旧版 d48bcda：平均 / P95 / 最大，秒 | e45b44e：平均 / P95 / 最大，秒 |
|---|---:|---:|
| checkpoint | 5.153 / 17.773 / 49.435 | 2.857 / 13.108 / 27.436 |
| WARM checkpoint | 3.212 / 11.920 / 41.345 | 1.194 / 2.022 / 4.559 |
| COLD checkpoint | 5.295 / 17.929 / 49.435 | 3.270 / 14.342 / 27.436 |
| restore | 2.198 / 4.453 / 11.289 | 1.375 / 3.764 / 12.354 |
| 实际 demand 到来后的 restore admission wait | 1.509 / 8.720 / 41.205 | 0.215 / 0.877 / 18.167 |
| 含 speculative prewarm 的全部 restore wait | 2.408 / 13.227 / 59.275 | 1.994 / 11.207 / 85.940 |
| create | 1.224 / 5.525 / 13.488 | 0.752 / 2.088 / 12.541 |
| destroy | 17.130 / 74.588 / 90.774 | 1.280 / 2.491 / 4.946 |

checkpoint 样本数分别为 1,341 和 1,026；restore 为 1,339 和 1,026；实际 demand wait 均为 696。截止时另有一个原生 checkpoint 请求尚未结束，保留在原始审计 JSON 中。

checkpoint 与模型等待重叠率从 79.71% 到 83.52%；restore 从 40.78% 到 24.41%。这是区间重叠，不能直接当作因果延迟收益。restore 的较低重叠率和仍存在的按需等待慢样本，说明不能宣布隐藏已完美。

### 额外开销统计的重要更正

旧报告直接将“端到端时间减去 LLM、完整 Tool、Queue、VM 操作区间并集”当作额外开销，但 Queue 漏掉了放置仲裁信号量等待。原报告中的 16.80%→23.79%，不能直接用来证明额外开销恶化。

历史日志可以用 `session_placement_timing` 起点到 `session_placement` 时间减去其内部 `wait_seconds`，近似恢复这段遗漏。它也可能含入口锁等待和少量事件记录时间，不能冒充精确的新计时。以下仅是估算，新的直接 span 才是后续正式口径：

| 完成任务子集 | 旧版估算额外时间 / 占比 | e45b44e 估算额外时间 / 占比 |
|---|---:|---:|
| 各自全部完成任务，542 / 509 个 | 171.88 秒 / 9.89% | 120.97 秒 / 8.81% |
| 双方均完成且无已记录回放偏差的相同 164 个任务 | 145.07 秒 / 10.99% | 111.33 秒 / 12.17% |

配对任务的绝对额外时间下降，但占比并未下降：其平均端到端时间也从约 1,320 秒降到 915 秒。仍有 SSH warmup、Agent 内部间隙等开销，不能用修正统计来宣称这些成本消失。所有区间取并集，避免重复扣除隐藏部分。

### 两个明确失败及结果边界

* `canonical__operator-1000`：文件 helper 成功执行，却因 `unmatched_static_clause` 被非 KB 验证器误判。对原实验保留的精确 artifact 重放验证，旧验证器失败，新验证器通过，且该观测仍禁止训练 KB。
* `PennyLaneAI__pennylane-4441`：3 GiB guest 内执行 `python3 -m pytest tests -q -n 8 --tb=native --no-flaky-report`，运行约 1,013 秒后退出 137，命令 RSS 峰值约 2.65 GiB，collector socket 拒绝连接。存在很强的 guest 内存压力证据，但没有保留到足以确证该次 guest OOM kill 的内核记录。没有通过吞掉遥测错误或随意改变录制命令把它算成成功。

本轮有 252 个不同任务记录到有害回放偏差，遥测丢失总计 35,526，`online_learning_valid=false`。其中包含录制环境与现有 Python/依赖路径不一致。128 并发能力验证和内存见证测试不能证明这些语料问题已经修复；这轮结果不可当作完整合格的 Full1280 正式性能结果。

## 新候选的实测验证

同一主机、同一新 Cubelet、同一快照库，8 台 Tool VM，每台 768 MiB 随机内存见证数据，连续四代 COLD/WARM/WARM/COLD checkpoint。每次恢复重新计算 SHA256，并跨代修改内存。下表每行均有 32 次 checkpoint、32 次 restore，全部数据一致，清理后 `populated=0`。

| 条件 | checkpoint 平均 / P95 / 最大，秒 | restore 平均 / P95 / 最大，秒 |
|---|---:|---:|
| 预留 CPU，空载 | 0.957 / 2.099 / 2.821 | 0.246 / 0.319 / 0.321 |
| B1：预留 CPU，操作期间 CPU 压力 | 1.089 / 3.054 / 3.300 | 0.552 / 0.911 / 1.208 |
| A：原 CPU 池，相同压力 | 2.819 / 7.168 / 8.163 | 3.301 / 5.607 / 6.225 |
| B2：再次预留 CPU，相同压力 | 1.238 / 3.367 / 3.706 | 0.564 / 1.061 / 1.209 |

CPU 压力为 160 个本次创建并清理的进程，只在 checkpoint/restore 期间运行；全量 guest 哈希校验在释放该负载后进行。这验证的是 VM 操作在 CPU 竞争下的改善，不是端到端工作负载吞吐 A/B。持续压力覆盖 guest 全量校验的早期试验曾出现约 60 秒的校验超时；诊断中 guest 进程仍存活且可执行命令，存在明显 vCPU 运行队列等待。该失败证据保留，不能声称任意饱和外部负载下 guest 计算都无长尾。

没有采用“预留 0–1 号核”的早期方案：这两个 CPU 当时被其他任务持续占用，磁盘对照无改善。最终使用每个计算 NUMA 末尾两个 CPU。真实线程亲和性证据确认 vCPU 使用缩小后的 CPU 池，而 VMM/I/O 线程仍能使用预留 CPU。

相关 Python 调度、内存结算、快照、配置及 artifact 测试通过。Go 的原版回归反例失败、候选通过，cgroup race 测试和快照/GC/lineage 测试通过。原生补丁的全新准备、已有完整补丁集升级、重复执行均通过；构建 Go 源与全新准备的 508 个生产 Go 文件逐一一致。

128 并发资格验证于 10:44:12 UTC（北京时间 18:44:12）成功结束：128 个任务全部完成，0 个失败，256 台 VM 全部销毁，`cleanup_verified=true`。回执的 scope 是 `capability_smoke`；它验证平台能力和清理，不代表已重放完整 Full1280 轨迹。

## 部署与审查

远端证据和冻结输入：`/data/clawbox-stability-20261225`。运行目录独立于其他 session 的工作树。安装前确认没有存活 VM，旧 Cubelet 备份为 `/data/clawbox-backend-backups/cubelet-sCdjRRuW/cubelet`。

| 组件 | SHA256 |
|---|---|
| 新 Cubelet | `ca4a1f7e543a62d5666a649f77c5196cb00a998db35244c364d56bf36ebc46ec` |
| 保留的 VM Shim | `96323a239bf2b441dfc8c786f93329beae0bee7a187effff8518add2159b8164` |
| 保留的快照库 | `8e60ef0abb3f6038a619a81eb862777661ab240ca780425484ee66ec4ba91612` |

关键证据包括 `witness-summary.json`、各次 `vm.jsonl`、`scoped-pressure-witness-results.json`、`real-filesystem-artifact-validation.json`、Go/Python 测试日志、源码准备日志及资格验证回执。历史实验中的原始报告和 JSON 保留，新增的 `extra-gate-estimate.json` 单列估算修正，不覆盖原记录。
