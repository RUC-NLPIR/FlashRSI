# HarnessBank

[英文说明](harnessbank.md) · [SearchQA 配置](../examples/quickstarts/harnessbank.yaml) · [实现](../flashrsi/algorithms/harnessbank/__init__.py)

本实现依据 [v1 的算法 1](https://arxiv.org/html/2607.13683v1)，冻结 Target 模型，按文件所属组件和失败原因建立二维档案。两个平均分相同、擅长处理不同问题的版本可以分别留在不同格子，供后续组合。

## 运行

按[安装说明](guide/installation.md)准备 Linux Docker，在原目录复制配置为 `harnessbank.local.yaml`。分别填写 Target 和 Worker 的模型、地址和凭据，确保容器可以访问 Target 端点。使用互不重叠的数据划分，训练集至少含两个不同问题。

```bash
flashrsi run --config examples/quickstarts/harnessbank.local.yaml --check-only
flashrsi run --config examples/quickstarts/harnessbank.local.yaml
```

示例开启 `instructions_only`，只修改 MiniAgent 声明的指令文件。关闭时可修改 Target 声明的 prompt、tool、code 组件，每次替换一个已有的 UTF-8 文件。运行生成的代码需要隔离环境。计分使用基准主指标，提案模型的自评不参与验收。

## 搜索与验证

- 基线在固定训练集上重复 K 次，默认 3 次。按任务均分与 0.5 的距离选择固定初筛样本，同分按原顺序。初筛只淘汰低于基线锚点均分减去 1.5 倍估计标准误的候选。该估计适合通过率指标。
- 每轮从同一个冠军出发。Worker 根据训练轨迹诊断规划、检索、工具使用、验证或格式问题，再生成替换内容。实际文件决定组件。存在其他格子的不同文件版本时，首个名额用于组合，子代在供体格竞争。
- 初筛分数不计入验收。重新跑完整训练集 K 次，按任务与保存的基线、格内优胜版本配对。每次增益均值都须为正，且至少达到配对差值标准误的 1.96 倍。替换全局冠军还须单独通过与冠军的比较。平手保留较早版本。重复比较仍可能误升。
- 成功轨迹必须带有对应快照的 RunConfig。至少一条复验轨迹需显示实际使用了修改后的系统指令，或带有路径和快照 ID 匹配的 ResourceActivated 消息。工具与代码需要 Target 提供这种事件。算法不读取 dev 和 test，runner 只在结束后评估一次 test。
- `max_rollouts` 限制训练任务派发量，包括最多两次失败行重试。基线不完整则终止，候选不完整则拒绝。异常直接抛出，崩溃时预留量可能大于实际执行量。Worker 调用次数最多为轮数乘以每轮名额再乘二。测试和模型 token 另计。达到轮次上限、连续指定轮次没有入档或剩余预算不足时停止。

[运行记录](running-experiments.md)保存预留量、配对差值、版本关系及最终档案。可重新加载快照评估。搜索复现需在新运行中使用相同起点、划分、配置和角色响应，不支持跨进程续搜。

相较 v1，本实现用固定类别、确定性初筛、单文件替换和快照记录，收紧入档与晋升条件，不实现环境开关、基础设施修复和留出收益保持率估计。[v2](https://arxiv.org/html/2607.13683v2) 将显著性和父代增益检查前移至子集初筛，本实现沿用 v1 的完整训练集验证顺序。离线测试使用脚本化角色和模拟容器，未验证真实模型收益。
