"""Structured logging context for tmux operations."""

from __future__ import annotations

import os
import shlex
import typing as t

if t.TYPE_CHECKING:
    from collections.abc import Sequence

_VALUE_FLAGS = frozenset("cfLST")
"""tmux global flags that consume a value (``tmux.c`` ``getopt``)."""

_BOOLEAN_FLAGS = frozenset("2CDdhlNquUvV")
"""tmux global flags that do not consume a value (``tmux.c`` ``getopt``)."""

LOG_OUTPUT_LINE_LIMIT = 100
"""Maximum output lines attached to one log record."""

_REDACTED = "***"
_MAX_CARRIER_DEPTH = 8


class _SubcommandSpec(t.NamedTuple):
    """Grammar metadata for a tmux subcommand relevant to log redaction."""

    canonical: str
    alias: str | None
    min_prefix: str
    value_flags: frozenset[str]


class _CommandSegment(t.NamedTuple):
    """One command slice from a ``;``-separated tmux command list."""

    tokens: list[str]
    attached_semicolon: bool
    standalone_semicolon: bool


class _PositionalItem(t.NamedTuple):
    """One positional argument or ``{ ... }`` block in a parsed command."""

    start: int
    end: int
    is_brace_block: bool


class _CarrierSelection(t.NamedTuple):
    """Carrier arguments selected from a command's positional items."""

    items: list[_PositionalItem]
    tail_slice_start: int | None


class _LexToken(t.NamedTuple):
    """One token with source offsets from a tmux command string."""

    kind: t.Literal["word", "sep", "lbrace", "rbrace"]
    value: str
    start: int
    end: int


_SUBCOMMAND_SPECS: tuple[_SubcommandSpec, ...] = (
    _SubcommandSpec("bind-key", "bind", "bi", frozenset("NT")),
    _SubcommandSpec("choose-buffer", None, "choose-b", frozenset("FKOft")),
    _SubcommandSpec("choose-client", None, "choose-c", frozenset("FKOft")),
    _SubcommandSpec("choose-tree", None, "choose-t", frozenset("FKOft")),
    _SubcommandSpec("command-prompt", None, "com", frozenset("ITpt")),
    _SubcommandSpec("confirm-before", "confirm", "con", frozenset("cpt")),
    _SubcommandSpec("display-menu", "menu", "display-men", frozenset("CHSTbcstxy")),
    _SubcommandSpec("display-panes", "displayp", "display-pa", frozenset("dst")),
    _SubcommandSpec("display-popup", "popup", "display-po", frozenset("STbcdehstwxy")),
    _SubcommandSpec("if-shell", "if", "i", frozenset("t")),
    _SubcommandSpec("new-pane", "newp", "new-p", frozenset("BFRSTXYcelmpstxy")),
    _SubcommandSpec("new-session", "new", "new-s", frozenset("Fcefnstxy")),
    _SubcommandSpec("new-window", "neww", "new-w", frozenset("Fcent")),
    _SubcommandSpec("respawn-pane", "respawnp", "respawn-p", frozenset("cet")),
    _SubcommandSpec("respawn-window", "respawnw", "respawn-w", frozenset("cet")),
    _SubcommandSpec("run-shell", "run", "ru", frozenset("cdst")),
    _SubcommandSpec("set-environment", "setenv", "set-e", frozenset("t")),
    _SubcommandSpec("set-hook", None, "set-h", frozenset("Bt")),
    _SubcommandSpec("show-environment", "showenv", "show-e", frozenset("t")),
    _SubcommandSpec("split-window", "splitw", "sp", frozenset("BFRSTcelmpst")),
    _SubcommandSpec("switch-mode", None, "switch-m", frozenset("FOft")),
)

_ENV_FLAG_SUBCOMMANDS = frozenset(
    {
        "display-popup",
        "new-pane",
        "new-session",
        "new-window",
        "respawn-pane",
        "respawn-window",
        "split-window",
    },
)

_SINGLE_TEMPLATE_CARRIERS = frozenset(
    {
        "choose-buffer",
        "choose-client",
        "choose-tree",
        "command-prompt",
        "confirm-before",
        "display-panes",
        "switch-mode",
    },
)


