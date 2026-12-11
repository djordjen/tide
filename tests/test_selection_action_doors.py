"""The doors of an action offered over a selection: REST, the manifest, remote mode.

`POST {resource}/_actions/{name}` takes the selected rows -- each with the
version its caller saw, spelled as `If-Match` spells it -- and the declared
parameters once, and answers row by row in a 200, as `_mass-update` does.
An idempotent action still needs its `Idempotency-Key`: one for the
request, from which each row's own is derived. The browse manifest names
each such action where this principal may run it, with what a client needs
to call it and to ask first; the remote twin judges the request as the
service does and sends it as one call. MCP abstains: an agent calls the
one-record tool per row.
"""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from test_selection_actions import COURSE, _project
from tide import compile_project
from tide.api.server import DevelopmentTokenAuthenticator, build_fastapi_app
from tide.data import InMemoryRepository
from tide.runtime import Channel, Principal, RequestContext
from tide.runtime.errors import ActionSelectionError
from tide.services import ActionSelectionResult, ActionService, RecordsService
from tide.services.records import MassUpdateTarget

TOKEN = "selection-doors-token-0123456789abcdef"

BROWSE = "view: tp.Course.browse\nentity: tp.Course\nkind: browse\ncolumns: [title, status]\n"
EDIT = (
    "view: tp.Course.edit\n"
    "entity: tp.Course\n"
    "kind: form\n"
    "layout:\n"
    "- group: Course\n"
    "  rows:\n"
    "  - - title\n"
    "    - note\n"
)
# Rename travels over REST too, but one record at a time.
EXPOSED_COURSE = COURSE.replace(
    "    execute: hooks.rename\n",
    "    execute: hooks.rename\n    expose: {rest: true}\n",
)


def _model(tmp_path: Path) -> Any:
    project = _project(tmp_path, EXPOSED_COURSE)
    manifest = project / "tide.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + "views: {paths: [views]}\n",
        encoding="utf-8",
    )
    for relative, text in (
        ("views/course-browse.yaml", BROWSE),
        ("views/course-edit.yaml", EDIT),
    ):
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return compile_project(project)


def _app(tmp_path: Path, role: str = "operator") -> Any:
    model = _model(tmp_path)
    records = RecordsService(model, InMemoryRepository())
    actions = ActionService(model, records)

    def close(record: dict[str, Any], context: Any, payload: Any) -> None:
        record["status"] = "closed"
        record["note"] = payload.get("note")

    actions.register("hooks.close", close)
    actions.register("hooks.rename", lambda record, context, payload: None)
    operator = RequestContext(
        Principal("tests:operator", roles=frozenset({"operator"})),
        channel=Channel.REST,
    )
    for title in ("Radar", "Safety", "Risky"):
        records.commit(records.create("tp.Course", operator, {"title": title}), operator)
    return build_fastapi_app(
        model,
        records,
        DevelopmentTokenAuthenticator(
            TOKEN, Principal("api:test", roles=frozenset({role}))
        ),
        actions=actions,
    )


def _rest(app: Any, method: str, path: str, **kwargs: Any) -> httpx.Response:
    async def exercise() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            headers = {"Authorization": f"Bearer {TOKEN}", **kwargs.pop("headers", {})}
            return await client.request(method, path, headers=headers, **kwargs)

    return asyncio.run(exercise())


def _close(app: Any, targets: list[dict[str, Any]], **kwargs: Any) -> httpx.Response:
    headers = kwargs.pop("headers", {"Idempotency-Key": "request-1"})
    return _rest(
        app,
        "POST",
        "/api/v1/courses/_actions/close",
        json={"targets": targets, "parameters": kwargs.pop("parameters", {})},
        headers=headers,
        **kwargs,
    )


# --- REST ---------------------------------------------------------------------


