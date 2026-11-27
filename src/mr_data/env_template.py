"""`.env` 模板的唯一事实源：注释与条目定义都在程序内。

- 启用项（active=True）的值从 `Settings` 字段默认值派生（占位符除外），
  程序默认值变更自动反映到模板，无第二事实源；
- 注释/示例项（active=False）的值为文档性示例，随注释一并维护在下方 GROUPS；
- `render_env()` 的渲染结果与仓库根 `.env.example` 由测试保持逐字一致
  （tests/test_env_template.py），`mr-data init-env` 用同一渲染生成 `.env`。
"""

from mr_data.config import Settings

HEADER = [
    "本文件由 mr-data init-env 生成（模板与默认值来自程序 Settings，唯一事实源在 mr_data/env_template.py）。",
    "使用方法：编辑本文件后另存（改名）为 .env 生效；重新生成：mr-data init-env（会覆盖本文件）。",
]

# 启用项中不取 Settings 默认值的占位符（默认值是空串，模板需要提示用户填写）
_PLACEHOLDERS = {"llm_api_key": "your_api_key_here"}


def _default_str(field_name: str) -> str:
    if field_name in _PLACEHOLDERS:
        return _PLACEHOLDERS[field_name]
    v = Settings.model_fields[field_name].default
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list):
        import json

        return json.dumps(v)
    return str(v)


