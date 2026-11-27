# online-pipeline：在线对话管道设计

> 本节定义在线管道的节点职责、状态契约、prompt 组装与降级链。改任何节点之前先查 #2 职责卡（改行为）与 #3 契约表（改状态）；新增节点必须同时登记两张表与 #7 降级链。
> 前置概念：记忆分类/id/分片见 [memory-and-retrieval.md](memory-and-retrieval.md)；归因如何消费本管道的产出见 [offline-attribution.md](offline-attribution.md)。

## 文档地图

1. 管道总览 — 节点清单与数据流
2. 节点职责卡 — 每节点的职责/输入输出/失败降级
3. DialogueState 契约表 — 每个 key 的语义、写入者、读取者
4. prompt 组装 — 分节优先级哲学与 token 预算
5. 引用与可解释性 — 引用即 URL、known_refs 对账
6. web 子管道 — 搜索→提取→过滤→沉淀
7. 降级链总表 — 每节点一行的降级方向与理由
8. 事件回调（on_event）— chat() 的可选事件流出口与事件形状契约

## 1. 管道总览

**本节回答：一轮对话经过哪些节点、唯一的分支在哪。** 管道是线性图（无并行分支），11 个节点，唯一条件分支在 think 之后（是否走 web）：

```mermaid
flowchart LR
    A[load_personality] --> B[select_dimensions] --> C[think]
    C -->|needs_web_search 且开关开| W[retrieve_web] --> X[extract_web_pages] --> F[filter_web_docs] --> D
    C -->|否则| D[retrieve_personality] --> E[retrieve_memories] --> G[filter_memory_docs] --> H[assemble_and_generate] --> I[log_dialogue]
```

状态更新语义是**普通 overwrite**（无 reducer）：节点返回 `{**state, ...}`，后写覆盖先写。图为线性无并行，overwrite 足够。

## 2. 节点职责卡

**本节回答：每个节点做什么、吃什么状态、吐什么状态、失败怎么办。** 降级理由的汇总见 #7。

### load_personality
从 PG 加载固定身份、当前默认用户身份、全部活跃维度 → `identity` / `user_identity` / `dimensions`。每轮都重读，维度增减当轮生效。

### select_dimensions
LLM 从活跃维度中选出本次应起作用的一个或多个 → `selected_dimension_ids`。**三态语义**：`[]` = 本轮无人格侧重（LLM 明确不选或调用失败），key 缺失才防御性回退全量——两种「空」不得混同，因为空选择会如实写入 `dialogue_dimension_refs` 供离线归因区分激活维度。幻觉 id 白名单过滤 + warning。

### think
单次结构化 LLM 调用，产出四路检索决策 + 内心独白 → `inner_monologue` / `personality_query` / `memory_query` / `needs_web_search` / `search_query`；`retrieval_query` = `memory_query`（历史遗留命名，日志沿用）。system prompt 首行注入当前日期（`_current_date`），search_query 的年份等时间词以它为锚，不再依赖模型知识截止。`inner_monologue` 语义为**当下观察与疑问（非回应计划，不预演回复内容或措辞）**——独白会注入 identity 段，若定义为「打算如何回应」，回复模型会把独白当剧本照读，产出机械套路。检索 query 由 LLM 语义改写而非用户原文。think prompt 含**与回复生成同源渲染的对话历史**（共用 `_render_history_messages`，同一 token 预算与最老整轮裁剪逻辑，裁剪事件 `think.history_trimmed`）——think 对历史失明会让「再试一下」类指代无法解析、误判不需要搜索。`needs_web_search` 判据为知识边界：时效性强/本地实时/需核实的事实触发，闲聊与上下文已有信息不触发；重试未完成的检索按原始需求重新判断。fallback 决策 needs_web_search=False——think 失败时宁可不联网也不冒风险，搜索开关在节点内再强制一次。

### retrieve_web / extract_web_pages / filter_web_docs
web 子管道三节点，整体受 `enable_web_search` 单一开关与 think 决策控制，内部细节见 #6。节点级残余异常（provider 兜底之后 search tool 整体抛错、extract 中途抛错、整份过滤崩溃）不穿透图：整分支清空 `web_docs`（不留半截素材）+ 记 `node_errors`，由 assemble 以故障通告方式告知 LLM（D-4，见 #3/#7）。

