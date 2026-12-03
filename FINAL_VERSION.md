# 当前默认版本

日常开发和实验使用两个仓库的 **main**。ClawBox 固定使用 ClawTune
`5fc6e1145ca35ebb40323e814abd22e5c891738b`，保留已测额外开销最低的
R 版采集器方案及原有任务模板。`e2e-targeted-20261203` 尚未证明
Full1280 整体收益，已放弃，不合并，也不继续重建或运行其候选实验。

正式配置作为项目资产放在
[`configs/experiments/full1280/kunpeng/`](configs/experiments/full1280/kunpeng/README.md)：
[baseline.yaml](configs/experiments/full1280/kunpeng/baseline.yaml)、
[workload.yaml](configs/experiments/full1280/kunpeng/workload.yaml) 和
[选择清单](configs/experiments/full1280/kunpeng/manifest.json)。
CLI 使用显式传入的配置，不会替换旧实验输入。

| 项目 | 默认设置 |
|---|---|
| GPU | `8A` × `cluster_count: 2`，共 16 engines；资格验证也使用 2 clusters |
| 模拟器 | `ab16142d9835052d5966f3c19679ce6d22789004`；`tpot_ms: null`、`decode_time_scale: null` |
| KB 更新 | `kb_observation_mode: sync`，异步关闭 |
| SSH | Python preload、60 秒认证连接复用；不采用原生客户端和 HTTP 连接池候选 |
| 快照准备 | `restore.prewarm: off`、`restore.timing: null`、`restore.promotion: off` |
| 快照决策 | `idle_reclaim.cost_aware: false`、`runtime_checkpoint: always`、`order: lru` |
| 页面研究机制 | `snapshot_page_management: null`、`idle_page_reclaim: null` |
| 其他研究控制 | `idle_cpu_weight: null`；页面 profiling、checkpoint gate、branching 均关闭 |

原有 GPU 感知回收、增量 CoW、分层存储、资源采集和预测集成继续保留。
本次整理只迁移配置及更新文档，不改变运行代码、工作负载或到达时间。

## 性能依据与模板

原始实测标签为两仓库的 `e2e-final-20261203`：ClawBox `012cc19`，
ClawTune `5fc6e11`。main 已整合该方案与快照研究代码，后者的新增控制默认关闭。
R 轮在 32 engines、1365.388584 秒固定窗口中完成 75 个有效任务，
完成样本额外开销占 E2E 的 **22.29%–22.76%**。它是此前候选中选定的
最低额外开销方案，不是所有配置下全局最优的证明。

**16 engines 是用户选择的日常默认；上述 32-engine 结果不是 16-engine
实测结果。** main 与 16-engine 的组合仍需在正式运行前资格验证。
本次整理不启动实验，不产生新的性能证明。

- Runtime 模板：`tpl-b0a7d998b338482a83717d55`。
- 通用 Tool 模板：`tpl-97a81027d4c3412a8e11b8ae`。
- 502 个任务模板及存储清单：
  `/home/weitianc/.config/clawbox/standards/e2e-final-20261203/template-retention-verification.json`。
- 主机冻结的默认输入：
  `/home/weitianc/.config/clawbox/standards/full1280-main16-20261203/`。
- 原始 R 轮结果：`/data/clawbox-e2e-collector-sync-20261203/`。

保留这些模板、冻结记录，以及配置引用的 workload、GPU bundle、KB 和存储。
其中 `/data/clawbox-e2e-async-20261202/` 包含最终选用的任务环境，
目录名中的 async 不代表当前启用异步 KB，不能据此删除。

## 仓库边界

`.artifacts/` 只保存本地实验产物，不再进入当前 Git 文件树。
正式配置归入 `configs/`，使用说明归入 `docs/`；测量结果、校验回执、
临时分析脚本及主机审计记录保留在本地或实验主机。旧 Git 历史不重写。
放弃的候选以本地 `archive/e2e-targeted-20261203-not-adopted` 标签保留，
远端候选分支删除；不将未验证的候选代码并入 main。
