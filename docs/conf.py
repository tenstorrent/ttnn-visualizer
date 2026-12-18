# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

# Configuration file for the Sphinx documentation builder.
#
# This file only contains a selection of the most common options. For a full
# list see the documentation:
# https://www.sphinx-doc.org/en/master/usage/configuration.html

# -- Path setup --------------------------------------------------------------

import collections

# If extensions (or modules to document with autodoc) are in another directory,
# add these directories to sys.path here. If the directory is relative to the
# documentation root, use os.path.abspath to make it absolute, like shown here.
#
import os
import sys

sys.path.insert(0, os.path.abspath("."))

SphinxConfig = collections.namedtuple("SphinxConfig", ["fullname", "slug"])

# `fullname` is the display name for titles; `slug` is the path the site is served
# under on docs.tenstorrent.com, and must match DOC_SITE_BASE_URL in
# .github/workflows/build-docs.yml.
sphinx_config = SphinxConfig(fullname="TT-NN Visualizer&trade;", slug="ttnn-visualizer")

# Trailing slash required: sphinx-sitemap appends each page's path to it as-is.
docs_base_url = f"https://docs.tenstorrent.com/{sphinx_config.slug}/"

# -- Project information -----------------------------------------------------

project = sphinx_config.fullname
copyright = "2025, Tenstorrent"
author = "Tenstorrent"

# -- General configuration ---------------------------------------------------

# Add any Sphinx extension module names here, as strings. They can be
# extensions coming with Sphinx (named 'sphinx.ext.*') or your custom
# ones.
extensions = [
    "sphinx.ext.autodoc",
    "sphinx.ext.autosummary",
    "sphinx.ext.napoleon",
    "sphinxcontrib.email",
    "sphinx.ext.mathjax",
    "sphinx_sitemap",
    "myst_parser",
]

sitemap_locales = [None]
sitemap_url_scheme = "{link}"

source_suffix = [".rst", ".md"]

# Markdown links to a heading's slug (`page.md#some-heading`) resolve only for
# headings down to this level; the deepest one linked today is a ###.
myst_heading_anchors = 3

# Napoleon settings
napoleon_google_docstring = False
napoleon_numpy_docstring = True
napoleon_include_init_with_doc = True
napoleon_include_private_with_doc = False
napoleon_include_special_with_doc = True
napoleon_use_admonition_for_examples = False
napoleon_use_admonition_for_notes = False
napoleon_use_admonition_for_references = False
napoleon_use_ivar = False
napoleon_use_param = True
napoleon_use_rtype = True
napoleon_preprocess_types = False
napoleon_type_aliases = None
napoleon_attr_annotations = True

# Email settings
email_automode = True

# Add any paths that contain templates here, relative to this directory.
# List of patterns, relative to source directory, that match files and
# directories to ignore when looking for source files.
# This pattern also affects html_static_path and html_extra_path.
exclude_patterns = []

# -- Options for HTML output -------------------------------------------------

# The theme to use for HTML and HTML Help pages.  See the documentation for
# a list of builtin themes.
#

html_theme = "sphinx_rtd_theme"
html_theme_options = {
    "collapse_navigation": False,
    "titles_only": True,
    "navigation_depth": 2,
}
html_logo = "shared/images/tt_logo.svg"
html_favicon = "shared/images/favicon.png"
html_static_path = ["shared/_static"]
templates_path = ["shared/_templates"]
html_last_updated_fmt = "%b %d, %Y"
html_css_files = ["https://docs.tenstorrent.com/_static/tt_theme.css"]
html_baseurl = docs_base_url
html_context = {
    "logo_link_url": "https://docs.tenstorrent.com/",
    "search_site_base_url": docs_base_url,
}


def setup(app):
    app.add_css_file("tt_theme.css")
