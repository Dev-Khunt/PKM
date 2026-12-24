"""Application entry point."""

from pkm.cli.commands import app


def main() -> None:
    """Run the PKM CLI application."""
    app()


if __name__ == "__main__":
    main()

