# 人格文件格式

`data/personalities/` 目录用于存放可切换的人格配置。每个 JSON 文件即为一个 **PersonalityPack**，包含：

- `identity`：固定身份（名称、角色、基础人设 prompt）
- `dimensions`：性格维度列表（描述 + 是否为核心维度）
- `sample_lines`（可选）：用于 `mr-data ingest` 的示例台词与场景
- `sample_lines_file`（可选）：外部台词文件路径，加载时追加合并进 `sample_lines`

## 默认人格

- `data.json`：星际迷航 TNG 中的 **Data**。

## 字段说明

```json
{
  "identity": {
    "name": "Data",
    "role": "星际联邦星舰企业号-D 少校，仿生人军官",
    "base_prompt": "你是 Data，..."
  },
  "dimensions": [
    {
      "description": "我对人类行为、艺术与未知现象抱有强烈的好奇心...",
      "core": true
    }
  ],
  "sample_lines": [
    {
      "content": "我无法确定这是否是一个玩笑。",
      "context": "用户讲了一个双关语后，Data 坦诚自己的局限。",
      "speaker": "Data"
    }
  ]
}
```

### identity

| 字段 | 说明 |
|------|------|
| `name` | 角色名称 |
| `role` | 角色身份 |
| `base_prompt` | 注入 LLM 系统提示的基础人设说明 |

### dimensions

| 字段 | 说明 |
|------|------|
| `title` | 维度短名（可选，程序暂不读取，仅作人工阅读/展示用途） |
| `description` | 性格自白，用于注入提示词与归因 |
| `core` | 是否核心维度。核心维度不会因失败次数达到阈值而被自动失效 |

**core 的两层语义**：`core: true` = 公共人格层（canon）——角色本体特质，冻结保护（不可编辑/停用/删除/自动淘汰，归因新建维度恒为 non-core）；`core: false` = 关系人格层——由离线归因从真实对话中习得、向用户演化的人格面向。默认人格 Data 的 13 条维度全部 core：它们来自全量台词语料 + 外部资料双重证据，定义「Data 是谁」；「这段关系里的 Data」由归因系统在 non-core 层从零生长（详见 doc/design/offline-attribution.md#3）。

### sample_lines

| 字段 | 说明 |
|------|------|
| `content` | 角色台词（注入 prompt 时使用的 utterance） |
| `context` | 前置场景，用于向量检索 embedding |
| `speaker` | 说话者标识，默认 `assistant` |

### sample_lines_file

| 字段 | 说明 |
|------|------|
| `sample_lines_file` | 外部台词 JSON 文件路径（数组，元素结构同 `sample_lines`）。相对路径按人格文件所在目录解析；加载时**追加**在 `sample_lines` 之后合并，对下游（`mr-data ingest`）透明。文件缺失/损坏时降级为仅用内联 `sample_lines`（记 warning 日志），不影响人格包本体加载。适用于台词量大、由脚本生成的语料（如默认人格的 `sample_lines_tng.json`，由 `scripts/convert_tng_lines.py` 生成）——人格定义与批量语料分文件维护 |

## 切换人格

1. 在 `data/personalities/` 下新建 JSON 文件，例如 `spock.json`。
2. 设置环境变量：

```bash
export MR_DATA_PERSONALITY_FILE=./data/personalities/spock.json
```

3. 重新初始化数据库并导入人格素材：

```bash
mr-data init
mr-data ingest
```

若未设置 `MR_DATA_PERSONALITY_FILE`，则默认使用 `data/personalities/data.json`。
