"""Unit tests for secret-safe logging and minimal CLI commands."""

import logging

import pytest
from typer.testing import CliRunner

from pkm import __version__
from pkm.config.logging import configure_logging, mask_secrets
from pkm.main import app


def test_mask_secrets_scrubs_api_keys_and_bearer_tokens() -> None:
    """Known key formats and Bearer tokens must be redacted."""
    raw = "Using gsk_1234567890abcdef and Authorization: Bearer tok_abc.def-123"
    masked = mask_secrets(raw)

    assert "gsk_1234567890abcdef" not in masked
    assert "tok_abc.def-123" not in masked
    assert "[REDACTED]" in masked


def test_secret_masking_filter_scrubs_logged_records(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Configured root logger must scrub secrets before writing to stdout."""
    configure_logging("INFO")
    logger = logging.getLogger("pkm.test")
    logger.info("Connecting with key sk-abcdef1234567890")

    captured = capsys.readouterr()
    assert "sk-abcdef1234567890" not in captured.out
    assert "[REDACTED]" in captured.out


def test_formatter_scrubs_exception_tracebacks_and_caps_httpx_logger(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exception tracebacks containing secrets are masked and httpx/httpcore stay at WARNING."""
    configure_logging("DEBUG")
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING

    logger = logging.getLogger("pkm.test.exc")
    try:
        raise RuntimeError(
            "Failed connecting to postgresql://admin:SuperSecret99@db:5432/pkm "
            "with sk-or-v1-secretkey1234567890123456"
        )
    except RuntimeError:
        logger.exception("Boom")

    captured = capsys.readouterr()
    assert "SuperSecret99" not in captured.out
    assert "sk-or-v1-secretkey1234567890123456" not in captured.out
    assert "[REDACTED]" in captured.out


def test_cli_version_command() -> None:
    """`pkm version` outputs the package version."""
    runner = CliRunner()
    result = runner.invoke(app, ["version"])

    assert result.exit_code == 0
    assert __version__ in result.stdout


def test_cli_check_config_command() -> None:
    """`pkm check-config` validates settings and exits cleanly."""
    runner = CliRunner()
    result = runner.invoke(app, ["check-config"])

    assert result.exit_code == 0
    assert "Config OK" in result.stdout

