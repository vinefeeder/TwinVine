# deal with script warnings here rather than in pyproject.yaml for better scope
# place before imports
import warnings

warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"click.*")
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"envied\.core\.services")
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"ast")
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"pycaption.*")
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"pytest_asyncio.*")

from aiohttp.web_exceptions import NotAppKeyWarning

warnings.filterwarnings("ignore", category=NotAppKeyWarning)

import atexit
import logging
import sys
from datetime import datetime

import click
import urllib3
from rich import traceback
from rich.console import Group
from rich.padding import Padding
from rich.text import Text
from urllib3.exceptions import InsecureRequestWarning

from envied.core import __code_hash__, __version__
from envied.core.commands import Commands
from envied.core.config import config
from envied.core.console import ComfyRichHandler, console
from envied.core.constants import HTTP_LOGGERS, context_settings
from envied.core.update_checker import UpdateChecker
from envied.core.utilities import close_debug_logger, init_debug_logger


# Banner for envied - replace def
def print_banner() -> None:
    console.print(
        Padding(
            Group(
                Text(
                r"░█▀▀░█▀█░█░█░▀█▀░█▀▀░█▀▄" + "\n"
                r"░█▀▀░█░█░▀▄▀░░█░░█▀▀░█░█" + "\n"
                r"░▀▀▀░▀░▀░░▀░░▀▀▀░▀▀▀░▀▀░" + "\n" ,
                    style="ascii.art",
                ),
                Text("  ...more than unshackled...", style = "ascii.art"),
                f"\nv [repr.number]{__version__}[/] - https://github.com/vinefeeder/TwinVine - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n",
            ),
            (1, 11, 1, 10),
            expand=True,
        ),
        justify="center",
        )



class Main(Commands):
    """The top-level group. Its help shows the banner, because its callback does not run for --help."""

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        print_banner()
        super().format_help(ctx, formatter)


@click.command(cls=Main, invoke_without_command=True, context_settings=context_settings)
@click.option("-v", "--version", is_flag=True, default=False, help="Print version information.")
@click.option("-d", "--debug", is_flag=True, default=False, help="Enable DEBUG level logs and JSON debug logging.")
def main(version: bool, debug: bool) -> None:
    """unshackle: Modular Movie, TV, and Music Archival Software."""
    debug_logging_enabled = debug or config.debug

    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(message)s",
        handlers=[
            ComfyRichHandler(
                show_time=False,
                show_path=debug,
                console=console,
                rich_tracebacks=True,
                tracebacks_suppress=[click],
                log_renderer=console._log_render,  # noqa
            )
        ],
    )

    if debug_logging_enabled:
        init_debug_logger(enabled=True)

    if debug and not config.debug_requests:
        for noisy in HTTP_LOGGERS:
            logging.getLogger(noisy).setLevel(logging.WARNING)

    urllib3.disable_warnings(InsecureRequestWarning)

    traceback.install(console=console, width=80, suppress=[click])

    if "serve" in sys.argv[1:]:
        serve_args = sys.argv[sys.argv.index("serve") + 1 :]
        if "--quiet" in serve_args or "-q" in serve_args:
            return

    print_banner()

    if version:
        return

    if config.update_checks:
        try:
            latest_version = UpdateChecker.check_for_updates_sync(__version__)
            if latest_version:
                console.print(
                    f"\n[yellow]Update available![/yellow] "
                    f"Current: {__version__} → Latest: [green]{latest_version}[/green]",
                    justify="center",
                )
                console.print(
                    "Visit: https://github.com/unshackle-dl/unshackle/releases/latest\n",
                    justify="center",
                )
        except Exception:
            pass


@atexit.register
def cleanup() -> None:
    """Clean up resources on exit."""
    close_debug_logger()


if __name__ == "__main__":
    main()
