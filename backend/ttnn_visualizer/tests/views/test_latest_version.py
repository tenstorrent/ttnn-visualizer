# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
Tests for the /api/latest-version endpoint.

Tests both success and failure cases for fetching the latest version from PyPI.
"""

from http import HTTPStatus
from unittest.mock import MagicMock, patch

import pytest
from ttnn_visualizer import views


@pytest.fixture(autouse=True)
def no_cached_answer(monkeypatch):
    """Each test starts with nothing fetched: the answer is cached per process."""
    monkeypatch.setattr(views, "_latest_version_answer", None)


def _pypi_answering(mock_urlopen, body: bytes) -> None:
    mock_response = MagicMock()
    mock_response.read.return_value = body
    mock_response.__enter__.return_value = mock_response
    mock_response.__exit__.return_value = None
    mock_urlopen.return_value = mock_response


@pytest.fixture
def mock_pypi_response():
    """Fixture providing a mock PyPI RSS response with a version."""
    xml_content = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
        <channel>
            <title>PyPI Latest Releases</title>
            <item>
                <title>3.14.15</title>
                <description>Latest stable release</description>
            </item>
            <item>
                <title>3.14.14</title>
                <description>Previous release</description>
            </item>
        </channel>
    </rss>
    """
    return xml_content.encode("utf-8")


class TestLatestVersionSuccess:
    """Tests for successful version retrieval."""

    def test_returns_the_latest_version(self, client):
        """Test that the endpoint extracts the first (latest) version correctly."""
        xml_with_many_releases = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0">
            <channel>
                <item><title>01.0.0</title></item>
                <item><title>1.0.1</title></item>
                <item><title>2.0.0</title></item>
                <item><title>2.1.0</title></item>
            </channel>
        </rss>
        """.encode("utf-8")

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_response = MagicMock()
            mock_response.read.return_value = xml_with_many_releases
            mock_response.__enter__.return_value = mock_response
            mock_response.__exit__.return_value = None
            mock_urlopen.return_value = mock_response

            response = client.get("/api/latest-version")

        assert response.status_code == HTTPStatus.OK
        data = response.get_json()
        # The first match in the XML is returned
        assert data == "01.0.0"


class TestLatestVersionFailures:
    """Tests for failure scenarios."""

    def test_returns_error_when_http_request_fails(self, client):
        """Test that the endpoint handles HTTP errors gracefully."""
        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.side_effect = OSError("Network error")

            response = client.get("/api/latest-version")

        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        data = response.get_json()
        assert "error" in data
        assert data["error"] == "Failed to fetch releases"

    def test_returns_error_when_pypi_times_out(self, client):
        """Test that the endpoint handles timeout errors."""
        with patch("urllib.request.urlopen") as mock_urlopen:
            import socket

            mock_urlopen.side_effect = socket.timeout("Request timed out")

            response = client.get("/api/latest-version")

        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        data = response.get_json()
        assert data["error"] == "Failed to fetch releases"

    def test_returns_error_when_correlation_error_occurs(self, client):
        """Test handling of correlation errors (invalid host, DNS, etc)."""
        with patch("urllib.request.urlopen") as mock_urlopen:
            import urllib.error

            mock_urlopen.side_effect = urllib.error.URLError("Connection refused")

            response = client.get("/api/latest-version")

        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        data = response.get_json()
        assert data["error"] == "Failed to fetch releases"

    def test_returns_null_when_no_version_found_in_response(self, client):
        """Test that endpoint returns null when XML has no valid version."""
        xml_without_version = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0">
            <channel>
                <item><title>Release Notes</title></item>
                <item><title>Latest Update</title></item>
            </channel>
        </rss>
        """.encode("utf-8")

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_response = MagicMock()
            mock_response.read.return_value = xml_without_version
            mock_response.__enter__.return_value = mock_response
            mock_response.__exit__.return_value = None
            mock_urlopen.return_value = mock_response

            response = client.get("/api/latest-version")

        assert response.status_code == HTTPStatus.OK
        data = response.get_json()
        assert data is None

    def test_returns_error_when_response_is_malformed(self, client):
        """Test handling of malformed XML response."""
        malformed_xml = b"Not XML at all, just garbage <title> data"

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_response = MagicMock()
            mock_response.read.return_value = malformed_xml
            mock_response.__enter__.return_value = mock_response
            mock_response.__exit__.return_value = None
            mock_urlopen.return_value = mock_response

            response = client.get("/api/latest-version")

        # Should not crash, but regex will not find a version
        assert response.status_code == HTTPStatus.OK
        data = response.get_json()
        assert data is None

    def test_returns_error_when_response_is_empty(self, client):
        """Test handling of empty response from PyPI."""
        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_response = MagicMock()
            mock_response.read.return_value = b""
            mock_response.__enter__.return_value = mock_response
            mock_response.__exit__.return_value = None
            mock_urlopen.return_value = mock_response

            response = client.get("/api/latest-version")

        assert response.status_code == HTTPStatus.OK
        data = response.get_json()
        assert data is None