def test_rest_runs_the_action_on_each_row_and_answers_row_by_row(tmp_path: Path) -> None:
    app = _app(tmp_path)

    response = _close(
        app,
        [{"identity": 2, "version": 1}, {"identity": 1, "version": 1}],
        parameters={"note": "Season over"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert [(o["identity"], o["status"], o["version"]) for o in body["outcomes"]] == [
        (2, "executed", 2),
        (1, "executed", 2),
    ]
    assert (body["executed"], body["refused"]) == (2, 0)
    stored = _rest(app, "GET", "/api/v1/courses/1").json()
    assert (stored["status"], stored["note"]) == ("closed", "Season over")


def test_rest_answers_each_row_for_itself(tmp_path: Path) -> None:
    app = _app(tmp_path)

    body = _close(
        app,
        [
            {"identity": "not-a-number", "version": 1},
            {"identity": 1, "version": 9},
            {"identity": 2},
            {"identity": 3, "version": 1},
        ],
    ).json()

    assert [(o["identity"], o["status"], o["code"]) for o in body["outcomes"]] == [
        ("not-a-number", "refused", "invalid_identity"),
        (1, "refused", "stale_version"),
        (2, "refused", "version_precondition_required"),
        (3, "refused", "validation_failed"),
    ]
    (warning,) = body["outcomes"][3]["issues"]
    assert (warning["rule"], warning["severity"]) == ("risky_title", "warning")


def test_rest_acknowledges_warnings_by_rule_id(tmp_path: Path) -> None:
    app = _app(tmp_path)

    body = _close(
        app,
        [{"identity": 3, "version": 1}],
        params={"acknowledge_warnings": "risky_title"},
    ).json()

    (outcome,) = body["outcomes"]
    assert outcome["status"] == "executed"
    assert [notice["rule"] for notice in outcome["notices"]] == ["risky_title"]


def test_rest_needs_the_key_an_idempotent_action_always_needs(tmp_path: Path) -> None:
    app = _app(tmp_path)

    response = _close(app, [{"identity": 1, "version": 1}], headers={})

    assert response.status_code == 428


@pytest.mark.parametrize(
    ("path", "body", "status"),
    [
        ("/api/v1/courses/_actions/close", {"targets": []}, 422),
        (
            "/api/v1/courses/_actions/close",
            {"targets": [{"identity": 1, "version": 1}], "parameters": {"seats": "x"}},
            422,
        ),
        (
            "/api/v1/courses/_actions/rename",
            {"targets": [{"identity": 1, "version": 1}]},
            404,
        ),
    ],
    ids=["no-rows", "bad-parameter", "single-record-action"],
)
def test_rest_refuses_what_the_declaration_refuses(
    tmp_path: Path, path: str, body: dict[str, Any], status: int
) -> None:
    app = _app(tmp_path)

    response = _rest(app, "POST", path, json=body, headers={"Idempotency-Key": "k"})

    assert response.status_code == status, response.text
    assert _rest(app, "GET", "/api/v1/courses/1").json()["status"] == "open"


def test_rest_refuses_a_person_who_may_not_run_it(tmp_path: Path) -> None:
    app = _app(tmp_path, role="clerk")

    response = _close(app, [{"identity": 1, "version": 1}])

    assert response.status_code == 403


# --- the manifest -------------------------------------------------------------


def _presentation(app: Any) -> dict[str, Any]:
    response = _rest(app, "GET", "/api/v1/_tide/presentation")
    assert response.status_code == 200
    found: dict[str, Any] = {}

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if "view" in node and ("resource_path" in node or "sections" in node):
                found[str(node["view"])] = node
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(response.json())
    return found


def test_the_browse_names_each_selection_action_this_person_may_run(
    tmp_path: Path,
) -> None:
    views = _presentation(_app(tmp_path))

    (close,) = views["tp.Course.browse"]["selection_actions"]
    assert close == {
        "name": "close",
        "label": "Close",
        "path": "/api/v1/courses/_actions/close",
        "idempotent": True,
        "confirm": "Close the selected courses?",
        "parameters": [
            {"name": "note", "label": "Note", "type": "string", "required": False},
            {"name": "seats", "label": "Seats", "type": "integer", "required": False},
        ],
        "version_field": "version",
        "limit": 1_000,
    }
    clerk = _presentation(_app(tmp_path, role="clerk"))
    assert clerk["tp.Course.browse"]["selection_actions"] == []


def test_the_form_asks_the_actions_question_too(tmp_path: Path) -> None:
    views = _presentation(_app(tmp_path))

    actions = {a["name"]: a for a in views["tp.Course.edit"]["actions"]}
    assert actions["close"]["confirm"] == "Close the selected courses?"
    assert actions["rename"]["confirm"] is None


# --- remote mode --------------------------------------------------------------


def _remote(tmp_path: Path) -> tuple[Any, httpx.Client, list[dict[str, Any]]]:
    app = _app(tmp_path)
    sent: list[dict[str, Any]] = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        if "/_actions/" in request.url.path:
            sent.append(
                {
                    "body": json.loads(request.content.decode("utf-8")),
                    "key": request.headers.get("Idempotency-Key"),
                    "acknowledged": request.url.params.get_list("acknowledge_warnings"),
                }
            )

        async def send() -> httpx.Response:
            async with httpx.AsyncClient(
                base_url="http://127.0.0.1", transport=httpx.ASGITransport(app=app)
            ) as forwarded:
                response = await forwarded.request(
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

        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(asyncio.run, send()).result()

    transport = httpx.Client(base_url="http://127.0.0.1", transport=httpx.MockTransport(dispatch))
    return _model(tmp_path / "client"), transport, sent


def test_remote_mode_sends_one_call_and_answers_with_the_services_outcomes(
    tmp_path: Path,
) -> None:
    from tide.api.client import TideApiClient
    from tide.api.remote import RemoteActionService

    model, transport, sent = _remote(tmp_path)
    with transport:
        client = TideApiClient(model, "http://127.0.0.1", TOKEN, http_client=transport)
        session = client.connect()
        context = RequestContext(
            Principal(session.principal, roles=frozenset(session.roles)),
            channel=Channel.TUI,
        )
        remote = RemoteActionService(client)

        result = remote.execute_selection(
            "tp.Course",
            "close",
            [MassUpdateTarget(1, 1), MassUpdateTarget(3, 1)],
            {"note": "Done"},
            context,
            idempotency_key="tui:request",
            acknowledged_warnings=frozenset({"risky_title"}),
        )

        assert isinstance(result, ActionSelectionResult)
        assert [(o.identity, o.status, o.version) for o in result.outcomes] == [
            (1, "executed", 2),
            (3, "executed", 2),
        ]
        assert [issue.rule for issue in result.outcomes[1].notices] == ["risky_title"]
        (call,) = sent
        assert call["body"] == {
            "targets": [{"identity": 1, "version": 1}, {"identity": 3, "version": 1}],
            "parameters": {"note": "Done"},
        }
        assert call["key"] == "tui:request"
        assert call["acknowledged"] == ["risky_title"]

        # The twin judges the request as the service does: nothing travels.
        with pytest.raises(ActionSelectionError):
            remote.execute_selection(
                "tp.Course", "rename", [MassUpdateTarget(1, 2)], {}, context
            )
        assert len(sent) == 1


# --- the terminal -------------------------------------------------------------


def _tui(tmp_path: Path) -> Any:
    from tide.tui import TideApp

    model = _model(tmp_path)
    records = RecordsService(model, InMemoryRepository())
    actions = ActionService(model, records)

    def close(record: dict[str, Any], context: Any, payload: Any) -> None:
        record["status"] = "closed"
        record["note"] = payload.get("note")

    actions.register("hooks.close", close)
    actions.register("hooks.rename", lambda record, context, payload: None)
    context = RequestContext(
        Principal("tui:test", roles=frozenset({"operator"})),
        channel=Channel.TUI,
        correlation_id="selection-tui",
    )
    for title in ("Radar", "Safety", "Risky"):
        records.commit(records.create("tp.Course", context, {"title": title}), context)
    actions.execute("tp.Course", "close", 2, {}, context, expected_version=1)
    return TideApp(
        model, records, context, actions=actions, view_name="tp.Course.browse"
    )


def _rows_loaded(app: Any, count: int) -> bool:
    from textual.widgets import DataTable

    tables = app.screen.query("#records")
    return bool(tables) and tables.first(DataTable).row_count >= count


def test_the_terminal_runs_the_action_on_the_marked_rows_and_reports_each(
    tmp_path: Path,
) -> None:
    from textual.widgets import Button, Static

    from textual_support import press_button, wait_until
    from tide.tui.mass_update import MassUpdateReportScreen
    from tide.tui.parameters import ParametersScreen

    app = _tui(tmp_path)

    async def exercise() -> None:
        async with app.run_test(size=(140, 40)) as pilot:
            await wait_until(pilot, lambda: _rows_loaded(app, 3), description="the rows")
            button = app.screen.query_one("#selection-action", Button)
            assert button.display and button.disabled
            await pilot.press("space")  # Radar
            await pilot.press("down")
            await pilot.press("space")  # Safety, already closed
            assert str(button.label) == "Close (2)"
            await press_button(pilot, "#selection-action")
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, ParametersScreen),
                description="the question",
            )
            question = str(app.screen.query_one("#parameters-question", Static).render())
            assert "Close the selected courses?" in question
            assert "2 marked records" in question
            # Optional-only: nothing to collect, only the question.
            assert not app.screen.query("Input")
            await press_button(pilot, "#confirm-parameters")
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, MassUpdateReportScreen),
                description="the report naming the refused row",
            )
            report = app.screen
            title = str(report.query_one("#mass-report-title", Static).render())
            assert title == "Close ran on 1 of 2 records"
            refusals = " ".join(
                str(line.render()) for line in report.query(".mass-update-refusal")
            )
            assert "Safety" in refusals and "disabled" in refusals
            await press_button(pilot, "#close-mass-report")

    asyncio.run(exercise())
    context = app.context
    assert app.records.get("tp.Course", 1, context)["status"] == "closed"
    assert app.records.get("tp.Course", 3, context)["status"] == "open"


