"""Sphinx configuration for libtmux."""

from __future__ import annotations

import pathlib
import sys

from gp_sphinx.config import make_linkcode_resolve, merge_sphinx_config
from gp_sphinx.defaults import DEFAULT_SPHINX_FONT_PRELOAD

import libtmux

# Get the project root dir, which is the parent dir of this
cwd = pathlib.Path(__file__).parent
project_root = cwd.parent
project_src = project_root / "src"

sys.path.insert(0, str(project_root))
sys.path.insert(0, str(project_src))

# package data
about: dict[str, str] = {}
with (project_src / "libtmux" / "__about__.py").open() as fp:
    exec(fp.read(), about)

conf = merge_sphinx_config(
    project=about["__title__"],
    version=about["__version__"],
    copyright=about["__copyright__"],
    source_repository=f"{about['__github__']}/",
    docs_url=about["__docs__"],
    source_branch="master",
    light_logo="img/libtmux.svg",
    dark_logo="img/libtmux.svg",
    extra_extensions=[
        "docs._ext.tmux_capabilities",
        "sphinx_autodoc_api_style",
        "sphinx_autodoc_pytest_fixtures",
        "sphinx.ext.todo",
    ],
    intersphinx_mapping={
        "python": ("https://docs.python.org/", None),
        "pytest": ("https://docs.pytest.org/en/stable/", None),
    },
    linkcode_resolve=make_linkcode_resolve(libtmux, about["__github__"], src_dir="src"),
    # Project-specific overrides
    theme_options={
        "announcement": (
            "<em>Friendly reminder:</em> 📌 Pin the package, libtmux is"
            " pre-1.0 and APIs will be <a href='/migration.html'>changing</a>"
            " throughout 2026."
        ),
    },
    html_favicon="_static/favicon.ico",
    ogp_image="_static/brand/opengraph-light.png",
    ogp_image_alt="libtmux for Python",
    html_css_files=["css/custom.css", "css/site-bars.css"],
    html_js_files=[("js/site-bars.js", {"defer": "defer"})],
    # The top bar sets its wordmark in IBM Plex Mono 600.
    sphinx_font_preload=[
        *DEFAULT_SPHINX_FONT_PRELOAD,
        ("IBM Plex Mono", 600, "normal"),
    ],
    html_extra_path=["manifest.json"],
    rediraffe_redirects="redirects.txt",
    # AGENTS.md (+ its CLAUDE.md symlink) is agent guidance, not a site
    # page; keep Sphinx from treating it as an orphan document.
    exclude_patterns=[
        "_build",
        "_ext",
        "AGENTS.md",
        "CLAUDE.md",
        "pages",
        "overrides",
    ],
)
conf["html_context"] = {
    **conf.get("html_context", {}),
    "brand_twitter_image": f"{about['__docs__']}/_static/brand/twitter-light.png",
}
globals().update(conf)
