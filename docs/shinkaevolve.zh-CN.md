# ShinkaEvolve

[English](./shinkaevolve.md) · **简体中文** · [算法总览](./integrations/algorithms.md) · [SearchQA 配置](../examples/quickstarts/shinkaevolve.yaml)

ShinkaEvolve 把不同版本的 harness 分成多个种群，每个种群称为一个岛。算法依次抽取岛、父版本和编辑算子，再由 Worker 按要求改写父版本。为节省 train 评估次数，算法先在所有岛之间排除完全重复的版本，再在当前岛内检查提案是否与已有版本过于相似。各岛定期交换成员。

**完成评估、进入档案和最终入选是三个独立事件。** 档案限制了通常可用于改写的父版本和参考样例。所有已评估版本始终有资格参加最终选优。搜索结束后，算法选出已记录的 train 均分最高的版本，同分时保留最早者。

## 使用条件

- train 必须非空，`task_id` 必须唯一，每道题的主指标必须在 `[0, 1]` 内。搜索不使用 dev 或 test。选版后，runner 对选中的 Snapshot 执行一次完整 test。train 的分数反映在同一批题上搜索的结果。
- 将 `algorithm.worker.type` 设为 `agent`，并选择支持文件编辑的 [harness](./integrations/harnesses.md)。Worker 可以读取和修改 Target 声明的所有组件。若要修改运行时代码，Target 需将其声明为可编辑组件。
- [SearchQA 模板](../examples/quickstarts/shinkaevolve.yaml)的两个角色都使用 MiniAgent。按[安装指南](./guide/installation.md)准备依赖，建议用 Linux 或 WSL 运行 Worker 的 shell，并安装 Docker CLI，确保能连接 Linux daemon。

## 使用本地样本预检

在源码仓库根目录查看计划，并在模板旁创建私有副本。

```bash
python scripts/run_experiment.py --config examples/quickstarts/shinkaevolve.yaml --plan
cp examples/quickstarts/shinkaevolve.yaml examples/quickstarts/shinkaevolve.local.yaml
```

启动器会检查 Worker 类型并列出前置条件。`--plan` 在校验角色设置和宿主环境之前返回。在私有副本的 `agent.llm` 和 `algorithm.worker.llm` 下分别填写 `model_name`、`api_key` 和 `base_url`。**SearchQA 要求显式填写 `agent.llm.base_url`，Target 容器必须能访问该端点。** 本例保留 `algorithm.worker.name: miniagent`。

[实验启动器](./experiment-launcher.zh-CN.md)支持用 `FLASHRSI_AGENT_*` 和 `FLASHRSI_WORKER_*` 覆盖设置。直接使用 CLI 时，需通过 YAML 或[命令行覆盖](./guide/configuration.md)单独提供角色配置，可使用点路径和 `--set`。

以下命令使用仓库附带的 12 道本地样题，按 6/3/3 划分 train、dev 和 test，检查初始化时无需下载 SearchQA 数据集。

```bash
flashrsi run --config examples/quickstarts/shinkaevolve.local.yaml \
  --benchmark.data_path examples/data/quickstart.jsonl \
  --benchmark.split '{train: 0.5, dev: 0.25, test: 0.25}' \
  --benchmark.limit 12 --check-only
```

`--check-only` 只执行启动检查和初始化，不运行任务，也不验证远端凭据。去掉该选项会启动实验，可能产生费用。模板原配置采用 SearchQA 原生划分，题量上限为 30。即使只抽取少量题目，准备原始数据时也可能需要完整下载。

## 搜索与选版

