"""FastAPI transport adapter over TIDE application services."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import json
from decimal import Decimal, InvalidOperation
import logging
from pathlib import Path as FileSystemPath
import re
import secrets
from time import perf_counter
from typing import Any, Callable, Literal, Mapping, Protocol, Sequence, cast
from urllib.parse import quote, unquote

from fastapi import (
    Body,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    Security,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field as PydanticField, create_model
from starlette.staticfiles import StaticFiles

from tide.api.contracts import (
    TIDE_WIRE_VERSION,
    TideAuditHistory,
    TideBrowserAuthenticationInfo,
    TideBrowserSessionInfo,
    TideCreateLocalUserInput,
    TideDistinctInput,
    TideDuplicateDraft,
    TideExportInput,
    TideFilterInput,
    TideDistinctResult,
    TideDistinctValue,
    TideEntityCapabilities,
    TideLocalPasswordInput,
    TideLocalUser,
    TideLocalUserList,
    TideMassUpdateOutcome,
    TideMassUpdateResult,
    TideMassUpdateTarget as TideMassUpdateTargetInput,
    TideActionSelectionOutcome,
    TideActionSelectionResult,
    TideChangeInput,
    TideChangeResult,
    TideNewRecord,
    TideNewRecordInput,
    TidePresentationManifest,
    TidePasswordLoginInput,
    TideQueryInput,
    TideRelatedSource,
    TideSortInput,
    TideReportDocument,
    TideRoleCatalogue,
    TideRoleGrants,
    TideSearchGroup,
    TideSearchHit,
    TideSearchInput,
    TideSearchResult,
    TideSessionInfo,
    TideSavedView,
    TideOwnSavedView,
    TideSavedViewCatalog,
    TideSavedViewList,
    TideUpdateLocalUserInput,
    TideViewState,
    TideViewStateColumn,
)
from tide.api.config import (
    DEFAULT_MAX_REQUEST_BODY_BYTES,
    DEFAULT_REQUEST_BODY_TIMEOUT_SECONDS,
)
from tide.api.development_auth import is_loopback_host_header
from tide.api.inputs import build_writable_models
from tide.api.administration import (
    AdministrationConflict,
    AdministrationDenied,
    AdministrationError,
    UnknownLocalUser,
    UserAdministration,
)
from tide.api.local_auth import (
    LocalAuthenticationBusy,
    LocalPasswordAuth,
    LocalUserSummary,
)
from tide.api.openapi import (
    DEFAULT_BASE_PATH,
    REST_OPERATIONS,
    TideApiError,
    TideApiValidationIssue,
    build_openapi_preview,
    rest_exposures,
)
from tide.api.presentation import (
    build_presentation_manifest,
    report_export_formats,
)
from tide.reporting.browse import (
    EXPORT as EXPORT_PERMISSION,
    BrowseExportService,
    UnknownBrowseView,
)
from tide.reporting.xlsx import SPREADSHEET_AVAILABLE, render_xlsx
from tide.api.wire import (
    coerce_identity as _coerce_identity,
    decode_filter_value as _decode_filter_value,
    decode_this_values as _decode_this_values,
    decode_wire_value as _decode_wire_value,
    primary_key as _primary_key,
    wire_audit_event as _wire_audit_event,
    wire_record as _wire_record,
)
from tide.compiler.normalized import (
    ApplicationModel,
    NormalizedEntity,
    NormalizedField,
    field_is_writable,
)
from tide.data import FilterCondition, QuerySpec, SortField, SummaryRequest
from tide.observability import (
    CORRELATION_HEADER,
    bind_correlation_id,
    log_runtime_event,
    reset_correlation_id,
    resolve_correlation_id,
)
from tide.presentation import (
    action_state,
    field_is_immutable,
    line_locks,
    record_appearance,
    RecordAppearance,
)
from tide.runtime import (
    AuthorizationError,
    ActionDisabled,
    ActionSelectionError,
    Channel,
    ConcurrencyError,
    DeleteRestricted,
    IdempotencyConflict,
    ImmutableFieldError,
    InvalidQueryCursor,
    MassAssignmentError,
    NotFoundError,
    NULL_VERSION,
    NullVersion,
    Principal,
    QueryFieldError,
    RequestContext,
    TideRuntimeError,
    ValidationFailed,
    VersionPreconditionRequired,
)
from tide.runtime.errors import ValidationIssue
from tide.runtime.parameters import coerce_parameters
from tide.reporting import (
    TypedReport,
    PdfDependencyMissing,
    pdf_available,
    ReportDocument,
    ReportService,
    render_csv,
    render_html,
    render_pdf,
)
from tide.security import PROTECTED
from tide.services import (
    ActionService,
    AuditHistoryReader,
    AuditHistoryService,
    MassUpdateTarget,
    RecordsService,
)
from tide.services.records import MASS_UPDATE_TARGET_LIMIT
from tide.model.source import parse_size_literal
from tide.services.attachment_store import AttachmentStoreError, AttachmentTooLarge
from tide.services.saved_views import (
    SavedView,
    SavedViewError,
    SavedViewService,
    UnknownSavedViewView,
)
from tide.services.view_state import (
    UnknownViewStateView,
    ViewStateColumn,
    ViewStateError,
    ViewStateService,
)
from tide.services.attachments import AttachmentService, file_fields
from tide.services.remote_files import (
    RemoteFiles,
    RemoteFileUnavailable,
    is_remote_file,
    remote_file_fields,
    remote_file_projection,
)
from tide.services.search import GlobalSearchService


SERVER_OPERATIONS = REST_OPERATIONS
_RUNTIME_LOGGER = logging.getLogger("tide.runtime")
_BROWSER_CSRF_HEADER = "X-TIDE-CSRF"
_BROWSER_LOGIN_HEADER = "X-TIDE-LOGIN"

SESSION_ORIGIN_SEPARATOR = "~"
"""Separates the issuing process from the session identifier in the cookie.

Not a character `secrets.token_urlsafe` can produce, so the split is exact and
a session identifier never has to be guessed at.
"""


def encode_session_cookie(origin: str | None, session_id: str) -> str:
    """Stamp a session with its issuing process, where there is one to stamp."""

    if origin is None:
        return session_id
    return f"{origin}{SESSION_ORIGIN_SEPARATOR}{session_id}"


def split_session_cookie(value: str | None) -> tuple[str | None, str | None]:
    """Recover the issuing process and the session identifier.

    An unstamped cookie is a session identifier and nothing else: that is a
    shared deployment, and also anything issued before this existed.
    """

    if not isinstance(value, str) or not value:
        return None, None
    origin, separator, session_id = value.partition(SESSION_ORIGIN_SEPARATOR)
    if not separator:
        return None, value
    return origin, session_id



SWAGGER_UI_DIRECTORY = FileSystemPath(__file__).parent / "swagger_ui"
SWAGGER_UI_ASSETS = {
    "swagger-ui-bundle.js": "text/javascript",
    "swagger-ui.css": "text/css",
}
SWAGGER_INITIALIZER = "swagger-initializer.js"
"""Swagger UI, vendored, and the file that starts it.

`swagger_ui/PROVENANCE.md` records the version and its checksums. It is here
rather than on a CDN because TIDE sends `script-src 'self'` whenever it owns
identities, and the alternative to hosting the assets is trusting a third-party
origin on a page that carries a session cookie. Hosting them also means `/docs`
works with no network at all.
"""


def _swagger_initializer(openapi_url: str) -> str:
    return (
        "window.ui = SwaggerUIBundle({\n"
        f"  url: {json.dumps(openapi_url)},\n"
        '  dom_id: "#swagger-ui",\n'
        "  deepLinking: true,\n"
        "  showExtensions: true,\n"
        "  showCommonExtensions: true,\n"
        "  presets: [SwaggerUIBundle.presets.apis],\n"
        '  layout: "BaseLayout",\n'
        "})\n"
    )


def _swagger_ui_html(*, title: str, assets_path: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "  <head>\n"
        '    <meta charset="utf-8" />\n'
        '    <meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        f"    <title>{title}</title>\n"
        f'    <link rel="stylesheet" href="{assets_path}/swagger-ui.css" />\n'
        "  </head>\n"
        "  <body>\n"
        '    <div id="swagger-ui"></div>\n'
        f'    <script src="{assets_path}/swagger-ui-bundle.js"></script>\n'
        f'    <script src="{assets_path}/{SWAGGER_INITIALIZER}"></script>\n'
        "  </body>\n"
        "</html>\n"
    )


class TideReadiness(BaseModel):
    """Safe operational readiness result without dependency details."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["ready", "not_ready"]
    application: str
    version: str


class BearerAuthenticator(Protocol):
    """Map a bearer credential to a server-controlled principal."""

    authentication_type: str
    production: bool

    def authenticate(self, credential: str) -> Principal | None: ...


class BrowserAuthenticator(Protocol):
    """Keep a server-owned identity behind an opaque browser session."""

    authentication_mode: Literal["oidc", "password", "development"]
    secure_cookie: bool
    session_cookie_name: str
    session_lifetime_seconds: int

    def authenticate_session(self, session_id: str | None) -> Any: ...

    def end_session(self, session_id: str | None) -> None: ...


class OidcBrowserAuthenticator(BrowserAuthenticator, Protocol):
    transaction_cookie_name: str
    transaction_lifetime_seconds: int

    def begin_login(self, *, return_to: str = "/") -> Any: ...

    def complete_login(
        self,
        *,
        state: str,
        transaction_binding: str,
        code: str,
    ) -> Any: ...


class PasswordBrowserAuthenticator(BrowserAuthenticator, Protocol):
    def login(self, *, username: str, password: str) -> Any: ...


class DevelopmentBrowserAuthenticator(BrowserAuthenticator, Protocol):
    """Starts a session for nobody in particular, on a machine-local request."""

    def begin_session(self) -> Any: ...


@dataclass(frozen=True, slots=True)
class DevelopmentTokenAuthenticator:
    """Single-token identity adapter for local development only."""

    token: str
    principal: Principal

    authentication_type = "development-bearer"
    production = False

    def __post_init__(self) -> None:
        if len(self.token) < 32:
            raise ValueError("development API token must contain at least 32 characters")

    def authenticate(self, credential: str) -> Principal | None:
        matches = secrets.compare_digest(
            credential.encode("utf-8"),
            self.token.encode("utf-8"),
        )
        return self.principal if matches else None


@dataclass(frozen=True, slots=True)
class TideApiRuntime:
    model: ApplicationModel
    records: RecordsService
    actions: ActionService
    reports: ReportService
    audits: AuditHistoryReader
    authenticator: BearerAuthenticator
    browser_auth: BrowserAuthenticator | None
    base_path: str
    readiness_probes: tuple[Callable[[], None], ...]
    max_request_body_bytes: int
    request_body_timeout_seconds: int
    attachments: AttachmentService | None = None
    view_state: ViewStateService | None = None
    saved_views: SavedViewService | None = None


