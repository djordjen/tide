"""Choosing which action to run on the marked rows, when there is more than one."""

from __future__ import annotations

from typing import Sequence

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static


class SelectionActionChooser(ModalScreen[str | None]):
    """One button per action offered over a selection; dismisses with its name."""

    ENABLE_COMMAND_PALETTE = False

    CSS = """
    SelectionActionChooser {
        align: center middle;
        background: $background 65%;
    }

    #selection-chooser-dialog {
        width: 56;
        height: auto;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }

    #selection-chooser-title {
        height: 2;
        color: $accent;
        text-style: bold;
    }

    #selection-chooser-dialog Button {
        width: 100%;
        margin-bottom: 1;
    }

    #selection-chooser-actions {
        height: 3;
        align-horizontal: right;
    }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(self, count: int, actions: Sequence[tuple[str, str]]) -> None:
        super().__init__()
        self.count = count
        self.actions = tuple(actions)

    def compose(self) -> ComposeResult:
        rows = "one marked record" if self.count == 1 else f"{self.count} marked records"
        with Vertical(id="selection-chooser-dialog"):
            yield Static(f"Run on {rows}", id="selection-chooser-title")
            for name, label in self.actions:
                yield Button(label, id=f"choose-{name}")
            with Horizontal(id="selection-chooser-actions"):
                yield Button("Cancel", id="cancel-selection-chooser")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        identifier = event.button.id or ""
        if identifier == "cancel-selection-chooser":
            self.action_cancel()
        elif identifier.startswith("choose-"):
            self.dismiss(identifier.removeprefix("choose-"))

    def action_cancel(self) -> None:
        self.dismiss(None)
