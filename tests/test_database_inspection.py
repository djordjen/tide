"""`tide db inspect` proposes legacy metadata from a schema it does not own."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.dialects import mssql

from tide import compile_project
from tide.cli import main
from tide.compiler.normalized import ApplicationModel, collection_is_associated
from tide.data import SQLAlchemyRepository, inspect_schema, render_project
from tide.data import inspection
from tide.data.inspection import (
    InspectionProposal,
    synthesize_collections,
)
from tide.runtime import Channel, Principal, RequestContext
from tide.data import QuerySpec
from tide.services import RecordsService
from tide.presentation import field_label, form_layout_sections

LEGACY_DDL = (
    "CREATE TABLE EMPLOYEE_MASTER ("
    "EMPLOYEE_NO INTEGER PRIMARY KEY, "
    "DISPLAY_NAME VARCHAR(120) NOT NULL, "
    "HIRED_ON DATE)",
    "CREATE TABLE CUSTOMER_MASTER ("
    "CUSTOMER_NO INTEGER PRIMARY KEY, "
    "DISPLAY_NAME VARCHAR(120) NOT NULL, "
    "CREDIT_LIMIT NUMERIC(12,2), "
    "IS_ACTIVE BOOLEAN NOT NULL, "
    # A plain integer that stands for something: the shape an enumeration
    # takes in a legacy schema, and indistinguishable from a quantity here.
    "STANDING_CODE INTEGER, "
    "OWNER_EMPLOYEE_NO INTEGER, "
    "FOREIGN KEY (OWNER_EMPLOYEE_NO) REFERENCES EMPLOYEE_MASTER(EMPLOYEE_NO))",
    # Neither of these can be proposed under schema v0.1.
    "CREATE TABLE ORDER_LINE ("
    "ORDER_NO INTEGER NOT NULL, LINE_NO INTEGER NOT NULL, QTY INTEGER, "
    "PRIMARY KEY (ORDER_NO, LINE_NO))",
    "CREATE TABLE NOTE_LOG (BODY TEXT)",
)

TANGLED_DDL = (
    # No field type carries a binary key, so this table cannot be proposed --
    # and the table below points a foreign key straight at it.
    "CREATE TABLE ATTACHMENT_STORE (STORE_KEY BLOB PRIMARY KEY, LABEL VARCHAR(40))",
    "CREATE TABLE CUSTOMER_ATTACHMENT ("
    "ATTACHMENT_NO INTEGER PRIMARY KEY, "
    "CAPTION VARCHAR(80) NOT NULL, "
    "STORE_KEY BLOB, "
    "FOREIGN KEY (STORE_KEY) REFERENCES ATTACHMENT_STORE(STORE_KEY))",
)

# The shape XPO and most .NET ORMs leave behind. A screaming-snake schema
# already carries its word boundaries in the name; this one carries them in
# the capitals, which is the case that has to survive reflection.
PASCAL_DDL = (
    "CREATE TABLE Manufacturer (OID INTEGER PRIMARY KEY, Name VARCHAR(60) NOT NULL)",
    "CREATE TABLE Equipment ("
    "OID INTEGER PRIMARY KEY, "
    "SerialNo VARCHAR(40) NOT NULL, "
    "ReplacedBy INTEGER, "
    "UniqueID VARCHAR(36), "
    "GCRecord INTEGER, "
    "Manufacturer INTEGER REFERENCES Manufacturer(OID))",
    # A multi-word entity, so the file it is written to and the permissions it
    # is granted can be told apart from the flattened forms of both.
    "CREATE TABLE EquipmentInstance ("
    "OID INTEGER PRIMARY KEY, "
    "AssetTag VARCHAR(30) NOT NULL, "
    "Equipment INTEGER REFERENCES Equipment(OID))",
)


def _database(tmp_path: Path, name: str, statements: tuple[str, ...]) -> str:
    url = f"sqlite+pysqlite:///{tmp_path / name}"
    engine = create_engine(url)
    with engine.begin() as connection:
        for statement in statements:
            connection.exec_driver_sql(statement)
    engine.dispose()
    return url


@pytest.fixture
def legacy_url(tmp_path: Path) -> str:
    return _database(tmp_path, "legacy.db", LEGACY_DDL)


@pytest.fixture
def tangled_url(tmp_path: Path) -> str:
    return _database(tmp_path, "tangled.db", TANGLED_DDL)


@pytest.fixture
def pascal_url(tmp_path: Path) -> str:
    return _database(tmp_path, "pascal.db", PASCAL_DDL)


@pytest.fixture
def paired_url(tmp_path: Path) -> str:
    """Two keys from one table into another, plus one into its own table."""

    return _database(
        tmp_path,
        "paired.db",
        (
            "CREATE TABLE DEPOT ("
            "DEPOT_NO INTEGER PRIMARY KEY, "
            "NAME VARCHAR(40) NOT NULL, "
            "PARENT_DEPOT_NO INTEGER REFERENCES DEPOT(DEPOT_NO))",
            "CREATE TABLE ROUTE_LEG ("
            "LEG_NO INTEGER PRIMARY KEY, "
            "ORIGIN_NO INTEGER REFERENCES DEPOT(DEPOT_NO), "
            "DESTINATION_NO INTEGER REFERENCES DEPOT(DEPOT_NO))",
        ),
    )


def _compiled(
    proposal: InspectionProposal,
    tmp_path: Path,
    name: str = "proposed",
    *,
    runnable: bool = False,
) -> ApplicationModel:
    """Write a proposal out and compile it, the way a reader would."""

    project = tmp_path / name
    documents = render_project(
        proposal, application="Legacy CRM", runnable=runnable
    )
    for path, text in documents.items():
        target = project / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return compile_project(project)


def test_the_proposal_maps_the_database_it_was_read_from(
    legacy_url: str, tmp_path: Path
) -> None:
    """The whole point: inspect, compile, and validate against the same schema.

    A proposal that compiles but does not match the database it came from would
    be worse than no proposal, because it looks finished.
    """

    model = _compiled(inspect_schema(legacy_url), tmp_path)
    assert str(model.database["mode"]) == "legacy"

    repository = SQLAlchemyRepository(model, legacy_url)
    repository.validate_schema()
    repository.dispose()


def test_a_key_shape_v0_1_cannot_map_is_reported_not_guessed(
    legacy_url: str,
) -> None:
    proposal = inspect_schema(legacy_url)

    assert sorted(entity.table for entity in proposal.entities) == [
        "CUSTOMER_MASTER",
        "EMPLOYEE_MASTER",
    ]
    reasons = {skipped.name: skipped.reason for skipped in proposal.skipped}
    assert "composite primary key" in reasons["ORDER_LINE"]
    assert "no primary key" in reasons["NOTE_LOG"]


def test_a_foreign_key_becomes_a_reference_to_the_entity_it_points_at(
    legacy_url: str,
) -> None:
    customer = next(
        entity
        for entity in inspect_schema(legacy_url).entities
        if entity.table == "CUSTOMER_MASTER"
    )
    declarations = dict(customer.fields)

    assert "type: reference" in declarations["owner_employee_no"]
    assert "target: legacy.EmployeeMaster" in declarations["owner_employee_no"]
    assert "storage: OWNER_EMPLOYEE_NO" in declarations["owner_employee_no"]
    assert declarations["customer_no"].startswith("{type: integer, primary_key: true")
    assert customer.display == "display_name"


def test_a_pascal_case_column_becomes_a_snake_case_field(pascal_url: str) -> None:
    """`SerialNo` is one word to the database and two to everyone reading it.

    The field name is TIDE's to choose and `column:` is what binds it to the
    table, so the name can follow the convention the rest of the framework
    uses. Every surface then spends it: it is the REST payload key, the MCP
    argument name, and the string a label is derived from.
    """

    equipment = next(
        entity
        for entity in inspect_schema(pascal_url).entities
        if entity.table == "Equipment"
    )
    declarations = dict(equipment.fields)

    assert list(declarations) == [
        "oid",
        "serial_no",
        "replaced_by",
        "unique_id",
        "gc_record",
        "manufacturer",
    ]
    assert "column: SerialNo" in declarations["serial_no"]
    assert "storage: Manufacturer" in declarations["manufacturer"]
    assert equipment.display == "serial_no"


def test_the_label_a_form_shows_is_derived_from_the_field_name(
    pascal_url: str, tmp_path: Path
) -> None:
    """Which is the reason the name is worth splitting: nothing else carries it.

    `inspect` emits no `label:` -- every surface derives one with `humanize` --
    so a name flattened to `serialno` reads `Serialno` on all four of them and
    no downstream layer can recover the boundary that was dropped here.
    """

    model = _compiled(inspect_schema(pascal_url), tmp_path, name="pascal")
    equipment = model.entity("legacy.Equipment")

    assert [
        field_label(equipment.field(name))
        for name in ("serial_no", "replaced_by", "manufacturer")
    ] == ["Serial No", "Replaced By", "Manufacturer"]


def test_renaming_a_field_leaves_it_bound_to_the_column_it_came_from(
    pascal_url: str, tmp_path: Path
) -> None:
    """The rename is TIDE-side only, and the schema check is what proves it."""

    model = _compiled(inspect_schema(pascal_url), tmp_path, name="pascal-bound")

    repository = SQLAlchemyRepository(model, pascal_url)
    repository.validate_schema()
    repository.dispose()


def test_a_generated_project_holds_one_naming_convention(pascal_url: str) -> None:
    """File names and permission subjects read the way the fields beside do.

    All three come from the same entity, so the risk is not that they disagree
    with each other but that they disagree with everything around them --
    `models/equipmentinstance.yaml` sitting next to an `equipment_instance`
    collection field, in one generated project.
    """

    documents = render_project(
        inspect_schema(pascal_url), application="XPO Legacy", runnable=True
    )

    assert "models/equipment_instance.yaml" in documents
    assert "views/equipment_instance-browse.yaml" in documents
    assert (
        "list: legacy.equipment_instance.list"
        in documents["models/equipment_instance.yaml"]
    )


def test_the_heading_over_a_generated_form_reads_the_way_the_entity_does(
    pascal_url: str, tmp_path: Path
) -> None:
    """The one string on the form that is not derived from a name.

    Every field below it is labelled by `humanize`, so a group left as the slug
    put `EquipmentInstance` at the top of a column of split labels. It is also
    the only string here no terminal shows -- a single group renders no heading
    in Textual -- so the surface that has to be asked is the Web UI.

    Written as a literal rather than left out: a reader is meant to edit these
    files, and a heading that is only implied cannot be edited.
    """

    model = _compiled(
        inspect_schema(pascal_url), tmp_path, name="pascal-heading", runnable=True
    )
    view = model.views["legacy.EquipmentInstance.edit"]
    entity = model.entity(view.entity)
    sections = form_layout_sections(view, entity)

    assert [
        section.label for section in sections if section.kind == "group"
    ] == ["Equipment Instance"]

    # And the same string the navigation entry, the browser tab and the lookup
    # dialog title already use, rather than a second derivation beside them:
    # both spend `humanize` on the entity's own name.
    assert entity.label == "Equipment Instance"


def test_a_selected_table_never_references_one_the_selection_left_out(
    legacy_url: str, tmp_path: Path
) -> None:
    """Narrowing the reflection must still produce something that compiles.

    CUSTOMER_MASTER holds a foreign key into EMPLOYEE_MASTER. Proposing the
    first without the second cannot emit a reference to an entity that is not
    there; the column itself still exists in the database, so it is mapped as
    the plain column it physically is.
    """

    proposal = inspect_schema(legacy_url, tables=("CUSTOMER_MASTER",))
    model = _compiled(proposal, tmp_path)

    assert list(model.entities) == ["legacy.CustomerMaster"]
    field = model.entity("legacy.CustomerMaster").field("owner_employee_no")
    assert field.metadata["type"] == "integer"
    assert field.metadata["column"] == "OWNER_EMPLOYEE_NO"

    demoted = {item.name: item for item in proposal.demoted}
    assert demoted["CUSTOMER_MASTER.OWNER_EMPLOYEE_NO"].target == "EMPLOYEE_MASTER"
    assert proposal.deselected == ("EMPLOYEE_MASTER", "NOTE_LOG", "ORDER_LINE")


def test_a_reference_to_a_table_that_cannot_be_mapped_is_demoted_too(
    tangled_url: str, tmp_path: Path
) -> None:
    """The same hole opens without any selection at all.

    ATTACHMENT_STORE is keyed by a column no field type carries, so it is not
    proposed -- and the foreign key pointing at it must not become a reference
    to an entity the proposal never contained.
    """

    proposal = inspect_schema(tangled_url)
    model = _compiled(proposal, tmp_path, name="tangled")

    assert list(model.entities) == ["legacy.CustomerAttachment"]
    assert proposal.deselected == ()
    assert (
        proposal.demoted[0].name == "CUSTOMER_ATTACHMENT.STORE_KEY"
    ), proposal.demoted
    assert "ATTACHMENT_STORE" in proposal.demoted[0].reason
    # A binary column has no field type either, so demotion drops it rather
    # than inventing one -- and says so instead of leaving a silent gap.
    assert "store_key" not in dict(proposal.entities[0].fields)


def test_a_table_pattern_selects_every_table_it_matches(legacy_url: str) -> None:
    proposal = inspect_schema(legacy_url, tables=("*_master",))

    assert sorted(entity.table for entity in proposal.entities) == [
        "CUSTOMER_MASTER",
        "EMPLOYEE_MASTER",
    ]
    assert proposal.deselected == ("NOTE_LOG", "ORDER_LINE")
    assert proposal.demoted == ()


def test_an_excluded_pattern_is_left_out_of_the_proposal(legacy_url: str) -> None:
    proposal = inspect_schema(legacy_url, exclude=("*_LOG", "ORDER_*"))

    assert sorted(entity.table for entity in proposal.entities) == [
        "CUSTOMER_MASTER",
        "EMPLOYEE_MASTER",
    ]
    assert proposal.deselected == ("NOTE_LOG", "ORDER_LINE")
    # Excluding what could never be proposed anyway removes the noise about it.
    assert proposal.skipped == ()


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        # A shouted single word reads better folded ...
        ("CUSTOMER_MASTER", "legacy.CustomerMaster"),
        ("NOTE_LOG", "legacy.NoteLog"),
        # ... but a name that already carries its own capitals is a name.
        ("EquipmentInstance", "legacy.EquipmentInstance"),
        ("Equipment", "legacy.Equipment"),
        ("equipment_instance", "legacy.EquipmentInstance"),
    ],
)
def test_an_entity_name_keeps_the_capitals_the_table_name_already_had(
    table: str, expected: str
) -> None:
    assert inspection._entity_name(table, None, "legacy") == expected


def test_a_runnable_proposal_is_one_the_tui_can_actually_open(
    legacy_url: str, tmp_path: Path
) -> None:
    """Compiling is not running: without these, every surface shows nothing.

    An entity exposed to no channel with no permissions, in an application
    with no views and no roles, is a valid model that no renderer can open.
    """

    proposal = inspect_schema(legacy_url)
    model = _compiled(proposal, tmp_path, name="runnable", runnable=True)

    assert sorted(model.views) == [
        "legacy.CustomerMaster.browse",
        "legacy.CustomerMaster.edit",
        "legacy.CustomerMaster.lookup",
        "legacy.EmployeeMaster.browse",
        # No inline editor for the collection turned around from
        # CUSTOMER_MASTER's foreign key: its section shows the customers'
        # own browse.
        "legacy.EmployeeMaster.edit",
        "legacy.EmployeeMaster.lookup",
    ]
    assert sorted(model.roles) == ["operator"]

    customer = model.entity("legacy.CustomerMaster")
    assert customer.metadata["expose"]["tui"] is True
    assert customer.metadata["permissions"]["list"] == "legacy.customer_master.list"

    # A reference with no lookup view cannot be picked: the form reports
    # "No lookup view is configured" and the field is dead. Naming the view is
    # only half of it -- the editor defaults to a select over the first 500
    # target rows, which cannot hold a legacy table. (A stored key outside
    # that window kept the whole screen from opening until the select learned
    # to keep the stored row offerable; the window itself still makes lookup
    # the only usable editor here.)
    edit = model.views["legacy.CustomerMaster.edit"]
    configured = edit.data["fields"]["owner_employee_no"]
    assert configured["editor"] == "lookup"
    assert configured["lookup_view"] == "legacy.EmployeeMaster.lookup"
    assert configured["lookup_view"] in model.views


def test_a_runnable_proposal_is_served_by_the_rest_api_the_web_ui_reads(
    legacy_url: str, tmp_path: Path
) -> None:
    """The Web UI is a REST client, so `expose: {tui: true}` renders nothing.

    Asserted against the generated description rather than the `expose`
    metadata, because the property that matters is whether the routes are
    there: a server with the entity metadata and no entity routes answers 404
    to every request the browser makes, and looks like an empty application.
    """

    from tide.api.openapi import generate_openapi

    model = _compiled(inspect_schema(legacy_url), tmp_path, "served", runnable=True)
    paths = set(generate_openapi(model)["paths"])

    assert "/api/v1/legacy/customer-master" in paths, sorted(paths)
    assert "/api/v1/legacy/customer-master/{customer_no}" in paths, sorted(paths)
    assert "/api/v1/legacy/employee-master" in paths, sorted(paths)

    exposure = model.entity("legacy.CustomerMaster").metadata["expose"]
    assert exposure["mcp"]["tools"] == ("search", "create", "update", "delete")


def test_a_reference_becomes_a_collection_on_the_entity_it_points_at(
    legacy_url: str, tmp_path: Path
) -> None:
    """One foreign key is two halves of a relationship, not one.

    Reflection can only see the half that holds the column, so proposing that
    alone gives every child a picker and every parent nothing -- no way to see
    what points at a record from the record itself.
    """

    model = _compiled(inspect_schema(legacy_url), tmp_path, "linked", runnable=True)

    collection = model.entity("legacy.EmployeeMaster").field("customer_master")
    assert collection.metadata["type"] == "collection"
    assert collection.metadata["target"] == "legacy.CustomerMaster"
    assert collection.metadata["inverse"] == "owner_employee_no"

    # Not part of the employee: reflection cannot tell what a record owns,
    # so the collection is associated -- a list of customers, shown
    # through their own browse. No row editor, no actions: a customer is
    # edited as a customer.
    assert collection_is_associated(collection)
    assert not [name for name in model.views if name.endswith(".inline")]
    layout = model.views["legacy.EmployeeMaster.edit"].data["layout"]
    section = next(item for item in layout if "collection" in item)
    assert dict(section) == {
        "collection": "customer_master",
        "view": "legacy.CustomerMaster.browse",
    }

    # A browse view lists columns, and a collection is not one.
    browse = model.views["legacy.EmployeeMaster.browse"].data["columns"]
    assert "customer_master" not in browse


def test_two_keys_from_one_table_become_two_differently_named_collections(
    paired_url: str, tmp_path: Path
) -> None:
    """Naming a collection after the child alone collides the moment it repeats.

    ROUTE_LEG points at DEPOT twice and DEPOT points at itself, so the owner
    would otherwise be given two fields called `route_leg`.
    """

    model = _compiled(inspect_schema(paired_url), tmp_path, "paired", runnable=True)
    depot = model.entity("legacy.Depot")

    collections = {
        name: field.metadata["inverse"]
        for name, field in depot.fields.items()
        if field.metadata["type"] == "collection"
    }
    # DEPOT.PARENT_DEPOT_NO points at DEPOT. A list is read a page at a
    # time through its own query and never loaded into the record, so a
    # collection of its own entity is proposed like any other.
    assert collections == {
        "route_leg_origin_no": "origin_no",
        "route_leg_destination_no": "destination_no",
        "depot": "parent_depot_no",
    }
    sections = {
        item["collection"]: item["view"]
        for item in model.views["legacy.Depot.edit"].data["layout"]
        if "collection" in item
    }
    assert sections == {
        "route_leg_origin_no": "legacy.RouteLeg.browse",
        "route_leg_destination_no": "legacy.RouteLeg.browse",
        "depot": "legacy.Depot.browse",
    }


@pytest.mark.parametrize("shape", ["chain", "cycle"])
def test_every_reference_is_turned_around_and_every_list_still_opens(
    tmp_path: Path, shape: str
) -> None:
    """A chain of any length and a cycle are proposed, and nothing breaks.

    These used to be declined: collections were loaded with every row, so
    a chain longer than the load plan followed raised
    `RelationshipExpansionLimit` and emptied the browse at its head, and a
    cycle recursed. An associated collection is now read through its own
    query and never loaded with the record, so the property worth pinning
    is the one the decline protected -- every browse still answers.
    """

    if shape == "cycle":
        statements = (
            "CREATE TABLE T0 (ID INTEGER PRIMARY KEY, "
            "PARTNER_ID INTEGER REFERENCES T1(ID))",
            "CREATE TABLE T1 (ID INTEGER PRIMARY KEY, "
            "PARTNER_ID INTEGER REFERENCES T0(ID))",
            "INSERT INTO T0 (ID, PARTNER_ID) VALUES (1, 1)",
            "INSERT INTO T1 (ID, PARTNER_ID) VALUES (1, 1)",
        )
        url = _database(tmp_path, "cycle.db", statements)
        expected_hops = 2
    else:
        depth = 6
        chain = ["CREATE TABLE T0 (ID INTEGER PRIMARY KEY, NAME VARCHAR(20))"]
        chain += [
            f"CREATE TABLE T{index} (ID INTEGER PRIMARY KEY, "
            f"PARENT_ID INTEGER REFERENCES T{index - 1}(ID))"
            for index in range(1, depth + 1)
        ]
        chain += ["INSERT INTO T0 (ID, NAME) VALUES (1, 'head')"]
        chain += [
            f"INSERT INTO T{index} (ID, PARENT_ID) VALUES (1, 1)"
            for index in range(1, depth + 1)
        ]
        url = _database(tmp_path, "chain.db", tuple(chain))
        expected_hops = depth

    proposal = inspect_schema(url)
    collections = synthesize_collections(proposal.entities)
    assert sum(len(items) for items in collections.values()) == expected_hops

    model = _compiled(proposal, tmp_path, shape, runnable=True)
    repository = SQLAlchemyRepository(model, url)
    records = RecordsService(model, repository)
    context = RequestContext(
        principal=Principal("local:probe", roles=frozenset({"operator"})),
        channel=Channel.TUI,
    )
    for entity in proposal.entities:
        page = records.query_page(entity.name, QuerySpec(limit=10), context)
        assert len(page.records) == 1, entity.name
        assert records.get(entity.name, 1, context)["id"] == 1
    repository.dispose()


def test_a_runnable_proposal_opens_in_the_tui_over_real_rows(
    legacy_url: str, tmp_path: Path
) -> None:
    """The property `--runnable` promises, asserted where it can be observed.

    `TideApp` raises `application does not define a browse view` on a model
    that merely compiles, so constructing it is the check that matters.
    """

    import asyncio

    from sqlalchemy import create_engine
    from textual.widgets import DataTable

    from tide.data import SQLAlchemyRepository
    from tide.runtime import Channel, Principal, RequestContext
    from tide.services import RecordsService
    from tide.tui import TideApp

    engine = create_engine(legacy_url)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO CUSTOMER_MASTER "
            "(CUSTOMER_NO, DISPLAY_NAME, CREDIT_LIMIT, IS_ACTIVE) "
            "VALUES (1001, 'Northwind', 250.00, 1)"
        )
    engine.dispose()

    model = _compiled(inspect_schema(legacy_url), tmp_path, "opened", runnable=True)
    repository = SQLAlchemyRepository(model, legacy_url)
    repository.validate_schema()
    application = TideApp(
        model,
        RecordsService(model, repository),
        RequestContext(
            principal=Principal("local:probe", roles=frozenset({"operator"})),
            channel=Channel.TUI,
        ),
    )

    async def drive() -> int:
        async with application.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            return int(application.query_one(DataTable).row_count)

    assert asyncio.run(drive()) == 1
    repository.dispose()


def test_a_synthesized_collection_renders_inside_the_record_it_belongs_to(
    legacy_url: str, tmp_path: Path
) -> None:
    """Where a collection has to appear to be worth proposing: on the form.

    Metadata and a view file prove the documents were written. Only opening
    the record shows the tab is really there, wired to the right rows.
    """

    import asyncio

    from sqlalchemy import create_engine
    from textual.widgets import DataTable

    from tide.data import SQLAlchemyRepository
    from tide.runtime import Channel, Principal, RequestContext
    from tide.services import RecordsService
    from textual_support import wait_until
    from tide.tui import TideApp

    engine = create_engine(legacy_url)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO EMPLOYEE_MASTER (EMPLOYEE_NO, DISPLAY_NAME) "
            "VALUES (7, 'Mira Lang')"
        )
        connection.exec_driver_sql(
            "INSERT INTO CUSTOMER_MASTER "
            "(CUSTOMER_NO, DISPLAY_NAME, CREDIT_LIMIT, IS_ACTIVE, OWNER_EMPLOYEE_NO) "
            "VALUES (1001, 'Northwind', 250.00, 1, 7)"
        )
    engine.dispose()

    model = _compiled(inspect_schema(legacy_url), tmp_path, "nested", runnable=True)
    repository = SQLAlchemyRepository(model, legacy_url)
    application = TideApp(
        model,
        RecordsService(model, repository),
        RequestContext(
            principal=Principal("local:probe", roles=frozenset({"operator"})),
            channel=Channel.TUI,
        ),
        view_name="legacy.EmployeeMaster.browse",
    )

    async def drive() -> list[tuple[str, int]]:
        async with application.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            application.open_record(7)
            # The collection is associated: its rows arrive through the
            # related edge a page at a time, after the screen mounts.
            await wait_until(
                pilot,
                lambda: any(
                    table.row_count
                    for table in application.screen.query(DataTable)
                ),
                description="the related list's first page",
            )
            return [
                (type(application.screen).__name__, table.row_count)
                for table in application.screen.query(DataTable)
            ]

    assert asyncio.run(drive()) == [("RecordEditScreen", 1)]
    repository.dispose()


def test_the_proposal_names_the_columns_that_might_be_enumerations(
    legacy_url: str, tmp_path: Path
) -> None:
    """Reflection cannot read an enumeration, so it says so where it would go.

    An integer column very often carries one and its member names live in the
    application that wrote the rows. Naming the candidates costs a comment;
    saying nothing leaves a reader looking at `2` with no reason to think it
    stands for anything.
    """

    proposal = inspect_schema(legacy_url)
    documents = render_project(proposal, application="Legacy CRM", runnable=True)
    customer = documents["models/customer_master.yaml"]

    # The key identifies and a foreign key already points somewhere; neither
    # is a code standing for a name.
    assert "values:" in customer
    candidates = customer.split("# Candidates here: ")[1].split("\n")[0]
    assert candidates == "standing_code"

    # Commented, so the proposal still compiles exactly as it is.
    _compiled(proposal, tmp_path, "stubbed", runnable=True)

    # And no reminder at all where there is nothing to caption: EMPLOYEE_MASTER
    # is a key, a name and a date.
    assert "# Candidates here: " not in documents["models/employee_master.yaml"]


def test_inspection_never_writes_to_the_database_it_read(legacy_url: str) -> None:
    """Read-only is a property of the statements issued, not of the intent."""

    engine = create_engine(legacy_url)
    statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.append(statement.strip().upper())

    inspect_schema(engine)

    assert statements, "no statement was captured, so nothing was observed"
    assert not any(
        statement.startswith(
            ("CREATE ", "ALTER ", "DROP ", "INSERT ", "UPDATE ", "DELETE ")
        )
        for statement in statements
    ), f"inspection wrote to the database: {statements}"
    engine.dispose()


@pytest.mark.parametrize(
    ("column_type", "expected"),
    [
        (mssql.MONEY(), "{type: decimal, precision: 19, scale: 4}"),
        (mssql.SMALLMONEY(), "{type: decimal, precision: 10, scale: 4}"),
        (mssql.UNIQUEIDENTIFIER(), "{type: uuid}"),
    ],
)
def test_sql_server_types_are_proposed_as_the_types_that_validate(
    column_type: object, expected: str
) -> None:
    """The proposal has to agree with the checker that will later judge it.

    Both read the money capacities through `_as_comparable`, so proposing a
    decimal the schema check would then reject is not a mistake either one can
    make on its own.
    """

    parts = inspection._type_parts(column_type)

    assert parts is not None
    assert "{" + ", ".join(parts) + "}" == expected


def test_the_command_writes_a_reviewable_project_without_overwriting(
    legacy_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("TIDE_DATABASE_URL", legacy_url)
    destination = tmp_path / "adopted"

    assert (
        main(["db", "inspect", "--database-env", "--output", str(destination)]) == 0
    )
    first = capsys.readouterr()
    assert "Not proposed -- ORDER_LINE" in first.err
    assert (destination / "tide.yaml").is_file()
    assert (destination / "models" / "customer_master.yaml").is_file()

    # A second run must not quietly discard hand edits made after the first.
    assert (
        main(["db", "inspect", "--database-env", "--output", str(destination)]) == 1
    )
    assert "refusing to overwrite" in capsys.readouterr().err


def test_a_table_pattern_matching_nothing_fails_before_writing_anything(
    legacy_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """A typo must not quietly hand back a smaller project than was asked for."""

    monkeypatch.setenv("TIDE_DATABASE_URL", legacy_url)
    destination = tmp_path / "typo"

    exit_code = main(
        [
            "db",
            "inspect",
            "--database-env",
            "--table",
            "CUSTOMER_MASTER",
            "--table",
            "CUSTMER_*",
            "--output",
            str(destination),
        ]
    )

    assert exit_code == 1
    assert "CUSTMER_*" in capsys.readouterr().err
    assert not destination.exists()


def test_the_listing_reports_every_table_and_writes_nothing(
    legacy_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Choosing tables sensibly means seeing the menu first."""

    monkeypatch.setenv("TIDE_DATABASE_URL", legacy_url)
    destination = tmp_path / "listed"

    exit_code = main(
        [
            "db",
            "inspect",
            "--database-env",
            "--list",
            "--exclude",
            "NOTE_LOG",
            "--output",
            str(destination),
        ]
    )

    assert exit_code == 0
    assert not destination.exists()
    listing = capsys.readouterr().out
    assert "CUSTOMER_MASTER" in listing
    assert "EMPLOYEE_MASTER" in listing
    assert "composite primary key" in listing
    assert "NOTE_LOG" in listing


