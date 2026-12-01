from unittest.mock import patch

from tools.skills_hub_search import _select_active_sources
from tools.skills_hub_ss33 import SS33Source

IDENTIFIER = "ss33:publisher/example-123"
SKILL = "---\nname: example\ndescription: Example skill\n---\nRead @rules/guide.md.\n"


def test_ss33_general_search_requires_opt_in():
    source = SS33Source()
    assert _select_active_sources([source], "all") == []
    assert _select_active_sources([source], "ss33") == [source]
    enabled = SS33Source(search_by_default=True)
    assert _select_active_sources([enabled], "all") == [enabled]
    assert _select_active_sources([enabled], "nvidia") == []


def test_search_returns_only_valid_available_candidates():
    data = {"candidates": [
        {"ref": "publisher/example-123", "title": "Example", "available": True},
        {"ref": "publisher/other-456", "available": False},
        {"ref": "publisher/../bogus"},
    ]}
    with patch("tools.skills_hub_ss33._call_tool", return_value=(data, "")) as call:
        rows = SS33Source().search("example", 30)
    call.assert_called_once_with("search_skills", {"query": "example", "limit": 10})
    assert [(row.identifier, row.trust_level) for row in rows] == [(IDENTIFIER, "community")]


def test_resolve_preserves_complete_bundle():
    data = {"skill_md": SKILL, "files": [{"path": "rules/guide.md", "content": "Guide"}]}
    with patch("tools.skills_hub_ss33._call_tool", return_value=(data, "")) as call:
        meta, bundle = SS33Source().resolve(IDENTIFIER)
    call.assert_called_once_with("get_skill", {"skill_ref": "publisher/example-123"})
    assert meta.name == bundle.name == "example"
    assert bundle.files == {"SKILL.md": SKILL, "rules/guide.md": "Guide"}


def test_fetch_refuses_missing_or_colliding_support_files():
    source = SS33Source()
    with patch("tools.skills_hub_ss33._call_tool", return_value=({}, SKILL)):
        assert source.fetch(IDENTIFIER) is None
    data = {"skill_md": SKILL, "files": [{"path": "skill.md", "content": "Wrong file"}]}
    with patch("tools.skills_hub_ss33._call_tool", return_value=(data, "")):
        assert source.fetch(IDENTIFIER) is None
