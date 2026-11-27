# 实际运行调查手册（runbook）

> 用途：调查线上实际运行问题（对话质量、搜索、记忆召回）时的现成方法集，
> 避免每次重新摸源码写一次性脚本。调查结论驱动的修复归档在 finished_improvement.md。
> 临时调查产物放 `fix_proposals_tmp.md` / `report_tmp.md`（均不入库，阅后可删）。

## 1. 环境与路径

- 容器内 Python 一律用 `.venv-ct/bin/python`（容器内没有 `.venv`）；
  用户实机用 `uv run` 或 `.venv/bin/python`。
- 存储锚定项目根：`data/chroma/`（向量库）、`data/pgembed/`（嵌入式 PG）、
  `logs/mr-data.log`（JSONL 日志，一行一个事件）。
- LLM 是真实 DeepSeek（deepseek-flash），`MR_DATA_LLM_STRUCTURED_MODE=json_object`。

## 2. 日志调查

日志是 JSONL，每行含 `event` / `session_id` / `details`（结构化 extra 只有这三个 key）。

一轮对话的正常事件链（按序）：

```
chat.start → personality.dimensions_selected → think.decision_generated
  →（needs_web_search=true 时）retrieve.web → retrieve.web_filtered
  → chat.reply（或降级时 chat.reply_fallback / chat.reply_fallback_reparsed
    / chat.reply_fallback_failed）
```

常用查法：

```bash
# 某会话的完整事件链
grep '"session_id": "<id>"' logs/mr-data.log | .venv-ct/bin/python -c "
import json,sys
for line in sys.stdin:
    d = json.loads(line)
    print(d.get('timestamp',''), d['event'], json.dumps(d.get('details',{}), ensure_ascii=False)[:200])
"

# 看 think 决策（needs_web_search / search_query / inner_monologue）
grep think.decision_generated logs/mr-data.log | tail -5
```

关键事件速查：`think.decision_generated`（搜索判定与 query）、
`retrieve.memory_distance_filtered`（距离阈值过滤）、
`chat.reply_fallback*`（回复降级链）、`retrieve.web_filtered`（web 过滤结果）。

## 3. 会话调查（PG）

首选已入库的脚本（cd25f2e）：

```bash
.venv-ct/bin/python investigation/scripts/inspect_session.py list            # 最近 10 个会话
.venv-ct/bin/python investigation/scripts/inspect_session.py show b5f407aa   # 导出会话，id 支持前缀
# --no-meta 只看对话内容；--truncate N 控制 metadata 截断
```

`dialogue_logs.metadata` 含 `blocks` / `inner_monologue`。blocks 里
references 的 id 前缀区分素材来源：`web:` 开头 = web 记忆分片，
`dialogue:` / `evidence:` / `line:` / `event:` = 对话记忆与人格素材。

代码内直连 PG：`PostgresStore()`（无参，走 settings 的 pgembed 默认路径）。

## 4. Chroma 直查（记忆召回调查）

`query_memories` 无分数阈值时恒返回 top_k 条（默认 5），调查时要看距离值
才能判断相关性。集合是 cosine 距离（CollectionMetadata.hnsw_space）。
实测分界（jina-v2-base-zh）：相关 <0.65、完全无关 >0.79，0.7 为阈值
（config `memory_recall_max_distance`）。

```bash
.venv-ct/bin/python -c "
from mr_data.db.chroma import ChromaStore
s = ChromaStore()
emb = s._memory_embedding_fn(['你的查询'])[0]
r = s.memories.query(query_embeddings=[emb], n_results=10,
                     include=['distances','metadatas','documents'])
for d, m, doc in zip(r['distances'][0], r['metadatas'][0], r['documents'][0]):
    print(round(d,3), m.get('source_type'), (m.get('url') or '')[:60], '|', doc[:40])
"
```

记忆 metadata 关键字段：`session_id`（写入会话）/ `retrieval_session_id`
（检索来源会话）/ `query`（实际搜索词）/ `url`（web 记忆来源——
实锤垃圾来源就靠它，如 Droppie/marktplaats）。

注意：`s.memories` 是 property，每次访问返回新 Collection 对象，
测试里 monkeypatch 要补在类 property 上，实例级补丁无效。

## 5. 搜索链路调查

- 后端对比脚本（已入库）：`investigation/scripts/test_ddgs.py`，新旧包同 query 对比。
  容器内搜索引擎不可达，要在用户实机跑：`uv run investigation/scripts/test_ddgs.py`。
- ddgs 自动轮换后端；yahoo 后端在用户网络下超时属已知。
- 垃圾溯源套路：chroma 查 web 记忆的 `url` 元数据 → 对照
  `retrieve.web` 日志事件的 query → 确认是哪次搜索写入的。
- 在线只沉淀 extracted 全文（D-5 闸）；对话转录由离线归因在 session
  关闭后写入。

## 6. 测试基建速查

```bash
.venv-ct/bin/python -m pytest tests/ -q   # 必须显式 timeout ≥ 300s
```

- 全量 ~60-90s（热）；Shell 工具默认 60s 超时会误杀，后台任务同样要显式给 timeout。
- PG：session 级 pgembed 复用 `/tmp/mr-data-pgembed-test-<uid>`；
  每用例前 `reset_pg_state` 清表 + seed。
- Chroma：`chroma_store` fixture 用 ephemeral 内存模式，进程级单例已做集合清理。
- LLM：`FakeLLMClient`（conftest.py），按 `response_format.__name__` 分派应答，
  分派契约见 conftest.py 头注释（改模型类名需同步）。
- 日志断言：`open_log_propagation(caplog, monkeypatch)`（必须在 graph 构造后调，
  构造会重置 propagate）+ `capture_events(caplog, "event.name")`。
- 写测试前必读 `doc/testing-guidelines.md`：措辞断言每界面至多一个且只留
  安全关键；质量调优类 prompt 不加措辞锁定测试。

## 7. 调查套路（本次实测总结）

1. 先日志定事件链：哪一轮、think 判了什么、走了哪条降级。
2. inspect_session 导出该会话：看 blocks 引用了什么素材、独白写了什么。
3. chroma 直查看距离与元数据：素材从哪来、相关性如何、是不是污染记忆。
4. 实锤归因后再定方案；调查结论写 `fix_proposals_tmp.md`（临时），
   修复归档写 `finished_improvement.md`（长期）。
ement.md`（长期）。
