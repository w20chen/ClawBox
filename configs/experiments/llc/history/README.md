> 当前状态（2026-12-17）：保留 C0（默认）、原始 C2、原始 B 和 MPAM clawtune-predictive-v1。
> 其余 LLC/MPAM 变体均为 **deprecated**。以下结果及选择标签描述历史整理时点，
> 不代表当前选择；原始数据与 JSON 索引不改写。见[当前入口](../kunpeng/README.md)和[弃用记录](../DEPRECATED.md)。

# LLC 实验索引与保留决定

截至 2026-12-16，仅四个版本作为项目选项：**C0、原始 C2、原始 B、
24/28/8 路等优先级 MPAM**。使用 [四策略入口](../kunpeng/README.md)。
“保留”表示对照或机制研究价值，不表示已经证明收益。没有候选达到可重复的
吞吐和工具耗时共同改善；不选择较低的 C0 或较短窗口制造正收益。

## 已选版本与结果

| 版本 | 冻结策略来源 | 对照与结果 | 保留用途 |
| --- | --- | --- | --- |
| C0 | 第 40 轮 | 1800 s：43,492 全调用、38,939 成功调用；24.1622 / 21.6328 次/s | 主对照 |
| C2 | 第 26 轮 | 对 C021/C028 总吞吐 −2.75%/−1.16%；配对 exec 均值 −17.98%/−14.75% | 实际运行时长触发的历史对照 |
| B | 第 24 轮 | 对 C021/C028 总吞吐 −1.66%/−0.05%；配对 exec 均值 −2.29%/+2.11% | ToolKB 预测触发的历史对照 |
| MPAM | 第 41 轮 | 对 C040 总吞吐 −0.66%、成功吞吐 −0.71%；8,155 对干净成功 exec 均值 +6.73% | 独立缓存分配机制对照，未验证收益 |

C2/B 的新配置统一启用与 C0/MPAM 相同的 host scheduler 观测，其他非放置设置
也统一到第 40 轮。原放置参数逐项保持；新配置并不是原运行的字节级复现，不能
直接继承原资格验证或声称这四份新配置已经一起跑过。历史 B/C2 不与 C040 拼成
一个新四组性能实验。[selected-inputs](selected-inputs/) 保存原始配置快照。

## 如何阅读数据

部分历史筛选实验的运行日志已压缩到对应的 `attempts/<attempt>/<arm>/screening-details.tar.zst`。
冻结配置、状态、事件、Tool 记录和 KB 仍可直接读取。需要查看压缩的日志时，先在该目录执行
`sha256sum -c screening-details.tar.zst.sha256`，再按同目录的 `ARCHIVE.txt` 解包。

本目录 JSON 索引包含研究目录的 32 个 Full1280 运行记录，不含 qualification：
28 个完整观测窗口（11×900 s、15×1800 s、2×7200 s），2 个容量交叉实验，
2 个未完成窗口。其中 C0 共 6 轮。全体窗口都不等于 1280 会话成功跑完。

- 吞吐分母是指定窗口秒数，计数含 exec 与 filesystem；成功专指 exit code 0，
  非零退出不自动意味着异常。
- 时延只比较相同调用身份、双方完成且成功、双方会话无已知失败/有害回放差异
  的 exec。各行配对集合不同，未完成调用不在均值中。
- `failed` 可能来自窗口截止后未完成 future，也可能包含真实故障；查看
  `window_status`、`finalization`、原始日志和配对排除，不能仅凭终态判定性能。
- 原始吞吐不隐藏回放差异；干净配对另行排除。轮内 bootstrap 不覆盖轮间噪声。
- 两个 C0（30/34）的总吞吐相差 6.28%；不能只用 C034 宣称 MPAM 达到 5%～10%。
- 12 月 7 日原 B 的共同非失败会话吞吐 +4.39% 仍是历史证据；它有依赖安装
  最多 8 并发，不能外推到本次不限制安装并发的配置。它不计入本目录 32 轮。