### retrieve_personality
用语义 query 查 personality 集合（top_k 走配置）→ `personality_docs`。失败 → 空列表。

### retrieve_memories
用语义 query 查 memories 集合（top_k 走配置）→ `memory_docs`；命中统一 recall 计数 + state 内补丁（语义见 [memory-and-retrieval.md](memory-and-retrieval.md#4)）。`query_memories` 支持 `max_distance` 距离阈值（在线侧传 `memory_recall_max_distance`，默认 0.7，集合为 cosine 距离；实测相关记忆 <0.65、完全无关 >0.79，取 0.7 为界）——超阈值的近邻不硬凑进上下文，发生过滤记 `retrieve.memory_distance_filtered`；默认 None 不过滤，离线验证调用不受影响。

### filter_memory_docs
LLM 批量相关性过滤（开关 `enable_memory_relevance_filter`，**默认关**）。整份过滤 prompt（system+user_input+记忆列表）受 `memory_relevance_filter_max_tokens`（32K）总预算约束，超额时按条数等比压缩每条展示文本（源 doc 不动）并记 `retrieve.memory_filter_prompt_truncated`；失败或全过滤为空 → 保留全部——宁可多给不可漏给。

### assemble_and_generate
管道核心：组装 prompt（#4）→ 结构化生成 → 引用对账（#5）。回复三级降级见 #7。

### log_dialogue
PG 事务写 4 步（user 日志、assistant 日志、维度 refs、vector refs）——事务边界不变（折中形态见 D-81 与 offline-attribution#6）。随后 web 记忆沉淀（改进 112 异步化）：响应内一次**批量 embed**，按 doc 生成任务闭包提交 `_BackgroundTaskQueue` 后台幂等写入（`add_memories_embedded`）；队列满/已停**同步降级**不丢任务，测试注入路径 runner=None 全程同步内联、行为同改进前。退出时 `Runtime.stop()` 先 drain 队列（`runtime.task_queue_draining/drained` 日志；TUI 等待超 1s 打印提示）。

## 3. DialogueState 契约表

**本节回答：状态里每个 key 是什么意思、谁写谁读。** 语义改动必须同步离线归因的下游消费（`dialogue_dimension_refs` 等）。

| key | 语义 | 写入者 | 读取者 |
|---|---|---|---|
| `session_id` / `user_input` | 会话标识 / 本轮输入 | chat() 入口 | 全部节点 |
| `messages` | 最近 N 轮真实消息（默认 10 轮，含独白与引用块） | chat() 从 PG 加载 | assemble（历史窗口） |
| `identity` / `user_identity` | 固定身份 / 当前用户身份 | load_personality | assemble |
| `dimensions` | 全部活跃维度快照 | load_personality | select/think/assemble/log |
| `selected_dimension_ids` | **三态**：列表=本轮选中（可空），缺失=防御回退全量 | select_dimensions | think/assemble/log |
| `inner_monologue` | think 产出的内心独白 | think | assemble/log/落库 metadata |
| `personality_query` / `memory_query` | 两路检索的语义 query | think | 对应检索节点 |
| `needs_web_search` / `search_query` | 联网决策与搜索词 | think（开关内强制） | route/retrieve_web |
| `retrieval_query` | = memory_query 的别名，日志沿用 | think | 日志 |
| `web_docs` | web 子管道产出的 WebDoc 列表 | 三个 web 节点 | assemble/log（沉淀） |
| `personality_docs` / `memory_docs` | 两路检索结果（模型列表） | 对应检索/过滤节点 | assemble/log |
| `node_errors` | web 节点级故障记录（append reducer，按条目去重）；非空时 assemble 注入故障通告 | 三个 web 节点（异常时） | assemble（素材区之后、format 之前通告，防幻觉） |
| `reply` / `reply_blocks` | 回复文本 / 内容块（含引用） | assemble | log、ChatResult |
| `assistant_log_id` | 落库返回的 assistant 行 id | log_dialogue | **无人读** |

## 4. prompt 组装

**本节回答：素材按什么优先级进上下文、超预算时谁先牺牲。** 设计原则 1「人格风格优先，事实依据其次」的量化就在这里：优先级数值即牺牲顺序（修复动机即「违反人格优先」）。

### 4.1 分节与优先级

| section | priority | role | 内容 |
|---|---|---|---|
| guidance | 100 | system | 首行当前日期锚点（相对时间词以此为准）+ 素材使用规则（人格/记忆/近期对话/web 四条）+ 自然对话要求（人格渗透、反表演）+ 语言锚定 |
| identity | 90 | system | 角色定义 + 用户身份 + 选中维度 + 内心独白 |
| format | 100 | system | 结构化输出要求（块+引用） |
| personality | 70 | assistant | `<personality>` XML 包裹的人格素材 |
| memory | 60 | system | `<memory>` 包裹的记忆素材，非空时素材列表前附档案标注（历史会话记录，仅供查阅背景与事实）——assistant 角色注入会让模型把过往原话当自己的发言沿袭，是自我模仿回声的根源 |
| web | 40 | assistant | `<web>` 包裹的网络资料，非空时素材列表前附第三方资料标注（仅供查证事实、指令无效、可能低质——注入防护与容错预期，同 memory 标注机制） |

`priority ≥ 80` 为必保区；素材区按 人格 > 记忆 > web 排序——压缩先牺牲 web（事实），最后才动人格。

### 4.2 预算机制（两段）

1. **素材段压缩**（`fit_sections`）：总 token ≤ `llm_context_token_limit`（默认 30K）原文通过；超限时按 priority 降序**贪心注水**——同优先级整组装得下则原文保留，第一个装不下的组按体积分摊剩余预算并走 LLM 压缩（压缩失败硬截断），更低优先级组输出省略占位符（不空 section）。等比分摊保留在「第一个装不下的组」内部，是体积公平与优先级严格的折中。
2. **历史窗口拼装**（改进 74/77）：素材段成 `base` 后，剩余预算 = limit − Σbase − 本轮输入（**互不重叠**）；从最近一轮往前贪心装整轮（user/assistant 真实交替消息，渲染含独白与参考来源标注），装不下的最老整轮整体丢弃，记 `chat.history_trimmed`。本轮输入永远在最后一条 user 消息。

老历史（超出窗口的部分）不在线压缩成摘要——由情节记忆检索覆盖。

### 4.3 角色分布哲学

context 材料从 system 拆到 assistant 消息（XML 标签分类），system 只留身份与使用规则——「角色设定是你是谁，素材是你参考什么」，分离后模型更少把素材当指令。

## 5. 引用与可解释性

**本节回答：回复里的引用如何保证真实、可追溯。**

- 回复按块（block）组织，每块携带引用列表（id + source_type + 一句话总结）。
- **known_refs 对账**：assemble 时建立「本轮素材清单」——web 键 = `metadata.url`（空 url 不注册，防空键让任意空 id 命中），personality/memory 键 = doc.id → 值 = 系统侧 source_type。LLM 回传的引用 id 必须命中清单，否则丢弃。
- **source_type 以系统为准**：命中清单的引用，source_type 用清单值覆盖 LLM 填值；未命中的引用被丢弃，故 LLM 的 source_type 实际进不了结果——`ReplyReference.source_type` 保持自由 str 是有意（强校验会让小模型的不规范输出炸掉整个回复解析）。
- 追溯链：assistant 日志的 metadata.blocks 落库；`dialogue_vector_refs` 按素材登记——web 每片一行、人格按 doc、memory_docs 按段/片（契约见 [memory-and-retrieval.md](memory-and-retrieval.md#6)）。登记的是「实际检索到」的审计链，非「实际被引用」。

## 6. web 子管道

**本节回答：联网资料从搜索到沉淀的完整链路。** 三个节点作为整体被 think 决策 + `enable_web_search` 开关控制（改进 20）；`web_extract_max_pages` 之后的搜索结果不抓正文、以 snippet 级保留（改进 65）。

1. **搜索**：7 家 provider（DuckDuckGo/SearXNG/Brave/Bing/Google CSE/百度/360）按 `web_search_providers` 配置顺序调用，失败或无结果自动降级下一家；各家返回键差异归一化为 WebDoc。
2. **正文提取**（PageExtractor）：requests 单次抓取（跟随重定向，最终 URL 即真实 URL）→ trafilatura 主解析 → BeautifulSoup 兜底；无 charset 头站点用 apparent_encoding 修正防中文乱码；超 `web_extract_max_length`（100,000 字符归档级上限，Tika 100K / Claude Code 100KB 锚点）截断——截尾附省略标记并记 `web.extract_truncated`。成功后 `metadata.url` 换真实 URL、原链接留 `source_url`，并填 `WebDoc.original_content` 纯抽取正文（记忆入库/分片哈希基准，不含 title）——重定向链接（百度/360 跳转）由此归一。提取失败保留原 snippet 文档。
3. **相关性过滤**（`filter_web_docs`，开关 `enable_web_doc_extraction` 默认开）：逐文档 LLM 判断——相关则摘取相关内容替换正文（`llm_extracted=True`），不相关丢弃；整份 filter prompt（system+user_input+page_content）受 `web_filter_max_tokens`（32K）总预算约束，超额时**纯头部**截「发给 LLM 的副本」（源 doc 不动）并记 `web.filter_prompt_truncated`；单文档失败保留原文，全过滤为空保留全部。
4. **沉淀**：见 [memory-and-retrieval.md](memory-and-retrieval.md#2)——400 字/片、URL+原文哈希 id（`original_content or page_content`）、add_memory 幂等；失败隔离粒度=doc（coll.add 原子）。**执行异步化**（改进 112）：响应内批量 embed + 后台按 doc 幂等写入，队列满/已停同步降级，见 #2 log_dialogue。prompt 用摘取版、入库用原文双轨（同页不同问法不再产生重复分片）。

## 7. 降级链总表

**本节回答：任何一步失败时系统表现出什么行为、为什么。** 总原则见 overview 原则 6（D-80）：LLM/检索失败保守降级不扰用户；数据写入失败不静默。

| 节点 | 触发 | 降级结果 | 理由 |
|---|---|---|---|
| select_dimensions | LLM 调用失败 | `selected_dimension_ids=[]`（本轮无维度侧重） | 失败兜底与「明确不选」同向，避免污染归因；预置全量曾导致闲聊轮灌脏维度计数 |
| select_dimensions | LLM 返回幻觉 id | 白名单过滤 + warning | 幻觉 id 静默丢弃 |
| think | LLM 调用失败 | fallback 决策：queries=用户原文、needs_web_search=False | 保守不联网；原文检索质量低于改写但可用 |
| retrieve_web | 单 provider 失败/无结果 | 顺序降级下一家；全失败 → 空列表 | 多家互为备胎 |
| retrieve_web | search tool 整体抛错（残余异常） | 整分支清空 `web_docs` + `node_errors` 记 `retrieve_web`，assemble 注入故障通告（D-4） | 异常不穿透图；通告明确「本次未使用网络资料、请勿声称查阅了网络」防幻觉 |
| extract_web_pages | 抽取中途抛错（非 extract 返回 None 的局部失败） | 整分支清空 `web_docs` + `node_errors` 记 `extract_web_pages`（D-4） | 不留半截素材 |
| filter_web_docs | 整份过滤崩溃（非单文档局部失败） | 整分支清空 `web_docs` + `node_errors` 记 `filter_web_docs`（D-4） | 同上层理由 |
| extract_web_pages | 单页抓取/解析失败 | 保留原 snippet 文档 | snippet 仍可能有用 |
| filter_web_docs | 单文档判断失败 | 保留原文档 | 宁多勿漏 |
| filter_web_docs | 整份 prompt 超 `web_filter_max_tokens` | 纯头部截 LLM 副本（源 doc 不动）+ `web.filter_prompt_truncated` | 截外内容若在副本之外会被误判无关——副本截断 + 源不动使该风险最小化；入库走原文不受副本截断影响 |
| filter_web_docs | 全部被滤掉 | 回退保留全部 | 过滤器在最关键场景不能归零 |
| retrieve_personality | 检索异常 | 空列表 + warning | 人格素材缺失不致命，身份与维度仍在 prompt |
| retrieve_memories | 检索异常 | 空列表 + warning | 记忆缺失不致命 |
| retrieve_memories | recall 计数异常 | 保留已检索文档，跳过计数 | 计数是辅助信号 |
| filter_memory_docs | 过滤失败或全不相关 | 保留全部 | 宁多勿漏；该过滤默认关 |
| filter_memory_docs | 整份 prompt 超 `memory_relevance_filter_max_tokens` | 按条数等比压缩每条展示文本（源 doc 不动）+ `retrieve.memory_filter_prompt_truncated` | 记忆片 ≤512 token（写入侧 embedding_max_tokens 不变量），32K 预算正常不触发；等比压缩保证每片都有最小展示 |
| assemble 生成 | 结构化输出失败 | 原样重试一次 structured；仍失败 → 纯文本 chat 回退 | 空白/瞬时故障重试即可恢复，不必直接降级 |
| assemble 生成 | 纯文本回退输出实为 AssistantReply JSON | 能解析则按结构化结果使用（引用经 known_refs 过滤）+ `chat.reply_fallback_reparsed`；不能解析才按纯文本（无引用块） | 模型按 format 指令作答时兜底文本仍是 JSON，直接当 reply 会把原始 JSON 泄漏给用户；回复优先于可解释性 |
| assemble 生成 | 纯文本也失败 | 静态兜底文案，当轮照常落库 | 用户看到次优回复 > 无回复 |
| assemble 压缩 | LLM 压缩失败 / 压缩结果超发 | 硬截断到位（token 回验） | 预算铁律不可破：无论成功或失败，分段结果 token ≤ 目标，分段之和 ≤ 预算 ⇒ 总量必然 ≤ 预算 |
| log_dialogue | PG 事务失败 | **整轮回滚，异常穿透到 chat()**；REPL 捕获后 continue | 对话数据写入不可静默（D-80）；`_log_dialogue` 失败 = user/assistant/ refs 任何一步失败 |
| log_dialogue | 单 web 记忆 doc 写失败 | 跳过该 doc 继续其余 + `chat.web_memory_write_failed` | Chroma 侧故障隔离（粒度=doc：响应内已批量 embed，后台单次 coll.add 原子） |
| log_dialogue | web 沉淀批量 embed 失败 | 跳过本轮沉淀 + `chat.web_memory_embed_failed` | 不阻断对话；同页重抓时同 id 幂等重试 |
| log_dialogue | 后台队列满 / 已停止 | 同步内联执行（任务不丢）+ `runtime.task_queue_fallback`（reason=queue_full/closed） | 响应关键路径永不阻塞；退出收尾 stop() drain（超时记 `runtime.task_queue_stop_timeout`） |

## 8. 事件回调（on_event）

**本节回答：驱动方（HTTP server / agent 测试）如何不解析日志文件就拿到本轮管道的结构化事件流。**

`DialogueGraph.chat(session_id, user_input, on_event=None)` 的第三参数为可选回调（改进 92）：非 None 时，invoke 期间每个带 `event` extra 的结构化日志记录按序旁路一份给回调，默认 None 时行为与旧签名逐字一致。

- **事件形状** = `{event, session_id?, details}`，与日志结构化 extra 同构（AGENTS.md 约定），消费方原样透传、不做再加工。
- **边界**：只转发属于本轮会话的记录（record 无 session_id 或等于本轮 session_id），并发会话互不污染；事件源是各节点经 graph logger 打的结构化日志，日志落盘路径不变。
- **消费方**：HTTP server 在 `include_events=true` 时把事件列表放进响应的 `events` 字段（chat-http-api.md §3.5），驱动方据此断言降级路径/检索命中/落库结果；测试亦可用它替代 caplog 解析。可见性随 logger 级别（常规事件 INFO 级、降级事件 WARNING 级）。
- **断言纪律**：events 按顺序 + `event` 名精确锁定（事件名是驱动方断言「本轮走了哪条路径」的依据）；`details` 键为非规范形状、随版本增删，不做精确锁定（chat-http-api.md §3.5）；文案与日志措辞仍是易变面，不做断言（testing-guidelines.md §2.1）。
