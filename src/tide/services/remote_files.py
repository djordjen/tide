"""Files a record names and a store somewhere else keeps.

A remote file field has no column and no row in the attachment table. The
record's own fields say which object it is, how large it is and what to
call it, and the bytes are fetched from a store TIDE reaches over HTTP --
an application that already has documents arrives with exactly this shape,
and a legacy database is not TIDE's to add an attachment table to.

What a record says about such a file is therefore read off the row in
hand, and is the same four things a kept attachment says, so no surface
has to know which kind it is showing.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import mimetypes
from typing import Any, Protocol, runtime_checkable

from tide.compiler.normalized import NormalizedEntity, NormalizedField
from tide.runtime.errors import TideRuntimeError
from tide.security import PROTECTED


class RemoteFileUnavailable(TideRuntimeError):
    """The store did not hand the file over.

    The message is safe to show: it never repeats the store's address,
    which may carry a secret path, or anything that was sent to it.
    """

    code = "remote_file_unavailable"


@runtime_checkable
class RemoteFiles(Protocol):
    """Where remote files are fetched from."""

    def open(self, key: str, *, filename: str) -> Iterator[bytes]:
        """The object's bytes, or `RemoteFileUnavailable`.

        Raises before the first chunk when the store refuses, so a caller
        can still answer with a failure rather than half a file.
        """
        ...


def is_remote_file(field: NormalizedField) -> bool:
    return field.metadata["type"] == "file" and bool(field.metadata.get("remote"))


def remote_file_fields(entity: NormalizedEntity) -> tuple[str, ...]:
    """The names of an entity's remote file fields, in declaration order."""

    return tuple(name for name, field in entity.fields.items() if is_remote_file(field))


def remote_file_projection(
    field: NormalizedField, row: Mapping[str, Any]
) -> dict[str, Any] | None:
    """What ``row`` says about the file ``field`` names, or None without one.

    ``row`` is a record as its reader is allowed to see it. A name or a
    size that reader may not see is left out rather than leaked: the file
    is then called by its key, which they could already read, and its size
    is unknown.
    """

    key = row.get(field.name)
    if key is PROTECTED or not isinstance(key, str) or not key:
        return None
    remote = field.metadata["remote"]
    named = row.get(str(remote["filename"])) if remote.get("filename") else None
    filename = named.strip() if isinstance(named, str) and named.strip() else key
    size = row.get(str(remote["size"])) if remote.get("size") else None
    return {
        "identity": key,
        "filename": filename,
        "size": size if isinstance(size, int) and not isinstance(size, bool) else None,
        "content_type": content_type_of(filename, key),
    }


def content_type_of(*names: str) -> str:
    """What a file probably is, going by the first name that says.

    The row does not record a type, so the name's ending is all there is.
    It decides only what a download is labelled as; nothing is ever served
    for a browser to interpret.
    """

    for name in names:
        guessed, _encoding = mimetypes.guess_type(name)
        if guessed:
            return guessed
    return "application/octet-stream"


__all__ = [
    "RemoteFileUnavailable",
    "RemoteFiles",
    "content_type_of",
    "is_remote_file",
    "remote_file_fields",
    "remote_file_projection",
]
