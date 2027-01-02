"""Sphinx configuration for portula."""

from pygments.lexers.special import TextLexer
from sphinx.highlighting import lexers

project = "portula"
author = "portula contributors"
copyright = "2026, portula contributors"
release = "0.6.0"
extensions = ["myst_parser"]
myst_enable_extensions = ["dollarmath"]
myst_heading_anchors = 3  # lets a page link to a heading of another page
# Mermaid panels are checked structurally, not rendered by Sphinx; highlight them as plain text.
lexers["mermaid"] = TextLexer()
html_theme = "furo"
exclude_patterns = ["_build"]
nitpicky = True