def test_the_command_reports_a_missing_url_variable(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.delenv("TIDE_INSPECT_URL", raising=False)

    assert main(["db", "inspect", "--database-env", "TIDE_INSPECT_URL"]) == 1
    assert "'TIDE_INSPECT_URL' is not set" in capsys.readouterr().err


def test_an_empty_schema_is_a_failure_not_an_empty_project(tmp_path: Path) -> None:
    """Writing a project with no entities would look like it worked."""

    url = f"sqlite+pysqlite:///{tmp_path / 'empty.db'}"
    create_engine(url).dispose()
    assert not inspect(create_engine(url)).get_table_names()
    os.environ["TIDE_EMPTY_URL"] = url
    try:
        assert main(["db", "inspect", "--database-env", "TIDE_EMPTY_URL"]) == 1
    finally:
        del os.environ["TIDE_EMPTY_URL"]


def test_an_xpo_deletion_marker_is_adopted_as_soft_delete(
    pascal_url: str, tmp_path: Path
) -> None:
    """`GCRecord` is how XPO says a row is deleted, so a proposal that maps
    it as an ordinary integer shows deleted rows as live everywhere. Adopted
    as the declaration, the generated project excludes them from the first
    browse -- checked against the database, not against the YAML."""

    engine = create_engine(pascal_url)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO Equipment (OID, SerialNo, GCRecord) VALUES "
            "(1, 'LIVE-1', NULL), (2, 'GONE-2', 918273645)"
        )
    engine.dispose()

    proposal = inspect_schema(pascal_url)
    equipment = next(
        entity for entity in proposal.entities if entity.table == "Equipment"
    )
    document = equipment.document()
    assert "soft_delete: {field: gc_record}" in document
    declaration = dict(equipment.fields)["gc_record"]
    assert "readonly: true" in declaration and "write: system" in declaration
    # The marker is not an enumeration waiting to be captioned.
    assert "gc_record" not in "\n".join(equipment.value_map_stub)

    from tide.data import QuerySpec
    from tide.runtime import Channel, Principal, RequestContext
    from tide.services import RecordsService

    model = _compiled(proposal, tmp_path, runnable=True)
    repository = SQLAlchemyRepository(model, pascal_url)
    repository.validate_schema()
    records = RecordsService(model, repository)
    context = RequestContext(
        Principal("tests:inspector", roles=frozenset({"operator"})),
        channel=Channel.REST,
    )
    serials = [
        record["serial_no"]
        for record in records.query(equipment.name, QuerySpec(), context)
    ]
    repository.dispose()

    assert serials == ["LIVE-1"]


