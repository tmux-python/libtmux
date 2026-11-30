"""TextFrame - ASCII terminal frame simulator with pytest/syrupy integration."""

from __future__ import annotations

import typing as t

from libtmux.textframe.core import ContentOverflowError, TextFrame

__all__ = ["ContentOverflowError", "TextFrame"]

if t.TYPE_CHECKING:
    from libtmux.textframe.plugin import TextFrameExtension

    __all__ = ["ContentOverflowError", "TextFrame", "TextFrameExtension"]
else:
    try:
        from libtmux.textframe.plugin import TextFrameExtension

        __all__.append("TextFrameExtension")
    except ImportError:
        pass