1. **评估初版。** 对初始 Snapshot 重复执行 `eval_samples` 次完整 train 评估。每个版本都将所有重复中的原始逐题分数合在一起求一次均值，避免分批求均值产生的舍入误差改变排序。父代选择、入档、奖励和最终选版共用这个总分，同时保留逐题均分和每次运行的原始结果。每个岛各有一条第 0 代种子记录。它们共享源码和分数，各自拥有独立的岛归属和子代计数。
2. **维护全局档案。** 种子依岛序申请入档，和新成员遵循同一规则。有空位就接纳，满档后只有严格高于当前最低分的成员才能替换一名最低分成员。新入档者追加在末尾，各岛查看档案时最新入档者排在最前。例如三个岛共用一个名额时，只有第一个种子初始入档，三个岛都能继续演化。
3. **先迁移，再采样。** 步号从 0 开始。每逢 `migration_interval` 的正整数倍，先规划所有迁移，再把选中的成员分别移到均匀随机抽取的其他岛，每个成员每轮至多移动一次。模板共尝试六次，在第四次尝试前检查迁移。迁移率为正时，每岛最多迁移 `max(1, int(island_size * migration_rate))` 个符合条件的成员。种子始终留在原岛。开启 `island_elitism` 时还保留分数最高的非种子成员。子代计数和在档状态随成员移动，目标岛立即可见。历史评估计数和摘要留在生成它们的岛上。
4. **抽取父版本。** 均匀随机选择一个岛。优先从本岛在档成员中采样，仅当本岛无人入档时才用本岛全部成员。资格按独立成员记录判断，另一岛的种子即使共享相同的 Snapshot ID，也无法给本岛的种子提供在档资格。
5. **收集参考样例。** 排除父版本并去重。若 `num_archive_inspirations` 大于 0，先考虑恰好在本岛的全局最佳成员，再从本岛档案中选取至多 `int(num_archive_inspirations * elite_selection_ratio)` 个精英，剩余名额随机补齐。另取本岛档案中尚未入选、得分最高的 `num_top_k_inspirations` 个成员。按分数从低到高展示。
6. **编辑与筛选。** Worker 收到父版本的工作副本、train 轨迹、参考样例、本岛档案、最近一次本岛摘要和组件规则，执行一次编辑并说明设计。`cross` 从参考样例中均匀抽取供体。提示词要求把临时供体副本当作只读参考，文件系统未强制只读。提交候选 Snapshot 前移除临时供体目录。随后按下文规则判重和检查新颖性。
7. **评估通过筛选的候选。** 按初版相同的设置在 train 上重复评估。每个取得分数的候选都加入本岛及完整历史，代数为父代加一。父版本的子代计数加一，再按档案规则决定候选是否入档。
8. **更新岛内摘要。** 当 `scratchpad_every = T > 0` 时，本岛每完成 T 个候选的全部评估，Worker 更新一次摘要（Meta-Scratchpad）。同分、退步和未入档的已评估候选都计数。种子、被拒编辑、未完成评估和迁入成员均不计。优先总结本岛档案，若本岛无人入档，则使用本岛最近完成的 T 个候选。下一次本岛编辑会读到新摘要。
9. **只选版一次。** 比较初版和全部已评估候选的已存分数，包含已被淘汰出档的版本。选取最早达到最高分的版本，选版时不复测。

## 父版本和编辑算子

