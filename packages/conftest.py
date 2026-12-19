from importlib.metadata import version

import pytest
from packaging.version import Version
from typer.testing import CliRunner


@pytest.fixture
def cli_runner() -> CliRunner:
    """
    A CLI test runner that captures stdout and stderr separately on every supported Click version.

    Click 8.1 mixes stderr into stdout unless `mix_stderr=False` is passed. Click 8.2 removed that
    argument and always keeps the two streams apart.
    """
    return CliRunner() if Version(version("click")) >= Version("8.2") else CliRunner(mix_stderr=False)