def _resolve_subcommand(token: str) -> _SubcommandSpec | None:
    """Resolve *token* by canonical name, exact alias, or unambiguous prefix.

    Examples
    --------
    >>> _resolve_subcommand("neww").canonical
    'new-window'
    >>> _resolve_subcommand("new").canonical
    'new-session'
    >>> _resolve_subcommand("new-") is None
    True
    >>> _resolve_subcommand("display-m") is None
    True
    >>> _resolve_subcommand("display-men").canonical
    'display-menu'
    >>> _resolve_subcommand("display-pa").canonical
    'display-panes'
    >>> _resolve_subcommand("choose-t").canonical
    'choose-tree'
    """
    if not token:
        return None
    for spec in _SUBCOMMAND_SPECS:
        if token == spec.alias or (
            len(token) >= len(spec.min_prefix) and spec.canonical.startswith(token)
        ):
            return spec
    return None


def _has_trailing_separator(token: str) -> bool:
    """Return True when *token* ends a command with an unescaped ``;``."""
    return len(token) > 1 and token.endswith(";") and not token.endswith("\\;")


def _find_matching_rbrace(
    tokens: Sequence[str],
    open_index: int,
    *,
    allow_attached_semicolon: bool = False,
) -> int | None:
    """Return the index of the ``}`` closing ``tokens[open_index] == "{"``."""
    depth = 1
    for idx in range(open_index + 1, len(tokens)):
        token = tokens[idx]
        if token == "{":
            depth += 1
        elif token == "}":
            depth -= 1
            if depth == 0:
                return idx
        elif allow_attached_semicolon and depth == 1 and token == "};":
            return idx
    return None


def _split_command_list(
    tokens: Sequence[str],
    *,
    allow_attached_semicolon: bool = True,
) -> list[_CommandSegment]:
    r"""Split per-command tokens on ``;``, preserving ``{ ... }`` blocks.

    Mirrors ``cmd_parse_from_arguments`` in ``cmd-parse.y``: a standalone
    ``";"`` separates commands without joining either command's argv, an
    argument ending in an unescaped ``";"`` (when *allow_attached_semicolon* is
    True) loses that ``";"`` during inspection and ends the command, ``"\;"``
    stays literal data, and ``;`` inside a matched ``{ ... }`` block stays
    inside that block.

    Examples
    --------
    >>> [
    ...     (s.tokens, s.standalone_semicolon)
    ...     for s in _split_command_list(["send-keys", "-R", ";", "clear-history"])
    ... ]
    [(['send-keys', '-R'], True), (['clear-history'], False)]
    >>> [
    ...     (s.tokens, s.attached_semicolon)
    ...     for s in _split_command_list(["new-window", "-eK=v;", "list-panes"])
    ... ]
    [(['new-window', '-eK=v'], True), (['list-panes'], False)]
    """
    segments: list[_CommandSegment] = []
    current: list[str] = []
    brace_close: int | None = None

    for idx, token in enumerate(tokens):
        if brace_close is None and token == "{":
            brace_close = _find_matching_rbrace(
                tokens,
                idx,
                allow_attached_semicolon=allow_attached_semicolon,
            )

        if brace_close is not None and idx < brace_close:
            current.append(token)
            continue

        if brace_close == idx:
            brace_close = None

        if token == ";":
            segments.append(
                _CommandSegment(
                    tokens=current,
                    attached_semicolon=False,
                    standalone_semicolon=True,
                ),
            )
            current = []
        elif allow_attached_semicolon and _has_trailing_separator(token):
            current.append(token[:-1])
            segments.append(
                _CommandSegment(
                    tokens=current,
                    attached_semicolon=True,
                    standalone_semicolon=False,
                ),
            )
            current = []
        else:
            current.append(token)

    if current:
        segments.append(
            _CommandSegment(
                tokens=current,
                attached_semicolon=False,
                standalone_semicolon=False,
            ),
        )
    return segments


