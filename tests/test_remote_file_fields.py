"""A file whose bytes live somewhere TIDE does not keep them.

A `file` field holds a key into TIDE's own attachment store, which needs a
column and a table TIDE may create -- so a legacy database could declare no
file at all. A *remote* file field is the other shape, and the one an
application that already has documents arrives with: the row says which
object it is in columns of its own, and the bytes are fetched from a store
reached over HTTP.

What is pinned here:

- the field has no column: its value is the object key, worked out from the
  sibling fields that hold it, and a row with no key has no file;
- what a record says about its file is read off the row -- name, size --
  and never asked of an attachment table;
- reading the file is reading the record: the download goes through the
  record's own security, and a principal who may not read the key may not
  read the file;
- the key cannot steer the request anywhere but the configured store.
"""

from __future__ import annotations

import asyncio
import http.server
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from sqlalchemy import inspect

from tide import CompilationFailed, compile_project
from tide.compiler.normalized import field_is_writable
from tide.data import InMemoryRepository, QuerySpec, SortField, SQLAlchemyRepository
from tide.data.remote_files import HttpRemoteFiles
from tide.runtime import Channel, Principal, RequestContext
from tide.security import PROTECTED
from tide.services import RecordsService
from tide.services.attachments import file_fields
from tide.services.remote_files import (
    RemoteFileUnavailable,
    remote_file_fields,
    remote_file_projection,
)

MANIFEST = (
    'schema_version: "0.1"\n'
    "application: {name: Documents, version: 0.1.0}\n"
    "database: {mode: managed}\n"
    "model: {paths: [models]}\n"
    "views: {paths: [views]}\n"
    "security: {paths: [security]}\n"
    "presentation: {defaults: presentation/defaults.yaml}\n"
)

# The operator reads everything. The clerk may not read the composed name,
# and the guest may not read the column that holds the key.
POLICIES = (
    "permissions:\n"
    "- docs.all\n"
    "- docs.names\n"
    "- docs.keys\n"
    "roles:\n"
    "  operator:\n"
    "    grants: [docs.all, docs.names, docs.keys]\n"
    "  clerk:\n"
    "    grants: [docs.all, docs.keys]\n"
    "  guest:\n"
    "    grants: [docs.all, docs.names]\n"
    "field_policies:\n"
    "- entity: docs.Document\n"
    "  field: download_name\n"
    "  read: docs.names\n"
    "- entity: docs.Document\n"
    "  field: file_name\n"
    "  read: docs.keys\n"
)

HEAD = (
    "entity: docs.Document\n"
    "display: title\n"
    "expose:\n"
    "  rest:\n"
    "    path: documents\n"
    "    operations: [list, get, create, update]\n"
    "permissions: {list: docs.all, read: docs.all, create: docs.all,"
    " update: docs.all}\n"
    "fields:\n"
    "  id: {type: integer, primary_key: true}\n"
    "  title: {type: string, length: 80}\n"
    "  file_name: {type: string, length: 100}\n"
    "  file_type: {type: string, length: 30}\n"
    "  file_size: {type: integer}\n"
    "  pages: {type: integer}\n"
    "  download_name:\n"
    "    type: string\n"
    '    computed: {expression: "concat(title, file_type)"}\n'
)

SCAN = (
    "  scan:\n"
    "    type: file\n"
    "    remote:\n"
    "      key: [file_name, file_type]\n"
    "      size: file_size\n"
    "      filename: download_name\n"
)

BROWSE = (
    "view: docs.Document.browse\n"
    "entity: docs.Document\n"
    "kind: browse\n"
    "columns: [title, scan]\n"
    "search: [title]\n"
)

FORM = (
    "view: docs.Document.form\n"
    "entity: docs.Document\n"
    "kind: form\n"
    "layout:\n"
    "  - group: Document\n"
    "    rows:\n"
    "      - [title]\n"
    "      - [scan]\n"
)

DEFAULTS = (
    "navigation:\n"
    "  - label: Documents\n"
    "    items:\n"
    "      - view: docs.Document.browse\n"
)

