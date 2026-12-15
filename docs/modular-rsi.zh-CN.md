# ModularRSI

[English](./modular-rsi.md) · **简体中文**

[算法总览](./integrations/algorithms.md) · [MiniAgent 配置](../examples/modular_rsi.yaml) · [Claude Code 配置](../examples/modular_rsi_claude_code.yaml)

ModularRSI 从同一个初始版本独立演化各模块，再集成并继续改进。它对同一道 train 任务重复执行，用成功与失败轨迹诊断问题。分支是否前进由文件检查、diff review 和执行门禁决定，不设 train/dev 涨分门禁，也不维护最高分档案。只要通过这些检查，候选即使同分或降分，也可以替换父版本。

## 使用条件

train 必须非空，任务 ID 唯一且与 dev/test ID 不重合。dev 不参与诊断、候选选择或 Worker 提示。Runner 对最终选中的 Snapshot 执行 test。算法使用当前 `benchmark.train`，独立外部演化数据集是可选项。

Worker 必须是独立的 Agent 实例，配置 `algorithm.worker.type: agent`。编辑 Target checkout 时，它保留自己的 harness 资源、模型与连接配置。Target 和 Worker 可以使用不同 harness。Target 活动 Snapshot 只在最终提升时切换，故障候选不会替换 Worker 的执行资源。

`algorithm.modules` 必须完整声明下述五个运行时模块或扩展模块组合。每个模块映射到非空的现有 Target Snapshot 文件列表。`evolve_scope = {"*"}` 总体允许 Target 组件编辑，模块文件列表进一步限制每次修改范围。

## 模块边界

MiniAgent 的五个功能模块可按原生文件映射：

```yaml
modules:
  agent_loop: [runtime/agent.py]
  tool_use: [runtime/agent.py, tools/shell.py]
  observation_management: [runtime/agent.py, runtime/tool_result.py]
  context_management: [runtime/agent.py]
  task_completion_detection: [runtime/agent.py]
```

多个模块可以共用一个文件。框架强制约束的是**文件边界**；文件内部的功能职责靠提示与 Worker review 约束，不是 AST 隔离或函数级权限。不接受 `文件.py::函数`。允许在已声明文件内新增或删除函数、签名、decorator；若需要新的文件路径，必须先在初始资源映射中准备好。

共享方法时，分析、编辑和审核按职责分工。`agent_loop` 负责步骤调度和循环状态，`tool_use` 负责工具调用与错误处理，`observation_management` 负责单次工具结果，`context_management` 负责跨步历史保留与压缩，`task_completion_detection` 负责判断何时结束及生成最终回复。整合时要求保留调用接口，优先完成能独立运行的小改动，并留出时间检查辅助方法、调用签名及状态初始化。

Claude Code 提供原生扩展资源，不开放闭源运行时源码。其四模块配置为：

```yaml
modules:
  prompt: [CLAUDE.md]
  skill: [skills/workflow/SKILL.md]
  hook: [hooks/hooks.json]
  tool: [.mcp.json]
```

`tool` 分支编辑 `.mcp.json` 中的原生 MCP 服务注册，包括服务名称、地址和启动参数。示例从空的 `mcpServers` 开始，实验配置者应先提供可用服务及其前置条件，再让 Worker 调整注册配置。Claude Code 通过 SDK 加载所选 Snapshot 的注册表。凭据放在运行环境中，benchmark 的任务工具、环境和评分器由对应集成管理。

示例为该分支开放 `.mcp.json`。若还需要演化本地 MCP 服务代码，应将其文件声明为 Target 资源，并把已有文件路径显式加入 `modules.tool`。服务依赖与连通性需要在 Target 实际运行的位置准备好，包括任务容器。

MCP 变更增加专门的接纳检查。修改后的 `.mcp.json` 必须是包含 `mcpServers` 映射的合法 JSON。相对初始 Snapshot，新增或重新配置的服务必须在每次抽样执行中连接成功并发现工具，且在抽样任务合计轨迹中，至少有一个发现到的工具完成了非错误调用。修改其他已声明的 `modules.tool` 文件时，对当前所有已注册服务要求上述证据。删除的服务必须不再加载。初始合并和后续整合候选也在抽样时检查这些证据。若有重试，每题只使用最后一次结果。MCP 资源未改变时不增加此要求。

Claude Code 从原生 SDK 记录工具发现情况，并匹配调用请求与结果，生成 `MCPStatus` 轨迹消息，不记录服务配置和凭据。缺失证据、连接待完成/失败/需要登录、未发现工具、没有成功调用都会拒收候选。其他适配器需要提供等价的 `MCPStatus` 证据；缺少证据不视为通过。检查读取真实执行轨迹，不会自行盲调工具。训练任务应实际使用相关工具，并给 `validation_samples` 足够的采样预算；抽到无关任务时，有用的修改也可能因为未获得证据而被拒收。协议层面的非错误工具返回不等于内容正确，也不证明 benchmark 分数提高。

