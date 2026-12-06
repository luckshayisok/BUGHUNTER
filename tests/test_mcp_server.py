"""MCP server: an MCP client can audit a site, list and read reports, and can't read other files."""

import asyncio

from mcp import Client

from bughunter.mcp_server import build_server

FAST = {"browser_pages": 0, "widget_pages": 0, "ai": "none", "max_pages": 20}


def test_tools_are_listed(tmp_path):
    async def run():
        async with Client(build_server(tmp_path)) as client:
            return {tool.name: tool for tool in (await client.list_tools()).tools}

    tools = asyncio.run(run())
    assert set(tools) == {"audit_site", "list_saved_reports", "get_report", "record_video"}
    schema = tools["audit_site"].input_schema
    assert schema["required"] == ["url"] and "ctx" not in schema["properties"]


def test_audit_then_read_the_report(tiny_site, tmp_path):
    updates = []

    async def on_progress(progress, total, message):
        updates.append(message)

    async def run():
        async with Client(build_server(tmp_path)) as client:
            audit = await client.call_tool("audit_site", {"url": tiny_site, **FAST}, progress_callback=on_progress)
            listing = await client.call_tool("list_saved_reports", {})
            name = audit.content[0].text.rsplit("Report name: ", 1)[1].strip()
            summary = await client.call_tool("get_report", {"name": name})
            full = await client.call_tool("get_report", {"name": name + ".json", "full": True})
            return audit, listing, name, summary, full

    audit, listing, name, summary, full = asyncio.run(run())
    text = audit.content[0].text
    assert not audit.is_error
    assert "Broken internal links" in text and "missing.html" in text
    assert name.startswith("127.0.0.1-") and (tmp_path / f"{name}.json").exists()
    assert any("Crawl" in (m or "") for m in updates), updates  # progress reached the client
    assert name in listing.content[0].text
    assert "Broken internal links" in summary.content[0].text
    assert full.content[0].text.startswith("# Website bug report")


def test_bad_input_is_refused(tmp_path):
    (tmp_path.parent / "secret.json").write_text("{}", encoding="utf-8")

    async def run():
        async with Client(build_server(tmp_path)) as client:
            return [await client.call_tool("get_report", {"name": "../secret"}),
                    await client.call_tool("get_report", {"name": "example.com-20260101-1200"}),
                    await client.call_tool("audit_site", {"url": "https://example.com", "ai": "openai-please"}),
                    await client.call_tool("list_saved_reports", {})]

    traversal, missing, bad_ai, empty = asyncio.run(run())
    assert traversal.is_error and "not a report name" in traversal.content[0].text
    assert missing.is_error and "No report called" in missing.content[0].text
    assert bad_ai.is_error and "ai must be one of" in bad_ai.content[0].text
    assert "No reports yet" in empty.content[0].text
