import json

import pytest

from mr_data.config import settings
from mr_data.db.personality_loader import load_personality_pack
from mr_data.models import PersonalityPack


def test_load_personality_pack_from_file(tmp_path, monkeypatch):
    custom = {
        "identity": {
            "name": "TestBot",
            "role": "测试角色",
            "base_prompt": "你是测试机器人。",
        },
        "dimensions": [
            {"description": "我喜欢测试。", "core": True},
            {"description": "我讨厌 bug。", "core": False},
        ],
        "sample_lines": [
            {
                "content": "正在运行测试。",
                "context": "用户要求测试时。",
                "speaker": "TestBot",
            }
        ],
    }
    file_path = tmp_path / "test_personality.json"
    file_path.write_text(json.dumps(custom, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(settings, "personality_file", str(file_path))
    pack = load_personality_pack()
    assert pack.identity.name == "TestBot"
    assert pack.dimensions[0].description == "我喜欢测试。"
    assert pack.dimensions[0].core is True
    assert len(pack.sample_lines) == 1


@pytest.mark.parametrize("write_bad_json", [False, True], ids=["missing_file", "invalid_json"])
def test_load_personality_pack_fallback(tmp_path, monkeypatch, write_bad_json):
    path = tmp_path / "bad.json"
    if write_bad_json:
        path.write_text("not json", encoding="utf-8")
    monkeypatch.setattr(settings, "personality_file", str(path))
    pack = load_personality_pack()
    assert pack.identity.name == "Data"


def test_personality_pack_validation_requires_identity():
    with pytest.raises(ValueError):
        PersonalityPack.model_validate({"dimensions": []})


def _write_pack(tmp_path, extra_fields=None):
    pack = {
        "identity": {"name": "TestBot", "role": "测试角色", "base_prompt": "你是测试机器人。"},
        "dimensions": [{"description": "我喜欢测试。", "core": True}],
        "sample_lines": [
            {"content": "内联台词。", "context": "内联场景。", "speaker": "TestBot"}
        ],
    }
    pack.update(extra_fields or {})
    path = tmp_path / "pack.json"
    path.write_text(json.dumps(pack, ensure_ascii=False), encoding="utf-8")
    return path


def test_sample_lines_file_merged_after_inline(tmp_path, monkeypatch):
    """外部台词文件按相对路径解析并追加在内联 sample_lines 之后。"""
    (tmp_path / "lines.json").write_text(
        json.dumps(
            [
                {"content": "外部台词一。", "context": "场景一。", "speaker": "TestBot"},
                {"content": "外部台词二。"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    pack_path = _write_pack(tmp_path, {"sample_lines_file": "lines.json"})
    monkeypatch.setattr(settings, "personality_file", str(pack_path))

    pack = load_personality_pack()

    assert [line.content for line in pack.sample_lines] == [
        "内联台词。",
        "外部台词一。",
        "外部台词二。",
    ]
    assert pack.sample_lines[2].speaker == "assistant"  # 缺省字段走 schema 默认


@pytest.mark.parametrize(
    "lines_content",
    [None, "not json", '{"not": "a list"}'],
    ids=["missing_file", "invalid_json", "invalid_schema"],
)
def test_sample_lines_file_broken_degrades_to_inline(tmp_path, monkeypatch, lines_content):
    """外部台词文件缺失/损坏时人格包正常加载，仅含内联台词（不回退默认人格）。"""
    if lines_content is not None:
        (tmp_path / "lines.json").write_text(lines_content, encoding="utf-8")
    pack_path = _write_pack(tmp_path, {"sample_lines_file": "lines.json"})
    monkeypatch.setattr(settings, "personality_file", str(pack_path))

    pack = load_personality_pack()

    assert pack.identity.name == "TestBot"
    assert [line.content for line in pack.sample_lines] == ["内联台词。"]