def test_a_time_column_is_proposed_as_a_time_field(tmp_path: Path) -> None:
    """A native TIME column used to be reported as unmappable; it has a field
    type now, and the proposal still has to match the database it came from."""

    url = _database(
        tmp_path,
        "shifts.db",
        (
            "CREATE TABLE SHIFT (SHIFT_ID INTEGER PRIMARY KEY, "
            "NAME VARCHAR(30) NOT NULL, STARTS_AT TIME)",
        ),
    )

    proposal = inspect_schema(url)
    shift = next(entity for entity in proposal.entities if entity.table == "SHIFT")
    assert dict(shift.fields)["starts_at"].startswith("{type: time")
    assert not proposal.skipped

    repository = SQLAlchemyRepository(_compiled(proposal, tmp_path), url)
    repository.validate_schema()
    repository.dispose()


# --- a database another framework owns: the XPO preset ------------------------

# What XAF and XPO leave in a database beside the application's own tables:
# their type registry, the security and model-difference tables, and on
# every business table a lock counter and (where a class is inherited) a
# pointer into the type registry.
XPO_DDL = (
    "CREATE TABLE XPObjectType (OID INTEGER PRIMARY KEY, TypeName VARCHAR(254))",
    "CREATE TABLE PermissionPolicyUser ("
    "Oid INTEGER PRIMARY KEY, UserName VARCHAR(100), StoredPassword TEXT)",
    "CREATE TABLE ModelDifference (Oid INTEGER PRIMARY KEY, UserId VARCHAR(100))",
    "CREATE TABLE XpoState (Oid INTEGER PRIMARY KEY, Caption VARCHAR(100))",
    "CREATE TABLE Course ("
    "OID INTEGER PRIMARY KEY, "
    "RefNo VARCHAR(20), "
    '"From" DATE, '
    "OptimisticLockField INTEGER, "
    "GCRecord INTEGER, "
    "ObjectType INTEGER, "
    "HandledBy INTEGER, "
    "FOREIGN KEY (ObjectType) REFERENCES XPObjectType(OID), "
    "FOREIGN KEY (HandledBy) REFERENCES PermissionPolicyUser(Oid))",
    # A business column that merely shares the name: text, and no foreign key.
    "CREATE TABLE FilteringCriterion ("
    "OID INTEGER PRIMARY KEY, ObjectType VARCHAR(100), Criterion TEXT)",
)


