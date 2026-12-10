"""Script GUI MCP package."""

from .dpi import init_dpi_awareness


def main() -> None:
    """CLI entry point starting the stdio MCP server."""
    init_dpi_awareness()
    from .server import main as run_server

    run_server()


__all__ = ["main", "init_dpi_awareness"]