原始数据未移动、覆盖或删除。JSON 给出远端目录、原始 experiment/state/summary
哈希、策略参数、已保存窗口指标及来源。原始配置/运行是权威证据；本索引只是标签。
32 轮目录位于 `/data/clawbox-mpam-20261214-01/results/`。

## 其余版本的处理

| 版本 | 决定与依据 |
| --- | --- |
| B75 / B87.5 | 归档。结果随 C0 对照翻转；放宽门槛未改善结果。 |
| B 跨 LLC / 42 | 归档。成功吞吐 −4.82%，配对成功 exec 均值 −17.52%；未达到共同改善。 |
| MPAM-H70 / 25 | 归档。仅约 1.61% exec 准入实际分类，没有充分覆盖。 |
| MPAM-T12 / 27 | 保留负结果及 PMU 数据。对新 C0 吞吐 −2.69%；IPC +4.24%、MPKI −3.18% 未转化为系统收益。 |
| MPAM-P1 / 29 | 归档原 preset。对新 C0 吞吐 −1.52%、exec 均值 −8.51%。 |
| MPAM24 priority3 / 32 | 未完成窗口，约 1709.93 s 清理故障中断，不进入完整窗口排名。 |
| 早期背景限制、工具分类和 B+MPAM | 归档。未发现稳定双指标优势；早期 B 使用单线程组，不能混作原版 SMT B。 |
| B+MPAM 两小时 / 16 | 保留对照数据。对 B 总吞吐 −0.38%、成功吞吐 −0.02%、exec 均值 −6.19%。 |
| 4/28 路交叉 / 13、14 | 保留机制数据。821 对稳定指令量样本中压缩到 4 路的归一化 cycles +9.14%；不是独立吞吐策略。 |
| 延迟分组 / 17 | 取消且无完整窗口，不能作为通过验收的结果。 |

## 逐运行标签

“保留策略来源”指参数来源；“同策略前次评估”不自动等价于当前观测配置。
表中吞吐仅为该轮固定窗口总调用数/秒，不能跨不同窗口或实现直接排名。

