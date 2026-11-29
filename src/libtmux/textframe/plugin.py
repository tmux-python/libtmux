"""Syrupy snapshot extension and pytest hooks for TextFrame.

This module provides:
- TextFrameExtension: A syrupy extension for .frame snapshot files
- pytest_assertrepr_compare: Rich assertion output for TextFrame comparisons
- textframe_snapshot: Pre-configured snapshot fixture

When installed via `pip install libtmux[textframe]`, this plugin is
auto-discovered by pytest through the pytest11 entry point.
"""

from __future__ import annotations

import difflib
import typing as t

import pytest
from syrupy.assertion import SnapshotAssertion
from syrupy.extensions.single_file import SingleFileSnapshotExtension, WriteMode

from libtmux.textframe.core import ContentOverflowError, TextFrame

if t.TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import TypeAlias

    from syrupy.types import (
        PropertyName,
        PropertyPath,
        SerializableData,
        SerializedData,
    )

    PropertyFilter: TypeAlias = Callable[[PropertyName, PropertyPath], bool]
    PropertyMatcher: TypeAlias = Callable[
        [SerializableData, PropertyPath],
        SerializableData | None,
    ]
    AssertOperand: TypeAlias = (
        TextFrame
        | ContentOverflowError
        | SnapshotAssertion
        | str
        | bytes
        | int
        | float
        | bool
        | Sequence["AssertOperand"]
        | Mapping[str, "AssertOperand"]
        | None
    )


class TextFrameExtension(SingleFileSnapshotExtension):
    """Single-file extension for TextFrame snapshots (.frame files).

    Each test snapshot is stored in its own .frame file, providing cleaner
    git diffs compared to the multi-snapshot .ambr format.

    Notes
    -----
    This extension serializes:
    - TextFrame objects → their render() output
    - ContentOverflowError → their overflow_visual attribute
    - Other types → str() representation
    """

    _write_mode = WriteMode.TEXT
    file_extension = "frame"

    def serialize(
        self,
        data: SerializableData,
        *,
        exclude: PropertyFilter | None = None,
        include: PropertyFilter | None = None,
        matcher: PropertyMatcher | None = None,
    ) -> SerializedData:
        """Serialize data to ASCII frame representation.

        Parameters
        ----------
        data : SerializableData
            The data to serialize.
        exclude : PropertyFilter | None, optional
            Properties to exclude (unused for TextFrame).
        include : PropertyFilter | None, optional
            Properties to include (unused for TextFrame).
        matcher : PropertyMatcher | None, optional
            Custom matcher (unused for TextFrame).

        Returns
        -------
        SerializedData
            ASCII representation of the data.
        """
        if isinstance(data, TextFrame):
            return data.render()
        if isinstance(data, ContentOverflowError):
            return data.overflow_visual
        return str(data)


# pytest hooks (auto-discovered via pytest11 entry point)


def pytest_assertrepr_compare(
    config: pytest.Config,
    op: str,
    left: AssertOperand,
    right: AssertOperand,
) -> list[str] | None:
    """Provide rich assertion output for TextFrame comparisons.

    This hook provides detailed diff output when two TextFrame objects
    are compared with ==, showing dimension mismatches and content diffs.

    Parameters
    ----------
    config : pytest.Config
        The pytest configuration object.
    op : str
        The comparison operator (e.g., "==", "!=").
    left : AssertOperand
        The left operand of the comparison.
    right : AssertOperand
        The right operand of the comparison.

    Returns
    -------
    list[str] | None
        List of explanation lines, or None to use default behavior.
    """
    if not isinstance(left, TextFrame) or not isinstance(right, TextFrame):
        return None
    if op != "==":
        return None

    lines = ["TextFrame comparison failed:"]

    # Dimension mismatch
    if left.content_width != right.content_width:
        lines.append(f"  width: {left.content_width} != {right.content_width}")
    if left.content_height != right.content_height:
        lines.append(f"  height: {left.content_height} != {right.content_height}")

    # Content diff
    left_render = left.render().splitlines()
    right_render = right.render().splitlines()
    if left_render != right_render:
        lines.append("")
        lines.append("Content diff:")
        lines.extend(difflib.ndiff(right_render, left_render))

    return lines


@pytest.fixture
def textframe_snapshot(snapshot: SnapshotAssertion) -> SnapshotAssertion:
    """Snapshot fixture configured with TextFrameExtension.

    This fixture is auto-discovered when libtmux[textframe] is installed.
    It provides a pre-configured snapshot for TextFrame objects.

    Parameters
    ----------
    snapshot : SnapshotAssertion
        The default syrupy snapshot fixture.

    Returns
    -------
    SnapshotAssertion
        Snapshot configured with TextFrame serialization.

    Examples
    --------
    >>> def test_my_frame(textframe_snapshot):
    ...     frame = TextFrame(content_width=10, content_height=2)
    ...     frame.set_content(["hello", "world"])
    ...     assert frame == textframe_snapshot
    """
    return snapshot.use_extension(TextFrameExtension)
