"""Conftest.py (root-level).

We keep this in root pytest fixtures in pytest's doctest plugin to be available, as well
as avoiding conftest.py from being included in the wheel, in addition to pytest_plugin
for pytester only being available via the root directory.

See "pytest_plugins in non-top-level conftest files" in
https://docs.pytest.org/en/stable/deprecations.html
"""

from __future__ import annotations

import asyncio
import functools
import shutil
import typing as t

import pytest
from _pytest.doctest import DoctestItem

from libtmux._internal.control_mode import ControlMode
from libtmux.asyncio import Server as AsyncServer
from libtmux.asyncio.testing import MockTransport, error, ev, result
from libtmux.client import Client
from libtmux.formats import Format
from libtmux.pane import Pane
from libtmux.pytest_plugin import USING_ZSH
from libtmux.session import Session
from libtmux.window import Window

if t.TYPE_CHECKING:
    import pathlib

pytest_plugins = ["pytester"]


@pytest.fixture(autouse=True)
def add_doctest_fixtures(
    request: pytest.FixtureRequest,
    doctest_namespace: dict[str, t.Any],
) -> None:
    """Configure doctest fixtures for pytest-doctest."""
    doctest_namespace.setdefault("async_run", asyncio.run)
    doctest_namespace.setdefault("AsyncServer", AsyncServer)
    doctest_namespace.setdefault("MockTransport", MockTransport)
    doctest_namespace.setdefault("result", result)
    doctest_namespace.setdefault("error", error)
    doctest_namespace.setdefault("ev", ev)
    if isinstance(request._pyfuncitem, DoctestItem) and shutil.which("tmux"):
        request.getfixturevalue("set_home")
        doctest_item = request._pyfuncitem
        module_name = getattr(doctest_item.dtest, "name", "")
        if module_name.startswith("libtmux.asyncio"):
            should_override = False
        else:
            existing_server = doctest_namespace.get("Server")
            server_module = getattr(existing_server, "__module__", "")
            should_override = not server_module.startswith("libtmux.asyncio")
        if should_override:
            test_server_factory = request.getfixturevalue("TestServer")
            doctest_namespace["Server"] = test_server_factory
            doctest_namespace["Session"] = Session
            doctest_namespace["Window"] = Window
            doctest_namespace["Pane"] = Pane
            doctest_namespace["Client"] = Client
            doctest_namespace["Format"] = Format
            doctest_namespace["server"] = request.getfixturevalue("server")
            doctest_namespace["TestServer"] = test_server_factory
            raw_session: object = request.getfixturevalue("session")
            assert isinstance(raw_session, Session)
            session = raw_session
            doctest_namespace["session"] = session
            doctest_namespace["window"] = session.active_window
            doctest_namespace["pane"] = session.active_pane
            doctest_namespace["ControlMode"] = ControlMode
            doctest_namespace["control_mode"] = functools.partial(
                ControlMode,
                server=session.server,
                session=session,
            )
        doctest_namespace["request"] = request
        doctest_namespace["monkeypatch"] = request.getfixturevalue("monkeypatch")
        doctest_namespace["caplog"] = request.getfixturevalue("caplog")


@pytest.fixture(autouse=True)
def set_home(
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
) -> None:
    """Configure home directory for pytest tests."""
    monkeypatch.setenv("HOME", str(user_path))


@pytest.fixture(autouse=True)
def setup_fn(
    clear_env: None,
) -> None:
    """Function-level test configuration fixtures for pytest."""


@pytest.fixture(autouse=True, scope="session")
def setup_session(
    request: pytest.FixtureRequest,
    config_file: pathlib.Path,
) -> None:
    """Session-level test configuration for pytest."""
    if USING_ZSH:
        request.getfixturevalue("zshrc")