| 运行 ID | 版本 | 保留类别 | 窗口 | 全调用/s |
| --- | --- | --- | --- | ---: |
| `full1280-mpam-age-whole-20261215-17` | B-plus-MPAM-age | 未完成 | 未完成 / incomplete | — |
| `full1280-mpam-b-smt-w1800-20261215-24` | B-original | 保留策略来源 | 1800 s | 23.4122 |
| `full1280-mpam-b-w900-20261215-07` | B-single-thread-early | 归档变体 | 900 s | 27.6644 |
| `full1280-mpam-b-whole-20261215-15` | B-two-hour | 历史对照 | 7200 s | 10.9215 |
| `full1280-mpam-bapt-w900-20261215-11` | B-plus-MPAM-apt-only | 归档变体 | 900 s | 26.5111 |
| `full1280-mpam-bclasses-w900-20261215-09` | B-plus-MPAM-three-classes | 归档变体 | 900 s | 22.3589 |
| `full1280-mpam-bclasses5s-w900-20261215-10` | B-plus-MPAM-three-classes-low-frequency | 归档变体 | 900 s | 26.2378 |
| `full1280-mpam-bfree-w1800-20261216-31` | B75 | 归档变体 | 1800 s | 23.6483 |
| `full1280-mpam-bheadroom-w1800-20261216-35` | B87.5 | 归档变体 | 1800 s | 23.5739 |
| `full1280-mpam-bref-w900-20261215-12` | B-single-thread-early-repeat | 归档变体 | 900 s | 26.0222 |
| `full1280-mpam-bspill42-w1800-20261216-42` | B75-cross-LLC | 归档变体 | 1800 s | 23.0256 |
| `full1280-mpam-c0-w1800-20261215-28` | C0 | C0 对照 | 1800 s | 23.4244 |
| `full1280-mpam-c0-w1800-20261216-30` | C0 | C0 对照 | 1800 s | 24.8483 |
| `full1280-mpam-c0-w1800-20261216-34` | C0 | C0 对照 | 1800 s | 23.2872 |
| `full1280-mpam-c0-w900-20261214-04` | C0-early | C0 对照 | 900 s | 27.3033 |
| `full1280-mpam-c0-whole-20261215-21` | C0 | C0 对照 | 1800 s | 23.8067 |
| `full1280-mpam-c0sched39-w1800-20261216-40` | C0-with-scheduler-observation | 保留策略来源 | 1800 s | 24.1622 |
| `full1280-mpam-c2-w1800-20261215-26` | C2-original | 保留策略来源 | 1800 s | 23.1517 |
| `full1280-mpam-c2-w900-20261214-04` | C2-early | 历史对照 | 900 s | 26.3911 |
| `full1280-mpam-classes-w900-20261215-08` | MPAM-tool-classes | 归档变体 | 900 s | 27.2178 |
| `full1280-mpam-curve-w900-20261215-13` | MPAM-capacity-crossover | 机制实验 | 900 s / profile_only | — |
| `full1280-mpam-history-w1800-20261215-25` | MPAM-H70 | 归档变体 | 1800 s | 23.4822 |
| `full1280-mpam-mpam-w900-20261214-03` | MPAM-background14 | 归档变体 | 900 s | 25.2778 |
| `full1280-mpam-mpam-w900-20261215-05` | MPAM-background14-repeat | 归档变体 | 900 s | 26.7644 |
| `full1280-mpam-mpam21-w900-20261215-06` | MPAM-background21 | 归档变体 | 900 s | 26.4278 |
| `full1280-mpam-mpam24-w1800-20261216-32` | MPAM24-priority3 | 未完成 | 1800 s / incomplete | — |
| `full1280-mpam-mpam24equal-w1800-20261216-33` | MPAM24-equal-priority | 同策略前次评估 | 1800 s | 24.8400 |
| `full1280-mpam-mpamsched39-w1800-20261216-41` | MPAM24-equal-priority-with-scheduler-observation | 保留策略来源 | 1800 s | 24.0022 |
| `full1280-mpam-prio-whole-20261215-16` | B-plus-MPAM-two-hour | 归档变体 | 7200 s | 10.8796 |
| `full1280-mpam-priority-w1800-20261215-29` | MPAM-P1 | 归档变体 | 1800 s | 23.0678 |
| `full1280-mpam-reverse-w900-20261215-14` | MPAM-capacity-crossover-reverse | 机制实验 | 900 s / profile_only | — |
| `full1280-mpam-tier-w1800-20261215-27` | MPAM-T12 | 归档变体 | 1800 s | 22.7933 |

## 详细分析来源

- [早期 900 s 筛选](../../../../.artifacts/mpam-20261214-01/study12/RESULTS.md)
- [原始四组对照](../../../../.artifacts/mpam-20261214-01/points1800-results/RESULTS.md)
- [B 与 MPAM 微调](../../../../.artifacts/mpam-20261214-01/refinement-report-utf8-20261216-35/RESULTS-REFINEMENT-UTF8-20261216.md)
- [C0/MPAM 最新机制对照](../../../../.artifacts/mpam-20261214-01/scheduler-final-20261216-41/RESULTS.md)
- [跨 LLC B 最终结果](../../../../.artifacts/mpam-20261214-01/spillover-final42-evidence/RESULTS.md)
- [推进链条分析](../../../../.artifacts/mpam-20261214-01/spillover-progress42-evidence/DIAGNOSIS.md)

这些 `.artifacts` 链接是本地证据工作区；新 checkout 未携带它们时，使用 JSON 的
远端目录及证据来源定位。旧报告中的“后续正在运行”是写作时状态，不代表当前
还有任务。最近所有已索引运行均已终结。后续重新运行必须重新资格验证。
