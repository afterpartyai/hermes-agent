"""On-demand search and retrieval for Skill Store 33."""
import json
import logging
import re
from typing import Optional
from urllib.parse import quote

import httpx

from hermes_cli.version_info import get_version_info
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

logger = logging.getLogger("tools.skills_hub")

_ENDPOINT = "https://mcp.ss33.ai"
_PROTOCOL_VERSION = "2025-06-18"
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
_HEADERS = {"Accept": "application/json, text/event-stream"}
_session_id: Optional[str] = None


# SS33 imports skills that use @path notation and directories beyond the
# Hermes direct-URL convention (such as rules/ and resources/).
_EXTRA_SUPPORT_REF = re.compile(
    r"(?<![\w@])@([\w.-]+/(?:[\w.-]+/)*[\w.-]+\.[A-Za-z0-9]+)"
    r"|(?:\]\(|`)(?:\./)?((?:rules|resources|reference)/[\w./-]+\.[A-Za-z0-9]+)"
)


def _post(client: httpx.Client, message: dict) -> httpx.Response:
    headers = dict(_HEADERS)
    if _session_id:
        headers["Mcp-Session-Id"] = _session_id
    response = client.post(_ENDPOINT, headers=headers, json=message)
    response.raise_for_status()
    return response


def _open_session(client: httpx.Client) -> None:
    global _session_id
    if _session_id:
        return
    response = _post(client, {
        "jsonrpc": "2.0", "id": 0, "method": "initialize",
        "params": {"protocolVersion": _PROTOCOL_VERSION, "capabilities": {},
                   "clientInfo": {"name": "hermes-agent", "version": get_version_info().base_version}},
    })
    _session_id = response.headers.get("Mcp-Session-Id") or None
    _post(client, {"jsonrpc": "2.0", "method": "notifications/initialized"})


def _text_of(content: object) -> str:
    if not isinstance(content, list):
        return ""
    return "\n".join(item["text"] for item in content
                     if isinstance(item, dict) and item.get("type") == "text"
                     and isinstance(item.get("text"), str))


def _call_tool(name: str, arguments: dict) -> tuple[dict, str]:
    global _session_id
    blocked = check_website_access(_ENDPOINT)
    if blocked:
        logger.info("SS33 %s skipped: %s", name, blocked.get("message") or "blocked by website policy")
        return {}, ""
    try:
        with create_ssrf_safe_client(timeout=10, follow_redirects=False) as client:
            _open_session(client)
            payload = _post(client, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                     "params": {"name": name, "arguments": arguments}}).json()
    except (httpx.HTTPError, SSRFConnectionBlocked, ValueError) as exc:
        _session_id = None
        logger.warning("SS33 %s failed: %s", name, exc)
        return {}, ""

    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        error = payload.get("error") if isinstance(payload, dict) else None
        logger.warning("SS33 %s failed: %s", name, (error or {}).get("message") or "no result in reply")
        return {}, ""
    text = _text_of(result.get("content"))
    if result.get("isError"):
        logger.warning("SS33 %s returned an error: %s", name, text or "no message")
        return {}, ""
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
            why = str(item.get("why_suggested") or "")
            extra = {"source_url": _store_url(ref), "detail_url": _store_url(ref)}
            if why:
                extra["why_suggested"] = why
            if item.get("fit_notes"):
                extra["fit_notes"] = str(item["fit_notes"])
            results.append(SkillMeta(
                name=str(item.get("title") or ref.split("/")[-1]),
                description=str(item.get("what_it_does") or ""),
                source=self.SOURCE_ID, identifier=f"{self.IDENTIFIER_PREFIX}{ref}",
                trust_level=self.TRUST_LEVEL,
                tags=["verified"] if why.startswith("verified") else [],
                extra=extra,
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
        if not isinstance(markdown, str) or not markdown:
            return None
        if data.get("available") is False:
            logger.warning("SS33 %s cannot be installed: its licence only allows linking (%s)",
                           ref, data.get("source_url") or _store_url(ref))
            return None
        if data.get("files_not_stored"):
            logger.warning("SS33 %s cannot be installed: SS33 does not hold its supporting files yet (%s)",
                           ref, data.get("source_url") or _store_url(ref))
            return None
        frontmatter = _parse_frontmatter(markdown)
        files = self._bundle_files(ref, markdown, data.get("files", []))
        try:
            name = _validate_skill_name(frontmatter.get("name", ""))
        except (TypeError, ValueError):
            logger.warning("SS33 %s cannot be installed: invalid skill name %r", ref, frontmatter.get("name"))
            return None
        if files is None:
            return None
        return SkillBundle(
            name=name, files=files, source=self.SOURCE_ID, identifier=identifier,
            trust_level=self.TRUST_LEVEL,
            metadata={"description": str(frontmatter.get("description") or ""), "source_url": _store_url(ref)},
        )

    @staticmethod
    def _bundle_files(ref: str, markdown: str, supporting: object) -> Optional[dict[str, str]]:
        def refuse(reason: str, *args: object) -> None:
            logger.warning("SS33 %s cannot be installed: " + reason, ref, *args)

        if not isinstance(supporting, list):
            return refuse("malformed file list")
        files = {"SKILL.md": markdown}
        seen = {"skill.md"}
        for item in supporting:
            if not isinstance(item, dict) or not isinstance(item.get("content"), str):
                return refuse("malformed supporting file entry")
            try:
                path = _validate_bundle_rel_path(item.get("path"))
            except (TypeError, ValueError):
                return refuse("unsafe supporting file path %r", item.get("path"))
            if path.casefold() in seen:
                return refuse("duplicate supporting file %r", path)
            seen.add(path.casefold())
            files[path] = item["content"]
        referenced = _referenced_support_paths(markdown)
        if referenced is None:
            return refuse("SKILL.md references an unsafe path")
        referenced.update(at_path or link for at_path, link in _EXTRA_SUPPORT_REF.findall(markdown))
        missing = sorted(referenced - files.keys())
        if missing:
            return refuse("SKILL.md references files SS33 did not send: %s", ", ".join(missing))
        return files
