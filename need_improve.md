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
（保留最近三条，完成的条目放到 finished_improvement.md 中归档；35-100 已迁移归档）

103. ✅ pending_decisions.md B.5/B.7 两条：dialogue 分片 overlap 行计入字符预算（段内容含 overlap 严格 ≤ 预算，超限逐级丢弃最旧 overlap 行，最坏 1200 字符封顶到 ≤400）；query_personality 读侧逐文档宽容跳过脏 source_type（写侧核验已是严格 Literal，restore 保持 verbatim）。详见 finished_improvement.md #103。

102. ✅ pending_decisions.md A.2/A.3/A.4 三条：调度器 start 幂等（含 stop 后重启清 stop_event）+ start 挪 lifespan startup 与 stop 对称；维度模式 /deactivate、/reactivate、/delete 加归因互斥锁（拿不到锁黄字拒绝+审计，锁内包 delete 的 PG 删除+Chroma purge）；create_app 删 pg 参数统一走 graph.pg（端点与 /offline 同源）。详见 finished_improvement.md #102。

101. ✅ F-7/F-9/F-17 收尾（remaining_items.md 清零）：create_app docstring 承认 start_scheduler 仅默认装配路径生效；手动 `mr-data offline` 收敛到 guarded_offline_run(source="manual")（locked/busy 黄字提示+退出码 1，failed 退出码 1 不上栈，补齐进程内互斥与事件族）；/newsession 后台归因 failed 补黄色重试提示；scheduler.py docstring 与 offline-attribution.md #1 契约同步。详见 finished_improvement.md #101。

# 未来可选增强（计划中）

2. 更完善的日志查看/搜索 UI 或 CLI 命令。
3. graph.py 中考虑到本地运行使用的模型，例如qwen3.5:9B，目前部分结构化输出对模型的压力可能太大了。我们需要一种兼容性的模式，根据配置来决定是否用复杂的结构化输出方式。（改进项 37 已落地 `llm_structured_mode` 配置与自动降级，剩余：复杂 schema 本身的精简，如块级引用嵌套结构的简化模式）, 我说的其实是model不能完成正确的json输出，甚至连格式都不能保证的情况下。要如何降级的问题。改进37没有处理这类问题的能力。
4. 最后对话组装和生成的部分，是不是考虑做个独立codeagent？让他有更好的思考完成任务的机会，可以考虑再加上获取相关内容的能力