DOCUMENTS = [
    {
        "id": 1,
        "title": "Passport",
        "file_name": "2f9c41e1",
        "file_type": ".pdf",
        "file_size": 2048,
        "pages": 2,
    },
    # Removed in the application these rows come from: an empty name.
    {
        "id": 2,
        "title": "Visa",
        "file_name": "",
        "file_type": "",
        "file_size": 0,
        "pages": None,
    },
    {
        "id": 3,
        "title": "Medical",
        "file_name": "77aa",
        "file_type": ".jpg",
        "file_size": None,
        "pages": 1,
    },
    {
        "id": 4,
        "title": "Never uploaded",
        "file_name": None,
        "file_type": None,
        "file_size": None,
        "pages": None,
    },
    # Half a key is not a key: every part has to be there.
    {
        "id": 5,
        "title": "Half recorded",
        "file_name": "9b1d",
        "file_type": None,
        "file_size": 10,
        "pages": None,
    },
]


def _project(
    tmp_path: Path,
    scan: str = SCAN,
) -> Path:
    project = tmp_path / "documents"
    for relative, text in (
        ("tide.yaml", MANIFEST),
        ("security/policies.yaml", POLICIES),
        ("models/document.yaml", HEAD + scan),
        ("views/document-browse.yaml", BROWSE),
        ("views/document-form.yaml", FORM),
        ("presentation/defaults.yaml", DEFAULTS),
    ):
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return project


def _codes(error: CompilationFailed) -> set[str]:
    return {diagnostic.code for diagnostic in error.diagnostics}


def _context(role: str = "operator") -> RequestContext:
    return RequestContext(
        Principal(f"tests:{role}", roles=frozenset({role})),
        channel=Channel.REST,
        correlation_id="remote-files",
    )


# --- what the declaration means ----------------------------------------------


def test_a_remote_file_field_is_worked_out_from_the_fields_that_hold_its_key(
    tmp_path: Path,
) -> None:
    model = compile_project(_project(tmp_path))
    entity = model.entity("docs.Document")
    field = entity.field("scan")

    assert field.metadata["type"] == "file"
    assert field.metadata["remote"]["key"] == ("file_name", "file_type")
    assert field.metadata["remote"]["size"] == "file_size"
    assert field.metadata["remote"]["filename"] == "download_name"
    # No column of its own, and nothing a caller may assign.
    assert field.metadata["computed"]["materialization"] == "virtual"
    assert not field_is_writable(field, "create")
    assert not field_is_writable(field, "update")
    # Reading it is reading the key.
    assert set(field.dependencies) == {"file_name", "file_type"}
    # A file is not something to sort or filter by, however it is stored.
    assert "queryable" not in field.metadata
    assert remote_file_fields(entity) == ("scan",)
    # ...and it is not one of the files TIDE keeps the bytes of.
    assert file_fields(entity) == ()


LEGACY = (
    "entity: docs.Document\n"
    "storage: {table: Document}\n"
    "display: title\n"
    "fields:\n"
    "  id: {type: integer, primary_key: true, column: OID}\n"
    "  title: {type: string, length: 80, column: Number}\n"
    "  file_name: {type: string, length: 100, column: FileName}\n"
    "  file_type: {type: string, length: 30, column: FileType}\n"
    "  file_size: {type: integer, column: FileSize}\n"
)


def _legacy_project(tmp_path: Path, scan: str) -> Path:
    project = tmp_path / "legacy"
    (project / "models").mkdir(parents=True)
    (project / "tide.yaml").write_text(
        'schema_version: "0.1"\n'
        "application: {name: Legacy, version: 0.1.0}\n"
        "database: {mode: legacy}\n"
        "model: {paths: [models]}\n",
        encoding="utf-8",
    )
    (project / "models" / "document.yaml").write_text(LEGACY + scan, encoding="utf-8")
    return project


