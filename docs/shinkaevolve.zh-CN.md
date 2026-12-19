# ShinkaEvolve

[English](./shinkaevolve.md) · **简体中文**

[算法总览](./integrations/algorithms.md) · [示例配置](../examples/quickstarts/shinkaevolve.yaml)

ShinkaEvolve 在岛屿子种群中进化 harness 版本。编辑算子默认采用论文的 AIME 固定概率（`operator_sampling: bandit` 可选启用 UCB1 算子 bandit），余弦新颖性门禁在任何评估之前拒绝近重复提案，岛屿之间周期性交换成员。每个已评估候选进入其岛屿和一个有界档案；父版本与灵感均取自该岛屿的档案成员。最终在全部已评估版本（含初始版本）中按保存的 train 分数选优，不使用 dev。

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

1. 在完整 train 上评估初始版本 `eval_samples` 次，保存总均分和逐题均分。与上游一致，每个岛屿各获得该初始程序（第 0 代）的一份独立副本作为种子；每份副本携带所在岛屿的元数据并进入档案。初始版本是最终选择的回退版本。
2. 在尝试序号为 `migration_interval` 的正整数倍时，岛屿先交换成员。规模大于 1 的岛屿计划 `max(1, int(size * migration_rate))` 个迁移者，并不超过合格数量。第 0 代种子永不迁移；开启 `island_elitism` 时，该岛屿已评估的最佳成员留在本岛。所有迁移先统一计划再执行，同一成员每轮至多迁移一次，目标岛屿在其他岛屿中均匀随机选取。`migration_interval: 0` 关闭迁移。
3. 均匀随机选一个岛屿，再按 `parent_sampling` 从中选一个父版本。与上游一致，抽样池是该岛屿中位于档案内的成员；若该岛没有任何档案成员，则回退到整个岛屿种群。被逐出档案的成员不再可能成为父版本。
   - `weighted`（默认）：设适应度中位数为 `m`，尺度为 `max(median(|F - m|), 1e-6)`，权重为 `sigmoid(lambda * (F - m) / scale) / (1 + offspring_count)`。奖励高适应度，惩罚被过度使用的父版本。
   - `power_law`：按分数从高到低排名（同分保留较早者），按 `rank ** (-exploitation_alpha)` 比例抽样；`0` 即均匀。
   - `uniform`：每个成员等概率。
   - `best`：最高分；同分保留较早成员。
4. 在 `diff`、`full`、`cross` 中选择编辑算子。默认（`operator_sampling: fixed`）采用论文附录 B.2（AIME）的概率 0.6/0.3/0.1，并在可用算子上重新归一化；`operator_sampling: bandit` 可选启用 UCB1 算子 bandit（见下节）。只有父版本存在灵感时 `cross` 才可用。灵感与上游开启岛屿隔离时一致，仅限本岛：全局最佳成员若位于父版本所在岛屿则入选，然后是岛屿档案的 `int(num_archive_inspirations * elite_selection_ratio)` 个 elite，再随机补齐至 `num_archive_inspirations` 个，另加剩余岛屿档案成员中最佳的 `num_top_k_inspirations` 个——排除父版本、不重复，按从差到好排序，使最强示例落在提示末尾。重组 donor 在灵感中均匀随机选取。
5. Worker 获得父版本 checkout、其轨迹、灵感行、本岛档案视图（最新在前）、本岛元草稿本和组件规则。`cross` 时，工作目录内提供一个临时只读 donor checkout，提交前移除。回复中的 `<DESIGN>` 说明会被保存。
6. 清理运行时产物并提交。空编辑、非法资源变化、与任意已评估版本重复的文件状态都会被拒绝，不评估。每次尝试（包括被拒编辑）都消耗一次 `max_steps` 预算；bandit 模式下为所选臂记一次信用。
7. 对提案做岛屿新颖性筛查（见下节）。被拒提案不评估，但仍消耗该次尝试；bandit 模式下以零奖励记账。
8. 通过的候选在完整 train 上评估 `eval_samples` 次，加入其岛屿（代数 = 父版本 + 1）和档案，父版本的子代计数加一。bandit 模式下奖励为 `exp(max(score - max(parent_score, seed_score), 0)) - 1`，回退得零而非负信用。
9. 若 `scratchpad_every` 为正，每这么多个已评估步数，Worker 将本岛档案视图总结为元草稿本，供本岛后续编辑提示逐字读取。`0` 关闭。
10. 在全部已评估成员（含种子）中选择保存的 train 最高分；完全同分保留较早成员。旧分数不会刷新。Target 活动版本只在这一次最终提升时切换。