def test_the_terminal_form_asks_the_question_before_it_runs(tmp_path: Path) -> None:
    from textual.widgets import Static

    from textual_support import press_button, wait_until
    from tide.tui.form import RecordEditScreen
    from tide.tui.parameters import ParametersScreen

    app = _tui(tmp_path)

    async def exercise() -> None:
        async with app.run_test(size=(140, 40)) as pilot:
            await wait_until(pilot, lambda: _rows_loaded(app, 3), description="the rows")
            app.open_record(1)
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, RecordEditScreen),
                description="the record form",
            )
            await press_button(pilot, "#record-action-close")
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, ParametersScreen),
                description="the question",
            )
            question = str(app.screen.query_one("#parameters-question", Static).render())
            assert question == "Close the selected courses?"
            # Cancelling the question runs nothing.
            await press_button(pilot, "#cancel-parameters")
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, RecordEditScreen),
                description="the form again",
            )
            assert app.records.get("tp.Course", 1, app.context)["status"] == "open"
            await press_button(pilot, "#record-action-close")
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, ParametersScreen),
                description="the question again",
            )
            await press_button(pilot, "#confirm-parameters")
            await wait_until(
                pilot,
                lambda: not isinstance(app.screen, (ParametersScreen, RecordEditScreen)),
                description="the action run and the form closed",
            )

    asyncio.run(exercise())
    assert app.records.get("tp.Course", 1, app.context)["status"] == "closed"


def test_a_narrow_terminal_keeps_the_action_on_its_key(tmp_path: Path) -> None:
    from textual.widgets import Button

    from textual_support import wait_until
    from tide.tui.parameters import ParametersScreen

    app = _tui(tmp_path)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: _rows_loaded(app, 3), description="the rows")
            # No room beside Quit at 80 columns: the button steps aside ...
            assert not app.screen.query_one("#selection-action", Button).display
            await pilot.press("space")
            # ... and the action is the `a` key alone.
            await pilot.press("a")
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, ParametersScreen),
                description="the question",
            )

    asyncio.run(exercise())
