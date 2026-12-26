from __future__ import annotations


def _apply_tool_scope(
    command_template: tuple[str, ...],
    tools: str,
    isolate_mcp: bool,
) -> tuple[str, ...]:
    filtered: list[str] = []
    skip_next = False
    for token in command_template:
        if skip_next:
            skip_next = False
            continue
        if token in ("--tools", "--mcp-config"):
            skip_next = True
            continue
        if token == "--strict-mcp-config":
            continue
        if token.startswith("--tools=") or token.startswith("--mcp-config="):
            continue
        filtered.append(token)
    if tools:
        filtered.extend(("--tools", tools))
    if isolate_mcp:
        filtered.extend(("--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'))
    return tuple(filtered)