def _scan_global_options(
    tokens: Sequence[str],
    *,
    stop_on_unknown: bool,
) -> tuple[int | None, str | None]:
    """Scan tmux client flags and return ``(first_cmd_index, socket)``."""
    socket_label: str | None = None
    socket_path: str | None = None
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            cmd_index = index + 1 if index + 1 < len(tokens) else None
            socket = socket_path if socket_path is not None else socket_label
            return cmd_index, socket
        if not token.startswith("-") or token == "-":
            socket = socket_path if socket_path is not None else socket_label
            return index, socket

        known_option = True
        takes_next = False
        unknown_at_end = False
        for position, flag in enumerate(token[1:]):
            if flag in _BOOLEAN_FLAGS:
                continue
            if flag in _VALUE_FLAGS:
                attached = token[position + 2 :]
                value = attached or (
                    tokens[index + 1] if index + 1 < len(tokens) else None
                )
                if flag == "L":
                    socket_label = value
                elif flag == "S":
                    socket_path = value
                takes_next = not attached
                break
            known_option = False
            unknown_at_end = (position + 2 == len(token)) and ("=" not in token)
            break

        if not known_option:
            if stop_on_unknown:
                socket = socket_path if socket_path is not None else socket_label
                return None, socket
            can_take_separate = unknown_at_end or (
                token.startswith("--") and "=" not in token
            )
            if can_take_separate and index + 2 < len(tokens):
                next_tok = tokens[index + 1]
                after_tok = tokens[index + 2]
                next_plain = (
                    next_tok[:-1] if _has_trailing_separator(next_tok) else next_tok
                )
                after_plain = (
                    after_tok[:-1] if _has_trailing_separator(after_tok) else after_tok
                )
                if (
                    not next_tok.startswith("-")
                    and next_tok != ";"
                    and not _has_trailing_separator(next_tok)
                    and _resolve_subcommand(next_plain) is None
                    and (
                        after_plain == "{"
                        or _resolve_subcommand(after_plain) is not None
                    )
                ):
                    index += 2
                    continue
            index += 1
            continue

        index += 2 if takes_next else 1

    socket = socket_path if socket_path is not None else socket_label
    return None, socket


def _scan_subcommand_flags(
    out: list[str],
    value_flags: frozenset[str],
    *,
    redact_e_flag: bool = False,
) -> tuple[set[str], list[int]]:
    """Parse short-flag clusters per ``arguments.c`` into flags and positionals."""
    flags_seen: set[str] = set()
    positional: list[int] = []
    index = 1
    while index < len(out):
        token = out[index]
        if token == "--":
            positional.extend(range(index + 1, len(out)))
            break
        if not token.startswith("-") or token == "-":
            positional.extend(range(index, len(out)))
            break

        pos = 1
        consumed_next = False
        while pos < len(token):
            flag = token[pos]
            flags_seen.add(flag)
            if redact_e_flag and flag == "e":
                if pos + 1 < len(token):
                    key, eq, _ = token[pos + 1 :].partition("=")
                    if eq:
                        out[index] = f"{token[: pos + 1]}{key}={_REDACTED}"
                else:
                    if index + 1 < len(out):
                        key, eq, _ = out[index + 1].partition("=")
                        if eq:
                            out[index + 1] = f"{key}={_REDACTED}"
                    consumed_next = True
                break
            if flag in value_flags:
                if pos + 1 == len(token):
                    consumed_next = True
                break
            pos += 1
        index += 2 if consumed_next else 1

    return flags_seen, positional


def _group_positionals(
    tokens: Sequence[str],
    positional: Sequence[int],
) -> list[_PositionalItem]:
    """Group positional token indices into scalar args and ``{ ... }`` blocks."""
    if not positional:
        return []
    items: list[_PositionalItem] = []
    cursor = positional[0]
    end = positional[-1]
    while cursor <= end:
        if tokens[cursor] == "{":
            close_idx = _find_matching_rbrace(tokens, cursor)
            if close_idx is not None and close_idx <= end:
                items.append(
                    _PositionalItem(start=cursor, end=close_idx, is_brace_block=True),
                )
                cursor = close_idx + 1
                continue
        items.append(
            _PositionalItem(start=cursor, end=cursor, is_brace_block=False),
        )
        cursor += 1
    return items