class TestLatestVersionEdgeCases:
    """Tests for edge cases and boundary conditions."""

    def test_makes_correct_request_to_pypi(self, client):
        """Test that the endpoint makes the correct HTTP request to PyPI."""
        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_response = MagicMock()
            mock_response.read.return_value = b"<title>1.0.0</title>"
            mock_response.__enter__.return_value = mock_response
            mock_response.__exit__.return_value = None
            mock_urlopen.return_value = mock_response

            client.get("/api/latest-version")

        # Verify the request was made with correct parameters
        assert mock_urlopen.called
        call_args = mock_urlopen.call_args
        request_obj = call_args[0][0]  # First positional argument

        assert (
            request_obj.full_url
            == "https://pypi.org/rss/project/ttnn-visualizer/releases.xml"
        )
        assert request_obj.method == "GET"
        assert request_obj.headers.get("Content-type") == "application/xml"

    def test_request_includes_timeout(self, client):
        """Test that the request includes a timeout of 2 seconds."""
        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_response = MagicMock()
            mock_response.read.return_value = b"<title>1.0.0</title>"
            mock_response.__enter__.return_value = mock_response
            mock_response.__exit__.return_value = None
            mock_urlopen.return_value = mock_response

            client.get("/api/latest-version")

        # Verify timeout parameter
        call_kwargs = mock_urlopen.call_args[1]
        assert call_kwargs.get("timeout") == 2


class TestLatestVersionCache:
    """An anonymous caller must not be able to drive outbound requests to PyPI."""

    def test_repeated_requests_share_one_fetch(self, client):
        with patch("urllib.request.urlopen") as mock_urlopen:
            _pypi_answering(mock_urlopen, b"<title>1.2.3</title>")

            answers = [client.get("/api/latest-version") for _ in range(5)]

        assert [answer.get_json() for answer in answers] == ["1.2.3"] * 5
        assert mock_urlopen.call_count == 1

    def test_a_failed_fetch_is_not_retried_by_the_next_request(self, client):
        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.side_effect = OSError("Network error")

            answers = [client.get("/api/latest-version") for _ in range(5)]

        assert {answer.status_code for answer in answers} == {
            HTTPStatus.INTERNAL_SERVER_ERROR
        }
        assert mock_urlopen.call_count == 1

    @pytest.mark.parametrize(
        "first_fetch, lifetime",
        [
            (b"<title>1.2.3</title>", views.LATEST_VERSION_CACHE_SECONDS),
            (OSError("Network error"), views.LATEST_VERSION_FAILURE_CACHE_SECONDS),
        ],
        ids=["answer", "failure"],
    )
    def test_the_cached_answer_expires(
        self, client, monkeypatch, first_fetch, lifetime
    ):
        now = [1000.0]
        monkeypatch.setattr(views.time, "monotonic", lambda: now[0])

        with patch("urllib.request.urlopen") as mock_urlopen:
            if isinstance(first_fetch, Exception):
                mock_urlopen.side_effect = first_fetch
            else:
                _pypi_answering(mock_urlopen, first_fetch)
            client.get("/api/latest-version")

            now[0] += lifetime - 1
            client.get("/api/latest-version")
            assert mock_urlopen.call_count == 1

            mock_urlopen.side_effect = None
            _pypi_answering(mock_urlopen, b"<title>2.0.0</title>")
            now[0] += 2
            response = client.get("/api/latest-version")

        assert mock_urlopen.call_count == 2
        assert response.get_json() == "2.0.0"

    def test_the_feed_read_is_bounded(self, client):
        with patch("urllib.request.urlopen") as mock_urlopen:
            _pypi_answering(mock_urlopen, b"<title>1.2.3</title>")

            client.get("/api/latest-version")

        read = mock_urlopen.return_value.read
        read.assert_called_once_with(views._MAX_RELEASES_FEED_BYTES)

    def test_a_failed_refresh_keeps_the_version_already_known(
        self, client, monkeypatch
    ):
        now = [1000.0]
        monkeypatch.setattr(views.time, "monotonic", lambda: now[0])

        with patch("urllib.request.urlopen") as mock_urlopen:
            _pypi_answering(mock_urlopen, b"<title>1.2.3</title>")
            client.get("/api/latest-version")

            mock_urlopen.side_effect = OSError("Network error")
            now[0] += views.LATEST_VERSION_CACHE_SECONDS + 1
            stale = client.get("/api/latest-version")
            # Retried after the shorter failure window, not the full one.
            now[0] += views.LATEST_VERSION_FAILURE_CACHE_SECONDS - 1
            client.get("/api/latest-version")
            assert mock_urlopen.call_count == 2
            now[0] += 2
            client.get("/api/latest-version")

        assert stale.status_code == HTTPStatus.OK
        assert stale.get_json() == "1.2.3"
        assert mock_urlopen.call_count == 3

    def test_a_feed_naming_no_version_is_fetched_once(self, client):
        with patch("urllib.request.urlopen") as mock_urlopen:
            _pypi_answering(mock_urlopen, b"<rss></rss>")

            answers = [client.get("/api/latest-version") for _ in range(2)]

        assert [answer.get_json() for answer in answers] == [None, None]
        assert mock_urlopen.call_count == 1
