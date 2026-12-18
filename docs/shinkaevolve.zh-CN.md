# ShinkaEvolve

[English](./shinkaevolve.md) · **简体中文**

[算法总览](./integrations/algorithms.md) · [示例配置](../examples/quickstarts/shinkaevolve.yaml)

ShinkaEvolve 在岛屿子种群中进化 harness 版本。bandit 选择 Worker 采用的编辑算子，词汇新颖性门禁在任何评估之前拒绝近重复提案，岛屿之间周期性交换成员。每个已评估候选进入其岛屿和一个有界档案；最终在全部已评估版本（含初始版本）中按保存的 train 分数选优，不使用 dev。

## 使用条件

train 必须非空，且 `task_id` 唯一。每次评估返回的逐题主指标必须在 `[0, 1]`，算法会在收到结果时检查。本算法不要求 dev。train 同时用于搜索证据和最终选优，其分数不是独立的泛化证据。Runner 在搜索结束后对选中的 Snapshot 进行一次 test 评估。

Worker 必须是文件编辑 Agent（`algorithm.worker.type: agent`），模型与连接独立配置。`evolve_scope = {"*"}` 允许编辑 Target 声明的全部组件。修改运行时代码要求 Target 暴露这些代码，不会因此开放闭源 harness 内部实现。详见 [Harness 接入](./integrations/harnesses.md)。

## 运行小示例

按[安装指南](./guide/installation.md)准备环境，在 [examples/quickstart.yaml](../examples/quickstart.yaml) 中配置 Target 和 Worker 的连接，再从仓库根目录运行：

```bash
flashrsi run --config examples/quickstart.yaml \
  --algorithm shinkaevolve \
  --algorithm.worker.type agent \
  --algorithm.worker.name miniagent \
  --algorithm.worker.max_turns 30 \
  --algorithm.max_steps 1 \
  --algorithm.num_islands 1 \
  --algorithm.migration_interval 0 \
  --algorithm.eval_samples 1
```

这会请求一次编辑尝试，单岛屿、不迁移。追加 `--check-only` 可检查初始化，不调用模型，也不验证远端认证。专用 [ShinkaEvolve 配置](../examples/quickstarts/shinkaevolve.yaml)启用双岛屿与周期迁移。迁移要求 `max_steps > migration_interval`，即运行内须出现该间隔的正整数倍尝试。覆盖方式见[配置与 CLI](./guide/configuration.md)。

## 搜索与选择

1. 在完整 train 上评估初始版本 `eval_samples` 次，保存总均分和逐题均分。每个岛屿都以这同一个初始程序（第 0 代）作为种子。初始版本始终是可选父版本，也是最终选择的回退版本。
2. 在尝试序号为 `migration_interval` 的正整数倍时，岛屿先交换成员。规模大于 1 的岛屿计划 `max(1, int(size * migration_rate))` 个迁移者，并不超过合格数量。第 0 代种子永不迁移；开启 `island_elitism` 时，该岛屿已评估的最佳成员留在本岛。所有迁移先统一计划再执行，同一成员每轮至多迁移一次，目标岛屿在其他岛屿中均匀随机选取。`migration_interval: 0` 关闭迁移。
3. 均匀随机选一个岛屿，再按 `parent_sampling` 从中选一个父版本：
   - `weighted`（默认）：设适应度中位数为 `m`，尺度为 `max(median(|F - m|), 1e-6)`，权重为 `sigmoid(lambda * (F - m) / scale) / (1 + offspring_count)`。奖励高适应度，惩罚被过度使用的父版本。
   - `power_law`：按分数从高到低排名（同分保留较早者），按 `rank ** (-exploitation_alpha)` 比例抽样；`0` 即均匀。
   - `uniform`：每个成员等概率。
   - `best`：最高分；同分保留较早成员。