@pytest.fixture
def xpo_url(tmp_path: Path) -> str:
    url = f"sqlite+pysqlite:///{tmp_path / 'xpo.db'}"
    engine = create_engine(url)
    with engine.begin() as connection:
        for statement in XPO_DDL:
            connection.exec_driver_sql(statement)
    engine.dispose()
    return url


def test_without_a_preset_nothing_is_left_out_by_name(xpo_url: str) -> None:
    """Dropping a table or a column because of what it is called is a guess,
    so it happens only when the person inspecting says whose database it is."""

    proposal = inspect_schema(xpo_url)

    assert {entity.table for entity in proposal.entities} == {
        "XPObjectType",
        "PermissionPolicyUser",
        "ModelDifference",
        "XpoState",
        "Course",
        "FilteringCriterion",
    }
    course = next(entity for entity in proposal.entities if entity.table == "Course")
    assert "optimistic_lock_field" in dict(course.fields)
    assert not proposal.preset_excluded


def test_the_xpo_preset_leaves_the_frameworks_own_tables_out(xpo_url: str) -> None:
    proposal = inspect_schema(xpo_url, preset="xpo")

    assert {entity.table for entity in proposal.entities} == {
        "Course",
        "FilteringCriterion",
    }
    assert set(proposal.preset_excluded) == {
        "XPObjectType",
        "PermissionPolicyUser",
        "ModelDifference",
        "XpoState",
    }
    # Left out by the preset is said separately from left out by the person.
    assert not set(proposal.preset_excluded) & set(proposal.deselected)