## 算子选择

每次实验只运行一个 Worker 模型，默认 `operator_sampling: fixed` 采用论文附录 B.2（AIME）的 patch 类型概率——`diff` 0.6、`full` 0.3、`cross` 0.1——`cross` 无 donor 时在可用算子上重新归一化，与上游单模型时的提示采样器一致。

`operator_sampling: bandit` 可选启用臂为编辑算子的 UCB1 bandit（这是一项扩展；论文中 bandit 选择的是 LLM 采样器）。未尝试过的臂优先（均匀）尝试。所有可用臂都尝试过后，每个臂的得分为

```text
normalized_mean = mean_reward / max_reward_seen   （尚无奖励时用原始均值）
score = normalized_mean + bandit_c * sqrt(2 * ln(max(t, 2)) / n_arm)
```

其中 `t` 为总拉动次数。选择是对得分的 epsilon-greedy：以 `bandit_epsilon` 的概率在非最高分臂中均匀选取，否则在最高分臂中均匀选取。奖励按已观测最大奖励归一化，尺度随 benchmark 自适应。

## 新颖性门禁

上游用 embedding 模型对整个程序编码，提案与岛屿的余弦相似度超过阈值即拒绝。FlashRSI 不附带 embedding 模型，也不为此新增依赖，因此本移植把文本编码为 TF-IDF 加权的词元 unigram+bigram 向量，再套用同样的余弦规则——这是明确披露的词汇近似，不是语义相似度。

比较路径取候选与*任一*岛屿成员存在差异的路径之并集，因此重组中来自父版本和 donor 的文件都可见；全岛共享的脚手架完全不参与比较。每段文本是这些路径上的内容（带路径标题）。候选与岛屿成员构成同一语料库：

```text
idf(term) = ln((1 + n_docs) / (1 + df(term))) + 1
vector    = 词元 unigram + 相邻 bigram 的 tf * idf，L2 归一化
sim(member) = cosine(候选向量, 成员向量)，截断到 [0, 1]
max_sim     = 岛屿成员上的最大值
```

特征多重集完全相同得 `1.0`，完全不相交得 `0`，空词元流得 `0`。idf 降低所有成员共享词元的权重。当 `max_sim > novelty_threshold` 时拒绝，因此阈值处的平局被接受。开启 `novelty_judge: true` 时，高相似度提案还会连同最相似成员一起交给 Worker（`worker.ask`）裁决；以 `NOVEL` 开头的回复可推翻拒绝。拒绝发生在任何 benchmark 评估之前。与上游步内重试循环不同，每个被拒提案消耗一次尝试；拒绝采样在尝试之间实现。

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
| `operator_sampling` | `fixed` | `fixed` 采用论文的 AIME 编辑概率；`bandit` 可选启用 UCB1 算子 bandit。 |
| `num_top_k_inspirations` | `1` | 作为灵感展示的剩余岛屿档案最佳成员数；整数，至少 0。 |
| `num_archive_inspirations` | `1` | 岛屿档案灵感槽位数（同岛全局最佳、elite、随机补齐）；整数，至少 0。 |
| `elite_selection_ratio` | `0.3` | 档案灵感槽位中 elite 的比例；数值，范围 `[0, 1]`。 |
| `migration_interval` | `10` | 每多少次尝试迁移一次；整数，至少 0。`0` 关闭迁移。 |
| `migration_rate` | `0.1` | 岛屿计划迁移的比例；数值，范围 `[0, 1]`。 |
| `island_elitism` | `true` | 保护各岛屿最佳已评估成员不被迁移。 |
| `novelty_threshold` | `0.95` | 余弦相似度超过此值即拒绝；数值，至少 0。大于等于 1 时接受所有平局。 |
| `novelty_judge` | `false` | 允许 Worker 推翻高相似度拒绝。 |
| `bandit_epsilon` | `0.2` | bandit 模式：epsilon-greedy 探索概率；数值，范围 `[0, 1]`。 |
| `bandit_c` | `1.0` | bandit 模式：UCB1 置信系数；数值，至少 0。 |
| `eval_samples` | `1` | 每个版本的重复评估次数（avg@k）；整数，至少 1。 |
| `scratchpad_every` | `0` | 每多少个已评估步数总结一次本岛档案；整数，至少 0。`0` 关闭。 |
| `seed` | `42` | 岛屿、父版本、算子、灵感、迁移与 bandit 采样的整数随机种子，不控制模型采样。 |
| `max_evidence_chars` | `24000` | 每个序列化证据块的字符上限；整数，至少 1。 |

