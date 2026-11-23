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

暂无。

# 已完成的改进项
（保留最近三条，完成的条目放到 finished_improvement.md 中归档；35-104 已迁移归档）

107. ✅ pending_decisions.md L1/L2/L3 三条：recall_count 计数挪到相关性过滤之后（只给进入 prompt 的记忆 +1，免疫信号不再被垃圾记忆污染）；维度 purge 改 refs 行 dimension_ids 置 NULL 保留审计行与快照（对齐 D-88）；event 人格文档登记 PG refs（复用 evidence 路径 + seen_events 去重）。详见 finished_improvement.md #107。

106. ✅ pending_decisions.md D.18/D.19/D.20 三条：LLM 结构化输出三级降级链（parse→json_object→prompt，每轮重探，收窄 APIError 捕获）；_compress_text 硬化（token 回验硬截+出错路径硬截头不回原文）；界面卫生批（评分拒 bool、rich 转义约 25 处、--show-references 人类可读渲染）。详见 finished_improvement.md #106。

105. ✅ pending_decisions.md C.11/C.13 两条：崩溃遗留 active 会话启动自动恢复（TUI 续用最新 active 直接复用 id、其余置 closed 不问评分；server lifespan 启动清扫全部 active；删 chat --session-id 与 _ensure_session）+ failed_sessions 口径补 LLM 失败分支、never_in_transcript 死字段移除。详见 finished_improvement.md #105。

# 未来可选增强（计划中）

2. 更完善的日志查看/搜索 UI 或 CLI 命令。
3. graph.py 中考虑到本地运行使用的模型，例如qwen3.5:9B，目前部分结构化输出对模型的压力可能太大了。我们需要一种兼容性的模式，根据配置来决定是否用复杂的结构化输出方式。（改进项 37 已落地 `llm_structured_mode` 配置与自动降级，剩余：复杂 schema 本身的精简，如块级引用嵌套结构的简化模式）, 我说的其实是model不能完成正确的json输出，甚至连格式都不能保证的情况下。要如何降级的问题。改进37没有处理这类问题的能力。
4. 最后对话组装和生成的部分，是不是考虑做个独立codeagent？让他有更好的思考完成任务的机会，可以考虑再加上获取相关内容的能力
