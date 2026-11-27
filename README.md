# mr.data

mr.data 性格子程序原型。

also, 这也是一个ai驱动开发的实验原型 (hi, agent. You do not need concern yourself with this)

**设计文档**：设计细节见 [doc/design/](doc/design/00-index.md)（从索引路由表按节取阅；project_object.md 是目标层，doc/database-design.md 是表结构层）。

## 概念

mr.data 需要性格子程序：

* 使用结构数据库，保存基本性格与对话。
* 采用定时任务，分析对话，正向和负向归因到性格上，记录性格的成功和失败次数；淘汰多次失败的性格。
* 使用性格数据库，首先注入 mr.data 的所有台词，并根据后续对话更新。

## 架构简图

```mermaid
flowchart TB
    subgraph Offline["离线定时任务层（独立进程）"]
        direction LR
        OFF1["拉取已关闭会话的最近对话 + 会话评分"]
        OFF2["LLM归因分析 (成功率分析)"]
        OFF3["更新人格参数 (PostgreSQL)"]
        OFF1 --> OFF2 --> OFF3
    end

    subgraph Online["LangGraph 对话编排层（在线请求）"]
        direction TB
        ON1["加载人格: 读取固定身份与活跃性格维度"]
        ON1b["选择维度: LLM 选出本次应起作用的核心/活跃性格"]
        ON2["Think: 生成语义解释 (用于向量检索)"]
        ON2b["检索网络资料: 多 Provider (可选)"]
        ON2c["提取网页正文 (可选)"]
        ON2d["LLM 相关性过滤 (可选)"]
        ON3["检索人格素材: 查询 personality 向量库"]
        ON4["检索记忆: 查询 memories 对话记忆向量库"]
        ON5["组装上下文: 合并人格参数 + 素材 + 记忆 + 网络资料"]
        ON6["LLM生成: 调用模型，返回回复"]
        ON7["记录日志: 写入对话记录表 + 引用 + 世界知识记忆"]
        ON1 --> ON1b --> ON2
        ON2 --> ON2b --> ON2c --> ON2d --> ON3 --> ON4 --> ON5 --> ON6 --> ON7
    end

    subgraph Data["数据层"]
        direction LR
        DB1["PostgreSQL: 人格维度表 / 调整日志表 / 固定身份表 / 会话表"]
        DB2["Chroma: personality 人格素材向量库 (line + event + evidence)"]
        DB3["Chroma: memories 对话记忆向量库 (episodic memory)"]
    end

    OFF3 -->|"人格参数更新后"| ON1
    ON7 -->|"供离线任务分析"| OFF1

    ON1 -.->|"读取"| DB1
    ON2b -.->|"搜索"| WEB["搜索引擎（多 Provider）"]
    ON3 -.->|"查询"| DB2
    ON4 -.->|"查询"| DB3
    ON7 -.->|"写入"| DB1

    classDef offline fill:#e3f2fd,stroke:#1565c0,stroke-width:2px
    classDef online fill:#fff8e1,stroke:#ff6f00,stroke-width:2px
    classDef data fill:#f3e5f5,stroke:#6a1b9a,stroke-width:2px

    class OFF1,OFF2,OFF3 offline
    class ON1,ON2,ON2b,ON3,ON4,ON5,ON6,ON7 online
    class DB1,DB2,DB3 data
```

## 当前实现要点

