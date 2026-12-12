> 历史实验计划，已归档。当前 CPU-GPU 协同实验采用[五方法配置](scripts/prepare_gpu_method_comparison.py)，单向消融设置见[实验指南](docs/guide.md)。下文仅用于解读早期实验记录。

可以。正式实验改为“每个配置只跑一次”。这样能保留完整的因果对照和机制证据，但必须接受一个边界：**无法估计跨运行方差，也不能把 session bootstrap 包装成 run-level 置信区间**。论文中会明确这是相同输入、固定窗口下的单次匹配实验。

当前主线干净，最新筛选运行已有 10,027 次 Tool 完成，可直接用于正式实验前调参。CPU→GPU 信号目前除 terminal 外还不改变调度；ThunderAgent 的 Python→native 路径已经支持 planned/pinned worker，因此大概率无需重编 ARM Rust，只需在聚合路由入口接上动态预测。

## 九个正式实验点

| 点 | GPU 策略 | 协同机制 | 作用 |
|---|---|---|---|
| B0 | Native | 全关 | CPU/GPU 不协同基线 |
| B1 | Native | 仅现有 GPU→CPU | 衡量现有单向协同 |
| C0 | Continuum | 不接跨侧信号 | 原始 Continuum |
| C+ | Continuum | 完整双向协同 | 协同对 Continuum 的收益 |
| T0 | ThunderAgent | 不接跨侧信号 | 原始 ThunderAgent |
| T+ | ThunderAgent | 完整双向协同 | 协同对 ThunderAgent 的收益 |
| J-P | 我们的策略 | 仅预测 | 预测贡献 |
| J-E | 我们的策略 | 仅事件同步 | 事件同步贡献 |
| J-PE | 我们的策略 | 预测＋事件同步 | 最终联合机制 |

关键比较为：

- `B1 − B0`：现有 GPU→CPU 协同收益。
- `C+ − C0`、`T+ − T0`：已有 GPU 策略接入协同后的收益。
- `J-PE − B1`：新增 CPU→GPU 协同的收益。
- `J-PE − J-P/J-E`：预测与事件同步是否互补。
- `J-PE − max(C+, T+)`：我们的机制是否优于两种已有策略。

## 10 小时执行安排

### 0:00–0:30：冻结输入和 ThunderAgent 硬门

- 核对 Kunpeng、模板、TAP、16-engine `8A × 2`、simulator `ab16142d`。
- 冻结 workload、到达时间、LLM replay 时间和 900 秒测量窗口。
- 验证 ThunderAgent 的 planned-worker 路径确实经过 native classifier。
- 生成九份仅策略配置不同的实验配置和固定随机顺序。

当前入口可见于 [dynamo.py](C:/Users/29068/Desktop/ClawBox/serving_sim/routers/dynamo.py:180) 和 [lib.rs](C:/Users/29068/Desktop/ClawBox/serving_sim/routers/dynamo_shim_d66/src/lib.rs:907)。

### 0:30–1:50：最小实现

只实现论文机制需要的路径：

- 接入 `handoff.forecast`、Tool started/progress/finishing/finished、Runtime ready/restore ETA、terminal。
- 按 program revision 合并；每 session 最多约 2 Hz。
- Continuum：动态修正 KV pin TTL、释放时间和队列优先级。
- ThunderAgent：预测 overlay 产生 planned worker，原生 classifier 和 worker selector 保持不变。
- J-PE：联合考虑返回概率、预计返回时间、已有 KV、GPU 排队和错误 pin 成本。
- 增加 `sent/received/applied/stale`、route changed、pin/release、queue changed 等决策计数。

目前只记录非 terminal 信号的入口在 [joined.py](C:/Users/29068/Desktop/ClawBox/serving_sim/joined/joined.py:342)。

### 1:50–2:40：离线调参与留出验证

使用 12 月 6 日筛选运行的 10,027 个 Tool 事件：

- 按 session hash 固定拆分 calibration/holdout。
- 最多评估三组参数，不进行无边界搜索。
- 重点调 forecast confidence、pin horizon、容量上限和事件失效时间。
- 放弃历史上已经造成约 −2.61% 的全局 CPU utilization/continuation heuristic。
- 选择必须同时在 calibration 和 holdout 为正的参数。

### 2:40–3:10：测试与机制证明

不仅验证信号收到，还必须证明它实际造成：

- GPU 路由选择改变；
- Continuum TTL/pin 改变；
- ThunderAgent planned-worker 生效；
- terminal 能清除状态；
- stale/duplicate 信号不产生决策。

### 3:10–3:40：C16 real-VM qualification

一个 qualification 流程覆盖 Native、Continuum、ThunderAgent 和 J-PE。这不是论文实验点，不计作重复。要求：

- 三类策略都至少产生非零 applied/decision-changed 计数；
- 无 simulator lag、清理或 Runtime 恢复错误；
- 信号开销和控制面 CPU 可接受。

### 3:40–6:40：九个正式点各跑一次

- `9 × 900 秒 = 135 分钟`纯测量时间。
- 预留约 45 分钟启动、清理和策略切换。
- 对照/增强臂相邻，但组顺序和组内顺序预先随机并写入 receipt。
- 所有实验使用新 run ID，不能覆盖冻结结果。
- 每个点完成后立即生成中间指标，但**不依据正式结果修改参数**。

### 6:40–7:40：故障预算

仅允许重跑无效点，例如：

- 主机或上游故障；
- GPU 服务退出；
- 信号根本未送达；
- 固定窗口没有完整记录。

不能因为收益为负而重跑或修改参数。若九点均有效，这一小时直接转给分析。

### 7:40–9:20：统一分析

主指标：

- 固定 900 秒窗口内完成的逻辑 Agent turns/s。

辅助指标：

- Tools/s、模型响应/s；
- p50/p95/p99 turn latency；
- 失败、未完成和积压；
- KV 命中、重算 token、无效 pin-seconds；
- GPU 路由变化、队列 hold、负载不平衡；
- pre-restore 及时率、Runtime 恢复等待；
- 信号 sent/received/applied/stale；
- simulator lag 和控制面 CPU。

统计上报告：

- 精确差值和百分比；
- 相同 session/case 的配对结果；
- 60 秒时间块敏感性；
- matched-session bootstrap 区间，但明确标注其**不包含跨运行波动**。

### 9:20–10:00：论文产物

输出：

- 一张九臂主结果表；
- 一张核心吞吐/延迟图；
- 一张 prediction/event 消融图；
- Continuum、ThunderAgent、J-PE 的机制归因表；
- 配置、代码 revision、运行顺序、run ID 和原始证据索引；
- 有效性威胁说明。

## 调优停止标准

正式冻结前，J-PE 进入实验的最低条件：

- 离线 holdout 相对 B1 为正；
- C16 中确实改变调度决策；
- 没有明显增加 p95 或失败；
- 信号开销可忽略。

论文意义上的“明显正收益”预定义为：

- `J-PE` 比最佳 `C+/T+` 至少高 5%；
- p95 延迟和失败率不恶化；
- 收益方向在多数 60 秒活动窗口一致；
- scheduler decision counters 能解释收益来源。

这个计划可以在 10 小时内完成九个单次正式点，并保留对照、消融、机制计数和证据链；唯一明确放弃的是跨运行重复性估计。当前冻结基线和最近 Full1280 证据记录在 [manifest.json](C:/Users/29068/Desktop/ClawBox/configs/experiments/full1280/kunpeng/manifest.json:37)。
