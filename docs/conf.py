"""Sphinx configuration for portula."""

project = "portula"
author = "portula contributors"
copyright = "2026, portula contributors"
release = "0.5.0"
extensions = ["myst_parser"]
myst_enable_extensions = ["dollarmath"]
html_theme = "furo"
exclude_patterns = ["_build"]
nitpicky = True