设 train 有 N 题，k = `eval_samples`：

| 阶段 | Target 任务执行数 |
| --- | --- |
| 初始版本 | `N * k` |
| 每个已评估候选 | `N * k` |
| 被拒编辑 / 新颖性拒绝 | `0` |

每次尝试调用一次 `worker.edit`。开启 `novelty_judge` 时，每个高相似度提案额外调用一次 `worker.ask`。开启 `scratchpad_every` 时，每这么多个已评估步数额外调用一次 `worker.ask`。以上不含最终 test、原生模型/工具轮次和后端重试；统计的是任务执行数，不是 API 请求数。Worker 失败和评估异常向外传播，没有算法级修复循环。

## 查看实验记录

`kind: evaluate` 记录每个已评估候选，含 `per_task`、`score`、`samples`、`island`、`generation`、`operator`、`parent_id`、`donor_id` 和 `max_similarity`。`kind: decline` 记录未评估的非法或重复编辑；`kind: novelty_reject` 记录被门禁拒绝的提案及其 `max_similarity`。`migration` 记录列出每次迁移的来源与目标岛屿。`scratchpad` 记录保存每次总结及其岛屿。

唯一的最终 `promote` 记录保存选中 Snapshot id、档案、岛屿成员、`operator_sampling`、bandit 各臂拉动次数与平均奖励（fixed 模式为 `null`）、草稿本和被拒设计。档案分数是保存的测量值，选优时不会重新测量。

## 来源与适配

[实现](../flashrsi/algorithms/shinkaevolve/__init__.py)固定引用 [SakanaAI/ShinkaEvolve](https://github.com/SakanaAI/ShinkaEvolve/tree/ac57460c52b1a8311c818b87c7ab41d9e5b62d31) revision `ac57460c52b1a8311c818b87c7ab41d9e5b62d31`（Apache-2.0），主要参考 `database/parents.py`、`database/islands.py`、`database/inspirations.py`、`core/sampler.py`、`core/novelty_judge.py` 和 `llm/prioritization.py`。论文：[arXiv 2509.19349](https://arxiv.org/abs/2509.19349)。这是机制移植，不是上游完整实验流程的复现。

- 用 FlashRSI Snapshot/Worker/Benchmark 接口替代 SQLite 程序库、embedding 服务和 campaign 驱动，不支持跨进程续跑。
- 每次实验只运行一个 Worker 模型，因此默认算子选择采用论文附录 B.2（AIME）的固定 patch 类型概率（0.6/0.3/0.1），`cross` 无 donor 时重新归一化——即论文的单模型设定。`operator_sampling: bandit` 是可选扩展，bandit 选择的是编辑算子（`diff`/`full`/`cross`），而非上游的 LLM 采样器集合。
- 新颖性是 TF-IDF 词汇特征向量（unigram+bigram）上的余弦相似度，是对上游 embedding 余弦的明确披露的近似；不新增 embedding 模型或依赖。比较覆盖候选与任一岛屿成员存在差异的全部路径，因此重组中父版本与 donor 来源的文件都可见，共享脚手架被排除。词汇相似不等于语义相似；可选 LLM 裁决是唯一的语义检查，且属于提示约束，不是独立验证器。
- 拒绝采样在尝试之间进行（每次拒绝消耗一步；bandit 模式下以零奖励记账），不是上游的步内有界重试循环。
- 可选 bandit 在线性空间保留论文的非对称指数奖励与自适应归一化。上游论文之后的新增——成本感知选择、可靠性加权、衰减、对数空间累积和失败记忆——均未移植。
- 父版本与灵感遵循档案成员资格和岛屿隔离，与上游开启 `enforce_island_separation` 时一致：种子以独立行复制到每个岛屿，各岛保留自己的档案视图与元草稿本，全局最佳只启发本岛。灵感沿用上游构成（同岛全局最佳、`int(n * elite_ratio)` 个 elite、随机补齐、top-K、从差到好），但取自有界档案而非完整程序库。
- `migration_rate` 默认取论文的 0.1，而非参考代码的 0.0。迁移移动成员（与上游一致），保护第 0 代种子；开启 elitism 时保护各岛最佳已评估成员。
- 元草稿本可选且默认关闭；上游每 T 代刷新。
- 未实现教师模型、独立反作弊验证器、held-out 准入门禁或集群调度。最终选优只使用保存的 train 分数；runner 在提升后的一次 test 评估是 held-out 测量。