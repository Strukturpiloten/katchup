"""Config-backed shell completion for host IDs and source selectors."""

from collections.abc import Iterator
from typing import Annotated

import typer

from katchup.config import Config, ConfigError, configured_selectors, default_config_path, load_config


def _completion_config(ctx: typer.Context) -> Config | None:
    path = ctx.find_root().params.get("config")
    try:
        return load_config(path.expanduser() if path is not None else default_config_path())
    except ConfigError:
        return None


def complete_host(ctx: typer.Context, incomplete: str) -> Iterator[str]:
    config = _completion_config(ctx)
    if config is not None:
        yield from (host for host in sorted(config.hosts) if host.startswith(incomplete))


def complete_selector(ctx: typer.Context, incomplete: str) -> Iterator[str]:
    config = _completion_config(ctx)
    if config is not None:
        yield from (name for name in configured_selectors(config) if name.startswith(incomplete))


Selector = Annotated[str, typer.Argument(help="Source selector (HOST/SOURCE).", autocompletion=complete_selector)]
OptionalSelector = Annotated[
    str | None, typer.Argument(help="Source selector (HOST/SOURCE).", autocompletion=complete_selector)
]
