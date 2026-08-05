"""Human-facing console output.

Kept separate from :mod:`oci_capacity_provisioner.logging_setup` because the two
audiences are different: this module writes prose for someone watching a run,
that one writes JSON for someone reconstructing it afterwards.

The provisioner depends on the :class:`Reporter` protocol rather than on Rich,
so the engine can be driven in tests with a recording reporter and no terminal.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol

import typer
from rich.console import Console
from rich.table import Table
from rich.theme import Theme

from oci_capacity_provisioner.models import CheckResult, CheckStatus, LaunchRequest

_THEME = Theme(
    {
        "pass": "bold green",
        "warn": "bold yellow",
        "fail": "bold red",
        "skip": "dim",
        "heading": "bold cyan",
        "muted": "dim",
    }
)

_STATUS_STYLE = {
    CheckStatus.PASS: "pass",
    CheckStatus.WARN: "warn",
    CheckStatus.FAIL: "fail",
    CheckStatus.SKIP: "skip",
}


def build_console(*, stderr: bool = False, no_color: bool = False) -> Console:
    """Build a console that styles only what we ask it to.

    ``highlight=False`` matters beyond aesthetics. Rich's automatic highlighter
    colours numbers, paths, and URLs by inserting ANSI sequences *inside* a
    token, so `0.1.0` becomes `ESC[1;36m0.1ESC[0m.ESC[1;36m0ESC[0m`. Anything
    downstream that captures or copies our output — a script reading the version,
    a user pasting the ssh command — then gets a corrupted string. Explicit
    markup in the format strings still applies.
    """
    return Console(theme=_THEME, stderr=stderr, no_color=no_color, soft_wrap=False, highlight=False)


def emit(text: str) -> None:
    """Print a line that must survive being captured, piped, or pasted.

    Bypasses Rich entirely: no styling, no highlighting, and no wrapping at the
    terminal width. Use for version strings and for commands the user will copy.
    """
    typer.echo(text)


class Reporter(Protocol):
    """What the provisioning engine needs to talk to a human."""

    def heading(self, text: str) -> None: ...

    def info(self, text: str) -> None: ...

    def success(self, text: str) -> None: ...

    def warn(self, text: str) -> None: ...

    def error(self, text: str) -> None: ...

    def detail(self, text: str) -> None: ...


class ConsoleReporter:
    """A :class:`Reporter` backed by a Rich console."""

    def __init__(self, console: Console | None = None) -> None:
        self.console = console or build_console()

    def heading(self, text: str) -> None:
        self.console.print(f"\n[heading]{text}[/heading]")

    def info(self, text: str) -> None:
        self.console.print(text)

    def success(self, text: str) -> None:
        self.console.print(f"[pass]✓[/pass] {text}")

    def warn(self, text: str) -> None:
        self.console.print(f"[warn]![/warn] {text}")

    def error(self, text: str) -> None:
        self.console.print(f"[fail]✗[/fail] {text}")

    def detail(self, text: str) -> None:
        self.console.print(f"  [muted]{text}[/muted]")


class NullReporter:
    """Silent reporter, for tests and for machine-readable command modes."""

    def heading(self, text: str) -> None: ...

    def info(self, text: str) -> None: ...

    def success(self, text: str) -> None: ...

    def warn(self, text: str) -> None: ...

    def error(self, text: str) -> None: ...

    def detail(self, text: str) -> None: ...


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------


def render_checks(console: Console, results: list[CheckResult], *, title: str) -> None:
    """Print a PASS/WARN/FAIL/SKIP table with remedies underneath."""
    table = Table(title=title, title_justify="left", show_lines=False, expand=False)
    table.add_column("", width=4)
    table.add_column("Check", style="bold", no_wrap=True)
    table.add_column("Detail", overflow="fold")

    for result in results:
        style = _STATUS_STYLE[result.status]
        table.add_row(f"[{style}]{result.status.value}[/{style}]", result.name, result.detail)
    console.print(table)

    actionable = [
        r for r in results if r.remedy and r.status in {CheckStatus.FAIL, CheckStatus.WARN}
    ]
    if actionable:
        console.print("\n[heading]What to do[/heading]")
        for result in actionable:
            style = _STATUS_STYLE[result.status]
            console.print(f"  [{style}]{result.status.value}[/{style}] {result.name}")
            console.print(f"    {result.remedy}")


def render_launch_request(
    console: Console,
    request: LaunchRequest,
    *,
    profile: str,
    region: str,
    availability_domains: list[str],
    interval_seconds: int,
    max_runtime_hours: float,
    duplicate_detail: str,
    guardrail_lines: list[str],
    image_display_name: str,
) -> None:
    """Print exactly what would be sent to OCI, with identifiers masked."""
    summary = request.redacted_summary()

    table = Table(title="Launch request (dry run — nothing is sent)", title_justify="left")
    table.add_column("Field", style="bold", no_wrap=True)
    table.add_column("Value", overflow="fold")

    rows: list[tuple[str, Any]] = [
        ("profile", profile),
        ("region", region),
        ("compartment_id", summary["compartment_id"]),
        ("subnet_id", summary["subnet_id"]),
        ("display_name", summary["display_name"]),
        ("image", f"{image_display_name} ({summary['image_id']})"),
        ("shape", summary["shape"]),
        ("ocpus", summary["ocpus"]),
        ("memory_gb", summary["memory_gb"]),
        ("boot_volume_gb", summary["boot_volume_gb"]),
        ("assign_public_ip", summary["assign_public_ip"]),
        ("ssh_authorized_keys", "<public key loaded>"),
        ("idempotency_token", summary["idempotency_token"]),
        ("availability_domain order", " -> ".join(availability_domains)),
        ("retry interval", f"{interval_seconds}s"),
        ("max runtime", f"{max_runtime_hours:g}h"),
    ]
    for name, value in rows:
        table.add_row(name, str(value))
    console.print(table)

    console.print("\n[heading]Pre-flight[/heading]")
    console.print(f"  duplicate check : {duplicate_detail}")
    for line in guardrail_lines:
        console.print(f"  allowance       : {line}")


def format_timestamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S %Z").strip()


def format_duration(seconds: float) -> str:
    """Render a duration the way a person would say it."""
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes, remainder = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{remainder:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"
