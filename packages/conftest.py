import inspect

import pytest
from typer.testing import CliRunner


@pytest.fixture
def cli_runner() -> CliRunner:
    """
    A CLI test runner that captures stdout and stderr separately on every supported Click and Typer version.

    Click 8.1 mixes stderr into stdout unless `mix_stderr=False` is passed. Click 8.2 and recent Typer versions,
    even with Click 8.1, removed that argument and always keep the two streams apart.
    """
    return CliRunner(mix_stderr=False) if "mix_stderr" in inspect.signature(CliRunner).parameters else CliRunner()