[Claude Code 示例](../examples/modular_rsi_claude_code.yaml)通过 `source_dir` 提供这些文件和原生插件资源，并使用独立编辑 Worker。Claude Code 使用自身的原生执行循环。已有 prompt、skill、hook 三模块配置仍受支持。文件列表是精确路径，不是目录通配符。切换 harness 时要同时提供匹配的资源目录和模块映射，不会根据 harness 名称自动推断。

## 运行小示例

按[安装指南](./guide/installation.md)准备环境，并在 [examples/modular_rsi.yaml](../examples/modular_rsi.yaml) 中独立配置 Target 与 Worker。该示例的 Target 和模块映射使用 MiniAgent。若希望用仓库自带的本地 SearchQA 任务替代示例中的 Terminal-Bench 任务，从仓库根目录运行：

```bash
flashrsi run --config examples/modular_rsi.yaml \
  --benchmark searchqa \
  --benchmark.data_path ./examples/data/quickstart.jsonl \
  --algorithm.num_epochs 1 \
  --algorithm.integration_epochs 1 \
  --algorithm.batch_size 1 \
  --algorithm.num_rollouts 2 \
  --algorithm.validation_samples 1
```

示例原有的 `split_counts: {train: 1, dev: 1, test: 1}` 继续生效。这仍会演化五个分支并进行集成，所以一个 epoch 不等于一次 Worker 编辑。追加 `--check-only` 可检查初始化，不调用模型，也不验证远端认证。运行原生 Terminal-Bench 或 SWE 任务时需配置相应数据与执行环境，见 [Terminal 配置](../examples/modular_rsi.yaml)和 [SWE 配置](../examples/quickstarts/modular_rsi_swe_bench.yaml)。

## 分支演化与准入

1. 各模块分支从同一个初始 Snapshot 出发，按配置顺序依次演化，不继承其他模块的中间修改或成功记忆。所有打乱和执行检查采样共用一个设定种子的随机数生成器。
2. 每个 epoch 打乱 train 并分 batch，用当前分支重复执行每批任务 `num_rollouts` 次。只有轨迹状态为 `finished` 且主指标达到 `success_threshold`，才记为成功。
3. 按任务分组：同时出现成功和失败为 `contrastive`，全部成功为 `positive`，没有成功为 `negative`。当前失败任务可附上本分支此前访问该任务时最近保存的成功轨迹。提示分别要求同题对比、失败诊断或效率改进。
4. Worker 输出 findings。针对同一文件的建议合并，按不同支持任务 ID 的数量排序，最多保留 `edit_budget` 个文件目标。同数时保留回复中首次出现的顺序。空 findings 列表会跳过该批编辑。
5. 围绕选中的建议执行一次目录编辑。检查实际改动路径，编译修改后仍存在的 `.py` 文件，并拒绝空编辑。随后审核包含可执行位变化的完整补丁。超出审核上限时记录补丁长度及上限，并拒绝该次编辑。
6. Worker 接受 diff 后，从当前 batch 随机抽取最多 `validation_samples` 道不同任务，检查候选能否运行。正常完成和明确耗尽解题轮次都可以通过这一项，不要求答对或涨分。
7. 通过这些检查才更新分支，否则保留前一版。已接受的模块修改写入该分支历史。完成全部 batch 和 epoch 后，保留各分支最后一个已接受版本。

这里没有分数平局规则：同分候选可以前进，降分候选也可以前进。`success_threshold` 控制证据分组，不控制准入。主指标不必限定在 `[0, 1]`，阈值应按该指标的单位设置。

## 审核源码与证据

每次审核在独立的临时工作目录中提供两份只读源码。diff 的 `before/` 对应本次编辑的实际父版本，`after/` 对应已提交的候选。提示列出两份 Snapshot 的 ID 和相对目录。审核通过 `worker.edit` 传递工作目录，让受目录限制的文件工具也能读取源码。Worker 始终使用自己的运行版本。框架移除副本文件的写权限，返回后核对文件内容和可执行位，发现篡改时中止运行。临时目录在审核结束或异常时清理。

分支审核以本模块职责和选中的 findings 为依据。首次合并审核依据各模块历史和文件范围，检查共享改动能否兼容，此时尚无合并后的执行证据。之后每批整合审核使用模块历史、整合目标和编辑时的同一份父版本批次对比证据。历史和对比证据分别受 `max_evidence_chars` 限制，无需额外调用分析模型。