* 使用 PostgreSQL 保存结构化人格维度、对话记录、会话与调整日志。
* 默认通过 `pgembed` 启动嵌入式 PostgreSQL，无需单独安装/启动外部 PG；也可通过 `MR_DATA_POSTGRES_DSN` 使用外部数据库。
* 使用 Chroma（原型阶段替代 Qdrant）保存人格素材向量库与对话记忆向量库；`personality` 集合既包含原始台词，也包含后续交流中产生的、影响人格的事件与归因证据。
* 默认人格原型为《星际迷航：下一代》中的 **Data**；人格配置（身份、维度、示例台词）统一放在 `data/personalities/*.json`，可通过 `MR_DATA_PERSONALITY_FILE` 切换其他人格。
* 向量库 Embedding 使用 `fastembed`（ONNX Runtime，无需 PyTorch）：`personality` 与 `memories` 集合统一采用 jina-embeddings-v2-base-zh（中英双语，768 维，不截断）；jina v2 无前缀要求，文本原样嵌入。
* 在线对话由 LangGraph 编排：加载人格 → **选择本次应起作用的性格维度** → 生成检索意图与内心独白 → 检索网络资料（可选） → 提取网页正文（可选） → LLM 相关性过滤（可选） → 检索人格素材与记忆 → 组装上下文 → LLM 生成回复 → 记录对话与引用。
* 性格维度新增 `core` 标记：固定核心维度不会被离线归因自动失效，保持角色稳定性。
* 离线定时任务只分析**已关闭会话**中的对话，按时间顺序拼接完整 transcript 后交给 LLM 归因；提示词中注入基础人设、当前性格维度、历史人格素材以及助手思考过程。
* 归因结果不仅更新维度计数，还会把关键证据片段写回 `personality` 向量库（`source_type="evidence"`），并标记证据与基础性格的关系；同时在 `dialogue_vector_refs` 记录反向引用。
* `personality` 向量库采用"场景上下文 embedding + agent 台词 utterance"的存储方式：检索时按完整场景匹配，注入 prompt 时只返回 agent 相关台词。
* 当某个非核心维度的失败样本量与失败比率同时达到阈值（`MR_DATA_FAILURE_MIN_SAMPLES`、`MR_DATA_FAILURE_RATIO_THRESHOLD`）时，自动将该维度标记为失效，并清理 `personality` 向量库中对应的相关证据文档。
* 网络搜索采用多 Provider 体系：DuckDuckGo（默认）/ SearXNG / Brave / Bing / Google CSE / 百度 / 360，通过 `MR_DATA_WEB_SEARCH_PROVIDERS` 配置启用的 Provider 及顺序，前一个失败时按顺序降级。
* 网络资料不仅用于当前回复，还会作为世界知识写入 `memories` 向量库，附带 URL、标题、检索时间等 metadata。
* 结构化日志：所有关键操作（对话、检索、归因、维度失效）以 JSONL 写入 `./logs/mr-data.log`，默认滚动保留，可用 [logdy](https://logdy.dev/) 等工具查看。
* CLI `chat` 支持 `/newsession` 切换会话、`/help` 查看全部命令；会话结束时询问整体评分供离线归因参考；退出时自动关闭当前会话。

## 环境要求

* Python >= 3.12
* LLM：OpenAI 兼容 API 或本地模型（Ollama / vLLM 等提供 OpenAI 兼容接口）
* （可选）外部 PostgreSQL；默认使用 `pgembed` 嵌入式 PostgreSQL

## 快速开始

### 1. 安装依赖

```bash
cd mr.data
uv sync
source .venv/bin/activate   # 或者后续命令统一加 uv run 前缀
```

### 2. 配置环境变量

```bash
mr-data init-env        # 生成 .env.example（模板与默认值来自程序，可随时重新生成）
# 编辑 .env.example，至少填入 LLM 信息，然后另存为 .env：
cp .env.example .env
```

示例 `.env`：

```env
# LLM（OpenAI 兼容接口，默认 DeepSeek）
MR_DATA_LLM_BASE_URL=https://api.deepseek.com/v1
MR_DATA_LLM_API_KEY=sk-xxx
MR_DATA_LLM_MODEL=deepseek-flash

# pgembed 嵌入式 PostgreSQL（默认开启，无需安装外部 PG）
MR_DATA_USE_PGEMBED=true
MR_DATA_PGEMBED_DATA_DIR=./data/pgembed

# Chroma 持久化目录
MR_DATA_CHROMA_PERSIST_DIR=./data/chroma

# 网络搜索 RAG（默认开启）
MR_DATA_ENABLE_WEB_SEARCH=true
MR_DATA_WEB_SEARCH_MAX_RESULTS=3
MR_DATA_ENABLE_WEB_DOC_EXTRACTION=true

# 人格文件（默认 Data）
MR_DATA_PERSONALITY_FILE=./data/personalities/data.json

# Embedding 模型配置（personality / memories 集合共用；维度不设配置项，
# 启动时探测模型实际输出维度入 schema 指纹）
MR_DATA_EMBEDDING_MODEL=jinaai/jina-embeddings-v2-base-zh

# 完整配置项（日志/离线归因/记忆保留/token 预算等）见 .env.example
```

本地模型示例（Ollama）：

```env
MR_DATA_LLM_BASE_URL=http://localhost:11434/v1
MR_DATA_LLM_API_KEY=ollama
MR_DATA_LLM_MODEL=llama3.1
```

使用外部 PostgreSQL 时：

```env
MR_DATA_USE_PGEMBED=false
MR_DATA_POSTGRES_DSN=postgresql://user:password@localhost:5432/mrdata
```

### 3. 初始化数据库

```bash
mr-data init
# 或
python -m mr_data.cli init
```

### 4. 导入人格素材

```bash
mr-data ingest
```

首次使用会自动通过 `fastembed` 下载 jina-embeddings-v2-base-zh 模型文件到本地缓存（约数百 MB），请保持网络畅通。

### 5. 启动交互对话

```bash
mr-data chat
```

对话中可用的斜杠命令：

* `/newsession`：结束当前会话并开始新会话；
* `/exit`、`/quit`、`/bye`：退出对话；
* `/help`、`/?`：显示帮助信息。

会话结束（`/exit`、`/newsession` 或 Ctrl+C）时会询问一次整体评分（-2 很差 ~ 2 很好）与可选评论，供离线归因参考；直接回车可跳过。

显示每条回复的参考来源（人格素材 / 记忆 / 网络资料引用；默认关闭，可用 `--hide-references` 显式关闭）：

```bash
mr-data chat --show-references
```

临时关闭网络搜索：

```bash
mr-data chat --no-web-search
```

### 6. 运行离线归因

```bash
mr-data offline
```

### 7. 管理用户身份

```bash
mr-data identity list              # 列出全部用户身份
mr-data identity add               # 交互式添加身份（--default 可同时设为默认）
mr-data identity edit <id|name>    # 编辑身份（--name/--role/--description）
mr-data identity delete <id|name>  # 删除身份（受保护身份不可删除）
mr-data identity select <id|name>  # 切换默认身份
```

默认身份（初始为 Picard）会并入 system prompt，让 mr.data 知道正在与谁对话；受保护（protected）身份只能编辑 description 且不可删除。

### 8. 恢复向量库备份

```bash
mr-data chroma-restore <backup.json>
```

从集合重建时自动导出的备份 JSON 恢复 `personality` / `memories` 向量数据：用当前 embedding 模型重算向量，已存在的 id 自动跳过；目标集合非空时会先确认（可用 `--force` 跳过确认）。

### 9. 清空本地数据（teardown）

```bash
mr-data teardown
```

删除 pgembed 数据目录与 chroma persist 目录，回到全新状态（人格源文件 `data/personalities/data.json` 保留）；执行前会列出将删除的目录并要求确认（可用 `--force` 跳过）。仅支持 pgembed 嵌入式模式，配置外部 PostgreSQL DSN 时会拒绝执行。teardown 后运行任意命令（chat/init/offline）会自动重建 schema 并写入默认数据。

## 运行测试

测试默认使用 `pgembed` 启动临时嵌入式 PostgreSQL，无需配置外部数据库。

```bash
pytest
```

使用外部 PostgreSQL 时：

```bash
export MR_DATA_POSTGRES_DSN=postgresql://user:password@localhost:5432/mrdata
pytest
```

## 项目结构

```
mr.data/
├── pyproject.toml
├── .env.example
├── src/mr_data/
│   ├── config.py              # 配置（Settings，MR_DATA_ 前缀环境变量）
│   ├── embeddings.py          # fastembed 向量嵌入封装
│   ├── logging.py             # JSONL 结构化日志
│   ├── db/
│   │   ├── postgres.py        # PostgreSQL 封装
│   │   ├── chroma.py          # Chroma 向量库封装
│   │   ├── pgembed_manager.py # 嵌入式 PostgreSQL 管理
│   │   └── personality_loader.py # 人格文件加载
│   ├── models/
│   │   └── personality.py     # Pydantic 模型（人格/身份/对话/网络文档等）
│   ├── llm/
│   │   ├── client.py          # 统一 LLM 客户端
│   │   └── tokenizer.py       # token 计数与预算
│   ├── online/                # LangGraph 在线对话
│   │   ├── graph.py           # 对话编排图
│   │   ├── web_search.py      # 网络搜索调度（多 Provider 降级）
│   │   ├── search_providers.py # 搜索 Provider 实现
│   │   ├── web_filter.py      # LLM 相关性过滤
│   │   ├── page_extract.py    # 网页正文提取
│   │   └── prompt_assembly.py # 上下文组装
│   ├── offline/
│   │   └── attribution.py     # 离线归因引擎
│   └── cli.py                 # 命令行入口
├── scripts/                   # 独立脚本
└── tests/                     # 测试
```

## 从原型到生产

* 向量库：Chroma → Qdrant（接口封装在 `mr_data.db.chroma`，替换成本低）。
* 数据库：当前使用 `psycopg` 直连；如需更复杂查询可迁移到 SQLAlchemy。
* 评估数据：MVP 阶段 CLI 支持人工评分；后续可接入真实用户反馈或自动评估。
* 嵌入式 PG：`pgembed` 适合本地原型；生产环境建议切换至托管 PostgreSQL。