# 条目：("c", 注释文本) | ("e", ENV_KEY, 显式值或 None=取 Settings 默认, active, [条目前注释行])
# None 值仅限 active 项（从 Settings 派生）；非 active 项必须给显式示例值。
GROUPS: list[list[tuple]] = [
    [
        ("c", "LLM 配置（OpenAI 兼容接口；默认 DeepSeek，官方文档 api-docs.deepseek.com）"),
        ("e", "MR_DATA_LLM_BASE_URL", None, True, []),
        ("e", "MR_DATA_LLM_API_KEY", None, True, []),
        ("e", "MR_DATA_LLM_MODEL", None, True, []),
        ("e", "MR_DATA_LLM_STRUCTURED_MODE", "auto", False, [
            "结构化输出模式：auto（三级降级链 parse → json_object → prompt）/ parse（仅原生解析）/ json_object（仅 JSON 模式，DeepSeek 等不支持原生 parse 的端点可钉死此档跳过探测）/ prompt（仅 schema-in-prompt）",
            "仅允许这四个值，其他值（含等号后留空）启动即报错",
            "auto 档降级标记只管本轮，每轮 chat 入口重新探测；确认端点真不支持时的显式出口是 prompt 档",
        ]),
    ],
    [
        ("e", "MR_DATA_POSTGRES_DSN", "postgresql://user:password@localhost:5432/mrdata", False, [
            "PostgreSQL DSN。优先级：显式 DSN > pgembed。",
            "留空且 MR_DATA_USE_PGEMBED=true 时使用嵌入式 PostgreSQL；",
            "若 USE_PGEMBED=false 且未设 DSN 会运行时报错。",
        ]),
    ],
    [
        ("e", "MR_DATA_DATA_DIR", "/path/to/data", False, [
            "数据根目录（默认锚定项目根：<项目根>/data，与运行目录无关）。",
            "注意：显式设置的相对路径仍相对当前工作目录（CWD）；等号后留空等同未设置，走默认。",
        ]),
    ],
    [
        ("c", "pgembed 嵌入式 PostgreSQL（未配置外部 DSN 时的默认方式）"),
        ("c", "默认 <data_dir>/pgembed；等号后留空等同未设置，走默认"),
        ("e", "MR_DATA_USE_PGEMBED", None, True, []),
        ("e", "MR_DATA_PGEMBED_DATA_DIR", "./data/pgembed", False, []),
    ],
    [
        ("e", "MR_DATA_CHROMA_PERSIST_DIR", "./data/chroma", False, [
            "Chroma 持久化目录（默认 <data_dir>/chroma；留空等同未设置）",
        ]),
    ],
    [
        ("e", "MR_DATA_PERSONALITY_FILE", "./data/personalities/data.json", False, [
            "人格文件配置（默认 <data_dir>/personalities/data.json；留空等同未设置）",
        ]),
    ],
    [
        ("c", "向量库 embedding 配置（personality / memories 集合共用同一模型；"),
        ("c", "jina v2 无 query/document 前缀要求）"),
        ("e", "MR_DATA_EMBEDDING_MODEL", "jinaai/jina-embeddings-v2-base-zh", False, []),
        ("e", "MR_DATA_EMBEDDING_CACHE_DIR", "./data/fastembed_cache", False, [
            "fastembed 模型缓存目录（默认 <data_dir>/fastembed_cache）",
        ]),
        ("e", "MR_DATA_EMBEDDING_MAX_TOKENS", "512", False, [
            "嵌入截断上限（token）：fastembed 读取模型 tokenizer_config.json 的 model_max_length",
            "静默截断超长输入，代码无法覆盖；换模型或 patch tokenizer_config 时须同步修改",
        ]),
        ("e", "MR_DATA_CHROMA_RECREATE_ON_MISMATCH", "true", False, []),
    ],
    [
        ("c", "日志配置（JSONL，滚动保留；log_dir 默认 <项目根>/logs；留空等同未设置）"),
        ("e", "MR_DATA_LOG_DIR", "./logs", False, []),
        ("e", "MR_DATA_LOG_LEVEL", None, True, []),
        ("e", "MR_DATA_LOG_MAX_BYTES", None, True, []),
        ("e", "MR_DATA_LOG_BACKUP_COUNT", None, True, []),
        ("e", "MR_DATA_LOG_TO_STDOUT", None, True, []),
    ],
    [
        ("c", "网络搜索 RAG（默认开启）"),
        ("e", "MR_DATA_ENABLE_WEB_SEARCH", None, True, []),
        ("e", "MR_DATA_WEB_SEARCH_MAX_RESULTS", None, True, []),
        ("e", "MR_DATA_WEB_SEARCH_PROVIDERS", '["duckduckgo"]', False, [
            "搜索 Provider 及尝试顺序（前一个失败时按顺序降级）；",
            "可选值：duckduckgo / searxng / brave / bing / google_cse / baidu / qihoo360",
        ]),
        ("c", "各 Provider 所需的地址 / 密钥（仅启用对应 Provider 时需要）"),
        ("e", "MR_DATA_SEARXNG_BASE_URL", "", False, []),
        ("e", "MR_DATA_BRAVE_API_KEY", "", False, []),
        ("e", "MR_DATA_BING_API_KEY", "", False, []),
        ("e", "MR_DATA_GOOGLE_API_KEY", "", False, []),
        ("e", "MR_DATA_GOOGLE_CSE_ID", "", False, []),
        ("c", "网页正文提取"),
        ("e", "MR_DATA_ENABLE_WEB_DOC_EXTRACTION", None, True, []),
        ("e", "MR_DATA_WEB_EXTRACT_MAX_PAGES", None, True, []),
        ("e", "MR_DATA_WEB_EXTRACT_MAX_LENGTH", None, True, [
            "正文归档级上限（Tika 100K / Claude Code 100KB 锚点），截断带省略标记",
        ]),
        ("e", "MR_DATA_WEB_FILTER_MAX_TOKENS", "32768", False, [
            "filter_web_docs 整份 prompt（system+user_input+page_content）token 总预算；",
            "超额时纯头部截发给 LLM 的副本（源数据不动）并记 web.filter_prompt_truncated",
        ]),
    ],
    [
        ("c", "离线归因配置"),
        ("e", "MR_DATA_OFFLINE_BATCH_SIZE", None, True, []),
        ("e", "MR_DATA_OFFLINE_MAX_SESSION_LOGS", None, True, []),
        ("e", "MR_DATA_OFFLINE_MAX_ATTRIBUTION_ATTEMPTS", "3", False, [
            "单会话归因失败重试上限：达到后该会话未处理日志置为已处理（死信），",
            "记 offline.session_dead_lettered 日志，不再无限重试",
        ]),
        ("e", "MR_DATA_OFFLINE_MAX_DELTAS_PER_SESSION", "3", False, [
            "单会话归因落库的最大 delta 条数",
        ]),
        ("e", "MR_DATA_ENABLE_DIMENSION_DEDUP", "true", False, [
            "新建性格维度前的 LLM 重合判断（防维度膨胀）",
        ]),
        ("e", "MR_DATA_OFFLINE_SCHEDULE_CRON", "0 * * * *", False, [
            "chat 内嵌离线归因定时调度的 cron 串（5 段标准格式，UTC，默认每小时整点）；",
            "非法串启动时告警并降级为不启用调度",
        ]),
        ("e", "MR_DATA_PERSONALITY_RETRIEVAL_TOP_K", None, True, []),
        ("c", "维度停用参数：总样本量（success+failure）达到 MR_DATA_FAILURE_MIN_SAMPLES 后，"),
        ("c", "若失败比率超过 MR_DATA_FAILURE_RATIO_THRESHOLD 则停用该非核心维度。"),
        ("e", "MR_DATA_FAILURE_MIN_SAMPLES", None, True, []),
        ("e", "MR_DATA_FAILURE_RATIO_THRESHOLD", None, True, []),
    ],
    [
        ("c", "对话记忆配置"),
        ("e", "MR_DATA_MEMORY_DIALOGUE_RETENTION_DAYS", "90", False, [
            "对话记录保留天数",
        ]),
        ("e", "MR_DATA_MEMORY_MIN_RECALL_COUNT", "3", False, [
            "记忆被检索命中的最低次数门槛（达到即获得保留免疫，不因超期被清理）",
        ]),
        ("e", "MR_DATA_MEMORY_RETRIEVAL_TOP_K", "5", False, [
            "记忆检索返回条数",
        ]),
        ("e", "MR_DATA_ENABLE_MEMORY_RELEVANCE_FILTER", "false", False, [
            "记忆检索的 LLM 相关性过滤（默认关闭）",
        ]),
        ("c", "离线写入记忆向量库的分段：每段字符预算 / 段间重叠行数"),
        ("c", "字符预算按 1 字 ≈ 1 token 保守口径，不得超过 MR_DATA_EMBEDDING_MAX_TOKENS，否则启动报错"),
        ("e", "MR_DATA_MEMORY_DIALOGUE_CHUNK_CHARS", "400", False, []),
        ("e", "MR_DATA_MEMORY_DIALOGUE_CHUNK_OVERLAP_LINES", "2", False, []),
        ("c", "web 记忆入库分片：每片字符预算 / 片间重叠字符（≤10%，切口句读优先）"),
        ("c", "字符预算同口径不得超过 MR_DATA_EMBEDDING_MAX_TOKENS，否则启动报错"),
        ("e", "MR_DATA_MEMORY_WEB_CHUNK_CHARS", "400", False, []),
        ("e", "MR_DATA_MEMORY_WEB_CHUNK_OVERLAP_CHARS", "40", False, []),
        ("e", "MR_DATA_MEMORY_RELEVANCE_FILTER_MAX_TOKENS", "32768", False, [
            "记忆相关性过滤 prompt（system+user_input+记忆列表）token 总预算；",
            "超额时按条数等比压缩每条展示文本（源 doc 不动）并记 retrieve.memory_filter_prompt_truncated",
        ]),
    ],
    [
        ("c", "对话行为配置"),
        ("e", "MR_DATA_SHOW_REFERENCES", "false", False, [
            "是否在 CLI 回复后显示参考来源（也可用 mr-data chat --show-references 临时开启）",
        ]),
        ("e", "MR_DATA_DIALOGUE_STATE_MESSAGE_TURNS", "10", False, [
            "DialogueState 中保留的最近对话轮数",
        ]),
    ],
    [
        ("c", "token 预算配置"),
        ("e", "MR_DATA_TOKENIZER_MODEL", "cl100k_base", False, [
            "LLM 上下文 tokenizer（tiktoken 编码名；留空回退 cl100k_base）",
        ]),
        ("e", "MR_DATA_LLM_CONTEXT_TOKEN_LIMIT", "30000", False, [
            "LLM 上下文 token 上限",
        ]),
    ],
    [
        ("c", "HTTP server（chat HTTP API，agent 驱动对话生命周期；仅绑定回环的本地工具，v1 无鉴权）"),
        ("e", "MR_DATA_SERVER_HOST", "127.0.0.1", False, [
            "留空回退 127.0.0.1，防止空串静默绑定 0.0.0.0",
        ]),
        ("e", "MR_DATA_SERVER_PORT", "8080", False, []),
    ],
]


def render_env() -> str:
    """渲染 .env 模板文本（.env.example 与 init-env 共用）。"""
    lines: list[str] = ["# " + h for h in HEADER]
    for group in GROUPS:
        lines.append("")
        for item in group:
            if item[0] == "c":
                lines.append(f"# {item[1]}")
                continue
            _, key, value, active, comments = item
            for c in comments:
                lines.append(f"# {c}")
            if value is None:
                value = _default_str(key.removeprefix("MR_DATA_").lower())
            lines.append(f"{key}={value}" if active else f"# {key}={value}")
    return "\n".join(lines) + "\n"