def test_a_legacy_database_may_declare_a_remote_file(tmp_path: Path) -> None:
    """The row already has the columns; TIDE adds nothing to the schema.

    A file TIDE keeps is still refused there: it needs a column and a table.
    """

    model = compile_project(
        _legacy_project(
            tmp_path,
            "  scan:\n"
            "    type: file\n"
            "    remote: {key: [file_name, file_type], size: file_size}\n",
        )
    )
    assert model.entity("docs.Document").field("scan").metadata["remote"]

    with pytest.raises(CompilationFailed) as caught:
        compile_project(
            _legacy_project(
                tmp_path / "kept", "  scan: {type: file, max_size: 1mb, column: Scan}\n"
            )
        )
    assert "TIDE290" in _codes(caught.value)


def test_the_name_and_the_size_are_optional(tmp_path: Path) -> None:
    model = compile_project(
        _project(tmp_path, "  scan: {type: file, remote: {key: [file_name]}}\n")
    )

    remote = model.entity("docs.Document").field("scan").metadata["remote"]
    assert remote["key"] == ("file_name",)
    assert "size" not in remote and "filename" not in remote


@pytest.mark.parametrize(
    ("remote", "why"),
    [
        ("{key: [missing]}", "names no field"),
        ("{key: [file_size]}", "text"),
        ("{key: [download_name]}", "stored"),
        ("{key: [scan]}", "text"),
        ("{key: [file_name], size: title}", "whole number"),
        ("{key: [file_name], size: missing}", "names no field"),
        ("{key: [file_name], filename: pages}", "text"),
        ("{key: [file_name], filename: missing}", "names no field"),
        ("{key: [file_name], filename: scan}", "text"),
    ],
)
def test_a_remote_file_names_fields_that_can_hold_what_it_asks_of_them(
    tmp_path: Path, remote: str, why: str
) -> None:
    with pytest.raises(CompilationFailed) as caught:
        compile_project(
            _project(tmp_path, f"  scan: {{type: file, remote: {remote}}}\n")
        )

    messages = [
        diagnostic.message
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "TIDE298"
    ]
    assert messages and any(why in message for message in messages), messages
    # Its own refusal, not a complaint about an expression nobody wrote.
    assert not any(
        "computed" in ".".join(str(part) for part in diagnostic.path)
        for diagnostic in caught.value.diagnostics
    )


def test_a_key_needs_at_least_one_field(tmp_path: Path) -> None:
    with pytest.raises(CompilationFailed):
        compile_project(
            _project(tmp_path, "  scan: {type: file, remote: {key: []}}\n")
        )


@pytest.mark.parametrize(
    "declaration",
    [
        "  note: {type: string, remote: {key: [file_name]}}\n",
        "  scan: {type: file, max_size: 1mb, remote: {key: [file_name]}}\n",
        "  scan: {type: file, accept: [pdf], remote: {key: [file_name]}}\n",
        "  scan: {type: file, required: true, remote: {key: [file_name]}}\n",
    ],
)
def test_remote_refuses_what_nothing_would_read(
    tmp_path: Path, declaration: str
) -> None:
    """Nothing uploads through a remote file field, so nothing bounds one."""

    with pytest.raises(CompilationFailed) as caught:
        compile_project(_project(tmp_path, declaration))

    assert "TIDE299" in _codes(caught.value)


def test_a_remote_file_is_not_also_computed(tmp_path: Path) -> None:
    with pytest.raises(CompilationFailed) as caught:
        compile_project(
            _project(
                tmp_path,
                "  scan: {type: file, remote: {key: [file_name]},"
                " computed: {expression: title}}\n",
            )
        )

    assert "TIDE289" in _codes(caught.value)


# --- the value on the record --------------------------------------------------


