"""MCP clients may run read-only tools without asking, so the flag must be true (fleet BUG-114).

A tool counts as read-only only if none of its operations changes anything.
Add a tool here after checking every operation it has.
"""

from vla_mcp.server import mcp

READ_ONLY_TOOLS = {
    "vla_agentic_workflow",
    "vla_events",
    "vla_help",
    "vla_pipeline_liveness",
    "vla_status",
}
# vla_fleet can call any tool on a peer server, vla_shutdown stops this one
DESTRUCTIVE_TOOLS = {"vla_fleet", "vla_shutdown"}


async def test_only_checked_tools_are_flagged_read_only():
    tools = await mcp.list_tools()
    flagged = {t.name for t in tools if t.annotations and t.annotations.readOnlyHint}
    assert flagged == READ_ONLY_TOOLS


async def test_tools_that_stop_or_call_servers_are_flagged_destructive():
    tools = {t.name: t for t in await mcp.list_tools()}
    for name in DESTRUCTIVE_TOOLS:
        assert tools[name].annotations.destructiveHint is True, name