对改动的 Python 文件，框架比较父版与候选中形如 `self.method()` 的调用。若候选新增了在本类中找不到对应方法的调用，或删除方法后仍有调用，审核者会收到待核实名单。继承和可调用的实例属性也可能出现在名单中，因此名单本身不会触发拒绝。该检查只覆盖模块顶层类中的直接调用，无法证明所有路径都可运行。

## 集成与最终选择

独立分支演化结束后，Worker 编辑一个全新的 seed checkout，同时读取各模块最终分支的临时 checkout 和已接受修改历史。共享文件中的改动通过普通文件编辑集成；框架不切片拼接函数，也不会机械地用一个分支覆盖另一个分支。参考目录在提交前移除。

初始合并沿用文件范围、编译和 diff review 检查。只有通过审核且不同于 seed 的合并版，才从 train 随机抽取最多 `validation_samples` 道题做一次执行检查。若未产生这样的候选，直接从 seed 继续，不额外验收 seed。

即使初始合并版未通过抽样，独立 Worker 仍有机会修复。整合阶段按 `integration_epochs` 遍历 train，在每批收集对比证据并直接请求编辑，不单独分析 findings。Worker 可以读取原始分支 checkout，改动范围为各模块声明文件的并集。每个新版本都要通过审核和当前 batch 的抽样检查。

最终选择最近一次通过检查的整合版本。若没有后续改进通过检查，保留通过抽样的初始合并版，否则回退到 seed。合并后和最终选版时均不做全量 train 验收。整合阶段遍历 train 仅用于演化，不按 train 或 dev 分数选优。

## 证据、回复格式与失败处理

findings 必须是 JSON 数组。每项严格包含 `target`、`task_ids`、`rationale`、`change`：目标必须是当前模块声明文件，引用 ID 必须属于当前 batch，原因与建议为非空字符串。review 必须严格返回包含布尔值 `accept` 和非空字符串 `reason` 的 JSON 对象。解析器允许最外层 Markdown JSON 围栏，但提示要求纯 JSON。非法 JSON 或字段协议错误会中止运行，不会静默丢弃 findings。

完整对比轨迹保留在实验记录与分支记忆中。提示证据过长时，保留每题的分组、计数、每种已有正负类别的一个近期样本，以及历史成功，再缩短文本字段。连这些结构都容纳不了则报错。普通历史与 findings 使用共享字符上限。集成阶段接收各模块历史，不把集成编辑追加到这些模块历史里。

文件或语法错误、超预算 diff、审核拒绝都会终止本次编辑。Worker 自身的执行失败向外传播。对比评估将常见的代码和协议异常（如 `NameError`、`ImportError`、`KeyError`）记作整批失败证据，不推断具体出错题目。后续 batch 可以再次编辑。

抽样检查按每道题的实际终止原因处理。

- `finished` 或明确的轮次耗尽信号（如宿主返回的 `TURN_LIMIT_EXCEEDED`）通过执行检查。轮次耗尽仍保留原始 `error` 状态和评分，在对比证据中归为失败。仅有 `MAX_ITERATIONS_REACHED` 或错误栈引用轮次上限不足以通过。
- 代码、协议、未识别的轨迹错误，以及缺少必需的 MCP 证据都会拒绝候选。未捕获的异常仍会向外传播。
- 若仅剩可识别的超时、限流或环境故障，只重试受影响的原题一次。整批抛出 `TimeoutError` 或 `ConnectionError` 且没有逐题结果时，重试该批待检查任务。仍无法确认时记为 `inconclusive`，不接纳该候选。

## 参数与成本

实现默认值放在 `algorithm` 下。

| 字段 | 默认值 | 含义 |
| --- | --- | --- |
| `modules` | `{}` | 必填的完整五运行时模块或三/四扩展模块到现有文件的映射；空默认值无法运行。 |
| `num_epochs` | `3` | 每个独立模块的 epoch 数；整数，至少 1。 |
| `batch_size` | `10` | 每批 train 任务数；整数，至少 1。 |
| `num_rollouts` | `3` | 每题用于对比证据的重复执行次数；整数，至少 2。 |
| `integration_epochs` | `1` | 合并 harness 的后续改进 epoch 数；整数，至少 1。 |
| `validation_samples` | `2` | 每次抽样检查的题数上限，为正整数。初始合并从 train 抽取，分支和整合改进从当前 batch 抽取，均不重复且不超过可用题数。 |
| `edit_budget` | `1` | 合并 findings 后优先处理的文件目标数上限；整数，至少 1。不是编辑尝试次数，也不是模块内实际改动文件数的硬限制。 |
| `success_threshold` | `1.0` | 对比证据中判为成功的主指标阈值。 |
| `seed` | `42` | train 打乱和执行检查采样的整数随机种子，不控制模型采样。 |
| `max_evidence_chars` | `60000` | 各证据块的字符上限，包括轨迹、历史和诊断结果。取正整数。 |
| `max_review_diff_chars` | `null` | 分支和整合审核中完整补丁经 JSON 编码后的字符上限。取正整数，未设置时沿用 `max_evidence_chars`。单独调整此项不影响其他证据块或模型输出上限。 |