@pytest.fixture(params=("memory", "sql"))
def records(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[RecordsService]:
    model = compile_project(_project(tmp_path))
    if request.param == "memory":
        repository: InMemoryRepository | SQLAlchemyRepository = InMemoryRepository()
    else:
        repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
        repository.create_schema()
    repository.seed("docs.Document", DOCUMENTS)
    yield RecordsService(model, repository)
    if isinstance(repository, SQLAlchemyRepository):
        repository.dispose()


def test_a_record_names_its_object_and_a_row_without_a_key_has_no_file(
    records: RecordsService,
) -> None:
    page = records.query_page(
        "docs.Document", QuerySpec(sort=(SortField("id"),)), _context()
    )

    assert {record["id"]: record["scan"] for record in page.records} == {
        1: "2f9c41e1.pdf",
        2: None,
        3: "77aa.jpg",
        4: None,
        5: None,
    }
    assert records.get("docs.Document", 1, _context())["scan"] == "2f9c41e1.pdf"


def test_the_database_has_no_column_for_it(tmp_path: Path) -> None:
    model = compile_project(_project(tmp_path))
    repository = SQLAlchemyRepository(model, "sqlite+pysqlite:///:memory:")
    try:
        repository.create_schema()
        columns = {
            column["name"]
            for column in inspect(repository.engine).get_columns("docs_document")
        }
    finally:
        repository.dispose()

    assert "scan" not in columns
    assert {"file_name", "file_type", "file_size"} <= columns


def test_a_file_is_not_sorted_by(records: RecordsService) -> None:
    with pytest.raises(Exception) as caught:
        records.query_page(
            "docs.Document", QuerySpec(sort=(SortField("scan"),)), _context()
        )

    assert "scan" in str(caught.value)


def test_a_reader_without_the_key_does_not_read_the_file(
    records: RecordsService,
) -> None:
    assert records.get("docs.Document", 1, _context("guest"))["scan"] is PROTECTED


def test_what_a_record_says_about_its_file_is_read_off_the_row(
    records: RecordsService,
) -> None:
    field = records.model.entity("docs.Document").field("scan")

    def said(identity: int, role: str = "operator") -> dict[str, Any] | None:
        return remote_file_projection(
            field, records.get("docs.Document", identity, _context(role))
        )

    assert said(1) == {
        "identity": "2f9c41e1.pdf",
        "filename": "Passport.pdf",
        "size": 2048,
        "content_type": "application/pdf",
    }
    assert said(2) is None
    # A row that never recorded a size says so rather than inventing one.
    assert said(3) == {
        "identity": "77aa.jpg",
        "filename": "Medical.jpg",
        "size": None,
        "content_type": "image/jpeg",
    }
    # The clerk may not read the composed name: the file is still theirs to
    # fetch, under the only name left to give it.
    assert said(1, "clerk") == {
        "identity": "2f9c41e1.pdf",
        "filename": "2f9c41e1.pdf",
        "size": 2048,
        "content_type": "application/pdf",
    }
    assert said(1, "guest") is None


def test_a_name_that_does_not_say_what_the_file_is_leaves_that_to_the_key(
    tmp_path: Path,
) -> None:
    model = compile_project(
        _project(
            tmp_path,
            "  scan:\n"
            "    type: file\n"
            "    remote: {key: [file_name, file_type], filename: title}\n",
        )
    )
    repository = InMemoryRepository()
    repository.seed("docs.Document", DOCUMENTS)
    records = RecordsService(model, repository)

    said = remote_file_projection(
        model.entity("docs.Document").field("scan"),
        records.get("docs.Document", 1, _context()),
    )

    assert said is not None
    assert said["filename"] == "Passport"
    assert said["content_type"] == "application/pdf"


def test_without_a_declared_name_the_key_is_the_name(tmp_path: Path) -> None:
    model = compile_project(
        _project(
            tmp_path,
            "  scan: {type: file, remote: {key: [file_name, file_type]}}\n",
        )
    )
    repository = InMemoryRepository()
    repository.seed("docs.Document", DOCUMENTS)
    records = RecordsService(model, repository)

    assert remote_file_projection(
        model.entity("docs.Document").field("scan"),
        records.get("docs.Document", 1, _context()),
    ) == {
        "identity": "2f9c41e1.pdf",
        "filename": "2f9c41e1.pdf",
        "size": None,
        "content_type": "application/pdf",
    }


# --- over REST ----------------------------------------------------------------

TOKEN = "tide-development-token-that-is-long-enough"


class _Store:
    """A store that hands back what it was seeded with, and says what was asked."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects
        self.asked: list[tuple[str, str]] = []

    def open(self, key: str, *, filename: str) -> Iterator[bytes]:
        self.asked.append((key, filename))
        if key not in self.objects:
            raise RemoteFileUnavailable(f"the file store has no {key}")
        body = self.objects[key]
        return iter((body[:3], body[3:]))


def _api_app(
    tmp_path: Path, role: str = "operator", store: object | None = None
) -> object:
    from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app

    model = compile_project(_project(tmp_path))
    repository = InMemoryRepository()
    repository.seed("docs.Document", DOCUMENTS)
    return build_fastapi_app(
        model,
        RecordsService(model, repository),
        DevelopmentTokenAuthenticator(
            TOKEN,
            Principal("api:test", roles=frozenset({role})),
        ),
        remote_files=store,  # type: ignore[arg-type]
    )


def _rest(app: object, method: str, path: str, **kwargs: Any) -> Any:
    import asyncio

    import httpx

    headers = {"Authorization": f"Bearer {TOKEN}", **kwargs.pop("headers", {})}

    async def exercise() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://testserver",
        ) as client:
            return await client.request(
                method,
                path,
                headers=headers,
                **kwargs,
            )

    return asyncio.run(exercise())


def test_rest_describes_the_file_the_way_it_describes_any_other(
    tmp_path: Path,
) -> None:
    app = _api_app(tmp_path, store=_Store({}))

    one = _rest(app, "GET", "/api/v1/documents/1").json()
    assert one["scan"] == {
        "identity": "2f9c41e1.pdf",
        "filename": "Passport.pdf",
        "size": 2048,
        "content_type": "application/pdf",
    }
    assert _rest(app, "GET", "/api/v1/documents/2").json()["scan"] is None

    listed = _rest(app, "GET", "/api/v1/documents", params={"sort": "id"}).json()
    assert [
        record["scan"] and record["scan"]["filename"] for record in listed["records"]
    ] == [
        "Passport.pdf",
        None,
        "Medical.jpg",
        None,
        None,
    ]


def test_rest_downloads_the_file_through_the_record(tmp_path: Path) -> None:
    store = _Store({"2f9c41e1.pdf": b"%PDF-bytes"})
    app = _api_app(tmp_path, store=store)

    response = _rest(app, "GET", "/api/v1/documents/1/_files/scan")

    assert response.status_code == 200
    assert response.content == b"%PDF-bytes"
    assert response.headers["content-type"] == "application/pdf"
    assert "Passport.pdf" in response.headers["content-disposition"]
    assert response.headers["content-disposition"].startswith("attachment")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert store.asked == [("2f9c41e1.pdf", "Passport.pdf")]


def test_a_record_without_a_file_has_nothing_to_download(tmp_path: Path) -> None:
    store = _Store({})
    app = _api_app(tmp_path, store=store)

    assert _rest(app, "GET", "/api/v1/documents/2/_files/scan").status_code == 404
    assert _rest(app, "GET", "/api/v1/documents/99/_files/scan").status_code == 404
    assert _rest(app, "GET", "/api/v1/documents/1/_files/title").status_code == 404
    assert store.asked == []


def test_a_reader_without_the_key_may_not_download(tmp_path: Path) -> None:
    store = _Store({"2f9c41e1.pdf": b"%PDF-bytes"})
    app = _api_app(tmp_path, role="guest", store=store)

    assert _rest(app, "GET", "/api/v1/documents/1/_files/scan").status_code == 403
    assert store.asked == []


def test_a_store_that_does_not_answer_is_the_stores_failure(tmp_path: Path) -> None:
    """Not a 404: the record says there is a file."""

    response = _rest(
        _api_app(tmp_path, store=_Store({})), "GET", "/api/v1/documents/1/_files/scan"
    )

    assert response.status_code == 502
    assert response.json()["code"] == "remote_file_unavailable"


def test_a_server_with_no_store_says_so(tmp_path: Path) -> None:
    response = _rest(_api_app(tmp_path), "GET", "/api/v1/documents/1/_files/scan")

    assert response.status_code == 503
    assert response.json()["code"] == "remote_files_not_configured"


def test_nothing_uploads_through_a_remote_file_field(tmp_path: Path) -> None:
    app = _api_app(tmp_path, store=_Store({}))

    upload = _rest(
        app,
        "POST",
        "/api/v1/documents/_files/scan",
        files={"file": ("a.pdf", b"x", "application/pdf")},
    )
    assert upload.status_code == 404

    manifest = _rest(app, "GET", "/api/v1/_tide/presentation").json()
    scan = manifest["forms"]["docs.Document.form"]["fields"]["scan"]
    assert scan["writable"] is False
    assert scan["upload_path"] is None
    # Assigning the key by hand is assigning a field nobody may write.
    refused = _rest(
        app, "PATCH", "/api/v1/documents/1", json={"scan": "other.pdf"},
        headers={"If-Match": "*"},
    )
    assert refused.status_code == 422


def test_a_kept_file_and_a_remote_one_live_on_the_same_record(tmp_path: Path) -> None:
    """One address for both, and only the kept one takes an upload."""

    from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app
    from tide.services.attachment_store import (
        InMemoryAttachmentBytes,
        InMemoryAttachmentRows,
    )
    from tide.services.attachments import AttachmentService

    model = compile_project(
        _project(tmp_path, SCAN + "  signed: {type: file, max_size: 1kb}\n")
    )
    assert file_fields(model.entity("docs.Document")) == ("signed",)
    repository = InMemoryRepository()
    repository.seed("docs.Document", DOCUMENTS)
    attachments = AttachmentService(
        model, InMemoryAttachmentRows(), InMemoryAttachmentBytes()
    )
    app = build_fastapi_app(
        model,
        RecordsService(model, repository, attachments=attachments),
        DevelopmentTokenAuthenticator(
            TOKEN, Principal("api:test", roles=frozenset({"operator"}))
        ),
        attachments=attachments,
        remote_files=_Store({"2f9c41e1.pdf": b"%PDF-remote"}),
    )
    upload = {"X-Tide-Filename": "signed.pdf", "Content-Type": "application/pdf"}

    refused = _rest(
        app, "POST", "/api/v1/documents/_files/scan", headers=upload, content=b"x"
    )
    staged = _rest(
        app, "POST", "/api/v1/documents/_files/signed", headers=upload, content=b"kept"
    )
    assert refused.status_code == 404
    assert staged.status_code == 201
    # A field that holds no file has nothing at this address, whichever
    # stores the server has.
    assert _rest(app, "GET", "/api/v1/documents/1/_files/title").status_code == 404
    saved = _rest(
        app,
        "PATCH",
        "/api/v1/documents/1",
        json={"signed": staged.json()["identity"]},
    )
    assert saved.status_code == 200, saved.text

    one = _rest(app, "GET", "/api/v1/documents/1").json()
    assert one["scan"]["filename"] == "Passport.pdf"
    assert one["signed"]["filename"] == "signed.pdf"
    assert (
        _rest(app, "GET", "/api/v1/documents/1/_files/scan").content == b"%PDF-remote"
    )
    assert _rest(app, "GET", "/api/v1/documents/1/_files/signed").content == b"kept"


# --- the store itself ---------------------------------------------------------


class _Gateway(http.server.BaseHTTPRequestHandler):
    seen: list[tuple[str, dict[str, str]]] = []

    def do_GET(self) -> None:  # noqa: N802 - the base class names it
        type(self).seen.append((self.path, dict(self.headers.items())))
        query = parse_qs(urlsplit(self.path).query)
        key = query.get("id", [""])[0]
        if key == "2f9c41e1.pdf":
            body = b"%PDF-" + b"x" * 200_000
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *arguments: Any) -> None:
        return


@pytest.fixture()
def gateway() -> Iterator[str]:
    _Gateway.seen = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Gateway)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_the_http_store_fetches_by_key(gateway: str) -> None:
    store = HttpRemoteFiles(
        f"{gateway}/webhook/download?id={{key}}&file_name={{filename}}",
        header="X-Tide-Key: s3cret",
    )

    body = b"".join(store.open("2f9c41e1.pdf", filename="Ana Zorić - Passport.pdf"))

    assert body == b"%PDF-" + b"x" * 200_000
    path, headers = _Gateway.seen[-1]
    query = parse_qs(urlsplit(path).query)
    assert urlsplit(path).path == "/webhook/download"
    assert query == {"id": ["2f9c41e1.pdf"], "file_name": ["Ana Zorić - Passport.pdf"]}
    assert headers["X-Tide-Key"] == "s3cret"


def test_a_key_cannot_add_to_the_request(gateway: str) -> None:
    """Whatever a row holds is one value in one place."""

    store = HttpRemoteFiles(f"{gateway}/webhook/download?id={{key}}")

    with pytest.raises(RemoteFileUnavailable):
        b"".join(store.open("x&id=2f9c41e1.pdf", filename="x"))
    with pytest.raises(RemoteFileUnavailable):
        b"".join(store.open("../../2f9c41e1.pdf#", filename="x"))

    for path, _headers in _Gateway.seen:
        assert urlsplit(path).path == "/webhook/download"
        assert parse_qs(urlsplit(path).query)["id"][0] in {
            "x&id=2f9c41e1.pdf",
            "../../2f9c41e1.pdf#",
        }


def test_a_store_that_refuses_or_is_not_there_is_unavailable(gateway: str) -> None:
    with pytest.raises(RemoteFileUnavailable):
        b"".join(
            HttpRemoteFiles(f"{gateway}/download?id={{key}}").open(
                "missing.pdf", filename="x"
            )
        )
    with pytest.raises(RemoteFileUnavailable):
        b"".join(
            HttpRemoteFiles("http://127.0.0.1:9/download?id={key}", timeout=2).open(
                "2f9c41e1.pdf", filename="x"
            )
        )


@pytest.mark.parametrize(
    "template",
    [
        "https://files.example/download",
        "https://{key}.example/download",
        "https://files.example{key}",
        "ftp://files.example/{key}",
        "files.example/{key}",
        "https://files.example/{key}?as={name}",
    ],
)
def test_a_store_address_that_could_not_be_trusted_is_refused(template: str) -> None:
    with pytest.raises(ValueError):
        HttpRemoteFiles(template)


@pytest.mark.parametrize("header", ["no-colon", ": value", "Name:", "Name:  "])
def test_a_header_that_is_not_one_is_refused(header: str) -> None:
    with pytest.raises(ValueError):
        HttpRemoteFiles("https://files.example/{key}", header=header)


def test_a_failure_never_repeats_the_address_or_the_header(gateway: str) -> None:
    """The address may carry a webhook's secret path; the header is a secret."""

    store = HttpRemoteFiles(
        f"{gateway}/hook-5ecret/download?id={{key}}", header="X-Tide-Key: s3cret"
    )

    with pytest.raises(RemoteFileUnavailable) as caught:
        b"".join(store.open("missing.pdf", filename="x"))

    assert "5ecret" not in str(caught.value)
    assert "s3cret" not in str(caught.value)
    assert "s3cret" not in repr(store) and "5ecret" not in repr(store)


# --- through the API client ---------------------------------------------------


def _sync_client(app: Any) -> httpx.Client:
    """An httpx.Client over the ASGI app, for `TideApiClient`."""

    def dispatch(request: httpx.Request) -> httpx.Response:
        async def send() -> httpx.Response:
            async with httpx.AsyncClient(
                base_url="http://127.0.0.1",
                transport=httpx.ASGITransport(app=app),
            ) as client:
                response = await client.request(
                    request.method,
                    str(request.url),
                    headers=request.headers,
                    content=request.content,
                )
                return httpx.Response(
                    response.status_code,
                    headers=response.headers,
                    content=await response.aread(),
                    request=request,
                )

        return asyncio.run(send())

    return httpx.Client(
        base_url="http://127.0.0.1", transport=httpx.MockTransport(dispatch)
    )


def test_the_api_client_reads_the_same_record_the_service_does(
    tmp_path: Path,
) -> None:
    """A terminal talking to a server sees what one beside the database sees."""

    from tide.api.client import TideApiClient

    app = _api_app(tmp_path, store=_Store({}))
    model = compile_project(_project(tmp_path / "again"))

    with _sync_client(app) as transport:
        client = TideApiClient(model, "http://127.0.0.1", TOKEN, http_client=transport)
        client.connect()
        with_file = client.get_record("docs.Document", 1).values
        without = client.get_record("docs.Document", 2).values

    assert with_file["scan"] == "2f9c41e1.pdf"
    assert without["scan"] is None
    assert remote_file_projection(
        model.entity("docs.Document").field("scan"), with_file
    ) == {
        "identity": "2f9c41e1.pdf",
        "filename": "Passport.pdf",
        "size": 2048,
        "content_type": "application/pdf",
    }


# --- in the terminal ----------------------------------------------------------


def test_the_terminal_shows_the_name_and_never_the_key(tmp_path: Path) -> None:
    """In the list and on the form alike, with or without a server between."""

    from types import SimpleNamespace

    from tide.tui.form import RecordEditScreen
    from tide.tui.table import list_cell_text

    model = compile_project(_project(tmp_path))
    entity = model.entity("docs.Document")
    field = entity.field("scan")
    repository = InMemoryRepository()
    repository.seed("docs.Document", DOCUMENTS)
    records = RecordsService(model, repository)
    passport = records.get("docs.Document", 1, _context())
    visa = records.get("docs.Document", 2, _context())

    # Every terminal list -- the browse and a record's related list -- draws
    # its cells through this one function.
    def no_reference(target_entity: str, identity: Any) -> str:
        raise AssertionError("a file is not a reference")

    assert list_cell_text(field, passport, no_reference) == "Passport.pdf"
    assert list_cell_text(field, visa, no_reference) == ""

    def on_form(record: dict[str, Any]) -> str:
        screen = SimpleNamespace(
            entity=entity, session=SimpleNamespace(values=record), records=records
        )
        return RecordEditScreen._format_value(screen, field, record["scan"])

    assert on_form(passport) == "Passport.pdf"
    assert on_form(visa) == ""


# --- telling a server where the store is --------------------------------------


def test_a_server_is_told_where_the_store_is_in_its_environment(
    tmp_path: Path, gateway: str
) -> None:
    from tide.cli.serve import remote_file_store

    model = compile_project(_project(tmp_path))

    store, notice = remote_file_store(
        model,
        {
            "TIDE_REMOTE_FILES_URL": f"{gateway}/download?id={{key}}",
            "TIDE_REMOTE_FILES_HEADER": "X-Tide-Key: s3cret",
        },
    )
    assert notice is None
    assert store is not None
    assert b"".join(store.open("2f9c41e1.pdf", filename="x")).startswith(b"%PDF-")
    assert _Gateway.seen[-1][1]["X-Tide-Key"] == "s3cret"


def test_a_server_that_was_not_told_still_serves_records_and_says_so(
    tmp_path: Path,
) -> None:
    from tide.cli.serve import remote_file_store

    store, notice = remote_file_store(compile_project(_project(tmp_path)), {})

    assert store is None
    assert notice is not None
    assert "docs.Document" in notice and "TIDE_REMOTE_FILES_URL" in notice


def test_an_address_that_cannot_be_trusted_stops_the_server(tmp_path: Path) -> None:
    from tide.cli.serve import remote_file_store

    with pytest.raises(ValueError):
        remote_file_store(
            compile_project(_project(tmp_path)),
            {"TIDE_REMOTE_FILES_URL": "https://files.example/download"},
        )


def test_an_application_without_remote_files_asks_for_nothing(tmp_path: Path) -> None:
    from tide.cli.serve import remote_file_store

    model = compile_project(_project(tmp_path, "  scan: {type: string}\n"))

    assert remote_file_store(model, {}) == (None, None)
    # Even a bad address is nobody's problem then.
    assert remote_file_store(model, {"TIDE_REMOTE_FILES_URL": "nonsense"}) == (
        None,
        None,
    )

