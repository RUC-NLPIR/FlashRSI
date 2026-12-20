# AIDE²

[English](./aide2.md) · **简体中文** · [算法目录](./integrations/algorithms.md)

AIDE² 有两层搜索。**Target** 在每道题内依据公开反馈选出一个解。固定的 **Worker** 改写 Target 的搜索代码。私有评测只给提交的解打分，外层根据 dev 平均分决定下次从哪版代码继续改。

FlashRSI 的 `aide2` 根据[论文算法 1](https://arxiv.org/html/2609.26457v1#S2.SS1) 适配外层搜索。[离线示例](../examples/aide2_minimal.py) 展示两层机制。[MiniAgent + SWE-bench Verified 配置](../examples/quickstarts/aide2_swe_bench.yaml) 是开发模板，真实模型成本、运行隔离和修复效果仍需实测。

## 离线观察两层搜索

从对应版本的源码仓库获取示例。**wheel 包含算法，不包含示例脚本**。安装 FlashRSI 后，在仓库根目录运行以下命令。示例使用本地数据、脚本化 Worker 和临时目录，无需密钥、网络或 Docker。

```bash
python examples/aide2_minimal.py
```

每个解是一条作业排序规则。按顺序把作业交给负载较低的机器，平局时选第一台。效率等于总工时除以最大负载的两倍。公开作业为 `[1, 1, 2]`，按原序执行的 FIFO 得 2/3，按工时降序执行的 LPT 和逆序执行的 Reverse 均得 1。

Target 先评 FIFO，再评第一个变体。只有变体严格优于 FIFO，才探索另一个分支，否则提前提交。固定执行器会在第 4 次公开评测运行前拦截。Worker 只修改 `policy.txt` 中的变体顺序和同分规则。

| 版本 | 父版 | 尝试顺序 | 公开同分时 | 提交 | 私有分 | 外层决策 |
| --- | --- | --- | --- | --- | --- | --- |
| a0 | 初版 | LPT、Reverse | 取最早 | LPT | 6/7 | 基线 |
| a1 | a0 | LPT、Reverse | 取最后 | Reverse | 1 | 接纳 |
| a2 | a1 | Reverse、LPT | 取最后 | LPT | 6/7 | 保留 a1 |

输出 JSON 包含快照父子关系、公开搜索节点、负载、提交和成绩。预期为 **9 次公开评测、3 次私有评分、2 次编辑，最终选中 a1**。示例只调用 `evolve()`。[回归测试](../tests/test_aide2_minimal.py) 通过更换公开作业触发提前提交，再固定快照、仅更换私有作业。后一种操作会改变成绩，提交保持不变。重新运行外层搜索时，下一轮父版可能随之改变。两组作业都能在源码中看到，这项验证只检查有限规则解释器下的信息流。

## 外层如何选版

1. 在固定且非空的 dev 集上给初始版本评分。dev 题目 ID 必须唯一且与 test 不重叠。搜索不用 train。
2. 同一个独立编辑型 Worker 获得当前最优快照的独立编辑副本、汇总分，以及限长的提案、差异和决策历史。算法不给提示词加入私有标签、原始验证器日志或 test 数据。
3. 每轮从该父版提交一次改动。只有已声明的 `code` 组件可写。无变化、无效或越权的编辑消耗一次提案机会，不产生可比较分数。
4. 每个有效版本按重复次数跑完整 dev 集，对全部逐题成绩等权取平均。沿用当前最优版的已有分数。严格涨分才换父版，同分保留原版。
5. 搜索结束后只选版一次。runner 随后对选中版本执行一次封存 test，次数不受 dev 重复数影响。

确认属于解题限轮时，保留基准分和错误状态。可归因于候选改动行的崩溃使该版整体无成绩，已完成的重复也不单独参加比较。下一轮从原最优版继续。基线失败、Worker 失败、基础设施错误、限轮信号冲突或评分不完整都会中止搜索。实现见[选版逻辑](../flashrsi/algorithms/aide2/__init__.py)和[错误归因](../flashrsi/algorithms/aide2/_execution.py)。

| 算法字段 | 默认值 | 单位 |
| --- | ---: | --- |
| `max_steps` | 2 | Worker 改写次数 P，不含初版 |
| `num_rollouts` | 2 | 每版完整评估 dev 的次数 R，含初版 |
| `max_evidence_chars` | 16000 | 序列化提案历史的字符上限，优先保留最近记录 |

三个参数均为正整数。题内搜索由 Target 执行。仅凭算法注册无法保证某个组合会多次改解，或保证私有终评与公开反馈分离。

## 配置 MiniAgent 和 SWE-bench Verified

按[安装指南](./guide/installation.md)安装 `all` 依赖，并准备 Git、Docker CLI 和可连接的 Linux daemon。建议在 Linux 或 WSL 中使用 MiniAgent Worker 的 shell。宿主校验[固定版本的 SWE-bench 评测器](../flashrsi/integrations/_swe_grade.py)。实际使用前需考虑数据访问、镜像拉取和环境安装，Target 的模型端点必须能从任务环境访问。

在源码仓库根目录先检查未填写模板的落盘结果。此命令会创建实验目录，保存脱敏配置，不做启动检查。

```bash
flashrsi run --config examples/quickstarts/aide2_swe_bench.yaml --prepare-only
```

在模板同目录保存私有副本 `aide2_swe_bench.local.yaml`。分别填写 `agent.llm` 和 `algorithm.worker.llm` 下的 `model_name`、`api_key`、`base_url`。Target 的地址必填。保留 `algorithm.worker.type: agent` 和 `algorithm.worker.name: miniagent`。直接使用 CLI 时读取 YAML 和命令行覆盖值。另一个入口[实验启动器](./experiment-launcher.zh-CN.md)还支持 `FLASHRSI_AGENT_*` 与 `FLASHRSI_WORKER_*` 环境变量覆盖。

```bash
flashrsi run --config examples/quickstarts/aide2_swe_bench.local.yaml --check-only
```

该命令检查环境并初始化两个角色、基准和算法。如果没有本地数据源或缓存，可能下载固定版本的数据集。预检不执行任务，也不验证远端凭据、模型可用性或实际解题能力。**去掉 `--check-only` 会启动实验，可能产生费用。**

### 数据划分与执行预算

[Verified 适配器](../flashrsi/benchmarks/swe_bench/__init__.py)使用上游发布的单一 test 集合。模板按 seed 42 自定义分区，train 1 题、dev 2 题、test 1 题。seed 只控制数据划分。实验结果不能作为官方榜单分数。

设 T 为 dev 题数，选择阶段最多执行 `(P + 1) × T × R` 次 Target 任务。模板最多执行 **12 次 dev 任务**（3 版 × 2 题 × 2 次重复）、**2 次 Worker 编辑**和 **1 次最终 test 任务**。无效提案或提前失败可能减少调用。模型请求、公开测试命令和完成的私有终评需分别计数。

| 角色 | 模板上限 | 约束位置 |
| --- | --- | --- |
| Target | 60 轮、1,800 秒、主模型单次请求默认输出上限 4,096 token | MiniAgent 的计轮循环在可编辑代码内。SWE 宿主将执行阶段时限设为配置的超时值加清理宽限时间，后者默认 30 秒。 |
| Worker | 30 轮、600 秒、主模型单次请求默认输出上限 4,096 token | 本地 MiniAgent 适配器限制编辑进程的执行时间。 |
| SWE 验证器 | 每次评测 900 秒 | 宿主单独计时。环境准备和清理另有时限。 |

[MiniAgent 组件声明](../flashrsi/agents/miniagent/components.yaml)将 `runtime/**`、`middleware/**` 和 `sub_agents/**` 归为 `code`。其他已声明组件可读。Worker 在本机运行并能使用 shell，独立编辑目录无法限制其访问任意宿主文件。应使用可信 Worker，或在外部限制文件、凭据和工具权限。解题期间，[SWE 集成](../flashrsi/integrations/swe_bench.py)将模型流量限制在配置的端点来源。依赖隔离结论前应核对实际挂载、网络访问和日志。

## 如何审计一次运行

- 在 `trajectories/` 中按快照与重复编号核对每批 dev。对照 `snapshots/` 检查 Worker 的编辑父版、`decision` 记录、变更路径和唯一一次最终选版。从每题的 `resolved` 指标复算均分，确认 test 只在选版后出现。
- 至少找到一条完整的 Target 轨迹，依次出现改解、本地公开测试反馈、依据反馈再改解和最终 `SWEBenchPatch`。正常完成的解还应有单独的 `SWEBenchVerifier`。核对两者的题目、校验和、快照、镜像及最终 `resolved`。错误轨迹即便没有完成验证也可能记零分。检查私有用例和判定结果是否回流到解题过程或下一次编辑。
- 用 `config.yaml`、`result.json` 或 `error.json` 和 `end-summary.json` 核对参数、结果与用量。完整轨迹只供内部审计。评分记录中的 `cost_verified: false` 表示费用未经验证。缺失用量按未知处理。若要主张等成本，需对模型请求和解执行两类成本独立计量并强制限额。

## 比较结论的边界

论文主实验固定外层优化器。这里用固定的编辑型 Worker 承担 AIDE-human 的角色，以固定 dev 集替代原选择套件。MiniAgent 用 ReAct 和本地测试反馈解题，论文的初始 AIDE₀ 使用树搜索。模板采用开发用小预算，未复现论文的模型、成本控制、选择集成绩或将胜出者提升为外层优化器的实验。

建议对照未改写的 Target、[Meta-Harness](./meta-harness.zh-CN.md) 和 AIDE²。统一初始快照、题目 ID、镜像、各角色模型与请求参数、逐题限制和总资源上限。Meta-Harness 从初版导出编辑目录，可读取历史源码和完整轨迹。应列明可编辑范围、证据和重复次数的差异，报告独立运行数、dev 与 test 分数、分角色 token、评测次数、成本、失败和无成绩提案。若要单独归因于父版策略，需另做只变更该规则的对照。小规模 dev 涨分不能证明泛化。
