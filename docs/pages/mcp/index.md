---
title: tmux MCP server for Python
description: Expose tmux tools, resources, and prompts through Python's libtmux-mcp server.
port: py
product: mcp
sidebar:
  label: Overview
  order: 0
cards:
  - label: Install
    href: '#install'
    body: Point an MCP client at this server.
  - label: Tools
    href: ./tools/
    body: Every MCP operation, with its arguments and results.
  - label: Guides
    href: ./guides/
    body: Connect a client and select a tmux socket.
  - label: Topics
    href: ./topics/
    body: Toolsets, trust, waiting, and caller context.
  - label: Examples
    href: ./examples/
    body: Call a tool, then explore server internals.
  - label: Language API
    href: ./reference/
    body: Embedding and implementation types.
---

`libtmux-mcp` lets an MCP client inspect tmux, create sessions and panes,
run commands, and wait for their results. The distribution and executable are
`libtmux-mcp`; Python imports use `libtmux_mcp`.

The server runs over standard input and output. It requires Python 3.10 or
newer and tmux 3.3a or newer; see
[tmux support](../../tmux/guides/tmux-support/). On Python 3.10, uv installs
the server with `libtmux` 0.62.0, which also supports tmux 3.2a.

Its default toolsets are `inspect`, `manage`, and `execute`; deletion tools
require an explicit selection.

For declarative session configuration, use the
[Workspace Manager](../workspace/), provided by the separate `tmuxp`
project. The MCP server does not provide a tmuxp file loader.

The [upstream Python documentation](https://libtmux-mcp.git-pull.com/)
covers client integrations and the complete tool reference.
These pages follow the [Python implementation](https://github.com/tmux-python/libtmux-mcp/tree/v0.1.0a22).