def test_the_xpo_preset_does_not_map_the_lock_counter_or_the_type_pointer(
    xpo_url: str, tmp_path: Path
) -> None:
    """Both are XPO's bookkeeping. Proposed as ordinary integers they are a
    junk column on every form and, worse, one a person could edit."""

    proposal = inspect_schema(xpo_url, preset="xpo")
    course = next(entity for entity in proposal.entities if entity.table == "Course")
    fields = dict(course.fields)

    assert "optimistic_lock_field" not in fields
    assert "object_type" not in fields
    assert "soft_delete: {field: gc_record}" in course.document()
    said = "\n".join(str(item) for item in proposal.skipped)
    assert "Course.OptimisticLockField" in said and "Course.ObjectType" in said
    # The type pointer is not reported as a reference that lost its target.
    assert not [item for item in proposal.demoted if "ObjectType" in str(item)]

    # A text column of the same name on a business table is a field like any.
    criterion = next(
        entity for entity in proposal.entities if entity.table == "FilteringCriterion"
    )
    assert "object_type" in dict(criterion.fields)

    # And the proposal still matches the database it was read from.
    repository = SQLAlchemyRepository(_compiled(proposal, tmp_path), xpo_url)
    try:
        repository.validate_schema()
    finally:
        repository.dispose()


