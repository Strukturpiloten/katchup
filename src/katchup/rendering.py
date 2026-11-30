"""Output shared by CLI commands."""

import json
from enum import StrEnum

from rich.console import Console, RenderableType
from rich.text import Text


class OutputFormat(StrEnum):
    TEXT = "text"
    JSON = "json"


class Renderer:
    def __init__(self, *, no_color: bool = False) -> None:
        color_system = None if no_color else "auto"
        self.stdout = Console(color_system=color_system)
        self.stderr = Console(stderr=True, color_system=color_system)

    def report(
        self, output: OutputFormat, data: object, renderable: RenderableType
    ) -> None:
        if output == OutputFormat.JSON:
            print(json.dumps(data, allow_nan=False))
        else:
            self.stdout.print(renderable, markup=False, highlight=False)

    def error(self, message: str) -> None:
        self.stderr.print(Text.assemble(("Error: ", "bold red"), message))
