# 最终保留版本

按用户 2026-12-03 的决定，暂停扩大端到端优化，以已验证的 R 版为基础。
随后按用户要求，将 R 版优化与 `snapshot-study` 合并到 main。
main 是后续使用的维护版本；下面的固定标签保留原始实测版本，便于复现。

- 两个仓库的固定标签：`e2e-final-20261203`（本地与 kunpeng）。
- ClawBox：`012cc1963694e28dc504e03ca20eea42bc72bed8`。
- ClawTune：`5fc6e1145ca35ebb40323e814abd22e5c891738b`。
- 配置：同步 KB、Python 客户端、HTTP 连接池关闭。
- 代码形成于北京时间 2026-12-02 21:28 左右，在 12 月 3 日 R 轮验证。

本地固定检出为 `.artifacts/e2e-final-20261203/source` 和
`.artifacts/e2e-final-20261203/clawtune`；kunpeng 对应目录为
`/home/weitianc/clawbox-e2e-final-20261203/{source,clawtune}`。
固定检出用于复现 R 版；日常开发使用两个仓库的 main。
ClawBox main 默认同步 KB，并将 ClawTune 安装/导出版本固定到上述提交。
快照研究选项保留且默认关闭；原生 checkpoint 行为仍是 `always`。
合并后的组合需要独立资格验证才能声称具有 R 轮的实测性能，
本次合并没有重建模板、部署新 shim 或重跑 Full1280。

封存清单：[manifest.json](.artifacts/e2e-final-20261203/manifest.json)。
主机清单及原样复制的输入在
`/home/weitianc/.config/clawbox/standards/e2e-final-20261203/`。
这些输入保留 R 轮的 32-engine 对照配置；项目 Full1280 默认仍为
16 engines，模拟器固定 ab16142d、原生计时。不得将 R 轮的实测收益
直接声称为 16-engine 的实测结果。

## 模板保留

2026-12-03 逐一只读核验通过：502 个任务模板，以及 Runtime、Tool
各一个，共 504 个。检查了 READY 状态、准确镜像引用、镜像仓库 manifest、
根文件系统主副本、缓存副本及内存快照文件。没有重建或追加 VM 实验。

- Runtime：`tpl-b0a7d998b338482a83717d55`。
- Tool：`tpl-97a81027d4c3412a8e11b8ae`。
- 完整清单：主机封存目录中的 `template-retention-verification.json`。
- 清理时保护该清单中的模板、镜像、存储路径，以及 manifest 中列出的
  `preserve_paths`。R 版任务环境来自 `clawbox-e2e-async-20261202` 目录，
  目录名中的 async 不代表最终版启用了异步 KB，不能据此删除。

## 已有结果

R 轮固定窗口 1365.388584 秒完成 75 个有效任务，另有 2 个重连失败。
完成样本额外开销占 E2E 的 22.29%–22.76%。与历史对照共同完成的
60 个任务相比，额外开销下降 12.5%–13.7%，E2E 下降 3.54%。
这属于顺序历史对照，不能归因全部差异，也不是所有指标均最优的证明。

依据：[R 轮结果](.artifacts/e2e-collector-sync-20261203/RESULTS.md)。
后续组合试验不作为最终版；优化 goal 已暂停，不再自动修复、重建或重跑。