def test_naming_a_framework_table_brings_it_back(xpo_url: str) -> None:
    """The preset is a default, not a wall: the users table is left out
    because it holds password hashes, and asked for by name it is proposed --
    with the reference to it intact."""

    proposal = inspect_schema(
        xpo_url, preset="xpo", tables=("Course", "PermissionPolicyUser")
    )

    assert {entity.table for entity in proposal.entities} == {
        "Course",
        "PermissionPolicyUser",
    }
    course = next(entity for entity in proposal.entities if entity.table == "Course")
    assert "type: reference" in dict(course.fields)["handled_by"]
    assert "PermissionPolicyUser" not in proposal.preset_excluded


def test_an_unknown_preset_is_refused() -> None:
    with pytest.raises(ValueError, match="xpo"):
        inspect_schema("sqlite+pysqlite:///:memory:", preset="hibernate")


def test_a_column_named_like_a_keyword_gets_a_field_an_expression_can_spell(
    xpo_url: str, tmp_path: Path
) -> None:
    """`From` is a natural column name and `from` cannot be written in an
    expression, so the field it became could never appear in a rule, a
    filter or a calculated value. Needs no preset: it is true of any schema."""

    from tide.compiler.expressions import validate_expression
    from tide.model.source import EntitySource

    proposal = inspect_schema(xpo_url)
    course = next(entity for entity in proposal.entities if entity.table == "Course")
    fields = dict(course.fields)

    assert "from" not in fields
    assert "column: From" in fields["from_"]

    model = _compiled(proposal, tmp_path)
    assert field_label(model.entity(course.name).field("from_")) == "From"
    source = EntitySource.model_validate(
        {
            "entity": "demo.Course",
            "fields": {
                "id": {"type": "integer", "primary_key": True},
                "from_": {"type": "date"},
            },
        }
    )
    assert not validate_expression(
        "year(from_) == 2026", entity=source, entities={"demo.Course": source}
    ).issues


def test_the_command_takes_the_preset_and_says_what_it_left_out(
    xpo_url: str, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("TIDE_DATABASE_URL", xpo_url)

    exit_code = main(["db", "inspect", "--database-env", "--preset", "xpo", "--list"])

    assert exit_code == 0
    listing = capsys.readouterr().out
    lines = {line.split()[0]: line for line in listing.splitlines() if line.strip()}
    assert "left out by the xpo preset" in lines["PermissionPolicyUser"]
    assert "left out by the xpo preset" in lines["XPObjectType"]
    assert "propose" in lines["Course"]
    assert "2 of 6 object(s)" in listing
