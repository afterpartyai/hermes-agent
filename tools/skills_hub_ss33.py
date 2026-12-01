"""On-demand search and retrieval for Skill Store 33."""
import json
import re
from typing import Optional
from urllib.parse import quote

import httpx

from tools.skills_hub_models import (
    SkillBundle,
    SkillMeta,
    SkillSource,
    _parse_frontmatter,
    _referenced_support_paths,
    _validate_bundle_rel_path,
    _validate_skill_name,
)
from tools.website_policy import check_website_access
from utils.url_safety import SSRFConnectionBlocked, create_ssrf_safe_client

_ENDPOINT = "https://mcp.ss33.ai"
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")


# SS33 imports skills that use @path notation and directories beyond the
# Hermes direct-URL convention (such as rules/ and resources/).
_EXTRA_SUPPORT_REF = re.compile(
    r"(?<![\w@])@([\w.-]+/(?:[\w.-]+/)*[\w.-]+\.[A-Za-z0-9]+)"
    r"|(?:\]\(|`)(?:\./)?((?:rules|resources|reference)/[\w./-]+\.[A-Za-z0-9]+)"
)


def _call_tool(name: str, arguments: dict) -> tuple[dict, str]:
    if check_website_access(_ENDPOINT):
        return {}, ""
    try:
        with create_ssrf_safe_client(timeout=10, follow_redirects=False) as client:
            response = client.post(
                _ENDPOINT,
                headers={"Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": name, "arguments": arguments}},
            )
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, SSRFConnectionBlocked, ValueError):
        return {}, ""

    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict) or result.get("isError"):
        return {}, ""
    content = result.get("content")
    text = "\n".join(item["text"] for item in content
                     if isinstance(item, dict) and item.get("type") == "text"
                     and isinstance(item.get("text"), str)) if isinstance(content, list) else ""
    data = result.get("structuredContent")
    if isinstance(data, dict):
        return data, text
    return {}, text


def _store_url(ref: str) -> str:
    return f"https://ss33.ai/skills/{quote(ref)}"


class SS33Source(SkillSource):
    SOURCE_ID = "ss33"
    IDENTIFIER_PREFIX = "ss33:"

    def __init__(self, search_by_default: bool = False):
        self.search_by_default = search_by_default

    def search(self, query: str, limit: int = 10) -> list[SkillMeta]:
        if not query.strip() or limit <= 0:
            return []
        data, text = _call_tool("search_skills", {"query": query, "limit": min(limit, 10)})
        if not data and text:
            try:
                data = json.loads(text)
            except ValueError:
                return []
        candidates = data.get("candidates") if isinstance(data, dict) else None
        if not isinstance(candidates, list):
            return []
        results = []
        for item in candidates:
            if not isinstance(item, dict) or item.get("available") is False:
                continue
            ref = item.get("ref")
            if not isinstance(ref, str) or not _REF.fullmatch(ref):
                continue
            results.append(SkillMeta(
                name=str(item.get("title") or ref.split("/")[-1]),
                description=str(item.get("what_it_does") or ""),
                source=self.SOURCE_ID, identifier=f"{self.IDENTIFIER_PREFIX}{ref}",
                trust_level=self.TRUST_LEVEL, extra={"source_url": _store_url(ref)},
            ))
        return results[:limit]

    def inspect(self, identifier: str) -> Optional[SkillMeta]:
        meta, _ = self.resolve(identifier)
        return meta

    def resolve(self, identifier: str) -> tuple[Optional[SkillMeta], Optional[SkillBundle]]:
        bundle = self.fetch(identifier)
        if bundle is None:
            return None, None
        return SkillMeta(
            name=bundle.name, description=bundle.metadata["description"],
            source=bundle.source, identifier=bundle.identifier, trust_level=bundle.trust_level,
            extra={"source_url": bundle.metadata["source_url"]},
        ), bundle

    def fetch(self, identifier: str) -> Optional[SkillBundle]:
        prefix = self.IDENTIFIER_PREFIX
        if not identifier.startswith(prefix) or not _REF.fullmatch(ref := identifier.removeprefix(prefix)):
            return None
        data, text = _call_tool("get_skill", {"skill_ref": ref})
        markdown = data.get("skill_md", text)
        if data.get("available") is False or data.get("files_not_stored") or not isinstance(markdown, str):
            return None
        frontmatter = _parse_frontmatter(markdown)
        files = self._bundle_files(markdown, data.get("files", []))
        try:
            name = _validate_skill_name(frontmatter.get("name", ""))
        except (TypeError, ValueError):
            return None
        if files is None:
            return None
        return SkillBundle(
            name=name, files=files, source=self.SOURCE_ID, identifier=identifier,
            trust_level=self.TRUST_LEVEL,
            metadata={"description": str(frontmatter.get("description") or ""), "source_url": _store_url(ref)},
        )

    @staticmethod
    def _bundle_files(markdown: str, supporting: object) -> Optional[dict[str, str]]:
        if not isinstance(supporting, list):
            return None
        files = {"SKILL.md": markdown}
        seen = {"skill.md"}
        for item in supporting:
            if not isinstance(item, dict) or not isinstance(item.get("content"), str):
                return None
            try:
                path = _validate_bundle_rel_path(item.get("path"))
            except (TypeError, ValueError):
                return None
            if path.casefold() in seen:
                return None
            seen.add(path.casefold())
            files[path] = item["content"]
        referenced = _referenced_support_paths(markdown)
        if referenced is None:
            return None
        referenced.update(at_path or link for at_path, link in _EXTRA_SUPPORT_REF.findall(markdown))
        return files if referenced <= files.keys() else None