def build_fastapi_app(
    model: ApplicationModel,
    records: RecordsService,
    authenticator: BearerAuthenticator,
    *,
    actions: ActionService | None = None,
    reports: ReportService | None = None,
    audits: AuditHistoryReader | None = None,
    attachments: AttachmentService | None = None,
    remote_files: RemoteFiles | None = None,
    view_state: ViewStateService | None = None,
    saved_views: SavedViewService | None = None,
    base_path: str = DEFAULT_BASE_PATH,
    logger: logging.Logger | None = None,
    max_request_body_bytes: int = DEFAULT_MAX_REQUEST_BODY_BYTES,
    request_body_timeout_seconds: int = DEFAULT_REQUEST_BODY_TIMEOUT_SECONDS,
    web_root: str | FileSystemPath | None = None,
    browser_auth: BrowserAuthenticator | None = None,
    session_origin: str | None = None,
    docs: bool = False,
) -> FastAPI:
    """Build an HTTP adapter over services without granting client database access.

    ``docs`` serves `/docs`, `/redoc` and `/openapi.json`. It is off unless
    asked for, because that document is not a courtesy -- it is every exposed
    entity, field and action plus the `x-tide` runtime configuration, which is
    a map of the application handed out before anyone authenticates. Defaulting
    it off means a caller that never considers the question is not publishing
    one, and `tide serve` turns it on only where nothing beyond the machine
    can reach the server -- a loopback bind with no declared proxy in front.

    Withheld rather than gated: a bearer token is not what makes publishing the
    model surface acceptable, and Swagger UI is a browser page that would have
    to carry credentials of its own to fetch a protected schema.
    """

    if (
        isinstance(max_request_body_bytes, bool)
        or not isinstance(max_request_body_bytes, int)
        or max_request_body_bytes <= 0
    ):
        raise ValueError("maximum request body size must be a positive integer")
    if (
        isinstance(request_body_timeout_seconds, bool)
        or not isinstance(request_body_timeout_seconds, int)
        or request_body_timeout_seconds <= 0
    ):
        raise ValueError("request body timeout must be a positive integer")
    web_directory: FileSystemPath | None = None
    if web_root is not None:
        web_directory = FileSystemPath(web_root).resolve()
        if not web_directory.is_dir():
            raise ValueError(
                f"Web build directory does not exist: {web_directory}"
            )
        if not (web_directory / "index.html").is_file():
            raise ValueError(
                f"Web build directory has no index.html: {web_directory}"
            )
    if browser_auth is not None and browser_auth.authentication_mode not in {
        "oidc",
        "password",
        "development",
    }:
        raise ValueError("browser authentication mode is unsupported")
    if (
        browser_auth is not None
        and browser_auth.authentication_mode == "development"
        and getattr(authenticator, "production", False)
    ):
        # A session nobody has to prove anything for cannot be attached to an
        # adapter that was chosen because it is production-grade. The mode is
        # already refused off loopback by `tide serve`; this is the fence for
        # everything that builds an app without going through the CLI, and it
        # is structural because a "development only" flag reaches production
        # exactly by being possible.
        raise ValueError(
            "a development browser session may not be combined with a "
            "production identity adapter"
        )
    development_browser_session = (
        browser_auth is not None
        and browser_auth.authentication_mode == "development"
    )
    preview = build_openapi_preview(model, base_path=base_path)
    exposures = rest_exposures(model, allowed_operations=SERVER_OPERATIONS)
    action_service = actions or ActionService(model, records)
    report_service = reports or ReportService(model, records)
    audit_service = audits or AuditHistoryService(
        model,
        action_service.execution_store,
        records,
        records.security,
    )
    search_service = GlobalSearchService(model, records)
    runtime_logger = logger or _RUNTIME_LOGGER
    create_models, update_models = build_writable_models(
        model,
        {
            entity_name: exposure.operations
            for entity_name, exposure in exposures.items()
        },
    )
    app = FastAPI(
        title=f"{model.name} API",
        version=model.version,
        description=(
            "TIDE application server. Every request is authenticated and "
            "reauthorized through the application service layer."
        ),
        # `/docs` is served below rather than by FastAPI, which points Swagger
        # UI at a CDN and initialises it from an inline script -- neither of
        # which survives the `script-src 'self'` this sends whenever it owns
        # identities. `/redoc` is left as FastAPI builds it and is therefore
        # still CDN-dependent; see the decision log.
        docs_url=None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.tide = TideApiRuntime(
        model,
        records,
        action_service,
        report_service,
        audit_service,
        authenticator,
        browser_auth,
        base_path,
        _readiness_probes(records, action_service),
        max_request_body_bytes,
        request_body_timeout_seconds,
        attachments,
    )
    bearer = HTTPBearer(
        bearerFormat=("JWT" if authenticator.authentication_type == "oidc-jwt" else "opaque"),
        scheme_name="bearerAuth",
        description=(
            "Bearer credentials are mapped to a Principal by server configuration; "
            "clients cannot choose their roles or permissions."
        ),
        auto_error=False,
    )

    def request_context(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Security(bearer),
    ) -> RequestContext:
        if credentials is not None:
            if credentials.scheme.casefold() != "bearer":
                raise _unauthorized()
            principal = authenticator.authenticate(credentials.credentials)
            if principal is None:
                raise _unauthorized()
        else:
            access = _browser_session_access(request, browser_auth, session_origin)
            principal = access.principal
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                supplied_csrf = request.headers.get(_BROWSER_CSRF_HEADER)
                if (
                    not isinstance(supplied_csrf, str)
                    or not secrets.compare_digest(supplied_csrf, access.csrf_token)
                ):
                    raise _csrf_failed()
        return RequestContext(
            principal=principal,
            channel=Channel.REST,
            correlation_id=request.state.tide_correlation_id,
        )

    @app.middleware("http")
    async def runtime_request_boundary(request: Request, call_next: Any) -> Any:
        correlation_id = resolve_correlation_id(
            request.headers.get(CORRELATION_HEADER)
        )
        request.state.tide_correlation_id = correlation_id
        context_token = bind_correlation_id(correlation_id)
        started = perf_counter()
        try:
            try:
                async with asyncio.timeout(request_body_timeout_seconds):
                    body_error = await _buffer_bounded_request_body(
                        request,
                        max_request_body_bytes,
                    )
            except TimeoutError:
                request.state.tide_operation = "requestBodyTimeout"
                response = _request_body_timeout()
                body_error = None
            else:
                response = None
            if body_error is not None:
                request.state.tide_operation = "requestBodyLimit"
                response = body_error
            elif response is None:
                if development_browser_session and not is_loopback_host_header(
                    request.headers.get("host")
                ):
                    # DNS rebinding is the one attacker the rest of this
                    # arrangement cannot see. Binding to 127.0.0.1 does not stop
                    # a browser whose attacker-controlled domain now resolves
                    # there, and no CORS header helps either, because to that
                    # browser the page is same-origin. What the request still
                    # carries is the name it asked for, and that name is not
                    # this machine's.
                    request.state.tide_operation = "nonLoopbackHost"
                    response = _non_loopback_host()
                else:
                    response = await call_next(request)
        except Exception as error:
            log_runtime_event(
                runtime_logger,
                logging.ERROR,
                "http.request.failed",
                channel=_request_channel(app, request),
                correlation_id=correlation_id,
                operation=_request_operation(request),
                method=request.method,
                duration_ms=_duration_ms(started),
                error_type=type(error).__name__,
            )
            raise
        else:
            response.headers["Cache-Control"] = (
                "public, max-age=31536000, immutable"
                if web_directory is not None
                and request.url.path.startswith("/assets/")
                else "no-store"
            )
            response.headers["X-Content-Type-Options"] = "nosniff"
            if browser_auth is not None:
                response.headers["Referrer-Policy"] = "no-referrer"
                response.headers["X-Frame-Options"] = "DENY"
                response.headers["Content-Security-Policy"] = (
                    "default-src 'self'; "
                    "script-src 'self'; "
                    # React writes element style attributes, which style-src
                    # governs; the built stylesheet itself is same-origin.
                    "style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' data:; "
                    "font-src 'self'; "
                    "connect-src 'self'; "
                    "object-src 'none'; "
                    "form-action 'self'; "
                    "frame-ancestors 'none'; "
                    "base-uri 'self'"
                )
                if request.url.scheme == "https":
                    # Only over TLS. Sent on a plain-HTTP loopback response it
                    # is ignored by browsers at best, and at worst pins a
                    # developer's machine to a scheme it is not serving.
                    response.headers["Strict-Transport-Security"] = (
                        "max-age=31536000; includeSubDomains"
                    )
            response.headers[CORRELATION_HEADER] = correlation_id
            log_runtime_event(
                runtime_logger,
                _response_log_level(response.status_code),
                "http.request.completed",
                channel=_request_channel(app, request),
                correlation_id=correlation_id,
                operation=_request_operation(request),
                method=request.method,
                status_code=response.status_code,
                duration_ms=_duration_ms(started),
            )
            return response
        finally:
            reset_correlation_id(context_token)

    @app.exception_handler(TideRuntimeError)
    async def tide_error_handler(
        _request: Request,
        error: TideRuntimeError,
    ) -> JSONResponse:
        status = _runtime_status(error)
        issues = (
            tuple(
                TideApiValidationIssue(
                    rule=issue.rule,
                    message=issue.message,
                    fields=issue.fields,
                    severity=issue.severity,
                )
                for issue in error.issues
            )
            if isinstance(error, ValidationFailed)
            else ()
        )
        return JSONResponse(
            status_code=status,
            content=TideApiError(
                code=error.code,
                message=str(error),
                issues=issues,
            ).model_dump(),
            headers=(
                {"WWW-Authenticate": "Bearer"}
                if status == 401
                else None
            ),
        )

    @app.exception_handler(HTTPException)
    async def http_error_handler(
        _request: Request,
        error: HTTPException,
    ) -> JSONResponse:
        if isinstance(error.detail, Mapping):
            code = str(error.detail.get("code", "http_error"))
            message = str(error.detail.get("message", "request failed"))
        else:
            code = "http_error"
            message = str(error.detail)
        return JSONResponse(
            status_code=error.status_code,
            content=TideApiError(code=code, message=message).model_dump(),
            headers=error.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_error_handler(
        _request: Request,
        error: RequestValidationError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=TideApiError(
                code="invalid_request",
                message="request validation failed",
                issues=tuple(
                    TideApiValidationIssue(
                        rule=str(item.get("type", "invalid")),
                        message=str(item.get("msg", "invalid value")),
                        fields=(
                            tuple(
                                str(part)
                                for part in tuple(item.get("loc", ()))[1:]
                                if not isinstance(part, int)
                            )
                            if tuple(item.get("loc", ()))[:1] == ("body",)
                            else ()
                        ),
                    )
                    for item in error.errors()
                ),
            ).model_dump(),
        )

    @app.get(
        "/health/live",
        tags=["Health"],
        summary="Process liveness",
        include_in_schema=True,
    )
    def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get(
        "/health/ready",
        tags=["Health"],
        summary="Application readiness",
        response_model=TideReadiness,
        responses={
            503: {
                "model": TideReadiness,
                "description": "A required runtime dependency is unavailable",
            }
        },
        include_in_schema=True,
    )
    def ready(request: Request, response: Response) -> TideReadiness:
        status: Literal["ready", "not_ready"] = "ready"
        try:
            for probe in app.state.tide.readiness_probes:
                probe()
        except Exception as error:
            status = "not_ready"
            response.status_code = 503
            log_runtime_event(
                runtime_logger,
                logging.ERROR,
                "readiness.failed",
                channel=Channel.SYSTEM.value,
                correlation_id=request.state.tide_correlation_id,
                operation=_probe_name(probe),
                error_type=type(error).__name__,
            )
        return TideReadiness(
            status=status,
            application=model.name,
            version=model.version,
        )

    if docs:
        assets_path = f"{base_path.rstrip('/')}/_tide/docs-assets"

        @app.get(
            f"{assets_path}/{{asset}}",
            include_in_schema=False,
        )
        def swagger_ui_asset(asset: str) -> Response:
            """Serve Swagger UI from TIDE rather than from a CDN.

            Registered only when the description is, so the assets are
            withheld with the document they draw. Same-origin is the whole
            point: it is what lets the page work under the security headers
            the renderer needs, instead of asking for an exception to them.
            """

            if asset == SWAGGER_INITIALIZER:
                # Generated rather than shipped, so it cannot name a schema URL
                # this application does not serve. A file and not an inline
                # block, because `'self'` covers a file and covering a block
                # would need `unsafe-inline` or a hash of a string FastAPI owns.
                return Response(
                    content=_swagger_initializer(app.openapi_url or ""),
                    media_type="text/javascript",
                )
            if asset not in SWAGGER_UI_ASSETS:
                raise HTTPException(status_code=404, detail={"error": "not_found"})
            return FileResponse(
                SWAGGER_UI_DIRECTORY / asset,
                media_type=SWAGGER_UI_ASSETS[asset],
            )

        @app.get("/docs", include_in_schema=False)
        def swagger_ui_page() -> Response:
            return Response(
                content=_swagger_ui_html(
                    title=f"{model.name} API",
                    assets_path=assets_path,
                ),
                media_type="text/html",
            )

    browser_auth_path = f"{base_path.rstrip('/')}/_tide/browser-auth"
    browser_login_path = f"{browser_auth_path}/login"
    browser_callback_path = f"{browser_auth_path}/callback"
    browser_session_path = f"{browser_auth_path}/session"
    browser_logout_path = f"{browser_auth_path}/logout"

    @app.get(
        browser_auth_path,
        tags=["TIDE"],
        summary="Browser authentication discovery",
        response_model=TideBrowserAuthenticationInfo,
    )
    def browser_authentication_info() -> TideBrowserAuthenticationInfo:
        return TideBrowserAuthenticationInfo(
            enabled=browser_auth is not None,
            mode=(
                browser_auth.authentication_mode
                if browser_auth is not None
                else None
            ),
            login_path=browser_login_path if browser_auth is not None else None,
            session_path=(
                browser_session_path if browser_auth is not None else None
            ),
            logout_path=browser_logout_path if browser_auth is not None else None,
        )

    if browser_auth is not None and browser_auth.authentication_mode == "oidc":
        oidc_browser_auth = cast(OidcBrowserAuthenticator, browser_auth)

        @app.get(
            browser_login_path,
            tags=["TIDE"],
            summary="Start browser sign-in",
            include_in_schema=False,
        )
        def browser_login(return_to: str = Query(default="/")) -> RedirectResponse:
            try:
                login = oidc_browser_auth.begin_login(return_to=return_to)
            except ValueError as error:
                raise _bad_request("browser login request is invalid") from error
            response = RedirectResponse(login.authorization_url, status_code=302)
            response.set_cookie(
                oidc_browser_auth.transaction_cookie_name,
                login.transaction_binding,
                max_age=oidc_browser_auth.transaction_lifetime_seconds,
                httponly=True,
                secure=oidc_browser_auth.secure_cookie,
                samesite="lax",
                path="/",
            )
            return response

        @app.get(
            browser_callback_path,
            tags=["TIDE"],
            summary="Complete browser sign-in",
            include_in_schema=False,
        )
        def browser_callback(
            request: Request,
            code: str | None = Query(default=None),
            state: str | None = Query(default=None),
            error: str | None = Query(default=None),
        ) -> RedirectResponse:
            transaction_binding = request.cookies.get(
                oidc_browser_auth.transaction_cookie_name
            )
            if error is not None or code is None or state is None:
                return _browser_login_error_redirect(oidc_browser_auth)
            try:
                result = oidc_browser_auth.complete_login(
                    state=state,
                    transaction_binding=transaction_binding or "",
                    code=code,
                )
            except ValueError:
                return _browser_login_error_redirect(oidc_browser_auth)
            response = RedirectResponse(result.return_to, status_code=303)
            response.delete_cookie(
                oidc_browser_auth.transaction_cookie_name,
                path="/",
                secure=oidc_browser_auth.secure_cookie,
                httponly=True,
                samesite="lax",
            )
            response.set_cookie(
                oidc_browser_auth.session_cookie_name,
                encode_session_cookie(session_origin, result.session_id),
                max_age=oidc_browser_auth.session_lifetime_seconds,
                httponly=True,
                secure=oidc_browser_auth.secure_cookie,
                samesite="strict",
                path="/",
            )
            return response

    if browser_auth is not None and browser_auth.authentication_mode == "password":
        password_browser_auth = cast(PasswordBrowserAuthenticator, browser_auth)

        @app.post(
            browser_login_path,
            tags=["TIDE"],
            summary="Sign in with a local username and password",
            response_model=TideBrowserSessionInfo,
            responses=_documented_errors(401, 503),
        )
        def browser_password_login(
            request: Request,
            credentials: TidePasswordLoginInput,
        ) -> Response:
            if request.headers.get(_BROWSER_LOGIN_HEADER) != "password":
                raise _bad_request("local login request is invalid")
            try:
                result = password_browser_auth.login(
                    username=credentials.username,
                    password=credentials.password,
                )
            except LocalAuthenticationBusy as error:
                # Capacity, not credentials. Telling a legitimate user their
                # password is wrong would send them to reset it.
                raise HTTPException(
                    status_code=503,
                    detail={
                        "code": "login_capacity_exhausted",
                        "message": "too many sign-in attempts in progress",
                    },
                    headers={"Retry-After": "1"},
                ) from error
            except ValueError as error:
                raise _unauthorized() from error
            response = JSONResponse(
                TideBrowserSessionInfo(
                    csrf_token=result.csrf_token
                ).model_dump()
            )
            response.set_cookie(
                password_browser_auth.session_cookie_name,
                encode_session_cookie(session_origin, result.session_id),
                max_age=password_browser_auth.session_lifetime_seconds,
                httponly=True,
                secure=password_browser_auth.secure_cookie,
                samesite="strict",
                path="/",
            )
            return response

    if development_browser_session:
        development_browser_auth = cast(
            DevelopmentBrowserAuthenticator, browser_auth
        )

        @app.post(
            browser_login_path,
            tags=["TIDE"],
            summary="Start a local development session without a credential",
            response_model=TideBrowserSessionInfo,
            responses=_documented_errors(400, 403),
        )
        def browser_development_login(request: Request) -> Response:
            # The same custom-header requirement the password flow uses. It
            # proves nothing about who is asking -- nothing here does -- but a
            # header a form post cannot set is what keeps a cross-site page
            # from starting a session in a developer's browser without any
            # script running at all.
            if request.headers.get(_BROWSER_LOGIN_HEADER) != "development":
                raise _bad_request("development login request is invalid")
            result = development_browser_auth.begin_session()
            response = JSONResponse(
                TideBrowserSessionInfo(csrf_token=result.csrf_token).model_dump()
            )
            response.set_cookie(
                development_browser_auth.session_cookie_name,
                encode_session_cookie(session_origin, result.session_id),
                max_age=development_browser_auth.session_lifetime_seconds,
                httponly=True,
                secure=development_browser_auth.secure_cookie,
                samesite="strict",
                path="/",
            )
            return response

    if browser_auth is not None:

        @app.get(
            browser_session_path,
            tags=["TIDE"],
            summary="Current browser session",
            response_model=TideBrowserSessionInfo,
            responses={
                204: {"description": "This browser has no session"},
                **_documented_errors(401),
            },
        )
        def browser_session(request: Request) -> Any:
            # No cookie is an answer, not a refusal. Every cold load of the Web
            # UI asks this endpoint whether the browser is already signed in,
            # and answering 401 put a red line in the console of a page where
            # nothing had gone wrong and nobody had tried anything. 401 is kept
            # for a cookie that was presented and rejected, which is a real
            # failure and worth seeing -- and which was indistinguishable from
            # this one until now, to the console and to the client alike.
            if request.cookies.get(browser_auth.session_cookie_name) is None:
                return Response(status_code=204)
            access = _browser_session_access(request, browser_auth, session_origin)
            return TideBrowserSessionInfo(csrf_token=access.csrf_token)

        @app.post(
            browser_logout_path,
            tags=["TIDE"],
            summary="End current browser session",
            status_code=204,
            responses=_documented_errors(401, 403),
        )
        def browser_logout(request: Request) -> Response:
            access = _browser_session_access(request, browser_auth, session_origin)
            supplied_csrf = request.headers.get(_BROWSER_CSRF_HEADER)
            if (
                not isinstance(supplied_csrf, str)
                or not secrets.compare_digest(supplied_csrf, access.csrf_token)
            ):
                raise _csrf_failed()
            _, session_id = split_session_cookie(
                request.cookies.get(browser_auth.session_cookie_name)
            )
            browser_auth.end_session(session_id)
            response = Response(status_code=204)
            response.delete_cookie(
                browser_auth.session_cookie_name,
                path="/",
                secure=browser_auth.secure_cookie,
                httponly=True,
                samesite="strict",
            )
            return response

    # Administering identities exists exactly where TIDE owns them. The store
    # is the password authenticator's, rather than a second thing to configure:
    # one identity file, named once, and no way for the two to disagree about
    # which accounts exist.
    administration = (
        UserAdministration(browser_auth.store, model, records.security)
        if isinstance(browser_auth, LocalPasswordAuth)
        else None
    )
    administration_path = f"{base_path.rstrip('/')}/_tide/administration"
    browse_exports = BrowseExportService(model, records)

    if administration is not None:

        def _log_administration(
            event: str,
            context: RequestContext,
            *,
            subject: str,
            operation: str,
        ) -> None:
            log_runtime_event(
                runtime_logger,
                logging.INFO,
                event,
                channel=Channel.REST.value,
                correlation_id=context.correlation_id,
                operation=operation,
                principal=context.principal.identifier,
                subject=subject,
            )

        @app.get(
            f"{administration_path}/roles",
            tags=["TIDE"],
            summary="Compiled roles and what they grant",
            response_model=TideRoleCatalogue,
            responses=_documented_errors(401, 403),
        )
        def administration_roles(
            context: RequestContext = Depends(request_context),
        ) -> TideRoleCatalogue:
            try:
                roles = administration.roles(context)
            except AdministrationError as error:
                raise _administration_refused(error) from error
            return TideRoleCatalogue(
                roles=tuple(
                    TideRoleGrants(name=role.name, grants=role.grants)
                    for role in roles
                )
            )

        @app.get(
            f"{administration_path}/users",
            tags=["TIDE"],
            summary="Accounts this application owns",
            response_model=TideLocalUserList,
            responses=_documented_errors(401, 403),
        )
        def administration_users(
            context: RequestContext = Depends(request_context),
        ) -> TideLocalUserList:
            try:
                listing = administration.list_users(context)
            except AdministrationError as error:
                raise _administration_refused(error) from error
            return TideLocalUserList(
                users=tuple(_local_user(user) for user in listing.users),
                truncated=listing.truncated,
            )

        @app.post(
            f"{administration_path}/users",
            tags=["TIDE"],
            summary="Create an account",
            response_model=TideLocalUser,
            status_code=201,
            responses=_documented_errors(400, 401, 403, 409),
        )
        def administration_create_user(
            payload: TideCreateLocalUserInput,
            context: RequestContext = Depends(request_context),
        ) -> TideLocalUser:
            try:
                created = administration.create_user(
                    context,
                    username=payload.username,
                    password=payload.password,
                    roles=payload.roles,
                    display_name=payload.display_name,
                )
            except AdministrationError as error:
                raise _administration_refused(error) from error
            _log_administration(
                "administration.user_created",
                context,
                subject=created.username,
                operation="create_user",
            )
            return _local_user(created)

        @app.patch(
            f"{administration_path}/users/{{username}}",
            tags=["TIDE"],
            summary="Change an account's roles or whether it may sign in",
            response_model=TideLocalUser,
            responses=_documented_errors(400, 401, 403, 404, 409),
        )
        def administration_update_user(
            username: str,
            payload: TideUpdateLocalUserInput,
            context: RequestContext = Depends(request_context),
        ) -> TideLocalUser:
            if payload.roles is None and payload.enabled is None:
                raise _bad_request(
                    "an account update must change roles or enabled"
                )
            try:
                # One service call, one store transaction: a refusal of
                # either half leaves the account exactly as it was.
                changed = administration.update_user(
                    context,
                    username,
                    roles=payload.roles,
                    enabled=payload.enabled,
                )
            except AdministrationError as error:
                raise _administration_refused(error) from error
            _log_administration(
                "administration.user_updated",
                context,
                subject=changed.username,
                operation="update_user",
            )
            return _local_user(changed)

        @app.post(
            f"{administration_path}/users/{{username}}/password",
            tags=["TIDE"],
            summary="Replace an account's password",
            status_code=204,
            responses=_documented_errors(400, 401, 403, 404),
        )
        def administration_reset_password(
            username: str,
            payload: TideLocalPasswordInput,
            context: RequestContext = Depends(request_context),
        ) -> Response:
            try:
                subject = administration.user(context, username)
                administration.set_password(context, username, payload.password)
            except AdministrationError as error:
                raise _administration_refused(error) from error
            _log_administration(
                "administration.password_reset",
                context,
                subject=subject.username,
                operation="reset_password",
            )
            return Response(status_code=204)

    @app.get(
        f"{base_path.rstrip('/')}/_tide/session",
        tags=["TIDE"],
        summary="Authenticated client capabilities",
        response_model=TideSessionInfo,
        responses=_documented_errors(401),
    )
    def session_info(
        context: RequestContext = Depends(request_context),
    ) -> TideSessionInfo:
        capabilities: dict[str, TideEntityCapabilities] = {}
        for entity_name, entity in model.entities.items():
            exposure = exposures.get(entity_name)
            operations = tuple(
                operation
                for operation in ("list", "get", "create", "update", "delete")
                if exposure is not None
                and operation in exposure.operations
                and _operation_allowed(records, entity, operation, context)
            )
            draft_operations = tuple(
                operation
                for operation in ("create", "update")
                if _nested_operation_allowed(
                    records,
                    exposures,
                    entity_name,
                    operation,
                    context,
                )
            )
            readable_fields = (
                tuple(
                    field_name
                    for field_name in entity.fields
                    if records.security.can_read_field(
                        entity_name,
                        field_name,
                        context,
                    )
                )
                if "get" in operations or draft_operations
                else ()
            )
            writable_fields = (
                tuple(
                    field_name
                    for field_name, field in entity.fields.items()
                    if field_is_writable(field, "update")
                    and records.security.can_write_field(
                        entity_name,
                        field_name,
                        context,
                    )
                )
                if {"create", "update"} & (set(operations) | set(draft_operations))
                else ()
            )
            allowed_actions = tuple(
                action_name
                for action_name, action in entity.actions.items()
                if entity_name in exposures
                and "get" in operations
                and action.get("expose", {}).get("rest") is True
                and records.security.can_execute_action(action, context)
            )
            capabilities[entity_name] = TideEntityCapabilities(
                operations=operations,
                draft_operations=draft_operations,
                readable_fields=readable_fields,
                writable_fields=writable_fields,
                actions=allowed_actions,
                audit=bool(
                    exposure is not None
                    and "get" in operations
                    and audit_service.can_view(entity_name, context)
                ),
            )
        return TideSessionInfo(
            application=model.name,
            application_version=model.version,
            schema_version=model.schema_version,
            authentication=authenticator.authentication_type,
            principal=context.principal.identifier,
            roles=tuple(sorted(context.principal.roles)),
            reports=tuple(
                report_name
                for report_name, report in model.reports.items()
                if report.get("expose", {}).get("rest") is True
                and report_service.can_generate(report_name, context)
            ),
            entities=capabilities,
            administration=(
                administration is not None
                and administration.can_administer(context)
            ),
        )

    if view_state is not None:
        state_path = f"{base_path.rstrip('/')}/_tide/view-state/{{view_name}}"

        def _view_state_missing(error: UnknownViewStateView) -> HTTPException:
            return HTTPException(
                status_code=404,
                detail={
                    "code": "not_found",
                    "message": f"no browse view named {error.args[0]!r}",
                },
            )

        @app.get(
            state_path,
            tags=["TIDE"],
            summary="This identity's stored arrangement of a browse view",
            response_model=TideViewState,
            responses=_documented_errors(401, 404),
        )
        def view_state_read(
            view_name: str,
            context: RequestContext = Depends(request_context),
        ) -> TideViewState:
            try:
                stored = view_state.get(context, view_name)
            except UnknownViewStateView as error:
                raise _view_state_missing(error) from error
            return TideViewState(
                columns=tuple(
                    TideViewStateColumn(name=column.name, label=column.label)
                    for column in stored
                )
            )

        @app.put(
            state_path,
            tags=["TIDE"],
            summary="Keep this identity's arrangement of a browse view",
            status_code=204,
            responses=_documented_errors(400, 401, 404),
        )
        def view_state_write(
            view_name: str,
            payload: TideViewState,
            context: RequestContext = Depends(request_context),
        ) -> Response:
            try:
                view_state.put(
                    context,
                    view_name,
                    tuple(
                        ViewStateColumn(name=column.name, label=column.label)
                        for column in payload.columns
                    ),
                )
            except UnknownViewStateView as error:
                raise _view_state_missing(error) from error
            except ViewStateError as error:
                # The house error shape: a code, a sentence, and one
                # issue per reason, so the chooser can show them all.
                return JSONResponse(
                    status_code=400,
                    content=TideApiError(
                        code="view_state_invalid",
                        message="the arrangement was refused",
                        issues=tuple(
                            TideApiValidationIssue(
                                rule="view_state",
                                message=issue,
                                fields=(),
                            )
                            for issue in error.issues
                        ),
                    ).model_dump(),
                )
            return Response(status_code=204)

        @app.delete(
            state_path,
            tags=["TIDE"],
            summary="Forget this identity's arrangement of a browse view",
            status_code=204,
            responses=_documented_errors(401, 404),
        )
        def view_state_reset(
            view_name: str,
            context: RequestContext = Depends(request_context),
        ) -> Response:
            try:
                view_state.delete(context, view_name)
            except UnknownViewStateView as error:
                raise _view_state_missing(error) from error
            return Response(status_code=204)

    if saved_views is not None:
        saved_list_path = f"{base_path.rstrip('/')}/_tide/saved-views/{{view_name}}"
        saved_item_path = f"{saved_list_path}/{{name}}"

        def _saved_view_missing(error: UnknownSavedViewView) -> HTTPException:
            return HTTPException(
                status_code=404,
                detail={
                    "code": "not_found",
                    "message": f"no browse view named {error.args[0]!r}",
                },
            )

        def _saved_view_wire(entry: SavedView) -> TideSavedView:
            return TideSavedView(
                name=entry.name,
                named_filter=entry.named_filter,
                value_filters=dict(entry.value_filters),
                conditions=tuple(
                    TideFilterInput(
                        field=field_name, operator=operator, value=value
                    )
                    for field_name, operator, value in entry.conditions
                ),
                sort=tuple(
                    TideSortInput(field=field_name, descending=descending)
                    for field_name, descending in entry.sort
                ),
                columns=(
                    tuple(
                        TideViewStateColumn(
                            name=column.name, label=column.label
                        )
                        for column in entry.columns
                    )
                    if entry.columns is not None
                    else None
                ),
            )

        @app.get(
            f"{base_path.rstrip('/')}/_tide/saved-views",
            tags=["TIDE"],
            summary="Everything this identity keeps, across browses",
            response_model=TideSavedViewCatalog,
            responses=_documented_errors(401),
        )
        def saved_views_catalogue(
            context: RequestContext = Depends(request_context),
        ) -> TideSavedViewCatalog:
            return TideSavedViewCatalog(
                views=tuple(
                    TideOwnSavedView(
                        view=view_name,
                        **_saved_view_wire(entry).model_dump(),
                    )
                    for view_name, entry in saved_views.list_mine(context)
                )
            )

        @app.get(
            saved_list_path,
            tags=["TIDE"],
            summary="This identity's saved views of a browse",
            response_model=TideSavedViewList,
            responses=_documented_errors(401, 404),
        )
        def saved_views_list(
            view_name: str,
            context: RequestContext = Depends(request_context),
        ) -> TideSavedViewList:
            try:
                entries = saved_views.list(context, view_name)
            except UnknownSavedViewView as error:
                raise _saved_view_missing(error) from error
            return TideSavedViewList(
                views=tuple(_saved_view_wire(entry) for entry in entries)
            )

        @app.put(
            saved_item_path,
            tags=["TIDE"],
            summary="Keep one named grid state",
            status_code=204,
            responses=_documented_errors(400, 401, 404),
        )
        def saved_views_write(
            view_name: str,
            name: str,
            payload: TideSavedView,
            context: RequestContext = Depends(request_context),
        ) -> Response:
            try:
                saved_views.put(
                    context,
                    view_name,
                    SavedView(
                        # The path names the entry; the body's copy of
                        # the name is informational, so a rename is a
                        # PUT to the new name and a DELETE of the old.
                        name=name,
                        named_filter=payload.named_filter,
                        value_filters={
                            field_name: tuple(values)
                            for field_name, values in payload.value_filters.items()
                        },
                        conditions=tuple(
                            (item.field, item.operator, item.value)
                            for item in payload.conditions
                        ),
                        sort=tuple(
                            (item.field, item.descending)
                            for item in payload.sort
                        ),
                        columns=(
                            tuple(
                                ViewStateColumn(
                                    name=column.name, label=column.label
                                )
                                for column in payload.columns
                            )
                            if payload.columns is not None
                            else None
                        ),
                    ),
                )
            except UnknownSavedViewView as error:
                raise _saved_view_missing(error) from error
            except SavedViewError as error:
                return JSONResponse(
                    status_code=400,
                    content=TideApiError(
                        code="saved_view_invalid",
                        message="the saved view was refused",
                        issues=tuple(
                            TideApiValidationIssue(
                                rule="saved_view",
                                message=issue,
                                fields=(),
                            )
                            for issue in error.issues
                        ),
                    ).model_dump(),
                )
            return Response(status_code=204)

        @app.delete(
            saved_item_path,
            tags=["TIDE"],
            summary="Forget one named grid state",
            status_code=204,
            responses=_documented_errors(401, 404),
        )
        def saved_views_forget(
            view_name: str,
            name: str,
            context: RequestContext = Depends(request_context),
        ) -> Response:
            try:
                saved_views.delete(context, view_name, name)
            except UnknownSavedViewView as error:
                raise _saved_view_missing(error) from error
            return Response(status_code=204)

    @app.post(
        f"{base_path.rstrip('/')}/_tide/search",
        tags=["TIDE"],
        summary="Search every record this identity may read",
        response_model=TideSearchResult,
        responses=_documented_errors(400, 401),
    )
    def search_everywhere(
        payload: TideSearchInput,
        context: RequestContext = Depends(request_context),
    ) -> TideSearchResult:
        # Only entities REST itself serves lists for: a hit is a doorway,
        # and this surface must not open one onto a resource it does not
        # host. The service applies the entity permission, row policies
        # and field security per entity through the secured lookup path.
        try:
            groups = search_service.search(
                payload.text,
                context,
                limit=payload.limit,
                entity_names=tuple(
                    entity_name
                    for entity_name, exposure in exposures.items()
                    if "list" in exposure.operations
                ),
            )
        except ValueError as error:
            raise _bad_request(str(error)) from error
        return TideSearchResult(
            text=payload.text.strip(),
            groups=tuple(
                TideSearchGroup(
                    entity=group.entity,
                    label=group.label,
                    records=tuple(
                        TideSearchHit(
                            identity=hit.identity,
                            display=hit.display,
                        )
                        for hit in group.hits
                    ),
                    truncated=group.truncated,
                )
                for group in groups
            ),
        )

    @app.get(
        f"{base_path.rstrip('/')}/_tide/presentation",
        tags=["TIDE"],
        summary="Secured application presentation manifest",
        response_model=TidePresentationManifest,
        responses=_documented_errors(401),
    )
    def presentation_manifest(
        context: RequestContext = Depends(request_context),
    ) -> TidePresentationManifest:
        # Filtered twice: by what this principal may do, and by what this
        # process can actually write. Offering a format the server has no
        # writer for would be offering a 503.
        export_formats: tuple[str, ...] = ()
        if EXPORT_PERMISSION in records.security.effective_permissions(
            context.principal
        ):
            export_formats = ("csv", "xlsx") if SPREADSHEET_AVAILABLE else ("csv",)
        return build_presentation_manifest(
            model,
            session_info(context),
            exposures,
            base_path=base_path,
            export_formats=export_formats,
            report_formats=report_export_formats(
                pdf=pdf_available(),
                spreadsheet=SPREADSHEET_AVAILABLE,
            ),
            path_readable=lambda entity_name, field_name: (
                records.calculated_field_readable(entity_name, field_name, context)
            ),
            filter_usable=lambda view_name, filter_name: (
                records.named_filter_usable(view_name, filter_name, context)
            ),
        )

    @app.post(
        f"{base_path.rstrip('/')}/_tide/on-change",
        tags=["TIDE"],
        summary="What else a record being edited changes to, now one field has",
        response_model=TideChangeResult,
        responses=_documented_errors(400, 401, 403, 404, 408, 413, 422),
    )
    def on_change(
        payload: TideChangeInput,
        context: RequestContext = Depends(request_context),
    ) -> TideChangeResult:
        # Entity-wide, like a new record: a line has no resource of its
        # own, and what the form edits may not be stored yet.
        if payload.entity not in model.entities:
            raise NotFoundError(f"entity {payload.entity!r} was not found")
        entity = model.entity(payload.entity)
        subject = entity
        if payload.collection is not None:
            field = entity.fields.get(payload.collection)
            if field is None or field.target_entity is None:
                raise NotFoundError(
                    f"{entity.name} owns no collection {payload.collection!r}"
                )
            subject = model.entity(field.target_entity)
        try:
            values = _decode_draft(model, entity, payload.values)
            line = (
                _decode_draft(model, subject, payload.line)
                if payload.line is not None
                else None
            )
            identity = (
                _coerce_identity(model, _primary_key(entity), payload.identity)
                if payload.identity is not None
                else None
            )
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise _bad_request("on-change payload is invalid") from error
        changed = records.preview_change(
            entity.name,
            payload.field,
            values,
            context,
            identity=identity,
            collection=payload.collection,
            line=line,
        )
        return TideChangeResult(values=_wire_draft(model, subject, changed))

    @app.post(
        f"{base_path.rstrip('/')}/_tide/new-record",
        tags=["TIDE"],
        summary="What a new record, or a new line of one, starts with",
        response_model=TideNewRecord,
        responses=_documented_errors(400, 401, 403, 404, 408, 413, 422),
    )
    def new_record(
        payload: TideNewRecordInput,
        context: RequestContext = Depends(request_context),
    ) -> TideNewRecord:
        # Entity-wide, like a reference selection: a line has no resource
        # of its own, and the owner's grant is what decides it.
        if payload.entity not in model.entities:
            raise NotFoundError(f"entity {payload.entity!r} was not found")
        entity = model.entity(payload.entity)
        if payload.collection is None:
            values = records.new_record_values(entity.name, context)
            return TideNewRecord(values=_wire_draft(model, entity, values))
        values = records.new_line_values(entity.name, payload.collection, context)
        target = model.entity(str(entity.field(payload.collection).target_entity))
        return TideNewRecord(values=_wire_draft(model, target, values))

    def build_summary_export(
        report_name: str,
        parameters: Mapping[str, Any],
        context: RequestContext,
    ) -> TypedReport:
        report = model.reports.get(report_name)
        if (
            report is None
            or report.get("kind", "record") != "summary"
            or report.get("expose", {}).get("rest") is not True
        ):
            raise NotFoundError(f"report {report_name!r} was not found")
        return report_service.build_export(report_name, parameters, context)

    def build_summary_document(
        report_name: str,
        parameters: Mapping[str, Any],
        context: RequestContext,
    ) -> ReportDocument:
        return build_summary_export(report_name, parameters, context).document

    def build_record_export(
        report_name: str,
        identity: str,
        context: RequestContext,
    ) -> TypedReport:
        report = model.reports.get(report_name)
        if (
            report is None
            or report.get("kind", "record") != "record"
            or report.get("expose", {}).get("rest") is not True
        ):
            raise NotFoundError(f"report {report_name!r} was not found")
        entity = model.entity(str(report["entity"]))
        primary_key = _primary_key(entity)
        try:
            typed_identity = _coerce_identity(model, primary_key, identity)
        except (TypeError, ValueError, InvalidOperation) as error:
            raise _bad_request("record identity has an invalid type") from error
        return report_service.build_export_for_record(
            report_name,
            typed_identity,
            context,
        )

    def build_record_document(
        report_name: str,
        identity: str,
        context: RequestContext,
    ) -> ReportDocument:
        return build_record_export(report_name, identity, context).document

    @app.post(
        f"{base_path.rstrip('/')}/_tide/reports/{{report_name}}",
        tags=["TIDE"],
        summary="Build one secured summary report",
        response_model=TideReportDocument,
        responses=_documented_errors(400, 401, 403, 404, 422),
    )
    def summary_report(
        context: RequestContext = Depends(request_context),
        report_name: str = Path(min_length=1),
        parameters: dict[str, Any] = Body(default_factory=dict),
    ) -> TideReportDocument:
        document = build_summary_document(report_name, parameters, context)
        return TideReportDocument.model_validate(asdict(document))

    @app.post(
        (
            f"{base_path.rstrip('/')}/_tide/reports/"
            "{report_name}/exports/{export_format}"
        ),
        tags=["TIDE"],
        summary="Export one secured summary report",
        response_class=Response,
        responses=_documented_errors(400, 401, 403, 404, 422, 503),
    )
    def summary_report_export(
        context: RequestContext = Depends(request_context),
        report_name: str = Path(min_length=1),
        export_format: Literal["csv", "html", "pdf", "xlsx"] = Path(),
        parameters: dict[str, Any] = Body(default_factory=dict),
    ) -> Response:
        built = build_summary_export(report_name, parameters, context)
        return _report_export_response(built, export_format)

    @app.get(
        f"{base_path.rstrip('/')}/_tide/reports/{{report_name}}/records/{{identity}}",
        tags=["TIDE"],
        summary="Build one secured record report",
        response_model=TideReportDocument,
        responses=_documented_errors(400, 401, 403, 404, 422),
    )
    def record_report(
        context: RequestContext = Depends(request_context),
        report_name: str = Path(min_length=1),
        identity: str = Path(min_length=1),
    ) -> TideReportDocument:
        document = build_record_document(report_name, identity, context)
        return TideReportDocument.model_validate(asdict(document))

    @app.get(
        (
            f"{base_path.rstrip('/')}/_tide/reports/"
            "{report_name}/records/{identity}/exports/{export_format}"
        ),
        tags=["TIDE"],
        summary="Export one secured record report",
        response_class=Response,
        responses=_documented_errors(400, 401, 403, 404, 422, 503),
    )
    def record_report_export(
        context: RequestContext = Depends(request_context),
        report_name: str = Path(min_length=1),
        identity: str = Path(min_length=1),
        export_format: Literal["csv", "html", "pdf", "xlsx"] = Path(),
    ) -> Response:
        built = build_record_export(report_name, identity, context)
        return _report_export_response(built, export_format)

    for entity_name, exposure in exposures.items():
        entity = model.entity(entity_name)
        resource_path = f"{base_path.rstrip('/')}/{exposure.path}"
        tag = entity.label
        if "list" in exposure.operations:
            list_endpoint = _list_endpoint(
                records,
                entity,
                preview.page_models[entity_name],
                request_context,
            )
            app.add_api_route(
                resource_path,
                list_endpoint,
                methods=["GET"],
                response_model=preview.page_models[entity_name],
                response_model_by_alias=True,
                name=f"List {entity.label}",
                operation_id=f"list{preview.record_models[entity_name].__name__.removesuffix('Record')}",
                tags=[tag],
                responses=_documented_errors(400, 401, 403, 408, 413, 422),
            )
            query_endpoint = _query_endpoint(
                records,
                entity,
                preview.page_models[entity_name],
                request_context,
            )
            app.add_api_route(
                f"{resource_path}/_query",
                query_endpoint,
                methods=["POST"],
                response_model=preview.page_models[entity_name],
                response_model_by_alias=True,
                name=f"Query {entity.label}",
                operation_id=(
                    f"query{preview.record_models[entity_name].__name__.removesuffix('Record')}"
                ),
                tags=[tag],
                responses=_documented_errors(400, 401, 403, 422),
            )
            distinct_endpoint = _distinct_endpoint(
                records,
                entity,
                request_context,
            )
            export_endpoint = _export_endpoint(
                browse_exports,
                records,
                entity,
                request_context,
                runtime_logger,
            )
            app.add_api_route(
                f"{resource_path}/_export/{{export_format}}",
                export_endpoint,
                methods=["POST"],
                response_class=Response,
                name=f"Export {entity.label}",
                operation_id=(
                    f"export{preview.record_models[entity_name].__name__.removesuffix('Record')}"
                ),
                tags=[tag],
                responses=_documented_errors(400, 401, 403, 404, 422, 503),
            )
            app.add_api_route(
                f"{resource_path}/_distinct",
                distinct_endpoint,
                methods=["POST"],
                response_model=TideDistinctResult,
                name=f"Distinct {entity.label}",
                operation_id=(
                    f"distinct{preview.record_models[entity_name].__name__.removesuffix('Record')}"
                ),
                tags=[tag],
                responses=_documented_errors(400, 401, 403, 422),
            )
        if "get" in exposure.operations:
            primary_key = _primary_key(entity)
            get_endpoint = _get_endpoint(
                records,
                entity,
                primary_key,
                preview.record_models[entity_name],
                request_context,
            )
            app.add_api_route(
                f"{resource_path}/{{{primary_key.name}}}",
                get_endpoint,
                methods=["GET"],
                response_model=preview.record_models[entity_name],
                response_model_by_alias=True,
                name=f"Get one {entity.label}",
                operation_id=f"get{preview.record_models[entity_name].__name__.removesuffix('Record')}",
                tags=[tag],
                responses=_documented_errors(400, 401, 403, 404, 422),
            )
            if entity.metadata.get("permissions", {}).get("audit") is not None:
                audit_endpoint = _audit_endpoint(
                    audit_service,
                    model,
                    entity,
                    primary_key,
                    request_context,
                )
                app.add_api_route(
                    f"{resource_path}/{{{primary_key.name}}}/_audit",
                    audit_endpoint,
                    methods=["GET"],
                    response_model=TideAuditHistory,
                    name=f"Audit history for {entity.label}",
                    operation_id=(
                        "audit"
                        f"{preview.record_models[entity_name].__name__.removesuffix('Record')}"
                    ),
                    tags=[tag],
                    responses=_documented_errors(400, 401, 403, 422),
                )
        if "create" in exposure.operations:
            create_endpoint = _create_endpoint(
                records,
                entity,
                create_models[entity_name],
                preview.record_models[entity_name],
                request_context,
                resource_path,
            )
            app.add_api_route(
                resource_path,
                create_endpoint,
                methods=["POST"],
                status_code=201,
                response_model=preview.record_models[entity_name],
                response_model_by_alias=True,
                name=f"Create {entity.label}",
                operation_id=f"create{preview.record_models[entity_name].__name__.removesuffix('Record')}",
                tags=[tag],
                responses=_documented_errors(400, 401, 403, 408, 409, 413, 422),
            )
            if "get" in exposure.operations:
                # Duplicating is reading plus creating, so the draft door
                # exists exactly where both do. It stores nothing: the
                # answer is what a create form opens with.
                primary_key = _primary_key(entity)
                app.add_api_route(
                    f"{resource_path}/{{{primary_key.name}}}/duplicate-draft",
                    _duplicate_draft_endpoint(
                        records,
                        entity,
                        primary_key,
                        request_context,
                    ),
                    methods=["GET"],
                    response_model=TideDuplicateDraft,
                    name=f"Duplicate draft of {entity.label}",
                    operation_id=(
                        f"duplicate{preview.record_models[entity_name].__name__.removesuffix('Record')}Draft"
                    ),
                    tags=[tag],
                    responses=_documented_errors(400, 401, 403, 404, 422),
                )
        if "update" in exposure.operations:
            primary_key = _primary_key(entity)
            update_endpoint = _update_endpoint(
                records,
                entity,
                primary_key,
                update_models[entity_name],
                preview.record_models[entity_name],
                request_context,
            )
            app.add_api_route(
                f"{resource_path}/{{{primary_key.name}}}",
                update_endpoint,
                methods=["PATCH"],
                response_model=preview.record_models[entity_name],
                response_model_by_alias=True,
                name=f"Update {entity.label}",
                operation_id=f"update{preview.record_models[entity_name].__name__.removesuffix('Record')}",
                tags=[tag],
                responses=_documented_errors(
                    400, 401, 403, 404, 408, 409, 412, 413, 422, 428
                ),
            )
            mass_update_endpoint = _mass_update_endpoint(
                records,
                entity,
                primary_key,
                update_models[entity_name],
                request_context,
            )
            app.add_api_route(
                f"{resource_path}/_mass-update",
                mass_update_endpoint,
                methods=["POST"],
                response_model=TideMassUpdateResult,
                name=f"Mass update {entity.label}",
                operation_id=(
                    f"massUpdate{preview.record_models[entity_name].__name__.removesuffix('Record')}"
                ),
                tags=[tag],
                responses=_documented_errors(400, 401, 403, 408, 413, 422),
            )
        if "delete" in exposure.operations:
            primary_key = _primary_key(entity)
            delete_endpoint = _delete_endpoint(
                records,
                entity,
                primary_key,
                request_context,
            )
            app.add_api_route(
                f"{resource_path}/{{{primary_key.name}}}",
                delete_endpoint,
                methods=["DELETE"],
                status_code=204,
                response_class=Response,
                name=f"Delete {entity.label}",
                operation_id=(
                    f"delete{preview.record_models[entity_name].__name__.removesuffix('Record')}"
                ),
                tags=[tag],
                responses=_documented_errors(
                    400, 401, 403, 404, 409, 412, 422, 428
                ),
            )

        primary_key = _primary_key(entity)
        for action_name, action in entity.actions.items():
            if action.get("expose", {}).get("rest") is not True:
                continue
            action_endpoint = _action_endpoint(
                action_service,
                entity,
                primary_key,
                action_name,
                action,
                preview.record_models[entity_name],
                request_context,
            )
            app.add_api_route(
                f"{resource_path}/{{{primary_key.name}}}/actions/{action_name}",
                action_endpoint,
                methods=["POST"],
                response_model=preview.record_models[entity_name],
                response_model_by_alias=True,
                name=str(action.get("label") or action_name),
                operation_id=(
                    f"{action_name}{preview.record_models[entity_name].__name__.removesuffix('Record')}"
                ),
                tags=[tag],
                responses=_documented_errors(
                    400, 401, 403, 404, 408, 409, 412, 413, 422, 428
                ),
            )
            if action.get("selection", "single") == "multiple":
                app.add_api_route(
                    f"{resource_path}/_actions/{action_name}",
                    _action_selection_endpoint(
                        action_service,
                        entity,
                        primary_key,
                        action_name,
                        action,
                        request_context,
                    ),
                    methods=["POST"],
                    response_model=TideActionSelectionResult,
                    name=f"{action.get('label') or action_name} (selection)",
                    operation_id=(
                        f"{action_name}{preview.record_models[entity_name].__name__.removesuffix('Record')}Selection"
                    ),
                    tags=[tag],
                    responses=_documented_errors(400, 401, 403, 408, 413, 422, 428),
                )

        if attachments is not None and file_fields(entity):
            app.add_api_route(
                f"{resource_path}/_files/{{field_name}}",
                _file_upload_endpoint(
                    attachments,
                    records,
                    entity,
                    request_context,
                    runtime_logger,
                ),
                methods=["POST"],
                response_class=Response,
                name=f"Upload {entity.label} file",
                operation_id=(
                    f"upload{preview.record_models[entity_name].__name__.removesuffix('Record')}File"
                ),
                tags=[tag],
                responses=_documented_errors(400, 401, 403, 404, 413, 422),
            )
        if (
            attachments is not None and file_fields(entity)
        ) or remote_file_fields(entity):
            app.add_api_route(
                f"{resource_path}/{{{primary_key.name}}}/_files/{{field_name}}",
                _file_download_endpoint(
                    attachments,
                    remote_files,
                    records,
                    entity,
                    primary_key,
                    request_context,
                    runtime_logger,
                ),
                methods=["GET"],
                response_class=Response,
                name=f"Download {entity.label} file",
                operation_id=(
                    f"download{preview.record_models[entity_name].__name__.removesuffix('Record')}File"
                ),
                tags=[tag],
                responses=_documented_errors(
                    400,
                    401,
                    403,
                    404,
                    # Only a file another store keeps can fail this way.
                    *((502,) if remote_file_fields(entity) else ()),
                ),
            )

    generated_openapi = app.openapi

    def tide_openapi() -> dict[str, Any]:
        schema = generated_openapi()
        schema["x-tide"] = {
            "runtime": True,
            "read_only": False,
            "wire_version": TIDE_WIRE_VERSION,
            "schema_version": model.schema_version,
            "authentication": authenticator.authentication_type,
            "browser_authentication": browser_auth is not None,
            "max_request_body_bytes": max_request_body_bytes,
            "request_body_timeout_seconds": request_body_timeout_seconds,
        }
        return schema

    app.openapi = tide_openapi  # type: ignore[method-assign]
    if web_directory is not None:
        app.mount(
            "/",
            StaticFiles(directory=web_directory, html=True),
            name="tide-web",
        )
    return app


def _readiness_probes(
    records: RecordsService,
    actions: ActionService,
) -> tuple[Callable[[], None], ...]:
    probes: list[Callable[[], None]] = []
    repository_probe = getattr(records.repository, "check_readiness", None)
    probes.append(
        repository_probe
        if callable(repository_probe)
        else _missing_repository_readiness_probe
    )
    for store in (records.cursor_store, actions.execution_store):
        validate_schema = getattr(store, "validate_schema", None)
        if callable(validate_schema):
            probes.append(validate_schema)
    return tuple(probes)


def _request_channel(app: FastAPI, request: Request) -> str:
    hosted_mcp = getattr(app.state, "tide_mcp", None)
    mcp_path = getattr(hosted_mcp, "path", None)
    if isinstance(mcp_path, str) and (
        request.url.path == mcp_path
        or request.url.path.startswith(f"{mcp_path}/")
    ):
        return Channel.MCP.value
    return Channel.REST.value


async def _buffer_bounded_request_body(
    request: Request,
    max_request_body_bytes: int,
) -> JSONResponse | None:
    content_length = request.headers.get("Content-Length")
    if content_length is not None and re.fullmatch(r"[0-9]+", content_length) is None:
        return JSONResponse(
            status_code=400,
            content=TideApiError(
                code="invalid_request",
                message="Content-Length must be a non-negative integer",
            ).model_dump(),
        )
    if content_length is not None and int(content_length) > max_request_body_bytes:
        return _request_too_large()
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_request_body_bytes:
            return _request_too_large()
        body.extend(chunk)
    request._body = bytes(body)
    return None


def _request_too_large() -> JSONResponse:
    return JSONResponse(
        status_code=413,
        content=TideApiError(
            code="request_too_large",
            message="request body exceeds the configured limit",
        ).model_dump(),
    )


def _request_body_timeout() -> JSONResponse:
    return JSONResponse(
        status_code=408,
        content=TideApiError(
            code="request_timeout",
            message="request body was not received within the configured timeout",
        ).model_dump(),
    )


def _request_operation(request: Request) -> str:
    boundary_operation = getattr(request.state, "tide_operation", None)
    if isinstance(boundary_operation, str) and boundary_operation:
        return boundary_operation[:128]
    route = request.scope.get("route")
    for attribute in ("operation_id", "name"):
        name = getattr(route, attribute, None)
        if isinstance(name, str) and name:
            return name[:128]
    return "unmatched"


def _response_log_level(status_code: int) -> int:
    if status_code >= 500:
        return logging.ERROR
    if status_code >= 400:
        return logging.WARNING
    return logging.INFO


def _duration_ms(started: float) -> float:
    return round((perf_counter() - started) * 1000, 3)


def _probe_name(probe: Callable[[], None]) -> str:
    name = getattr(probe, "__qualname__", None)
    if not isinstance(name, str) or not name:
        name = type(probe).__qualname__
    return name[:128]


def _missing_repository_readiness_probe() -> None:
    raise RuntimeError("repository does not implement the readiness contract")


def _audit_endpoint(
    audits: AuditHistoryReader,
    model: ApplicationModel,
    entity: NormalizedEntity,
    primary_key: NormalizedField,
    context_dependency: Any,
) -> Any:
    def record_audit(
        context: RequestContext = Depends(context_dependency),
        identity: str = Path(alias=primary_key.name, description="Record identity"),
        limit: int = Query(100, ge=1, le=500),
    ) -> TideAuditHistory:
        try:
            typed_identity = _coerce_identity(model, primary_key, identity)
        except (TypeError, ValueError, InvalidOperation) as error:
            raise _bad_request("record identity has an invalid type") from error
        events = audits.for_record(
            entity.name,
            typed_identity,
            context,
            limit=limit,
        )
        return TideAuditHistory(
            entity=entity.name,
            identity=typed_identity,
            events=tuple(_wire_audit_event(event) for event in events),
        )

    record_audit.__name__ = f"audit_{entity.name.replace('.', '_')}"
    record_audit.__annotations__["identity"] = _identity_annotation(
        model,
        primary_key,
    )
    return record_audit


_ACKNOWLEDGE_WARNINGS_DOC = (
    "Warning rule ids this request accepts. A commit refused only by "
    "warning-severity rules proceeds once every raised warning's id is "
    "listed; ids that did not fire are ignored. Errors are never "
    "acknowledgeable."
)


def _create_endpoint(
    records: RecordsService,
    entity: NormalizedEntity,
    input_model: type[BaseModel],
    record_model: type[BaseModel],
    context_dependency: Any,
    resource_path: str,
) -> Any:
    def create_record(
        response: Response,
        payload: BaseModel = Body(),
        context: RequestContext = Depends(context_dependency),
        acknowledge_warnings: list[str] = Query(
            default_factory=list,
            description=_ACKNOWLEDGE_WARNINGS_DOC,
        ),
    ) -> BaseModel:
        values = payload.model_dump(by_alias=True, exclude_unset=True)
        session = records.create(entity.name, context, values)
        stored = records.commit(
            session,
            context,
            acknowledged_warnings=frozenset(acknowledge_warnings),
        )
        _set_etag(response, entity, stored)
        identity = stored[_primary_key(entity).name]
        response.headers["Location"] = f"{resource_path}/{identity}"
        return record_model.model_validate(
            _wire_record_with_state(
                records,
                entity,
                stored,
                context,
                notices=session.notices,
            )
        )

    create_record.__name__ = f"create_{entity.name.replace('.', '_')}"
    create_record.__annotations__["payload"] = input_model
    return create_record


def _update_endpoint(
    records: RecordsService,
    entity: NormalizedEntity,
    primary_key: NormalizedField,
    input_model: type[BaseModel],
    record_model: type[BaseModel],
    context_dependency: Any,
) -> Any:
    def update_record(
        response: Response,
        payload: BaseModel = Body(),
        context: RequestContext = Depends(context_dependency),
        identity: str = Path(alias=primary_key.name, description="Record identity"),
        if_match: str | None = Header(None, alias="If-Match"),
        acknowledge_warnings: list[str] = Query(
            default_factory=list,
            description=_ACKNOWLEDGE_WARNINGS_DOC,
        ),
    ) -> BaseModel:
        try:
            typed_identity = _coerce_identity(records.model, primary_key, identity)
        except (TypeError, ValueError, InvalidOperation) as error:
            raise _bad_request("record identity has an invalid type") from error
        session = records.begin_edit(entity.name, typed_identity, context)
        expected = _required_version(entity, if_match)
        _bind_expected_version(session, expected)
        values = payload.model_dump(by_alias=True, exclude_unset=True)
        if not values:
            raise _bad_request("update payload must contain at least one field")
        for field_name, value in values.items():
            session.set(field_name, value)
        stored = records.commit(
            session,
            context,
            acknowledged_warnings=frozenset(acknowledge_warnings),
        )
        _set_etag(response, entity, stored)
        return record_model.model_validate(
            _wire_record_with_state(
                records,
                entity,
                stored,
                context,
                notices=session.notices,
            )
        )

    update_record.__name__ = f"update_{entity.name.replace('.', '_')}"
    update_record.__annotations__["payload"] = input_model
    update_record.__annotations__["identity"] = _identity_annotation(
        records.model,
        primary_key,
    )
    return update_record


def _wire_mass_update_issues(
    issues: Sequence[ValidationIssue],
) -> tuple[TideApiValidationIssue, ...]:
    return tuple(
        TideApiValidationIssue(
            rule=issue.rule,
            message=issue.message,
            fields=tuple(issue.fields),
            severity=issue.severity,
        )
        for issue in issues
    )


def _mass_update_endpoint(
    records: RecordsService,
    entity: NormalizedEntity,
    primary_key: NormalizedField,
    update_model: type[BaseModel],
    context_dependency: Any,
) -> Any:
    # The same generated update payload the PATCH door validates with, so
    # the wire can never admit a field the single-record update refuses.
    input_model = create_model(
        f"{update_model.__name__.removesuffix('UpdateInput')}MassUpdateInput",
        __config__=ConfigDict(extra="forbid", frozen=True),
        __module__=__name__,
        changes=(update_model, ...),
        targets=(
            list[TideMassUpdateTargetInput],
            PydanticField(
                ...,
                min_length=1,
                max_length=MASS_UPDATE_TARGET_LIMIT,
                description=(
                    "The selected rows, each with the version its caller "
                    'observed -- an integer, or "null" for a row whose '
                    "adopted token was never written."
                ),
            ),
        ),
    )

    def mass_update_records(
        payload: BaseModel = Body(),
        context: RequestContext = Depends(context_dependency),
        acknowledge_warnings: list[str] = Query(
            default_factory=list,
            description=_ACKNOWLEDGE_WARNINGS_DOC,
        ),
    ) -> TideMassUpdateResult:
        changes = payload.changes.model_dump(  # type: ignore[attr-defined]
            by_alias=True, exclude_unset=True
        )
        # An identity that does not coerce refuses its own row, never the
        # batch: each target is independent, and one malformed key must not
        # hold the rest hostage.
        entries: list[tuple[bool, Any]] = []
        for wire_target in payload.targets:  # type: ignore[attr-defined]
            try:
                typed_identity = _coerce_identity(
                    records.model, primary_key, wire_target.identity
                )
            except (TypeError, ValueError, InvalidOperation):
                entries.append((False, wire_target.identity))
                continue
            expected: int | NullVersion | None = (
                NULL_VERSION if wire_target.version == "null" else wire_target.version
            )
            entries.append((True, MassUpdateTarget(typed_identity, expected)))
        targets = [target for coerced, target in entries if coerced]
        try:
            if targets:
                result = records.mass_update(
                    entity.name,
                    changes,
                    targets,
                    context,
                    acknowledged_warnings=frozenset(acknowledge_warnings),
                )
                service_outcomes = iter(result.outcomes)
            else:
                # Nothing coercible: still answer 403 before an all-refused
                # report, exactly as the service itself would have.
                records.security.authorize_entity(entity, "update", context)
                records.require_mass_assignable(entity.name, changes)
                service_outcomes = iter(())
        except MassAssignmentError as error:
            raise _bad_request(str(error)) from error
        outcomes: list[TideMassUpdateOutcome] = []
        for coerced, value in entries:
            if not coerced:
                outcomes.append(
                    TideMassUpdateOutcome(
                        identity=value,
                        status="refused",
                        code="invalid_identity",
                        message="record identity has an invalid type",
                    )
                )
                continue
            outcome = next(service_outcomes)
            outcomes.append(
                TideMassUpdateOutcome(
                    identity=value.identity,
                    status=outcome.status,  # type: ignore[arg-type]
                    code=outcome.code,
                    message=outcome.message,
                    issues=_wire_mass_update_issues(outcome.issues),
                    notices=_wire_mass_update_issues(outcome.notices),
                    version=outcome.version,
                )
            )
        updated = sum(1 for outcome in outcomes if outcome.status == "updated")
        return TideMassUpdateResult(
            outcomes=tuple(outcomes),
            updated=updated,
            refused=len(outcomes) - updated,
        )

    mass_update_records.__name__ = f"mass_update_{entity.name.replace('.', '_')}"
    mass_update_records.__annotations__["payload"] = input_model
    return mass_update_records


def _action_endpoint(
    actions: ActionService,
    entity: NormalizedEntity,
    primary_key: NormalizedField,
    action_name: str,
    action: Mapping[str, Any],
    record_model: type[BaseModel],
    context_dependency: Any,
) -> Any:
    def execute_action(
        response: Response,
        context: RequestContext = Depends(context_dependency),
        identity: str = Path(alias=primary_key.name, description="Record identity"),
        if_match: str | None = Header(None, alias="If-Match"),
        idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
        # The body is the declared parameters object itself, exactly like
        # the report routes: the transport carries, the action service
        # types and refuses. `{}` keeps meaning what it always meant.
        parameters: dict[str, Any] = Body(default_factory=dict),
        acknowledge_warnings: list[str] = Query(
            default_factory=list,
            description=_ACKNOWLEDGE_WARNINGS_DOC,
        ),
    ) -> BaseModel:
        try:
            typed_identity = _coerce_identity(actions.model, primary_key, identity)
        except (TypeError, ValueError, InvalidOperation) as error:
            raise _bad_request("record identity has an invalid type") from error
        expected = _required_version(entity, if_match)
        if action.get("idempotent") and idempotency_key is None:
            raise _precondition_required("Idempotency-Key header is required")
        outcome = actions.execute(
            entity.name,
            action_name,
            typed_identity,
            parameters,
            context,
            idempotency_key=idempotency_key,
            expected_version=expected,
            acknowledged_warnings=frozenset(acknowledge_warnings),
        )
        _set_etag(response, entity, outcome.record)
        return record_model.model_validate(
            _wire_record_with_state(
                actions.records,
                entity,
                outcome.record,
                context,
                notices=outcome.notices,
            )
        )

    execute_action.__name__ = (
        f"execute_{entity.name.replace('.', '_')}_{action_name}"
    )
    execute_action.__annotations__["identity"] = _identity_annotation(
        actions.model,
        primary_key,
    )
    return execute_action


class TideActionSelectionInput(BaseModel):
    """The selected rows, and the declared parameters once for all of them."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    targets: list[TideMassUpdateTargetInput] = PydanticField(
        ...,
        min_length=1,
        max_length=MASS_UPDATE_TARGET_LIMIT,
        description=(
            "The selected rows, each with the version its caller observed -- "
            'an integer, or "null" for a row whose adopted token was never '
            "written."
        ),
    )
    parameters: dict[str, Any] = PydanticField(default_factory=dict)


def _action_selection_endpoint(
    actions: ActionService,
    entity: NormalizedEntity,
    primary_key: NormalizedField,
    action_name: str,
    action: Mapping[str, Any],
    context_dependency: Any,
) -> Any:
    def execute_action_selection(
        payload: TideActionSelectionInput = Body(),
        context: RequestContext = Depends(context_dependency),
        idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
        acknowledge_warnings: list[str] = Query(
            default_factory=list,
            description=_ACKNOWLEDGE_WARNINGS_DOC,
        ),
    ) -> TideActionSelectionResult:
        if action.get("idempotent") and idempotency_key is None:
            raise _precondition_required("Idempotency-Key header is required")
        # An identity that does not coerce refuses its own row, never the
        # request, exactly as on the mass-update door.
        entries: list[tuple[bool, Any]] = []
        for wire_target in payload.targets:
            try:
                typed_identity = _coerce_identity(
                    actions.model, primary_key, wire_target.identity
                )
            except (TypeError, ValueError, InvalidOperation):
                entries.append((False, wire_target.identity))
                continue
            expected: int | NullVersion | None = (
                NULL_VERSION if wire_target.version == "null" else wire_target.version
            )
            entries.append((True, MassUpdateTarget(typed_identity, expected)))
        targets = [target for coerced, target in entries if coerced]
        try:
            if targets:
                result = actions.execute_selection(
                    entity.name,
                    action_name,
                    targets,
                    payload.parameters,
                    context,
                    idempotency_key=idempotency_key,
                    acknowledged_warnings=frozenset(acknowledge_warnings),
                )
                service_outcomes = iter(result.outcomes)
            else:
                # Nothing coercible: still answer 403 or 422 before an
                # all-refused report, as the service would have.
                actions.security.authorize_action(entity, action, context)
                coerce_parameters(
                    action.get("parameters") or {},
                    payload.parameters,
                    rule="action_parameter",
                )
                service_outcomes = iter(())
        except ActionSelectionError as error:
            raise _bad_request(str(error)) from error
        outcomes: list[TideActionSelectionOutcome] = []
        for coerced, value in entries:
            if not coerced:
                outcomes.append(
                    TideActionSelectionOutcome(
                        identity=value,
                        status="refused",
                        code="invalid_identity",
                        message="record identity has an invalid type",
                    )
                )
                continue
            outcome = next(service_outcomes)
            outcomes.append(
                TideActionSelectionOutcome(
                    identity=value.identity,
                    status=outcome.status,  # type: ignore[arg-type]
                    code=outcome.code,
                    message=outcome.message,
                    issues=_wire_mass_update_issues(outcome.issues),
                    notices=_wire_mass_update_issues(outcome.notices),
                    version=outcome.version,
                )
            )
        executed = sum(1 for outcome in outcomes if outcome.status == "executed")
        return TideActionSelectionResult(
            outcomes=tuple(outcomes),
            executed=executed,
            refused=len(outcomes) - executed,
        )

    execute_action_selection.__name__ = (
        f"execute_{entity.name.replace('.', '_')}_{action_name}_selection"
    )
    return execute_action_selection


def _duplicate_draft_endpoint(
    records: RecordsService,
    entity: NormalizedEntity,
    primary_key: NormalizedField,
    context_dependency: Any,
) -> Any:
    def duplicate_draft(
        context: RequestContext = Depends(context_dependency),
        identity: str = Path(alias=primary_key.name, description="Record identity"),
    ) -> TideDuplicateDraft:
        try:
            typed_identity = _coerce_identity(records.model, primary_key, identity)
        except (TypeError, ValueError, InvalidOperation) as error:
            raise _bad_request("record identity has an invalid type") from error
        draft = records.duplicate_draft(entity.name, typed_identity, context)
        return TideDuplicateDraft(
            values=_wire_draft(records.model, entity, draft),
        )

    duplicate_draft.__name__ = (
        f"duplicate_{entity.name.replace('.', '_')}_draft"
    )
    duplicate_draft.__annotations__["identity"] = _identity_annotation(
        records.model,
        primary_key,
    )
    return duplicate_draft


def _delete_endpoint(
    records: RecordsService,
    entity: NormalizedEntity,
    primary_key: NormalizedField,
    context_dependency: Any,
) -> Any:
    def delete_record(
        context: RequestContext = Depends(context_dependency),
        identity: str = Path(alias=primary_key.name, description="Record identity"),
        if_match: str | None = Header(None, alias="If-Match"),
    ) -> Response:
        try:
            typed_identity = _coerce_identity(records.model, primary_key, identity)
        except (TypeError, ValueError, InvalidOperation) as error:
            raise _bad_request("record identity has an invalid type") from error
        expected = _required_version(entity, if_match)
        records.delete(
            entity.name,
            typed_identity,
            context,
            expected_version=expected,
        )
        return Response(status_code=204)

    delete_record.__name__ = f"delete_{entity.name.replace('.', '_')}"
    delete_record.__annotations__["identity"] = _identity_annotation(
        records.model,
        primary_key,
    )
    return delete_record


def _list_endpoint(
    records: RecordsService,
    entity: NormalizedEntity,
    page_model: type[BaseModel],
    context_dependency: Any,
) -> Any:
    def list_records(
        context: RequestContext = Depends(context_dependency),
        limit: int = Query(100, ge=1, le=500),
        cursor: str | None = Query(None, min_length=1),
    ) -> BaseModel:
        try:
            page = records.query_page(
                entity.name,
                QuerySpec(limit=limit, cursor=cursor),
                context,
            )
        except ValueError as error:
            # The message is the service's, not the caller's: it can name
            # internal limits and fields. The correlation identifier is how
            # an operator finds the detail this deliberately withholds.
            raise _bad_request("list query parameters are invalid") from error
        page_attachments = _attachment_projections(records, entity, page.records)
        return page_model.model_validate(
            {
                "records": [
                    # A page carries the appearance verdict too. A rule that
                    # only shows its colour once the record is open is not a
                    # warning; it is a reward for having already looked.
                    _apply_appearance(
                        _wire_record(
                            records.model,
                            entity,
                            record,
                            page.references,
                            page_attachments,
                        ),
                        entity,
                        state,
                    )
                    for record, state in zip(
                        page.records,
                        records.state_values(entity.name, page.records, context),
                    )
                ],
                "next_cursor": page.next_cursor,
            }
        )

    list_records.__name__ = f"list_{entity.name.replace('.', '_')}"
    return list_records


def _query_endpoint(
    records: RecordsService,
    entity: NormalizedEntity,
    page_model: type[BaseModel],
    context_dependency: Any,
) -> Any:
    def query_records(
        payload: TideQueryInput,
        context: RequestContext = Depends(context_dependency),
    ) -> BaseModel:
        try:
            filters = tuple(
                FilterCondition(
                    item.field,
                    item.operator,
                    _decode_filter_value(
                        records.model,
                        entity,
                        item.field,
                        item.value,
                        item.operator,
                    ),
                )
                for item in payload.filters
            )
            sort = tuple(
                SortField(item.field, descending=item.descending)
                for item in payload.sort
            )
            page = records.query_page(
                entity.name,
                QuerySpec(
                    filters=filters,
                    sort=sort,
                    limit=payload.limit,
                    cursor=payload.cursor,
                    summaries=tuple(
                        SummaryRequest(item.field, item.function)
                        for item in payload.summaries
                    ),
                    lookup_source=(
                        (payload.lookup_source.entity, payload.lookup_source.field)
                        if payload.lookup_source is not None
                        else None
                    ),
                    lookup_this=(
                        _decode_this_values(
                            records.model,
                            payload.lookup_source.entity,
                            payload.lookup_source.this,
                        )
                        if payload.lookup_source is not None
                        else ()
                    ),
                    named_filter=(
                        (payload.named_filter.view, payload.named_filter.name)
                        if payload.named_filter is not None
                        else None
                    ),
                    related=_related_edge(records.model, payload.related),
                ),
                context,
            )
        except QueryFieldError as error:
            # Composed here, so it is safe to repeat: it names a field the
            # caller sent, not an internal limit or a library's exception type.
            raise _bad_request(str(error)) from error
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise _bad_request("structured query is invalid") from error
        page_attachments = _attachment_projections(records, entity, page.records)
        envelope: dict[str, Any] = {
            "records": [
                # A page carries the appearance verdict too. A rule that
                # only shows its colour once the record is open is not a
                # warning; it is a reward for having already looked.
                _apply_appearance(
                    _wire_record(
                        records.model,
                        entity,
                        record,
                        page.references,
                        page_attachments,
                    ),
                    entity,
                    state,
                )
                for record, state in zip(
                    page.records,
                    records.state_values(entity.name, page.records, context),
                )
            ],
            "next_cursor": page.next_cursor,
        }
        if page.summaries:
            # `_wire_value` already speaks every summary's type: a count is
            # an integer, a decimal sum a string, a date bound ISO text and
            # an empty set's answer null.
            envelope["summaries"] = [
                {
                    "field": request.field,
                    "function": request.function,
                    "value": _wire_value(
                        records.model,
                        entity.fields[request.field],
                        value,
                    ),
                }
                for request, value in page.summaries
            ]
        return page_model.model_validate(envelope)

    query_records.__name__ = f"query_{entity.name.replace('.', '_')}"
    return query_records


def _file_upload_endpoint(
    attachments: AttachmentService,
    records: RecordsService,
    entity: NormalizedEntity,
    context_dependency: Any,
    runtime_logger: logging.Logger,
) -> Any:
    """Stage an uploaded file for one field of one entity.

    Scoped to the field rather than to a record, because a create has no
    record yet -- and because the field is what declares how large a file
    may be and which kinds it accepts, so the same declaration the form
    shows is the one the server insists on.
    """

    async def upload_file(
        request: Request,
        field_name: str = Path(),
        context: RequestContext = Depends(context_dependency),
    ) -> Response:
        try:
            attachments.file_field(entity.name, field_name)
        except ValueError as error:
            # Absent rather than denied: a field that holds no file has no
            # upload to refuse, and saying "forbidden" would imply one.
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": str(error)},
            ) from error
        records.security.authorize_entity(entity, "update", context)
        if not records.security.can_write_field(entity.name, field_name, context):
            raise AuthorizationError(
                f"field {field_name!r} is not writable"
            )
        filename = request.headers.get("X-Tide-Filename", "")
        if not filename.strip():
            raise _bad_request("an upload must name the file it carries")

        # Read once into the field's own bound rather than through the
        # global body limit: the declared `max_size` is what decides here,
        # and it is smaller than the request cap by construction.
        limit = parse_size_literal(
            str(attachments.file_field(entity.name, field_name).metadata["max_size"])
        )
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > limit:
                return _request_too_large()
        try:
            record = attachments.stage(
                entity.name,
                field_name,
                filename=unquote(filename),
                content_type=request.headers.get("Content-Type", ""),
                chunks=[bytes(body)],
                principal=context.principal.identifier,
            )
        except AttachmentTooLarge:
            return _request_too_large()
        log_runtime_event(
            runtime_logger,
            logging.INFO,
            "records.attachment",
            channel=context.channel.value,
            correlation_id=context.correlation_id,
            operation="upload",
            principal=context.principal.identifier,
            subject=f"{entity.name}.{field_name}",
        )
        return JSONResponse(
            status_code=201, content=attachments.projection(record)
        )

    upload_file.__name__ = f"upload_{entity.name.replace('.', '_')}_file"
    return upload_file


def _file_download_endpoint(
    attachments: AttachmentService | None,
    remote_files: RemoteFiles | None,
    records: RecordsService,
    entity: NormalizedEntity,
    primary_key: NormalizedField,
    context_dependency: Any,
    runtime_logger: logging.Logger,
) -> Any:
    """Hand back one record's file.

    Scoped to the record on purpose: reading it is the entity permission,
    the row policies and the field's own read security, all of which the
    ordinary record read already applies. Asking those questions again here
    would be a second implementation of the answer.

    One address for both kinds of file. Whether the bytes are in TIDE's own
    store or in one it reaches over HTTP is the field's business, and a
    caller holding a record has no reason to know.
    """

    def download_file(
        field_name: str = Path(),
        context: RequestContext = Depends(context_dependency),
        identity: str = Path(alias=primary_key.name, description="Record identity"),
    ) -> Response:
        field = entity.fields.get(field_name)
        remote = field is not None and is_remote_file(field)
        if (
            field is None
            or field.metadata["type"] != "file"
            or (not remote and attachments is None)
        ):
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "not_found",
                    "message": f"{entity.name}.{field_name} does not hold a file",
                },
            )
        try:
            typed_identity = _coerce_identity(records.model, primary_key, identity)
            values = records.get(entity.name, typed_identity, context)
        except (TypeError, ValueError, InvalidOperation) as error:
            raise _bad_request("record identity has an invalid type") from error
        guid = values.get(field_name)
        if guid is PROTECTED:
            raise AuthorizationError(
                f"field {field_name!r} may not be read"
            )
        if not isinstance(guid, str) or not guid:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "no file is attached"},
            )
        if remote:
            return _remote_file_response(
                remote_files, entity, field, values, context, runtime_logger
            )
        assert attachments is not None
        try:
            record, stream = attachments.open_download(guid)
        except (ValueError, AttachmentStoreError) as error:
            # The row said there is a file and the store disagrees. That is
            # a defect `tide attachments check` reports, not a 404 telling
            # the caller their record has no document.
            raise HTTPException(
                status_code=500,
                detail={
                    "code": "attachment_missing",
                    "message": "the attached file could not be read",
                },
            ) from error
        log_runtime_event(
            runtime_logger,
            logging.INFO,
            "records.attachment",
            channel=context.channel.value,
            correlation_id=context.correlation_id,
            operation="download",
            principal=context.principal.identifier,
            subject=f"{entity.name}.{field_name}",
        )
        return StreamingResponse(
            stream,
            media_type=record.content_type,
            headers={
                "Content-Disposition": _content_disposition(record.filename),
                "Content-Length": str(record.size),
                # The bytes are whatever was uploaded; nothing here has
                # interpreted them and the browser must not either.
                "X-Content-Type-Options": "nosniff",
            },
        )

    download_file.__name__ = f"download_{entity.name.replace('.', '_')}_file"
    return download_file


def _remote_file_response(
    remote_files: RemoteFiles | None,
    entity: NormalizedEntity,
    field: NormalizedField,
    values: Mapping[str, Any],
    context: RequestContext,
    runtime_logger: logging.Logger,
) -> Response:
    """Hand back a file some other store keeps.

    The store is asked before anything is answered, so a store that will
    not give the file up is a failure with a status rather than a download
    that stops. It is the store's failure and says so: the record names a
    file, and telling the caller it has none would be a wrong answer about
    their data.
    """

    projection = remote_file_projection(field, values)
    assert projection is not None
    if remote_files is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "remote_files_not_configured",
                "message": "this server was not told where remote files are kept",
            },
        )
    try:
        stream = remote_files.open(
            str(projection["identity"]), filename=str(projection["filename"])
        )
    except RemoteFileUnavailable as error:
        log_runtime_event(
            runtime_logger,
            logging.WARNING,
            "records.attachment",
            channel=context.channel.value,
            correlation_id=context.correlation_id,
            operation="download",
            outcome="unavailable",
            principal=context.principal.identifier,
            subject=f"{entity.name}.{field.name}",
        )
        raise HTTPException(
            status_code=502,
            detail={"code": error.code, "message": str(error)},
        ) from error
    log_runtime_event(
        runtime_logger,
        logging.INFO,
        "records.attachment",
        channel=context.channel.value,
        correlation_id=context.correlation_id,
        operation="download",
        principal=context.principal.identifier,
        subject=f"{entity.name}.{field.name}",
    )
    return StreamingResponse(
        stream,
        media_type=str(projection["content_type"]),
        headers={
            "Content-Disposition": _content_disposition(str(projection["filename"])),
        },
    )


def _content_disposition(filename: str) -> str:
    """Name the download without letting the name break the header."""

    return f"attachment; filename*=UTF-8''{quote(filename, safe='')}"


def _export_endpoint(
    exports: BrowseExportService,
    records: RecordsService,
    entity: NormalizedEntity,
    context_dependency: Any,
    runtime_logger: logging.Logger,
) -> Any:
    def export_records(
        export_format: Literal["csv", "xlsx"] = Path(),
        payload: TideExportInput = Body(),
        context: RequestContext = Depends(context_dependency),
    ) -> Response:
        try:
            filters = tuple(
                FilterCondition(
                    item.field,
                    item.operator,
                    _decode_filter_value(
                        records.model,
                        entity,
                        item.field,
                        item.value,
                        item.operator,
                    ),
                )
                for item in payload.filters
            )
            sort = tuple(
                SortField(item.field, item.descending) for item in payload.sort
            )
            built = exports.build(
                payload.view,
                filters,
                sort,
                context,
                named_filter=payload.named_filter,
            )
        except UnknownBrowseView as error:
            # A plain `TideRuntimeError` would be answered 400 by the global
            # handler, and a view that is not there is an absence rather than
            # a malformed ask. This one is load-bearing.
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": str(error)},
            ) from error
        # `ExportNotPermitted` is an `AuthorizationError`, which the app's
        # own `TideRuntimeError` handler already answers 403 `forbidden`.
        # Catching it here changed nothing -- a sabotage proved it -- and a
        # second copy of that mapping is one that can drift from the first.
        except QueryFieldError as error:
            raise _bad_request(str(error)) from error
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise _bad_request("export query is invalid") from error

        if export_format == "xlsx":
            if not SPREADSHEET_AVAILABLE:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "code": "export_format_unavailable",
                        "message": (
                            "XLSX export needs the 'spreadsheet' extra"
                        ),
                    },
                )
            content = render_xlsx(built.document, built.typed_values)
            media_type = (
                "application/vnd.openxmlformats-officedocument"
                ".spreadsheetml.sheet"
            )
        else:
            content = render_csv(built.document).encode("utf-8-sig")
            media_type = "text/csv; charset=utf-8"

        # The one read worth finding in a log a year later. Two integers
        # rather than a truncation flag: they say more, and the allowlist
        # drops booleans by construction.
        log_runtime_event(
            runtime_logger,
            logging.INFO,
            "records.export",
            channel=context.channel.value,
            correlation_id=context.correlation_id,
            operation=export_format,
            principal=context.principal.identifier,
            subject=payload.view,
            rows=built.rows,
            total=built.total,
        )
        return Response(
            content=content,
            media_type=media_type,
            headers={
                "Content-Disposition": _attachment_disposition(
                    f"{built.document.suggested_filename}.{export_format}",
                    fallback=f"export.{export_format}",
                ),
                "X-Tide-Export-Rows": str(built.rows),
                "X-Tide-Export-Total": str(built.total),
            },
        )

    return export_records


def _distinct_endpoint(
    records: RecordsService,
    entity: NormalizedEntity,
    context_dependency: Any,
) -> Any:
    def distinct_values(
        payload: TideDistinctInput,
        context: RequestContext = Depends(context_dependency),
    ) -> TideDistinctResult:
        try:
            filters = tuple(
                FilterCondition(
                    item.field,
                    item.operator,
                    _decode_filter_value(
                        records.model,
                        entity,
                        item.field,
                        item.value,
                        item.operator,
                    ),
                )
                for item in payload.filters
            )
            answer = records.distinct_values(
                entity.name,
                payload.field,
                filters,
                context,
                named_filter=(
                    (payload.named_filter.view, payload.named_filter.name)
                    if payload.named_filter is not None
                    else None
                ),
                related=_related_edge(records.model, payload.related),
            )
        except QueryFieldError as error:
            raise _bad_request(str(error)) from error
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise _bad_request("distinct query is invalid") from error
        field = entity.fields[payload.field]
        return TideDistinctResult(
            field=payload.field,
            values=tuple(
                TideDistinctValue(
                    value=_wire_value(records.model, field, value),
                    display=display,
                )
                for value, display in answer.values
            ),
            truncated=answer.truncated,
        )

    distinct_values.__name__ = f"distinct_{entity.name.replace('.', '_')}"
    return distinct_values


def _get_endpoint(
    records: RecordsService,
    entity: NormalizedEntity,
    primary_key: NormalizedField,
    record_model: type[BaseModel],
    context_dependency: Any,
) -> Any:
    def get_record(
        response: Response,
        context: RequestContext = Depends(context_dependency),
        identity: str = Path(alias=primary_key.name, description="Record identity"),
    ) -> BaseModel:
        try:
            typed_identity = _coerce_identity(records.model, primary_key, identity)
            record = records.get(entity.name, typed_identity, context)
        except (TypeError, ValueError, InvalidOperation) as error:
            raise _bad_request("record identity has an invalid type") from error
        _set_etag(response, entity, record)
        return record_model.model_validate(
            _wire_record_with_state(records, entity, record, context)
        )

    get_record.__name__ = f"get_{entity.name.replace('.', '_')}"
    get_record.__annotations__["identity"] = _identity_annotation(
        records.model,
        primary_key,
    )
    return get_record


def _attachment_projections(
    records: RecordsService,
    entity: NormalizedEntity,
    rows: Sequence[Mapping[str, Any]],
) -> Mapping[str, Mapping[str, Any]]:
    """How this page's file fields name themselves, resolved once."""

    if records.attachments is None:
        return {}
    return records.attachments.projections_for_records(entity, rows)


def _wire_record_with_state(
    records: RecordsService,
    entity: NormalizedEntity,
    values: Mapping[str, Any],
    context: RequestContext,
    *,
    notices: tuple[ValidationIssue, ...] = (),
) -> dict[str, Any]:
    projected = _wire_record(
        records.model,
        entity,
        values,
        records.reference_displays(entity.name, (values,), context),
        _attachment_projections(records, entity, (values,)),
    )
    # The verdicts read the record with the rows its rules walk to, laid
    # as this reader reads them; the record sent is the record as read.
    (state,) = records.state_values(entity.name, (values,), context)
    appearance = _record_appearance(
        entity.metadata.get("appearance") or (),
        state,
    )
    writable_fields = _record_writable_fields(
        records,
        entity,
        values,
        context,
        appearance,
        state=state,
    )
    if writable_fields:
        projected.setdefault("_tide", {})["writable_fields"] = list(
            writable_fields
        )
    action_states = _record_action_states(
        records,
        entity,
        state,
        context,
    )
    if action_states:
        projected.setdefault("_tide", {})["actions"] = action_states
    _apply_appearance(projected, entity, state, appearance)
    _apply_line_locks(projected, records.model, entity, state)
    if notices:
        # Absent when there is nothing to say, like every other sidecar key:
        # a read pays no bytes and an old client meets no new shape.
        projected.setdefault("_tide", {})["notices"] = [
            {
                "rule": issue.rule,
                "message": issue.message,
                "fields": list(issue.fields),
                "severity": issue.severity,
            }
            for issue in notices
        ]
    return projected


def _apply_line_locks(
    projected: dict[str, Any],
    model: ApplicationModel,
    entity: NormalizedEntity,
    state: Mapping[str, Any],
) -> None:
    """Name, beside each stored line, the fields its own locks hold.

    Absent on a line locking nothing, like every other sidecar key. The
    editor closes these on that row; the commit refuses the same.
    """

    for collection, by_line in line_locks(model.entities, entity, state).items():
        target = model.entity(str(entity.fields[collection].target_entity))
        key = target.primary_key.name
        for line in projected.get(collection) or ():
            locked = by_line.get(line.get(key))
            if locked:
                line.setdefault("_tide", {})["locked_fields"] = list(locked)


def _apply_appearance(
    projected: dict[str, Any],
    entity: NormalizedEntity,
    values: Mapping[str, Any],
    resolved: RecordAppearance | None = None,
) -> dict[str, Any]:
    """Attach the entity's appearance verdict, when it has anything to say.

    Absent when no rule matched, so an application declaring none pays no
    bytes for the feature and a renderer needs no default to compare against.
    """

    appearance = resolved or _record_appearance(
        entity.metadata.get("appearance") or (),
        values,
    )
    verdict: dict[str, Any] = {}
    if appearance.record is not None:
        verdict["record"] = appearance.record
    if appearance.fields:
        verdict["fields"] = dict(appearance.fields)
    if appearance.hidden:
        verdict["hidden"] = sorted(appearance.hidden)
    # A lock is not carried here: it has already left the record through
    # `writable_fields`, which every renderer reads. Two lists saying one
    # thing is how one of them starts saying something else.
    if not verdict:
        return projected
    projected.setdefault("_tide", {})["appearance"] = verdict
    return projected


def _record_writable_fields(
    records: RecordsService,
    entity: NormalizedEntity,
    values: Mapping[str, Any],
    context: RequestContext,
    appearance: RecordAppearance | None = None,
    *,
    state: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Return advisory field state after server-side workflow evaluation.

    ``state`` is the record with the rows its locks walk to, which a lock
    is judged by; ``values`` is the record as read, which the row policies
    are.
    """

    if not _operation_allowed(records, entity, "update", context):
        return ()
    if not records.security.row_allowed(
        entity.name,
        "update",
        values,
        context,
    ) or not records.row_allowed_by_repository(
        entity.name, "update", values.get(entity.primary_key.name), context
    ):
        return ()
    result: list[str] = []
    for name, field in entity.fields.items():
        if (
            not field_is_writable(field, "update")
            or not records.security.can_read_field(entity.name, name, context)
            or not records.security.can_write_field(entity.name, name, context)
        ):
            continue
        if _field_is_immutable(
            field, values if state is None else state, appearance
        ):
            continue
        result.append(name)
    return tuple(result)



_action_state = action_state
_field_is_immutable = field_is_immutable
_record_appearance = record_appearance

def _record_action_states(
    records: RecordsService,
    entity: NormalizedEntity,
    values: Mapping[str, Any],
    context: RequestContext,
) -> dict[str, dict[str, bool]]:
    """Return safe record-specific action hints without exposing expressions."""

    result: dict[str, dict[str, bool]] = {}
    for action_name, action in entity.actions.items():
        if (
            action.get("expose", {}).get("rest") is not True
            or not records.security.can_execute_action(action, context)
        ):
            continue
        state = _action_state(action, values)
        result[action_name] = {
            "visible": state.visible,
            "enabled": state.enabled,
        }
    return result


def _attachment_disposition(filename: str, *, fallback: str) -> str:
    """Name a download for both an ASCII-only client and a modern one."""

    plain = re.sub(
        r"[^A-Za-z0-9._-]+",
        "-",
        filename.encode("ascii", "ignore").decode("ascii"),
    ).strip("-.") or fallback
    return (
        f'attachment; filename="{plain}"; '
        f"filename*=UTF-8''{quote(filename, safe='')}"
    )


def _report_export_response(
    built: TypedReport,
    export_format: Literal["csv", "html", "pdf", "xlsx"],
) -> Response:
    """Render one already-authorized report with a safe attachment name."""

    document = built.document
    disposition = _attachment_disposition(
        f"{document.suggested_filename}.{export_format}",
        fallback=f"report.{export_format}",
    )
    if export_format == "csv":
        content = render_csv(document).encode("utf-8-sig")
        media_type = "text/csv; charset=utf-8"
    elif export_format == "xlsx":
        if not SPREADSHEET_AVAILABLE:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "report_format_unavailable",
                    "message": "XLSX export needs the 'spreadsheet' extra",
                },
            )
        content = render_xlsx(document, built.typed_values)
        media_type = (
            "application/vnd.openxmlformats-officedocument"
            ".spreadsheetml.sheet"
        )
    elif export_format == "html":
        content = render_html(document).encode("utf-8")
        media_type = "text/html; charset=utf-8"
    else:
        try:
            content = render_pdf(document)
        except PdfDependencyMissing as error:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "report_format_unavailable",
                    "message": str(error),
                },
            ) from error
        media_type = "application/pdf"
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": disposition},
    )


def _decode_draft(
    model: ApplicationModel,
    entity: NormalizedEntity,
    values: Mapping[str, Any],
) -> dict[str, Any]:
    unknown = set(values) - set(entity.fields)
    if unknown:
        raise ValueError(
            f"unknown draft field(s): {', '.join(sorted(unknown))}"
        )
    return {
        field_name: _decode_wire_value(model, entity.field(field_name), value)
        for field_name, value in values.items()
    }


def _wire_draft(
    model: ApplicationModel,
    entity: NormalizedEntity,
    values: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        field_name: _wire_value(model, entity.field(field_name), value)
        for field_name, value in values.items()
        if field_name in entity.fields and value is not PROTECTED
    }


def _wire_value(
    model: ApplicationModel,
    field: NormalizedField,
    value: Any,
) -> Any:
    if value is None:
        return None
    field_type = str(field.metadata["type"])
    if field_type == "collection":
        if field.target_entity is None:
            raise TypeError
        target = model.entity(field.target_entity)
        return [_wire_draft(model, target, item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _identity_annotation(
    model: ApplicationModel,
    field: NormalizedField,
) -> Any:
    field_type = str(field.metadata["type"])
    if field_type == "reference" and field.target_entity:
        return _identity_annotation(model, _primary_key(model.entity(field.target_entity)))
    return {"integer": int, "decimal": Decimal}.get(field_type, str)


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail={"code": "unauthorized", "message": "authentication required"},
        headers={"WWW-Authenticate": "Bearer"},
    )


def _browser_session_access(
    request: Request,
    browser_auth: BrowserAuthenticator | None,
    session_origin: str | None = None,
) -> Any:
    if browser_auth is None:
        raise _unauthorized()
    origin, session_id = split_session_cookie(
        request.cookies.get(browser_auth.session_cookie_name)
    )
    access = browser_auth.authenticate_session(session_id)
    if access is not None:
        return access
    # A cookie that names a different process, in a deployment that stamps
    # one, is not an expired session -- it is a request that reached the
    # wrong server. Saying so turns a misconfiguration that looks like a
    # random sign-out into one an operator can act on. Only reachable where
    # sessions are process-local, because that is the only case that stamps.
    if (
        session_origin is not None
        and origin is not None
        and origin != session_origin
    ):
        raise HTTPException(
            status_code=401,
            detail={
                "code": "session_from_another_server",
                "message": (
                    "this session was issued by another server process, which "
                    "keeps its sessions to itself"
                ),
            },
        )
    raise _unauthorized()


def _browser_login_error_redirect(
    browser_auth: OidcBrowserAuthenticator,
) -> RedirectResponse:
    response = RedirectResponse("/?tide_auth_error=login_failed", status_code=303)
    response.delete_cookie(
        browser_auth.transaction_cookie_name,
        path="/",
        secure=browser_auth.secure_cookie,
        httponly=True,
        samesite="lax",
    )
    return response


def _csrf_failed() -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={
            "code": "csrf_failed",
            "message": "browser request verification failed",
        },
    )


def _non_loopback_host() -> JSONResponse:
    """Refuse a request that asked for a name other than this machine's.

    A response rather than a raise: this runs in the middleware, before routing,
    so there is no handler to carry an `HTTPException` out of. 403 rather than
    404 because the resource exists and the caller is not allowed to reach it by
    that name, and the message says which name is wrong so a developer who has
    put a proxy in front of a development server is not left guessing.
    """

    return JSONResponse(
        status_code=403,
        content={
            "detail": {
                "code": "non_loopback_host",
                "message": (
                    "a development browser session serves only loopback host "
                    "names"
                ),
            }
        },
    )


def _local_user(user: LocalUserSummary) -> TideLocalUser:
    """Project one account for the wire. There is no hash to withhold."""

    return TideLocalUser(
        username=user.username,
        display_name=user.display_name,
        enabled=user.enabled,
        roles=tuple(sorted(user.roles)),
        created_at=user.created_at,
        password_changed_at=user.password_changed_at,
    )


def _administration_refused(error: AdministrationError) -> HTTPException:
    """Answer with what the caller can act on.

    A conflict is the store's current state refusing -- an account that is
    already there, the last way back in -- and is worth telling apart from a
    request that was simply wrong. The message never repeats a value that was
    refused, because one of them is a password.
    """

    if isinstance(error, AdministrationDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "forbidden", "message": str(error)},
        )
    if isinstance(error, UnknownLocalUser):
        return HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": str(error)},
        )
    if isinstance(error, AdministrationConflict):
        return HTTPException(
            status_code=409,
            detail={"code": "conflict", "message": str(error)},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "invalid_request", "message": str(error)},
    )


def _bad_request(message: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"code": "invalid_request", "message": message},
    )


def _precondition_required(message: str) -> HTTPException:
    return HTTPException(
        status_code=428,
        detail={"code": "precondition_required", "message": message},
    )


def _related_edge(
    model: ApplicationModel, related: TideRelatedSource | None
) -> tuple[str, str, Any] | None:
    """The wire edge as the service's tuple, the owner's identity typed.

    The identity is typed by the owner's own key, as a record URL's is: a
    malformed one is a bad request (``ValueError``/``TypeError``). An owner
    the model does not know is passed through untyped -- the service
    refuses the edge itself, with a message naming what was sent.
    """

    if related is None:
        return None
    try:
        owner = model.entity(related.entity)
    except (KeyError, ValueError):
        return (related.entity, related.field, related.identity)
    return (
        related.entity,
        related.field,
        _coerce_identity(model, owner.primary_key, related.identity),
    )


def _runtime_status(error: TideRuntimeError) -> int:
    if isinstance(error, AuthorizationError):
        return 403
    if isinstance(error, NotFoundError):
        return 404
    if isinstance(error, ConcurrencyError):
        return 412
    if isinstance(error, VersionPreconditionRequired):
        return 428
    if isinstance(error, ValidationFailed):
        return 422
    if isinstance(
        error,
        (ActionDisabled, DeleteRestricted, IdempotencyConflict, ImmutableFieldError),
    ):
        return 409
    if isinstance(error, InvalidQueryCursor):
        return 400
    return 400


def _documented_errors(*statuses: int) -> dict[int, dict[str, Any]]:
    descriptions = {
        400: "Invalid query, identity, or cursor",
        401: "Authentication required",
        403: "Operation not permitted",
        404: "Record not found",
        408: "Request body was not received within the configured timeout",
        409: "Mutation conflict or disabled action",
        412: "Observed version does not match",
        413: "Request body exceeds the configured limit",
        422: "Request validation failed",
        428: "Required mutation precondition is missing",
        502: "A store this server depends on did not answer",
        503: "Requested optional report format is unavailable",
    }
    return {
        status: {
            "model": TideApiError,
            "description": descriptions[status],
        }
        for status in statuses
    }


def _required_version(
    entity: NormalizedEntity,
    if_match: str | None,
) -> int | NullVersion | None:
    version_field = _version_field(entity)
    if version_field is None:
        return None
    if if_match is None:
        raise _precondition_required("If-Match header is required")
    text = if_match.strip()
    if text == '"null"':
        # The caller read a row whose declared token is NULL -- a value
        # TIDE did not write. It compares as IS NULL, and the first
        # successful write heals the row to version 1.
        return NULL_VERSION
    match = re.fullmatch(r'"(\d+)"', text)
    if match is None:
        raise _bad_request(
            'If-Match must be a strong integer ETag such as "3", or "null" '
            "for a row whose version was never written"
        )
    return int(match.group(1))


def _bind_expected_version(
    session: Any,
    expected: int | NullVersion | None,
) -> None:
    if expected is None:
        return
    asserted = None if isinstance(expected, NullVersion) else expected
    if session.expected_version != asserted:
        raise ConcurrencyError(asserted, session.expected_version)
    session.expected_version = asserted


def _set_etag(
    response: Response,
    entity: NormalizedEntity,
    values: Mapping[str, Any],
) -> None:
    version_field = _version_field(entity)
    if version_field is None:
        return
    value = values.get(version_field.name)
    if value is None:
        # A token that was never written still identifies a version: the
        # wire says "null", If-Match "null" matches it, and the first
        # successful write heals the row to 1.
        response.headers["ETag"] = '"null"'
    elif isinstance(value, int) and not isinstance(value, bool):
        response.headers["ETag"] = f'"{value}"'
    # Anything else -- a value withheld by a field policy -- emits no ETag
    # rather than crashing the read; without a readable token the caller
    # cannot edit optimistically anyway.


def _version_field(entity: NormalizedEntity) -> NormalizedField | None:
    return entity.version_field


def _operation_allowed(
    records: RecordsService,
    entity: NormalizedEntity,
    operation: str,
    context: RequestContext,
) -> bool:
    security_operation = "read" if operation == "get" else operation
    if not records.security.can_access_entity(entity, security_operation, context):
        return False
    return not (
        operation == "update"
        and not records.security.can_access_entity(entity, "read", context)
    )


def _nested_operation_allowed(
    records: RecordsService,
    exposures: Mapping[str, Any],
    target_name: str,
    operation: str,
    context: RequestContext,
) -> bool:
    target = records.model.entity(target_name)
    if not _operation_allowed(records, target, operation, context):
        return False
    for parent_name, exposure in exposures.items():
        if operation not in exposure.operations:
            continue
        parent = records.model.entity(parent_name)
        if not _operation_allowed(records, parent, operation, context):
            continue
        for field_name, field in parent.fields.items():
            if (
                field.metadata["type"] == "collection"
                and field.target_entity == target_name
                and operation in field.metadata.get("cascade", ())
                and records.security.can_write_field(
                    parent_name,
                    field_name,
                    context,
                )
            ):
                return True
    return False
