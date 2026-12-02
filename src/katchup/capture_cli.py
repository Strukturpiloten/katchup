"""Console entry points for scheduled capture and the collection handoff."""

import sys
from contextlib import contextmanager
from dataclasses import asdict
from signal import SIGTERM, getsignal, signal
from typing import Annotated

import typer
from rich.text import Text

from katchup.capture import DEFAULT_MAX_PENDING, capture_request, capture_source
from katchup.capture_db import capture_database
from katchup.capture_fs import CaptureError
from katchup.completion import Selector
from katchup.config import ConfigError, load_config
from katchup.credentials import (
    REQUEST_ACTION, CredentialExchangeError, CredentialFailure, CredentialScopeMismatch,
    MemoryCredentialsUnavailable, challenge, encode_frame, failure_frame, read_logins,
)
from katchup.rendering import OutputFormat
from katchup.spool import RequestStatus, SourceSpool

Output = Annotated[OutputFormat, typer.Option(help="Report format.")]
PendingLimit = Annotated[
    int, typer.Option(min=1, help="Maximum unacknowledged ready runs per source.")
]
RequestId = Annotated[str, typer.Argument(help="Collector request ID (32 lowercase hex digits).")]
spool_app = typer.Typer(help="Request, list and acknowledge source runs.", no_args_is_help=True)


def _interrupt(_sig, _frame):
    raise KeyboardInterrupt


@contextmanager
def _capture_errors(ctx: typer.Context):
    previous = getsignal(SIGTERM)
    signal(SIGTERM, _interrupt)
    try:
        yield
    except (ConfigError, CaptureError, OSError) as error:
        ctx.obj.renderer.error(str(error))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        ctx.obj.renderer.error("Capture interrupted. A run is collectable once listed as ready.")
        raise typer.Exit(130) from None
    finally:
        signal(SIGTERM, previous)


def capture(
    ctx: typer.Context,
    selector: Selector,
    output: Output = OutputFormat.TEXT,
    max_pending: PendingLimit = DEFAULT_MAX_PENDING,
) -> None:
    """Capture one source without connecting to the collector."""
    with _capture_errors(ctx):
        result = capture_source(
            load_config(ctx.obj.config_path), selector,
            database_capture=capture_database, max_pending=max_pending,
        )
    manifest = result.run.manifest
    warnings = [
        f"volumes/{component['name']}: {warning}"
        for component in manifest["components"]
        if component["kind"] == "volumes" and (warning := component["details"].get("warning"))
    ]
    ctx.obj.renderer.report(
        output,
        {
            "selector": selector, "run_id": manifest["run_id"],
            "manifest_sha256": result.run.manifest_sha256,
            "pending_ready": result.pending_ready, "recovered_partial": result.recovered_partial,
            **({"warnings": warnings} if warnings else {}),
        },
        Text(
            f"Ready {selector} run {manifest['run_id']}\n"
            f"{result.pending_ready} unacknowledged ready runs\n"
            f"{result.recovered_partial} partial runs cleaned up"
            + "".join(f"\nWarning: {warning}" for warning in warnings)
        ),
    )


def _report_request(ctx: typer.Context, output: Output, result: RequestStatus) -> None:
    text = f"{result.selector} request {result.request_id} is {result.status}"
    if result.run_id is not None:
        text += f" (run {result.run_id})"
    ctx.obj.renderer.report(output, asdict(result), Text(text))


@spool_app.command("request")
def request_capture(
    ctx: typer.Context,
    selector: Selector,
    request_id: RequestId,
    output: Output = OutputFormat.TEXT,
    max_pending: PendingLimit = DEFAULT_MAX_PENDING,
) -> None:
    """Capture in the foreground or replay the result for this request ID."""
    with _capture_errors(ctx):
        result = capture_request(
            load_config(ctx.obj.config_path), selector, request_id,
            database_capture=capture_database, max_pending=max_pending,
        )
    _report_request(ctx, output, result)


@spool_app.command(REQUEST_ACTION, hidden=True)
def request_with_credentials(
    ctx: typer.Context, selector: Selector, request_id: RequestId,
    output: Output = OutputFormat.JSON, max_pending: PendingLimit = DEFAULT_MAX_PENDING,
) -> None:
    """Negotiate and receive a version 1 collector credential payload."""
    def send(frame: object) -> None:
        sys.stdout.buffer.write(encode_frame(frame))
        sys.stdout.buffer.flush()

    def receive(components: tuple[str, ...]) -> dict[str, bytes]:
        send(challenge(selector, request_id, components))
        try:
            return read_logins(sys.stdin.fileno(), components)
        except (CaptureError, OSError):
            raise CredentialExchangeError("collector credential exchange did not complete") from None

    with _capture_errors(ctx):
        try:
            result = capture_request(
                load_config(ctx.obj.config_path), selector, request_id,
                database_capture=capture_database, max_pending=max_pending,
                load_credentials=receive,
            )
        except (ConfigError, CaptureError, OSError) as error:
            failure = {
                CredentialScopeMismatch: CredentialFailure.SCOPE,
                CredentialExchangeError: CredentialFailure.EXCHANGE,
                MemoryCredentialsUnavailable: CredentialFailure.MEMORY,
            }.get(type(error), CredentialFailure.CAPTURE)
            send(failure_frame(selector, request_id, failure))
            raise
    _report_request(ctx, output, result)


@spool_app.command("status")
def request_status(
    ctx: typer.Context, selector: Selector, request_id: RequestId, output: Output = OutputFormat.TEXT,
) -> None:
    """Check a request without starting or restarting capture."""
    try:
        result = SourceSpool(load_config(ctx.obj.config_path), selector).request_status(request_id)
    except (ConfigError, CaptureError, OSError) as error:
        ctx.obj.renderer.error(str(error))
        raise typer.Exit(1) from None
    _report_request(ctx, output, result)


@spool_app.command("list")
def list_ready(ctx: typer.Context, selector: Selector, output: Output = OutputFormat.TEXT) -> None:
    """List ready runs and the number of partial runs currently in the spool."""
    try:
        spool = SourceSpool(load_config(ctx.obj.config_path), selector)
        runs = spool.list_ready()
        partial = spool.count_partial()
    except (ConfigError, CaptureError, OSError, ValueError) as error:
        ctx.obj.renderer.error(str(error))
        raise typer.Exit(1) from None
    ctx.obj.renderer.report(
        output,
        {
            "selector": selector, "pending_ready": len(runs), "partial": partial,
            "runs": [{**asdict(run), "path": str(run.path)} for run in runs],
        },
        Text("\n".join([
            f"{selector} has {len(runs)} unacknowledged ready runs and {partial} partial runs",
            *(f"{run.manifest['finished_at']}  {run.manifest['run_id']}" for run in runs),
        ])),
    )


@spool_app.command("ack")
def acknowledge(
    ctx: typer.Context, selector: Selector, run_id: str, manifest_sha256: str,
    output: Output = OutputFormat.TEXT,
) -> None:
    """Release a run after durable collector publication."""
    try:
        spool = SourceSpool(load_config(ctx.obj.config_path), selector)
        spool.acknowledge(run_id, manifest_sha256)
    except (ConfigError, CaptureError, OSError, ValueError) as error:
        ctx.obj.renderer.error(str(error))
        raise typer.Exit(1) from None
    ctx.obj.renderer.report(
        output,
        {"selector": selector, "run_id": run_id, "acknowledged": True},
        Text(f"Acknowledged {selector} run {run_id}"),
    )
