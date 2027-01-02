# Topics

Explore libtmux's core functionalities and underlying principles at a high level, while providing essential context and detailed explanations to help you understand its design and usage.

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Architecture
:link: architecture
:link-type: doc
Module hierarchy, data flow, and internal identifiers.
:::

:::{grid-item-card} Traversal
:link: traversal
:link-type: doc
Navigate the {class}`~libtmux.Server`, {class}`~libtmux.Session`,
{class}`~libtmux.Window`, {class}`~libtmux.Pane` hierarchy.
:::

:::{grid-item-card} Locating Yourself
:link: self_location
:link-type: doc
Code running inside a pane asking which pane, window, session, and server
it is in.
:::

:::{grid-item-card} Filtering
:link: filtering
:link-type: doc
Query and filter collections by attributes.
:::

:::{grid-item-card} Pane Interaction
:link: pane_interaction
:link-type: doc
Send keys, capture output, and interact with panes.
:::

:::{grid-item-card} Floating Panes
:link: floating_panes
:link-type: doc
Create and position floating (overlay) panes on tmux 3.7+.
:::

:::{grid-item-card} Incremental History Capture
:link: incremental_capture
:link-type: doc
Read counter-aligned history rows and distinguish resets, gaps, and unknowns.
:::

:::{grid-item-card} Workspace Setup
:link: workspace_setup
:link-type: doc
Create sessions, windows, and panes programmatically.
:::

:::{grid-item-card} Automation Patterns
:link: automation_patterns
:link-type: doc
Common patterns for scripting and automation.
:::

:::{grid-item-card} Logging
:link: logging
:link-type: doc
Structured log records, the `tmux_` field schema, and application-owned
handlers.
:::

:::{grid-item-card} Context Managers
:link: context_managers
:link-type: doc
Automatic cleanup with temporary sessions and windows.
:::

:::{grid-item-card} Options & Hooks
:link: options_and_hooks
:link-type: doc
Get and set tmux options and hooks.
:::

:::{grid-item-card} Clients
:link: clients
:link-type: doc
Attached terminals, live-attachment lookup, and the view-vs-identity model.
:::

:::{grid-item-card} Format-Token Fields
:link: format-tokens
:link-type: doc
Scope- and version-gated typed fields on every libtmux object.
:::

:::{grid-item-card} Literal Text and Formats
:link: formats
:link-type: doc
Names and paths kept as typed, and `Format` to have tmux expand a value.
:::

::::

```{toctree}
:hidden:

architecture
configuration
design-decisions
public-vs-internal
traversal
self_location
filtering
pane_interaction
incremental_capture
floating_panes
workspace_setup
automation_patterns
context_managers
logging
options_and_hooks
clients
format-tokens
formats
```
