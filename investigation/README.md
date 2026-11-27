# investigation/：实际运行调查

调查线上实际运行问题（对话质量、搜索、记忆召回）的方法、工具与案例。

## 目录结构

- `runbook.md` — 调查方法手册：日志事件链、会话导出、Chroma 直查、
  搜索后端对比、测试基建速查、调查套路。**调查前必读。**
- `scripts/` — 调查脚本：
  - `inspect_session.py` — 会话列表/导出（PG dialogue_logs 含 metadata）
  - `test_ddgs.py` — 搜索后端新旧包对比（需在能连外网的实机跑）
- `cases/` — 单次调查案例报告，按 `YYYYMMDD-主题.md` 命名
  （如 `20261127-mechanical-reply.md`）。案例可含会话内容摘录，
  入库前注意脱敏。

## 与其他目录的分工

- `scripts/`（根目录）：开发/维护工具（如 code_struct.py），非调查专用。
- `review/`：代码审查产物（永不提交，do_review.md 除外）。
- 调查结论驱动的修复归档在 `finished_improvement.md`；
  临时调查产物（fix_proposals_tmp.md / report_tmp.md）在根目录，不入库。