def _select_carrier_targets(
    canonical: str,
    flags_seen: set[str],
    tokens: Sequence[str],
    positional: Sequence[int],
) -> _CarrierSelection:
    """Identify carrier positional items or tail command slices for *canonical*."""
    items = _group_positionals(tokens, positional)
    if canonical == "if-shell":
        return _CarrierSelection(
            items=[item for pos, item in enumerate(items) if pos in {1, 2}],
            tail_slice_start=None,
        )
    if canonical in _SINGLE_TEMPLATE_CARRIERS:
        return _CarrierSelection(items=items[:1], tail_slice_start=None)
    if canonical == "set-hook":
        chosen = items[:1] if "B" in flags_seen else items[1:2]
        return _CarrierSelection(items=chosen, tail_slice_start=None)
    if canonical == "display-menu":
        chosen_menu: list[_PositionalItem] = []
        pos = 0
        while pos < len(items):
            if not items[pos].is_brace_block and tokens[items[pos].start] == "":
                pos += 1
                continue
            if pos + 2 < len(items):
                chosen_menu.append(items[pos + 2])
            pos += 3
        return _CarrierSelection(items=chosen_menu, tail_slice_start=None)
    if canonical == "bind-key":
        if len(items) == 2:
            return _CarrierSelection(items=[items[1]], tail_slice_start=None)
        if len(items) > 2:
            return _CarrierSelection(items=[], tail_slice_start=items[1].start)
    if canonical == "run-shell" and "C" in flags_seen:
        if len(items) == 1:
            return _CarrierSelection(items=[items[0]], tail_slice_start=None)
        if len(items) > 1:
            return _CarrierSelection(items=[], tail_slice_start=items[0].start)
    return _CarrierSelection(items=[], tail_slice_start=None)


def _tokenize_tmux_string(raw: str) -> list[_LexToken] | None:
    r"""Tokenize a tmux command string per ``cmd-parse.y`` with source spans.

    Handles ``'...'``, ``"..."``, ``\x`` escapes, ``;`` and ``\n`` statement
    separators (with or without surrounding spaces), and ``{`` / ``}`` blocks.
    Returns ``None`` on unterminated quotes or trailing backslashes.
    """
    tokens: list[_LexToken] = []
    pos = 0
    length = len(raw)

    while pos < length:
        ch = raw[pos]
        if ch in {" ", "\t"}:
            pos += 1
            continue
        if ch == "\r" and pos + 1 < length and raw[pos + 1] == "\n":
            tokens.append(_LexToken("sep", "\r\n", pos, pos + 2))
            pos += 2
            continue
        if ch in {";", "\n"}:
            tokens.append(_LexToken("sep", ch, pos, pos + 1))
            pos += 1
            continue
        if ch == "{":
            tokens.append(_LexToken("lbrace", "{", pos, pos + 1))
            pos += 1
            continue
        if ch == "}":
            tokens.append(_LexToken("rbrace", "}", pos, pos + 1))
            pos += 1
            continue

        start = pos
        buf: list[str] = []
        quote: str | None = None
        inline_braces = 0

        while pos < length:
            cur = raw[pos]
            if quote is None:
                if cur in {" ", "\t", ";", "\n"} or (
                    cur == "\r" and pos + 1 < length and raw[pos + 1] == "\n"
                ):
                    break
                if cur == "}":
                    if inline_braces > 0:
                        inline_braces -= 1
                        buf.append(cur)
                        pos += 1
                        continue
                    break
                if cur == "{":
                    inline_braces += 1
                    buf.append(cur)
                    pos += 1
                    continue
                if cur in {"'", '"'}:
                    quote = cur
                    pos += 1
                    continue
                if cur == "\\":
                    if pos + 1 >= length:
                        return None
                    esc = raw[pos + 1]
                    buf.append(_decode_escape(esc))
                    pos += 2
                    continue
                buf.append(cur)
                pos += 1
            elif quote == "'":
                if cur == "'":
                    quote = None
                    pos += 1
                    continue
                buf.append(cur)
                pos += 1
            else:
                if cur == '"':
                    quote = None
                    pos += 1
                    continue
                if cur == "\\":
                    if pos + 1 >= length:
                        return None
                    esc = raw[pos + 1]
                    buf.append(_decode_escape(esc))
                    pos += 2
                    continue
                buf.append(cur)
                pos += 1

        if quote is not None:
            return None
        tokens.append(_LexToken("word", "".join(buf), start, pos))

    return tokens


def _decode_escape(ch: str) -> str:
    """Decode single-letter escapes recognized by ``yylex_token_escape``."""
    return {
        "a": "\a",
        "b": "\b",
        "e": "\x1b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "s": " ",
        "t": "\t",
        "v": "\v",
    }.get(ch, ch)


def _find_matching_lex_rbrace(
    tokens: Sequence[_LexToken],
    open_index: int,
) -> int | None:
    """Return index of ``rbrace`` matching ``tokens[open_index]``."""
    depth = 1
    for idx in range(open_index + 1, len(tokens)):
        if tokens[idx].kind == "lbrace":
            depth += 1
        elif tokens[idx].kind == "rbrace":
            depth -= 1
            if depth == 0:
                return idx
    return None


