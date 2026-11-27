"""env_template 漂移守卫：.env.example 必须与程序内模板渲染结果逐字一致。

程序（Settings 默认值 + env_template 注释）是唯一事实源；.env.example 是生成物。
改默认值或注释后忘了重新生成 .env.example 时，本测试变红。
重新生成：python -c "from mr_data.env_template import render_env; open('.env.example','w').write(render_env())"
"""

from mr_data.config import Settings, _PROJECT_ROOT
from mr_data.env_template import GROUPS, render_env


def test_env_example_matches_rendered_template():
    on_disk = (_PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert on_disk == render_env()


def test_active_entries_derive_from_settings_defaults():
    """启用项（active）的模板值必须等于 Settings 字段默认值（占位符除外）。"""
    placeholders = {"llm_api_key"}
    for group in GROUPS:
        for item in group:
            if item[0] != "e":
                continue
            _, key, value, active, _comments = item
            if not active:
                continue
            field = key.removeprefix("MR_DATA_").lower()
            if field in placeholders:
                continue
            default = Settings.model_fields[field].default
            expected = (
                ("true" if default else "false") if isinstance(default, bool) else str(default)
            )
            if isinstance(default, list):
                import json

                expected = json.dumps(default)
            assert value in (None, expected), f"{key}: 模板值 {value!r} != Settings 默认 {expected!r}"