4. bandit 在 `diff`、`full`、`cross` 中选择编辑算子。只有父版本存在灵感时 `cross` 才可用：灵感为同岛排除父版本后的前 `num_top_k_inspirations` 个最佳成员，加上 `num_archive_inspirations` 个随机成员，不重复。第一个灵感作为重组 donor。
5. Worker 获得父版本 checkout、其轨迹、灵感行、档案、元草稿本和组件规则。`cross` 时，工作目录内提供一个临时只读 donor checkout，提交前移除。回复中的 `<DESIGN>` 说明会被保存。
6. 清理运行时产物并提交。空编辑、非法资源变化、与任意已评估版本重复的文件状态都会被拒绝，不评估。每次尝试（包括被拒编辑）都消耗一次 `max_steps` 预算，并为所选 bandit 臂记一次信用。
7. 对提案做岛屿新颖性筛查（见下节）。被拒提案不评估，但仍消耗该次尝试，并以零奖励为 bandit 记账。
8. 通过的候选在完整 train 上评估 `eval_samples` 次，加入其岛屿（代数 = 父版本 + 1）和档案，父版本的子代计数加一。bandit 奖励为 `exp(max(score - max(parent_score, seed_score), 0)) - 1`，回退得零而非负信用。
9. 若 `scratchpad_every` 为正，每这么多个已评估步数，Worker 将档案总结为元草稿本，供后续编辑提示逐字读取。`0` 关闭。
10. 在全部已评估成员（含种子）中选择保存的 train 最高分；完全同分保留较早成员。旧分数不会刷新。Target 活动版本只在这一次最终提升时切换。

## Bandit 选择

bandit 是编辑算子上的 UCB1。未尝试过的臂优先（均匀）尝试。所有可用臂都尝试过后，每个臂的得分为

```text
normalized_mean = mean_reward / max_reward_seen   （尚无奖励时用原始均值）
score = normalized_mean + bandit_c * sqrt(2 * ln(max(t, 2)) / n_arm)
```

其中 `t` 为总拉动次数。选择是对得分的 epsilon-greedy：以 `bandit_epsilon` 的概率在非最高分臂中均匀选取，否则在最高分臂中均匀选取。奖励按已观测最大奖励归一化，尺度随 benchmark 自适应。

## 新颖性门禁

FlashRSI 不附带 embedding 模型，因此新颖性是词汇层面的。提案文本取相对父版本发生变化的文件内容；每个岛屿成员提供这些相同路径上的内容。相似度为自归一化 BM25Plus（取 `delta = 0`，其 idf 恒正）：

```text
sim(member) = BM25Plus(query = 提案词元, doc = 成员词元)
              / BM25Plus(query = 提案词元, doc = 提案词元)
max_sim = 岛屿成员上的最大值，截断到 [0, 1]
```

词元流完全相同得 `1.0`，完全不相交得 `0`。当 `max_sim > novelty_threshold` 时拒绝，因此阈值处的平局被接受。开启 `novelty_judge: true` 时，高相似度提案还会连同最相似成员一起交给 Worker（`worker.ask`）裁决；以 `NOVEL` 开头的回复可推翻拒绝。拒绝发生在任何 benchmark 评估之前。与上游步内重试循环不同，每个被拒提案消耗一次尝试；拒绝采样在尝试之间实现。

## 参数与成本

实现默认值放在 `algorithm` 下。

| 字段 | 默认值 | 含义 |
| --- | --- | --- |
| `max_steps` | `10` | 编辑尝试数；整数，至少 1。被拒编辑与新颖性拒绝均计数。 |
| `num_islands` | `2` | 岛屿子种群数；整数，至少 1。全部以初始版本为种子。 |
| `archive_size` | `40` | 有界档案容量；整数，至少 1。满档案只把最差席位让给严格更优者。 |
| `parent_sampling` | `weighted` | `weighted`、`power_law`、`uniform`、`best` 之一。 |
| `parent_selection_lambda` | `10.0` | weighted 采样 sigmoid 锐度；数值，大于 0。 |
| `exploitation_alpha` | `1.0` | 幂律排名指数；数值，至少 0。`0` 即均匀。 |
| `num_top_k_inspirations` | `1` | 作为灵感展示的最佳岛屿成员数；整数，至少 0。 |
| `num_archive_inspirations` | `1` | 作为灵感展示的随机岛屿成员数；整数，至少 0。 |
| `migration_interval` | `10` | 每多少次尝试迁移一次；整数，至少 0。`0` 关闭迁移。 |
| `migration_rate` | `0.1` | 岛屿计划迁移的比例；数值，范围 `[0, 1]`。 |
| `island_elitism` | `true` | 保护各岛屿最佳已评估成员不被迁移。 |
| `novelty_threshold` | `0.95` | 词汇相似度超过此值即拒绝；数值，至少 0。大于等于 1 时接受所有平局。 |
| `novelty_judge` | `false` | 允许 Worker 推翻高相似度拒绝。 |
| `bandit_epsilon` | `0.2` | epsilon-greedy 探索概率；数值，范围 `[0, 1]`。 |
| `bandit_c` | `1.0` | UCB1 置信系数；数值，至少 0。 |
| `eval_samples` | `1` | 每个版本的重复评估次数（avg@k）；整数，至少 1。 |
| `scratchpad_every` | `0` | 每多少个已评估步数总结一次档案；整数，至少 0。`0` 关闭。 |
| `seed` | `42` | 岛屿、父版本、灵感、迁移与 bandit 采样的整数随机种子，不控制模型采样。 |
| `max_evidence_chars` | `24000` | 每个序列化证据块的字符上限；整数，至少 1。 |

