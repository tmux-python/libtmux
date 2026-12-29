---
title: Runtime and configuration support
description: Runtime, configuration and extension requirements for tmuxp.
port: py
product: workspace
sidebar:
  label: Runtime and configuration support
  group: "Reference"
  order: 30
tableOfContents: true
---

These pages document tmuxp 1.84.0, which requires Python 3.11 or newer and
tmux 3.3a or newer; see [tmux support](../../../../tmux/guides/tmux-support/).
Install tmuxp in its own Python environment and let its dependency resolver
select a compatible libtmux release.

On Python 3.10, uv installs tmuxp 1.76.0 with `libtmux` 0.62.0, which also
supports tmux 3.2a.

## Configuration and extensions

Read [configuration](../../configuration/) for normalization, inheritance,
directories, commands and hooks. Parsing YAML alone does not establish that
a field changes builder behavior. Plugins and custom builders execute Python
code from their installed packages or configured import paths.

The [inspection shell](../../cli/shell/) runs in the same Python environment.
Optional interactive backends need their corresponding packages installed.

## Output and errors

Machine formats are command-specific. Read [output](../output/) and
[exit codes](../exit-codes/) for empty output and status exceptions before
using tmuxp in automation.

Capture reads current tmux state; it cannot recover original scripts,
application state or comments. Review captured commands and directories before
reloading. Gallery examples may require their named applications or plugins.

Use [builder internals](../../internals/) for programmatic construction and
extension development.

[Command source](https://github.com/tmux-python/tmuxp/blob/v1.84.0/src/tmuxp/cli/__init__.py).
