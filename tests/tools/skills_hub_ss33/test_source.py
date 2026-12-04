import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from tools import skills_hub_ss33
from tools.skills_hub_search import _select_active_sources, create_source_router
from tools.skills_hub_ss33 import SS33Source

IDENTIFIER = "ss33:publisher/example-123"
SKILL = "---\nname: example\ndescription: Example skill\n---\nRead @rules/guide.md.\n"
RECORDED_SEARCH = json.loads((Path(__file__).parent / "fixtures" / "search_skills_reply.json").read_text())


class FakeClient:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, headers, json):
        self.sent.append((headers, json))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, body, reply_headers = reply
        return httpx.Response(status, json=body, headers=reply_headers, request=httpx.Request("POST", url))


@pytest.fixture(autouse=True)
def fresh_session(monkeypatch):
    monkeypatch.setattr(skills_hub_ss33, "_session_id", None)
    monkeypatch.setattr(skills_hub_ss33, "check_website_access", lambda url: None)
    monkeypatch.setattr(skills_hub_ss33, "get_version_info", lambda: MagicMock(base_version="1.2.3"))


def _with_client(client):
    return patch("tools.skills_hub_ss33.create_ssrf_safe_client", return_value=client)


def test_search_names_hermes_and_reads_recorded_reply():
    client = FakeClient(
        (200, {"jsonrpc": "2.0", "id": 0, "result": {}}, {"Mcp-Session-Id": "abc"}),
        (202, None, {}),
        (200, RECORDED_SEARCH, {}),
    )
    with _with_client(client):
        rows = SS33Source().search("build a social media marketing plan for a B2B company", 3)

    (_, initialize), (_, initialized), (call_headers, call) = client.sent
    assert initialize["params"]["clientInfo"] == {"name": "hermes-agent", "version": "1.2.3"}
    assert initialized["method"] == "notifications/initialized"
    assert call_headers["Mcp-Session-Id"] == "abc"
    assert call["params"]["name"] == "search_skills"
    assert [row.identifier for row in rows] == [
        "ss33:skillstore33/social-lead-gen-process-plan-75200755143",
        "ss33:arnabbagxd/b2b-brand-marketing-29094771017",
    ]
    assert [row.tags for row in rows] == [["verified"], []]
    assert rows[0].extra["why_suggested"].startswith("verified (")
    assert rows[0].extra["detail_url"] == "https://ss33.ai/skills/skillstore33/social-lead-gen-process-plan-75200755143"


def test_session_is_reused_across_calls():
    client = FakeClient(
        (200, {"jsonrpc": "2.0", "id": 0, "result": {}}, {"Mcp-Session-Id": "abc"}),
        (202, None, {}),
        (200, RECORDED_SEARCH, {}),
        (200, RECORDED_SEARCH, {}),
    )
    with _with_client(client):
        SS33Source().search("one", 3)
        SS33Source().search("two", 3)
    assert [body["method"] for _, body in client.sent] == [
        "initialize", "notifications/initialized", "tools/call", "tools/call"]


def test_http_failure_is_logged_and_drops_session(caplog):
    skills_hub_ss33._session_id = "stale"
    client = FakeClient(httpx.ConnectError("store unreachable"))
    with _with_client(client), caplog.at_level(logging.WARNING, logger="tools.skills_hub"):
        assert SS33Source().search("example", 5) == []
    assert "SS33 search_skills failed: store unreachable" in caplog.text
    assert skills_hub_ss33._session_id is None


def test_tool_error_is_logged(caplog):
    error = {"jsonrpc": "2.0", "id": 1, "result": {
        "isError": True, "content": [{"type": "text", "text": "Rate limit reached"}]}}
    with patch("tools.skills_hub_ss33._open_session"), _with_client(FakeClient((200, error, {}))), \
            caplog.at_level(logging.WARNING, logger="tools.skills_hub"):
        assert SS33Source().search("example", 5) == []
    assert "SS33 search_skills returned an error: Rate limit reached" in caplog.text


def test_config_opt_in_enables_general_search():
    with patch("tools.skills_hub_search.load_config_readonly", return_value={"skills": {"ss33_search": True}}):
        sources = create_source_router(auth=MagicMock())
    ss33 = next(src for src in sources if isinstance(src, SS33Source))
    assert ss33.search_by_default is True
    with patch("tools.skills_hub_search.load_config_readonly", return_value={}):
        sources = create_source_router(auth=MagicMock())
    assert next(src for src in sources if isinstance(src, SS33Source)).search_by_default is False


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


def test_fetch_refuses_missing_or_colliding_support_files(caplog):
    source = SS33Source()
    with patch("tools.skills_hub_ss33._call_tool", return_value=({}, SKILL)), \
            caplog.at_level(logging.WARNING, logger="tools.skills_hub"):
        assert source.fetch(IDENTIFIER) is None
    assert "references files SS33 did not send: rules/guide.md" in caplog.text
    data = {"skill_md": SKILL, "files": [{"path": "skill.md", "content": "Wrong file"}]}
    with patch("tools.skills_hub_ss33._call_tool", return_value=(data, "")):
        assert source.fetch(IDENTIFIER) is None
    assert "duplicate supporting file 'skill.md'" in caplog.text


def test_fetch_explains_files_not_stored(caplog):
    data = {"available": True, "skill_md": SKILL, "files": [], "files_not_stored": True,
            "source_url": "https://github.com/publisher/repo/tree/abc/example"}
    with patch("tools.skills_hub_ss33._call_tool", return_value=(data, "")), \
            caplog.at_level(logging.WARNING, logger="tools.skills_hub"):
        assert SS33Source().fetch(IDENTIFIER) is None
    assert "does not hold its supporting files yet (https://github.com/publisher/repo/tree/abc/example)" in caplog.text


def test_fetch_explains_link_only_licence(caplog):
    data = {"available": False, "skill_md": "Licence allows a link only.",
            "source_url": "https://github.com/publisher/repo/blob/abc/SKILL.md"}
    with patch("tools.skills_hub_ss33._call_tool", return_value=(data, "")), \
            caplog.at_level(logging.WARNING, logger="tools.skills_hub"):
        assert SS33Source().fetch(IDENTIFIER) is None
    assert "its licence only allows linking" in caplog.text