默认 `weighted` 策略沿用[上游固定版本的中位数和中位绝对偏差（MAD）](https://github.com/SakanaAI/ShinkaEvolve/blob/ac57460c52b1a8311c818b87c7ab41d9e5b62d31/shinka/database/parents.py#L359-L381)。论文第 3.1 节用分数减去中位数。代码再除以由 MAD 确定的尺度。

```text
m = median(scores in the parent pool)
scale = max(median(abs(score - m)), 1e-6)
weight = sigmoid(parent_selection_lambda * (score - m) / scale) / (1 + offspring)
```

`power_law` 按 `rank ** (-exploitation_alpha)` 采样，最高分排名为 1。`uniform` 令每位成员等概率入选。`best` 取候选池中排在最前的最高分成员。

默认情况下，算法以 **0.6、0.3、0.1** 的概率分别选择局部修改（`diff`）、重写（`full`）和交叉重组（`cross`）。没有可用供体时，仅保留 `diff` 和 `full`，概率重新归一化为 2/3 和 1/3。

设置 `operator_sampling: bandit` 可以启用 UCB1 选择编辑算子。先在尚未尝试过的可用算子中均匀抽取。每次完成的尝试记账一次，无效编辑和新颖性拒绝的奖励为零。已评估候选的奖励为 `exp(max(score - max(parent_score, seed_score), 0)) - 1`。

```text
normalized_mean = mean_reward / largest_observed_reward
ucb = normalized_mean + bandit_c * sqrt(2 * ln(max(total_pulls, 2)) / operator_pulls)
```

若全部奖励为零，直接用平均奖励。算法在 UCB 最高的算子中均匀选择，留出 `bandit_epsilon` 的概率探索其他可用算子。所有算子同分时均匀采样。

## 新颖性检查

**先做精确判重。** 没有变化、编辑非法或与任一岛上已评估版本完全一致时，直接拒绝，不调用 Judge，也不评估候选。Snapshot 比较覆盖文件路径、字节、组件归属和可执行位。

[词法检查](../flashrsi/algorithms/shinkaevolve/_novelty.py)取候选相对本岛任一当前成员存在差异的路径并集，按路径排序。交叉重组时，继承自父版本和供体的文件都能参与比较。只要岛内存在差异，长技能文件和短提示词各占一份权重。

- 逐路径计算相似度。一个路径的文本语料包括候选和组件归属、可执行位均与候选相同的本岛文本文件。转小写后提取 Unicode 单词、单个汉字、运算符和标点，统计单个词元与相邻词元对的频次，乘以 `ln((1 + document_count) / (1 + document_frequency)) + 1`，再对归一化向量计算余弦相似度。
- 文件状态完全相同或两侧均缺失时记 1。仅一侧有文件、组件或可执行位不同、二进制内容不同时记 0。文本两侧都没有词元时记 1，只有一侧没有词元时记 0。
- 对每个成员的各路径分数取等权平均，最高均分即 `max_similarity`。同分选岛内顺序最前者。没有差异路径的提案已在精确判重阶段被拒绝。

只有 `max_similarity > novelty_threshold` 时才进入高相似度处理。等于阈值可通过这一关，即使阈值设为 1 仍保留精确判重。默认拒绝高相似度提案。设置 `novelty_judge: true` 后，可由 Worker 复核。

Judge 接收最近成员和候选的差异片段及上下文。路径、两侧标签、正文和省略标记共用 `max_evidence_chars` 的字符预算，固定指令另计。跳过二进制文件（无法按 UTF-8 解码或含 NUL 字节）以及名称或内容包含已知运行凭据的路径。若无法展示有效差异，记录原因并拒绝，不调用 Judge。

Judge 应在一行内只回复 `NOVEL` 或 `NOT NOVEL`。不确定时回复 `NOT NOVEL`。[解析器](../flashrsi/algorithms/shinkaevolve/_prompts.py)忽略大小写和首尾空白。为兼容旧示例，另接受 `NOVEL it adds a new mechanism.` 和 `NOT NOVEL cosmetic rename.` 两个固定句式，句末英文句点可省略。只有肯定判定能放行。其他回复（包括自由撰写的理由）均记为格式无效，直接拒绝，不重试，也不评估候选。Worker 执行错误会向上传播。

## 参数与成本

下表为 `algorithm` 的实现默认值。[SearchQA 示例](../examples/quickstarts/shinkaevolve.yaml)将 `max_steps` 改为 6，`migration_interval` 改为 3。

| 字段 | 默认值 | 含义 |
| --- | --- | --- |
| `max_steps` | `10` | 编辑尝试次数，正整数，包含被拒提案。 |
| `num_islands` | `2` | 岛的数量，正整数。 |
| `archive_size` | `40` | 全局档案容量，正整数，可小于岛数。 |
| `parent_sampling` | `weighted` | 可选 `weighted`、`power_law`、`uniform`、`best`。 |
| `parent_selection_lambda` | `10.0` | Sigmoid 斜率，须为正数。 |
| `exploitation_alpha` | `1.0` | 非负的排名指数，0 表示均匀采样。 |
| `operator_sampling` | `fixed` | 固定概率，或启用 `bandit`。 |
| `num_top_k_inspirations` | `1` | 额外高分样例数，非负整数。 |
| `num_archive_inspirations` | `1` | 档案参考名额，非负整数。 |
| `elite_selection_ratio` | `0.3` | 精英占比，范围 `[0, 1]`。 |
| `migration_interval` | `10` | 两轮迁移之间的尝试数，0 表示关闭。 |
| `migration_rate` | `0.1` | 迁移比例，范围 `[0, 1]`，0 表示不迁移。 |
| `island_elitism` | `true` | 保留本岛最佳非种子成员。 |
| `novelty_threshold` | `0.95` | 触发高相似度处理的非负阈值。 |
| `novelty_judge` | `false` | 证据充足时请 Worker 复核高相似度提案。 |
| `bandit_epsilon` | `0.2` | 探索概率，范围 `[0, 1]`。 |
| `bandit_c` | `1.0` | 非负 UCB 探索系数。 |
| `eval_samples` | `1` | 每版完整 train 评估次数，正整数。 |
| `scratchpad_every` | `0` | 每岛每次摘要需完成评估的候选数，0 表示关闭。 |
| `seed` | `42` | 算法采样使用的整数种子。模型采样独立控制。 |
| `max_evidence_chars` | `24000` | Judge 两侧证据共享的字符上限，正整数。其他序列化证据块分别限长。 |

设 train 题数为 N，完成评估的候选数为 C，每版重复 k 次。正常完成且无重试时，搜索阶段执行 **`(1 + C) × N × k` 次 Target 任务**，选版后另加一批 test。每次尝试调用一次 `worker.edit`。Judge 实际复核一次或更新一次摘要，各调用一次 `worker.ask`。模型请求、工具调用和费用需另外统计。

例如，train 有两题，每版重复三次，`scratchpad_every: 2`。A 和 B 各完成一次候选评估，随后 A 的一次编辑被拒，最后 A 又完成一次候选评估。共四次编辑、三个完成评估的候选、24 次 Target 任务，只有 A 在第四次编辑后更新一次摘要。若关闭 Judge，这次摘要是唯一的 `worker.ask`。

## 查看实验记录

对照 `trajectories/` 与 `snapshots/`。每条 `kind: evaluate` 决策记录包含父版本、供体、算子、岛归属、代数、重复次数、逐题均分、总分和当时是否入档（`archived`）。`decline` 记录非法或重复编辑。通过 `max_similarity`、`nearest_id`、`judge_called`、`judge_verdict` 和 `evidence_chars` 复核已评估提案及 `novelty_reject`。拒绝原因记在 `problem`。迁移记录给出源岛和目标岛。摘要记录给出岛和本岛已评估候选数（`island_evaluations`）。

唯一的 `promote` 决策记录选中 Snapshot 的 ID、档案、各岛成员和评估计数、摘要、被拒设计及算子策略。固定概率模式下 Bandit 统计为 `null`。可用初版及所有候选的 train 均分复算选版，再核对其后只执行了一批 test。

## 来源与适配

[FlashRSI 实现](../flashrsi/algorithms/shinkaevolve/__init__.py)参考 [SakanaAI/ShinkaEvolve](https://github.com/SakanaAI/ShinkaEvolve/tree/ac57460c52b1a8311c818b87c7ab41d9e5b62d31) 的 `ac57460c52b1a8311c818b87c7ab41d9e5b62d31` 版本（Apache-2.0），使用 FlashRSI 的 Snapshot、Worker 和 Benchmark。此次适配未引入上游实验调度、支持跨进程恢复的数据库或独立防作弊检查。

- [ICLR 2026 论文附录 B.2 表 2](https://proceedings.iclr.cc/paper_files/paper/2026/file/7886b9bafe76c52fd568db10ff9772df-Paper-Conference.pdf#page=18)列出 AIME 实验启用的三个提案模型 Gemini 2.5 Pro、Claude Sonnet 4 和 o4-mini，并关闭动态模型选择。0.6/0.3/0.1 对应**编辑方式**。FlashRSI 每次实验使用一个 Worker，可选的 Bandit 用于选择编辑算子。论文通用方法中的 Bandit 用于选择模型。
- [上游新颖性检查](https://github.com/SakanaAI/ShinkaEvolve/blob/ac57460c52b1a8311c818b87c7ab41d9e5b62d31/shinka/core/novelty_judge.py#L110-L141)计算程序嵌入向量的余弦相似度。本实现用 TF-IDF 余弦衡量词法重叠程度，无法据此确认语义新颖性。每次拒绝消耗一次编辑尝试，步内不自动重新采样。
- 论文每 T 代更新摘要。FlashRSI 按每个岛完成评估的候选数计数。论文 AIME 实验在 2024 年题集上对各版本重复评估三次，再用其他年份考察泛化。FlashRSI 在配置的 train 上搜索和选优，随后在配置的 test 上评估。

示例展示配置方法。真实模型成本、性能收益和完整 SearchQA 运行情况仍需单独验证。
