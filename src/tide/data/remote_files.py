"""Remote files fetched over HTTP, from an address the operator configured.

The address is a template: `{key}` is where the object's key goes and
`{filename}`, when the store wants it, is the name the record gives the
file. Both are percent-encoded whole, so whatever a row holds lands as one
value in one place -- it cannot add a parameter, climb a path or name
another host. The template itself is checked once, when the server starts:
it must be http or https, and `{key}` must come after the host.

Standard library only. Fetching a file is one GET, and a server that keeps
no remote files should not need an HTTP client installed to start.
"""

from __future__ import annotations

from collections.abc import Iterator
import http.client
import urllib.error
import urllib.request
from urllib.parse import quote, urlsplit

from tide.services.remote_files import RemoteFileUnavailable

CHUNK = 65_536
PLACEHOLDERS = ("{key}", "{filename}")


class HttpRemoteFiles:
    """A file store answering `GET` with an object's bytes."""

    def __init__(
        self,
        download_url: str,
        *,
        header: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._template = _checked_template(download_url)
        self._headers = _parsed_header(header)
        self._timeout = timeout

    def __repr__(self) -> str:
        # The address may carry a webhook's secret path and the header is a
        # secret outright; a repr ends up in logs and tracebacks.
        return f"HttpRemoteFiles(host={urlsplit(self._template).hostname!r})"

    def open(self, key: str, *, filename: str) -> Iterator[bytes]:
        url = self._template.replace("{key}", quote(key, safe="")).replace(
            "{filename}", quote(filename, safe="")
        )
        request = urllib.request.Request(url, headers=self._headers, method="GET")
        try:
            response = urllib.request.urlopen(request, timeout=self._timeout)  # noqa: S310 - scheme checked at construction
        except urllib.error.HTTPError as error:
            error.close()
            raise RemoteFileUnavailable(
                f"the file store answered {error.code}"
            ) from None
        except (OSError, http.client.HTTPException):
            # `from None`: the cause's text carries the address.
            raise RemoteFileUnavailable("the file store could not be reached") from None
        if response.status != 200:
            response.close()
            raise RemoteFileUnavailable(f"the file store answered {response.status}")
        return _chunks(response)


def _chunks(response: http.client.HTTPResponse) -> Iterator[bytes]:
    try:
        while True:
            chunk = response.read(CHUNK)
            if not chunk:
                return
            yield chunk
    finally:
        response.close()


def _checked_template(download_url: str) -> str:
    template = download_url.strip()
    parts = urlsplit(template)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("a remote file address must be an http or https URL")
    if "{key}" not in template:
        raise ValueError("a remote file address must say where {key} goes")
    after_host = parts.path + "?" + parts.query
    if any(mark in parts.netloc for mark in "{}") or not parts.path.startswith("/"):
        raise ValueError(
            "a remote file address may place {key} in its path or its query, "
            "never in its host"
        )
    remainder = after_host
    for placeholder in PLACEHOLDERS:
        remainder = remainder.replace(placeholder, "")
    if "{" in remainder or "}" in remainder or parts.fragment:
        raise ValueError(
            "a remote file address knows two placeholders: {key} and {filename}"
        )
    return template


def _parsed_header(header: str | None) -> dict[str, str]:
    if header is None or not header.strip():
        return {}
    name, separator, value = header.partition(":")
    if not separator or not name.strip() or not value.strip():
        raise ValueError("a remote file header is written 'Name: value'")
    if any(character in header for character in "\r\n"):
        raise ValueError("a remote file header is one line")
    return {name.strip(): value.strip()}


__all__ = ["HttpRemoteFiles"]