def _split_lex_statements(tokens: Sequence[_LexToken]) -> list[list[_LexToken]]:
    """Split lexed string tokens on top-level ``sep`` outside ``{ ... }``."""
    statements: list[list[_LexToken]] = []
    current: list[_LexToken] = []
    brace_close: int | None = None

    for idx, tok in enumerate(tokens):
        if brace_close is None and tok.kind == "lbrace":
            brace_close = _find_matching_lex_rbrace(tokens, idx)

        if brace_close is not None and idx < brace_close:
            current.append(tok)
            continue

        if brace_close == idx:
            brace_close = None
            current.append(tok)
            continue

        if tok.kind == "sep":
            if current:
                statements.append(current)
                current = []
        else:
            current.append(tok)

    if current:
        statements.append(current)
    return statements


def _redact_carrier_string(raw: str, *, depth: int) -> str:
    """Redact a tmux command string when at least one inner token changes."""
    if not any(ch.isspace() or ch in ";{}" for ch in raw):
        return raw
    lex_tokens = _tokenize_tmux_string(raw)
    if not lex_tokens:
        return raw

    replacements: list[tuple[int, int, str]] = []
    for stmt in _split_lex_statements(lex_tokens):
        stmt_strings = [";" if tok.kind == "sep" else tok.value for tok in stmt]
        redacted = _redact_single_command(
            stmt_strings,
            depth=depth + 1,
            allow_attached_semicolon=False,
        )
        if len(redacted) != len(stmt):
            continue
        for tok, new_val in zip(stmt, redacted, strict=True):
            if tok.kind == "word" and new_val != tok.value:
                replacements.append((tok.start, tok.end, shlex.quote(new_val)))

    if not replacements:
        return raw

    parts: list[str] = []
    cursor = 0
    for start, end, replacement in replacements:
        parts.append(raw[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(raw[cursor:])
    return "".join(parts)


def _redact_single_command(
    tokens: Sequence[str],
    *,
    depth: int = 0,
    allow_attached_semicolon: bool = True,
) -> list[str]:
    """Mask environment values within a single parsed tmux command."""
    out = list(tokens)
    if not out or depth >= _MAX_CARRIER_DEPTH:
        return out

    if out[0] == "{" and _find_matching_rbrace(out, 0) == len(out) - 1:
        out[1:-1] = _redact_command_tokens(
            out[1:-1],
            depth=depth + 1,
            allow_attached_semicolon=allow_attached_semicolon,
        )
        return out

    spec = _resolve_subcommand(out[0])
    if spec is None:
        return out

    canonical = spec.canonical
    if canonical in _ENV_FLAG_SUBCOMMANDS:
        _scan_subcommand_flags(out, spec.value_flags, redact_e_flag=True)
        return out

    flags_seen, positional = _scan_subcommand_flags(out, spec.value_flags)

    if canonical == "set-environment":
        if "u" not in flags_seen and "r" not in flags_seen and len(positional) >= 2:
            out[positional[1]] = _REDACTED
        return out

    selection = _select_carrier_targets(canonical, flags_seen, out, positional)
    if selection.tail_slice_start is not None:
        start = selection.tail_slice_start
        out[start:] = _redact_command_tokens(
            out[start:],
            depth=depth + 1,
            allow_attached_semicolon=allow_attached_semicolon,
        )
    for item in reversed(selection.items):
        if item.is_brace_block:
            out[item.start + 1 : item.end] = _redact_command_tokens(
                out[item.start + 1 : item.end],
                depth=depth + 1,
                allow_attached_semicolon=allow_attached_semicolon,
            )
        else:
            out[item.start] = _redact_carrier_string(out[item.start], depth=depth)

    return out


def _redact_command_tokens(
    tokens: Sequence[str],
    *,
    depth: int = 0,
    allow_attached_semicolon: bool = True,
) -> list[str]:
    """Redact every command in a ``;``-separated command list."""
    if not tokens or depth >= _MAX_CARRIER_DEPTH:
        return list(tokens)

    result: list[str] = []
    for segment in _split_command_list(
        tokens,
        allow_attached_semicolon=allow_attached_semicolon,
    ):
        redacted = (
            _redact_single_command(
                segment.tokens,
                depth=depth,
                allow_attached_semicolon=allow_attached_semicolon,
            )
            if segment.tokens
            else []
        )
        if segment.attached_semicolon and redacted:
            redacted[-1] = f"{redacted[-1]};"
        result.extend(redacted)
        if segment.standalone_semicolon:
            result.append(";")
    return result


def _redact_env_values(argv: Sequence[str]) -> list[str]:
    """Return *argv* with environment values masked and their names kept.

    Covers ``-e NAME=value`` on the commands that take it, the value argument
    of ``set-environment``, ``;``-chained commands, ``{ ... }`` command blocks,
    and tmux command-string carriers such as ``if-shell``, ``choose-tree``,
    ``bind-key``, and ``run-shell -C``. Only the logged copy goes through this;
    the argv tmux receives is unchanged.

    Examples
    --------
    >>> _redact_env_values(["tmux", "new-window", "-deTOKEN=hunter2"])
    ['tmux', 'new-window', '-deTOKEN=***']

    >>> _redact_env_values(["tmux", "splitw", "-e", "TOKEN=hunter2"])
    ['tmux', 'splitw', '-e', 'TOKEN=***']

    >>> _redact_env_values(["tmux", "setenv", "-t", "$0", "--", "-dash", "hunter2"])
    ['tmux', 'setenv', '-t', '$0', '--', '-dash', '***']

    >>> _redact_env_values(
    ...     ["tmux", "set-option", "-q", "@x", "1", ";", "new-window", "-eK=v"]
    ... )
    ['tmux', 'set-option', '-q', '@x', '1', ';', 'new-window', '-eK=***']

    >>> _redact_env_values(["tmux", "if-shell", "-F", "1", "new-window -eK=v"])
    ['tmux', 'if-shell', '-F', '1', "new-window '-eK=***'"]

    >>> _redact_env_values(
    ...     ["tmux", "bind-key", "C-b", "{", "new-window", "-e", "K=v", "}"]
    ... )
    ['tmux', 'bind-key', 'C-b', '{', 'new-window', '-e', 'K=***', '}']

    A flag that is not an environment assignment is left alone:

    >>> _redact_env_values(["tmux", "capture-pane", "-e", "-p"])
    ['tmux', 'capture-pane', '-e', '-p']
    """
    out = list(argv)
    if len(out) <= 1:
        return out
    cmd_index, _ = _scan_global_options(out, stop_on_unknown=False)
    if cmd_index is None:
        return out
    out[cmd_index:] = _redact_command_tokens(out[cmd_index:])
    return out


def _string_mentions_show_environment(raw: str, *, depth: int) -> bool:
    """Return True if carrier string *raw* resolves ``show-environment``."""
    if not any(ch.isspace() or ch in ";{}" for ch in raw):
        inner = _resolve_subcommand(raw)
        return inner is not None and inner.canonical == "show-environment"

    lex_tokens = _tokenize_tmux_string(raw)
    if not lex_tokens:
        return False

    for stmt in _split_lex_statements(lex_tokens):
        stmt_strings = [";" if tok.kind == "sep" else tok.value for tok in stmt]
        if _carrier_mentions_show_environment(
            stmt_strings,
            depth=depth + 1,
            allow_attached_semicolon=False,
        ):
            return True
    return False


def _carrier_mentions_show_environment(
    tokens: Sequence[str],
    *,
    depth: int = 0,
    allow_attached_semicolon: bool = True,
) -> bool:
    """Return True if *tokens* or any nested carrier resolves ``show-environment``."""
    if not tokens or depth >= _MAX_CARRIER_DEPTH:
        return False
    for segment in _split_command_list(
        tokens,
        allow_attached_semicolon=allow_attached_semicolon,
    ):
        seg_tokens = segment.tokens
        if not seg_tokens:
            continue
        if (
            seg_tokens[0] == "{"
            and _find_matching_rbrace(seg_tokens, 0) == len(seg_tokens) - 1
        ):
            if _carrier_mentions_show_environment(
                seg_tokens[1:-1],
                depth=depth + 1,
                allow_attached_semicolon=allow_attached_semicolon,
            ):
                return True
            continue

        spec = _resolve_subcommand(seg_tokens[0])
        if spec is None:
            continue
        if spec.canonical == "show-environment":
            return True

        probe = list(seg_tokens)
        flags_seen, positional = _scan_subcommand_flags(probe, spec.value_flags)
        selection = _select_carrier_targets(
            spec.canonical,
            flags_seen,
            probe,
            positional,
        )
        if (
            selection.tail_slice_start is not None
            and _carrier_mentions_show_environment(
                probe[selection.tail_slice_start :],
                depth=depth + 1,
                allow_attached_semicolon=allow_attached_semicolon,
            )
        ):
            return True
        for item in selection.items:
            if item.is_brace_block:
                if _carrier_mentions_show_environment(
                    probe[item.start + 1 : item.end],
                    depth=depth + 1,
                    allow_attached_semicolon=allow_attached_semicolon,
                ):
                    return True
            elif _string_mentions_show_environment(probe[item.start], depth=depth):
                return True
    return False


def _closes_shell_export(line: str, name: str) -> bool:
    """Return True when *line* closes ``NAME="..."; export NAME;`` unescaped."""
    suffix = f'"; export {name};'
    if not line.endswith(suffix):
        return False
    body_end = len(line) - len(suffix)
    backslashes = 0
    cursor = body_end - 1
    while cursor >= 0 and line[cursor] == "\\":
        backslashes += 1
        cursor -= 1
    return backslashes % 2 == 0


def _redact_shell_show_environment(lines: Sequence[str]) -> list[str]:
    """Mask ``show-environment -s`` output while keeping variable names."""
    redacted: list[str] = []
    multiline_name: str | None = None
    for line in lines:
        if multiline_name is not None:
            if _closes_shell_export(line, multiline_name):
                multiline_name = None
            redacted.append(_REDACTED)
            continue

        if line.startswith("unset ") and line.endswith(";") and "=" not in line:
            redacted.append(line)
            continue

        name, eq_quote, _ = line.partition('="')
        if eq_quote and name:
            prefix_len = len(name) + 2
            suffix = f'"; export {name};'
            if len(line) >= prefix_len + len(suffix) and _closes_shell_export(
                line[prefix_len:],
                name,
            ):
                redacted.append(f'{name}="{_REDACTED}"; export {name};')
            else:
                multiline_name = name
                redacted.append(f'{name}="{_REDACTED}"; export {name};')
            continue

        redacted.append(_REDACTED)
    return redacted


def _candidate_env_entry(line: str) -> tuple[bytes, str, bool] | None:
    """Parse *line* as a candidate ``RB_TREE`` entry ``(sort_bytes, name, is_set)``."""
    if "=" in line:
        name, _, _ = line.partition("=")
        is_set = True
    elif line.startswith("-") and len(line) > 1:
        name = line[1:]
        is_set = False
    else:
        return None

    if not name or any(ch.isspace() or not ch.isprintable() for ch in name):
        return None
    return (name.encode("utf-8", "surrogateescape"), name, is_set)


def _redact_default_show_environment(
    lines: Sequence[str],
    variable_name: str | None,
) -> list[str]:
    """Mask default ``show-environment`` output using ``RB_TREE`` sort order."""
    if not lines:
        return []
    if variable_name is not None:
        first = lines[0]
        if first == f"-{variable_name}" and len(lines) == 1:
            return [first]
        if first.startswith(f"{variable_name}="):
            return [
                f"{variable_name}={_REDACTED}",
                *(_REDACTED for _ in lines[1:]),
            ]
        return [_REDACTED for _ in lines]

    parsed = [_candidate_env_entry(line) for line in lines]
    if parsed[0] is None:
        return [_REDACTED for _ in lines]

    count = len(parsed)
    best_len = [0] * count
    next_idx = [-1] * count
    for idx in range(count - 1, -1, -1):
        entry = parsed[idx]
        if entry is None:
            continue
        best_len[idx] = 1
        key_bytes = entry[0]
        for later in range(idx + 1, count):
            later_entry = parsed[later]
            if later_entry is None or key_bytes >= later_entry[0]:
                continue
            cand_len = 1 + best_len[later]
            prev_next = next_idx[idx]
            prev_next_entry = parsed[prev_next] if prev_next != -1 else None
            if cand_len > best_len[idx] or (
                cand_len == best_len[idx]
                and prev_next_entry is not None
                and later_entry[0] < prev_next_entry[0]
            ):
                best_len[idx] = cand_len
                next_idx[idx] = later

    accepted: set[int] = set()
    cursor = 0
    while cursor != -1:
        accepted.add(cursor)
        cursor = next_idx[cursor]

    redacted: list[str] = []
    for idx, line in enumerate(lines):
        entry = parsed[idx]
        if idx in accepted and entry is not None:
            _, name, is_set = entry
            redacted.append(f"{name}={_REDACTED}" if is_set else line)
        else:
            redacted.append(_REDACTED)
    return redacted


def redact_stdout(argv: Sequence[str], lines: Sequence[str]) -> list[str]:
    """Mask environment variable values in ``show-environment`` stdout lines.

    Leaves output from other commands unchanged. Unscoped ``show-environment``
    output is validated against tmux's ``RB_TREE`` ``strcmp`` byte ordering so
    PEM headers, whitespace-bearing lines, and out-of-order continuations
    collapse to ``***``; pass ``-s`` or a single *variable* name when a
    multiline value could contain an ``=``-bearing token that sorts
    lexicographically after the variable name with no later entries to bound
    it. When ``show-environment`` is chained with another command or run inside
    a command carrier, every stdout line is masked to ``***``.

    Examples
    --------
    >>> redact_stdout(
    ...     ["tmux", "show-environment"],
    ...     ["-dash=secret", "EDITOR=vim", "-UNSET_VAR", "continuation"],
    ... )
    ['-dash=***', 'EDITOR=***', '-UNSET_VAR', '***']

    >>> redact_stdout(
    ...     ["tmux", "showenv", "-s"],
    ...     ['API_TOKEN="hunter2"; export API_TOKEN;', "unset OLD_VAR;"],
    ... )
    ['API_TOKEN="***"; export API_TOKEN;', 'unset OLD_VAR;']

    >>> redact_stdout(
    ...     ["tmux", "show-environment", ";", "list-sessions"],
    ...     ["API_TOKEN=hunter2", "work: 1 windows"],
    ... )
    ['***', '***']

    >>> redact_stdout(["tmux", "list-sessions"], ["work: 1 windows"])
    ['work: 1 windows']
    """
    tokens = [str(arg) for arg in argv]
    if len(tokens) <= 1:
        return list(lines)
    cmd_index, _ = _scan_global_options(tokens, stop_on_unknown=False)
    if cmd_index is None:
        return list(lines)

    cmd_tokens = tokens[cmd_index:]
    non_empty = [seg.tokens for seg in _split_command_list(cmd_tokens) if seg.tokens]
    if not non_empty:
        return list(lines)

    if len(non_empty) == 1:
        single = list(non_empty[0])
        spec = _resolve_subcommand(single[0])
        if spec is not None and spec.canonical == "show-environment":
            flags_seen, positional = _scan_subcommand_flags(single, spec.value_flags)
            if "s" in flags_seen:
                return _redact_shell_show_environment(lines)
            var_name = single[positional[0]] if positional else None
            return _redact_default_show_environment(lines, var_name)

    if _carrier_mentions_show_environment(cmd_tokens):
        return [_REDACTED for _ in lines]

    return list(lines)


def _safe_scalar(value: str) -> str:
    """Keep printable identities readable and escape control characters."""
    return value if value.isprintable() else ascii(value)


def _quote(value: str) -> str:
    """Quote a printable operation token or escape it as an ASCII literal."""
    return shlex.quote(value) if value.isprintable() else ascii(value)


def command_extra(argv: Sequence[str]) -> dict[str, str]:
    """Describe a tmux command and derive best-effort structured context."""
    tokens = [str(arg) for arg in argv]
    executable = tokens[0] if tokens else "tmux"
    cmd_index, socket = _scan_global_options(tokens, stop_on_unknown=True)
    subcommand = tokens[cmd_index] if cmd_index is not None else None

    masked = _redact_env_values(tokens) if tokens else [executable]
    extra = {"tmux_cmd": " ".join(_quote(token) for token in masked)}
    if subcommand is not None:
        extra["tmux_subcommand"] = _safe_scalar(subcommand)
    if socket is not None:
        extra["tmux_socket"] = _safe_scalar(socket)
    return extra


def object_extra(
    subcommand: str,
    *,
    socket: str | os.PathLike[str] | None = None,
    session: str | None = None,
    window: str | None = None,
    pane: str | None = None,
    target: str | int | None = None,
) -> dict[str, str]:
    """Build structured context for a tmux object lifecycle record."""
    extra = {"tmux_subcommand": subcommand}
    if socket is not None:
        extra["tmux_socket"] = _safe_scalar(str(socket))
    for key, value in (
        ("tmux_session", session),
        ("tmux_window", window),
        ("tmux_pane", pane),
        ("tmux_target", target),
    ):
        if value is not None:
            extra[key] = _safe_scalar(str(value))
    return extra
