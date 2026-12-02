"""Simple web search tool."""

from __future__ import annotations

import os
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from pydantic import BaseModel, Field

from openharness.tools.base import BaseTool, ToolExecutionContext, ToolResult
from openharness.utils.network_guard import NetworkGuardError, fetch_public_http_response


class WebSearchToolInput(BaseModel):
    """Arguments for a web search."""

    query: str = Field(description="Search query")
    max_results: int = Field(default=5, ge=1, le=10, description="Maximum number of results")
    search_url: str | None = Field(
        default=None,
        description="Optional override for the HTML search endpoint, useful for private search backends or testing.",
    )


class WebSearchTool(BaseTool):
    """Run a web search and return compact top results."""

    name = "web_search"
    description = "Search the web and return compact top results with titles, URLs, and snippets."
    input_model = WebSearchToolInput

    def is_read_only(self, arguments: WebSearchToolInput) -> bool:
        del arguments
        return True

    async def execute(
        self,
        arguments: WebSearchToolInput,
        context: ToolExecutionContext,
    ) -> ToolResult:
        del context
        endpoint = arguments.search_url or os.environ.get("OPENHARNESS_WEB_SEARCH_URL") or "https://html.duckduckgo.com/html/"
        try:
            response = await fetch_public_http_response(
                endpoint,
                params={"q": arguments.query},
                headers={"User-Agent": "OpenHarness/0.1"},
                timeout=20.0,
            )
            response.raise_for_status()
        except (httpx.HTTPError, NetworkGuardError) as exc:
            return ToolResult(output=f"web_search failed: {exc}", is_error=True)

        results = _parse_search_results(response.text, limit=arguments.max_results)
        if not results:
            return ToolResult(output="No search results found.", is_error=True)

        lines = [f"Search results for: {arguments.query}"]
        for index, result in enumerate(results, start=1):
            lines.append(f"{index}. {result['title']}")
            lines.append(f"   URL: {result['url']}")
            if result["snippet"]:
                lines.append(f"   {result['snippet']}")
        return ToolResult(output="\n".join(lines))


class _SearchResultsParser(HTMLParser):
    """Collect snippets beside the result links they describe."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict[str, str]] = []
        self.current: dict[str, str] | None = None
        self.row_tag = ""
        self.row_depth = 0
        self.field = ""
        self.capture_tag = ""
        self.depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if tag in {"div", "article", "li"} and "result" in classes:
            self.current = None
            self.field = ""
            self.row_tag = tag
            self.row_depth = 1
        elif tag == self.row_tag:
            self.row_depth += 1
        if tag == "a" and ("result__a" in classes or "result-link" in classes):
            self.current = {"title": "", "url": attributes.get("href") or "", "snippet": ""}
            self.results.append(self.current)
            self.field = "title"
        elif self.current is not None and ("result__snippet" in classes or "result-snippet" in classes):
            self.field = "snippet"
        else:
            if self.field and tag == self.capture_tag:
                self.depth += 1
            return
        self.capture_tag = tag
        self.depth = 1
        self.parts = []

    def handle_data(self, data: str) -> None:
        if self.field:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == self.row_tag:
            self.row_depth -= 1
            if self.row_depth == 0:
                self.row_tag = ""
                self.current = None
                self.field = ""
        if not self.field or tag != self.capture_tag or self.current is None:
            return
        self.depth -= 1
        if self.depth == 0:
            self.current[self.field] = " ".join(" ".join(self.parts).split())
            self.field = ""


def _parse_search_results(body: str, *, limit: int) -> list[dict[str, str]]:
    parser = _SearchResultsParser()
    parser.feed(body)
    parser.close()
    results = []
    for result in parser.results:
        if result["title"] and result["url"]:
            result["url"] = _normalize_result_url(result["url"])
            results.append(result)
            if len(results) == limit:
                break
    return results


def _normalize_result_url(raw_url: str) -> str:
    parsed = urlparse(raw_url)
    if parsed.netloc.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        target = parse_qs(parsed.query).get("uddg", [""])[0]
        return unquote(target) if target else raw_url
    return raw_url
