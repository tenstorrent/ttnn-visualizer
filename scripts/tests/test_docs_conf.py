# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Pin the docs site's base URL to the path the deploy workflow publishes under.

`html_baseurl` once came from the display name (`TT-NN Visualizer&trade;`), so
every sitemap entry and canonical link pointed nowhere and nothing failed. The
search indexer reads `DOC_SITE_BASE_URL` from the workflow independently, so the
two have to agree as well.
"""

import runpy
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def docs_conf():
    # conf.py prepends to sys.path for Sphinx; keep that out of the test process.
    saved_path = list(sys.path)
    try:
        return runpy.run_path(str(REPO_ROOT / "docs" / "conf.py"))
    finally:
        sys.path[:] = saved_path


def test_base_url_is_a_well_formed_docs_path(docs_conf):
    base_url = docs_conf["html_baseurl"]

    assert base_url.startswith("https://docs.tenstorrent.com/")
    # sphinx-sitemap appends each page's path to it as-is.
    assert base_url.endswith("/")
    assert not any(char in base_url for char in "&; ")


def test_search_base_url_matches_base_url(docs_conf):
    assert (
        docs_conf["html_context"]["search_site_base_url"] == docs_conf["html_baseurl"]
    )


def test_base_url_matches_deploy_workflow(docs_conf):
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "build-docs.yml").read_text()
    )
    deployed_base_url = workflow["jobs"]["build"]["env"]["DOC_SITE_BASE_URL"]

    assert docs_conf["html_baseurl"].rstrip("/") == deployed_base_url.rstrip("/")
