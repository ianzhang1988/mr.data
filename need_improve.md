# 在改进前，首先
* 使用 scripts下的code_struct.py 获取src目录下的代码结构

# 加入以下prompt，这是我对你的要求
- 如果还未读取project_object.md 文件，那么读取文件回忆项目目标
- 从待改进部分，去读当前的任务，做必要的分析
  - 首先分析是否合理，有没有重大的脱离当前项目结构的问题，如果有与我交流确认。没有就继续。
  - 计划要做的事情，分成具体的步骤内容。
  - 如果可以并行完成，则使用子agent来加速生产速度。
- 目前项目的概念多了，所以你需要更关注待改进部分范围的修改，对于不在范围中但是你倾向于顺手改的地方，你不要直接改，而是把建议给我，让我来判断。
- 完成修改后，更新本文档

# 待改进

（空）

# 已完成的改进项
（保留最近三条，完成的条目放到 finished_improvement.md 中归档；35-108 已迁移归档）

114. ✅ 实际运行发现的 UI 三问题修复：cli.py 顶部加载 readline（解方向键控制字符 + 退格按 byte 删中文，同一根因）+ chat 主循环空输入守卫（解空回车触发完整 LLM 轮）；tests/test_cli.py 补两个回归用例。readline 实际手感需真实终端验收。

113. ✅ 向量库语料适配与收尾小项（逐项拍板全部实施，详见 finished_improvement.md #113）。

112. ✅ web 记忆沉淀异步化（按已定方案 a+d 实施，含 drain 日志与 TUI 等待提示，详见 finished_improvement.md #112）。

111. ✅ pending_decisions.md X-2/X-3 最后两条拍板实施：run() prune 异常保护（completed 照常发射+prune_failed 事件）；update_user_identity protected 守卫下沉 store 层（只拒 name/role、description-only 合法）。pending_decisions 全量清零。详见 finished_improvement.md #111。

110. ✅ pending_decisions.md X-4：embedding 指纹维度腿改实测——新增 _probe_dim 探针（启动探测+惰性补探测+chroma.embedding_dim_probed 日志），删除 embedding_dim 配置项（含 FastembedEmbedding/JinaEmbedding 死 dim 参数），换模型漂移触发重建自愈。详见 finished_improvement.md #110。

109. ✅ review/test_report_followup.md 需拍板部分 D.1~D.5 五条实施（用户批注拍板：D-1 单维度移除对齐文档 / D-2 attempts 保持不清零 / D-3 埋葬集合保持现状锁定 / D-4 web 三节点 node_errors 降级+LLM 故障通告 / D-5 snippet 不沉淀）。详见 finished_improvement.md #109。

# 未来可选增强（计划中）

2. 更完善的日志查看/搜索 UI 或 CLI 命令。
3. graph.py 中考虑到本地运行使用的模型，例如qwen3.5:9B，目前部分结构化输出对模型的压力可能太大了。我们需要一种兼容性的模式，根据配置来决定是否用复杂的结构化输出方式。（改进项 37 已落地 `llm_structured_mode` 配置与自动降级，剩余：复杂 schema 本身的精简，如块级引用嵌套结构的简化模式）, 我说的其实是model不能完成正确的json输出，甚至连格式都不能保证的情况下。要如何降级的问题。改进37没有处理这类问题的能力。
4. 最后对话组装和生成的部分，是不是考虑做个独立codeagent？让他有更好的思考完成任务的机会，可以考虑再加上获取相关内容的能力

1. mrdata的回答太机械了，快无法完成正常的对话了。
1. 实际运行发现的ui问题
  - 日志输出问题，chat日志直接打印到交互中了。你可以做成一个窗口（可以隐藏和显示的）显示日志, 可以和chat水平分开。放到右侧占一部分。4：1例如
1. 搜索引擎这里需要考虑一下怎么组织一下。可能需要个降级链条类似的功能。
1.  连续会话聊同话题时，上一 session 的原话转录会被召回。这是说记忆素材的问题。需要确认是否是真的有问题。还是说修改了prompt之后这个就没有实际影响了。
1. 实测中维度选择塌缩到只剩 7 号诚实承认局限， 是机械感的可疑因素之一，还没定性，需要更多观察数据。
1. 退出的时候，似乎没有等离线归因完成
1. /newsession 完成打分，等待离线归因完成，立刻退出，会跳出打分提示。这个逻辑有点问题。