设模块数 M 为 3、4 或 5，train 大小为 N，B = `ceil(N / batch_size)`，E = `num_epochs`，I = `integration_epochs`，R = `num_rollouts`，V = `min(validation_samples, batch_size)`。

| 工作 | Target 任务执行数 / Worker 调用数 |
| --- | --- |
| 全部分支和集成的对比评估 | 完成运行时执行 `(M * E + I) * N * R` 次 Target 任务 |
| 分支及整合改进的抽样检查 | 重试前最多额外 `(M * E + I) * B * V` 次 Target 任务 |
| 初始合并与最终选版 | 初始合并重试前最多额外 `min(N, validation_samples)` 次 Target 任务，最终选版为 0 次 |
| 独立模块的每个 batch | 一次分析；最多一次编辑和一次 review |
| 初始合并 | 一次编辑，文件检查通过后再做一次 review |
| 集成改进的每个 batch | 最多一次编辑和一次 review，不单独分析 |

最后一批可能少于 V 道任务。每次抽样的每道题最多因基础设施故障额外执行一次。空 findings 和被拒编辑会减少执行门禁与 review 次数。最终 test、原生模型/工具轮次、后端重试及环境准备另计。`edit_budget` 只截取优先 findings，增加它不会让每批执行多次编辑尝试。

## 演化数据

默认使用所配置数据集的 train 划分，不要求 `metadata.evolution_source`。不同 ID 的任务可以共享 policy 文本或环境目录。各 Benchmark 加载器保留自身数据检查；算法本身检查 train ID 唯一并与 dev/test ID 隔离。

TerminalBench 与 SWEBench 可选配置 `benchmark.evolution_data_path` 和 `evolution_limit`，用外部任务集合替换 train，保留已配置的下游 dev/test。TerminalBench 接受原生 Harbor 任务；SWEBench 接受带任务镜像、基线 commit 和评分必需字段的 SWE 记录，不能填 Harbor 目录。二者继续使用原生加载、执行与评分。

显式外部模式额外检查 ID、任务文本和 checksum 重合，SWEBench 还拒绝共用任务镜像。`evolution_limit` 独立限制外部池，下游仍由 `limit` 控制。示例使用绝对数据路径；若使用相对路径，遵循[配置与 CLI](./guide/configuration.md)及对应 Benchmark 的路径规则。前面的本地示例不需要外部来源。

## 查看实验记录

`contrast` 保留每次重复评估，`contrast_groups` 保存任务分组，`contrast_error` 保存整批协议失败。`review` 记录 `parent_id`、`candidate_id`、`self_calls_to_verify`、审核结论和理由。`execution_gate` 保存抽样执行轨迹。`gate` 记录每次尝试的题目 ID、逐题结果或整批异常，以及 `passed`、`failed` 或 `inconclusive` 的最终结论。

最终 `promote` 记录选中候选，以及模块名到最终分支 Snapshot ID 的 `modules` 映射。选中的集成 Snapshot 可能与任何单独模块分支都不同。临时参考目录不进入候选资源。

## 来源与适配

[实现](../flashrsi/algorithms/modular_rsi/__init__.py)固定引用 [IQuestLab/ModularRSI](https://github.com/IQuestLab/ModularRSI/tree/b5c72c36b0d08ff93f00ee202a8fbdebe849dfb9) commit `b5c72c36b0d08ff93f00ee202a8fbdebe849dfb9`，参考 `src/harbor/agents/terminus_2_modular/self_evo/`。本地代码与提示围绕 FlashRSI 接口独立编写。

- 原生 harness 文件替代上游可发现函数库及按任务组合的运行时 Function Composer。没有函数级权限、discovery-contract 强制检查或完整的 self-attribute audit。
- 扩展模式演化 prompt、skill、hook 和可选的 MCP 工具注册资源，Claude Code 管理自身的原生执行循环。
- 分支顺序执行。集成通过 Worker 文件编辑和 review 完成，包括共享文件冲突处理及可选的冗余函数删除，没有独立 Function Merge 阶段。
- 默认允许同源 train/dev/test 划分，不强制采用上游独立演化池；可显式配置外部数据。
- Python 检查编译修改源码，不在宿主 import 候选。diff review 是模型判断，不是独立反作弊证明。执行与最终选择遵循上述本地门禁，不做 dev 分数优化。