设 train 有 N 题，k = `eval_samples`：

| 阶段 | Target 任务执行数 |
| --- | --- |
| 初始版本 | `N * k` |
| 每个已评估候选 | `N * k` |
| 被拒编辑 / 新颖性拒绝 | `0` |

每次尝试调用一次 `worker.edit`。开启 `novelty_judge` 时，每个高相似度提案额外调用一次 `worker.ask`。开启 `scratchpad_every` 时，每这么多个已评估步数额外调用一次 `worker.ask`。以上不含最终 test、原生模型/工具轮次和后端重试；统计的是任务执行数，不是 API 请求数。Worker 失败和评估异常向外传播，没有算法级修复循环。

## 查看实验记录

`kind: evaluate` 记录每个已评估候选，含 `per_task`、`score`、`samples`、`island`、`generation`、`operator`、`parent_id`、`donor_id` 和 `max_similarity`。`kind: decline` 记录未评估的非法或重复编辑；`kind: novelty_reject` 记录被门禁拒绝的提案及其 `max_similarity`。`migration` 记录列出每次迁移的来源与目标岛屿。`scratchpad` 记录保存每次总结。

唯一的最终 `promote` 记录保存选中 Snapshot id、档案、岛屿成员、bandit 各臂拉动次数与平均奖励、草稿本和被拒设计。档案分数是保存的测量值，选优时不会重新测量。

## 来源与适配

[实现](../flashrsi/algorithms/shinkaevolve/__init__.py)固定引用 [SakanaAI/ShinkaEvolve](https://github.com/SakanaAI/ShinkaEvolve/tree/ac57460c52b1a8311c818b87c7ab41d9e5b62d31) revision `ac57460c52b1a8311c818b87c7ab41d9e5b62d31`（Apache-2.0），主要参考 `database/parents.py`、`database/islands.py`、`database/inspirations.py`、`core/novelty_judge.py` 和 `llm/prioritization.py`。论文：[arXiv 2509.19349](https://arxiv.org/abs/2509.19349)。这是机制移植，不是上游完整实验流程的复现。

- 用 FlashRSI Snapshot/Worker/Benchmark 接口替代 SQLite 程序库、embedding 服务和 campaign 驱动，不支持跨进程续跑。
- 每次实验只运行一个 Worker 模型，因此 bandit 选择编辑算子（`diff`/`full`/`cross`），而不是 LLM 采样器集合。上游固定 patch 类型概率（0.6/0.3/0.1）由 bandit 选择替代；没有 donor 灵感时 `cross` 被过滤。
- 新颖性是对被编辑文件的自归一化 BM25Plus 词汇相似度，而非对整个程序的 embedding 余弦相似度。整目录比较会被固定 harness 脚手架主导。词汇相似不等于语义相似；可选 LLM 裁决是唯一的语义检查，且属于提示约束，不是独立验证器。
- 拒绝采样在尝试之间进行（每次拒绝消耗一步并以零奖励为 bandit 记账），不是上游的步内有界重试循环。
- bandit 在线性空间保留论文的非对称指数奖励与自适应归一化。上游论文之后的新增——成本感知选择、可靠性加权、衰减、对数空间累积和失败记忆——均未移植。
- 灵感简化为同岛 top-K 加随机成员；上游 elite 比例与全局回退选择未移植。
- `migration_rate` 默认取论文的 0.1，而非参考代码的 0.0。迁移移动成员（与上游一致），保护第 0 代种子；开启 elitism 时保护各岛最佳已评估成员。
- 元草稿本可选且默认关闭；上游每 T 代刷新。
- 未实现教师模型、独立反作弊验证器、held-out 准入门禁或集群调度。最终选优只使用保存的 train 分数；runner 在提升后的一次 test 评估是 held-out 测量。