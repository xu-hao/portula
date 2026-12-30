"""Sphinx configuration for portula."""

project = "portula"
author = "portula contributors"
copyright = "2026, portula contributors"
release = "0.5.0"
extensions = ["myst_parser"]
myst_enable_extensions = ["dollarmath"]
myst_heading_anchors = 3  # lets a page link to a heading of another page
html_theme = "furo"
exclude_patterns = ["_build"]
nitpicky = True
