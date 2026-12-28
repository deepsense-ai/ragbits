import sys
from pathlib import Path

import pytest

from ragbits.core.config import CoreConfig, core_config
from ragbits.core.utils._pyproject import get_config_instance
from ragbits.core.utils.config_handling import InvalidConfigError, ObjectConstructionConfig, WithConstructionConfig

projects_dir = Path(__file__).parent / "testprojects"


class ExampleClassWithConfigMixin(WithConstructionConfig):
    default_module = sys.modules[__name__]
    configuration_key = "example"

    def __init__(self, foo: str, bar: int) -> None:
        self.foo = foo
        self.bar = bar


class ExampleSubclass(ExampleClassWithConfigMixin): ...


class ExampleWithNoDefaultModule(WithConstructionConfig):
    def __init__(self, foo: str, bar: int) -> None:
        self.foo = foo
        self.bar = bar


def example_factory() -> ExampleClassWithConfigMixin:
    return ExampleSubclass("aligator", 42)


async def async_example_factory() -> ExampleClassWithConfigMixin:
    """Async factory function for testing async support."""
    return ExampleSubclass("async_aligator", 84)


def test_default_from_config():
    config = {"foo": "foo", "bar": 1}
    instance = ExampleClassWithConfigMixin.from_config(config)
    assert instance.foo == "foo"
    assert instance.bar == 1


def test_subclass_from_config():
    config = ObjectConstructionConfig.model_validate(
        {
            "type": "ExampleSubclass",
            "config": {"foo": "foo", "bar": 1},
        }
    )
    instance = ExampleClassWithConfigMixin.subclass_from_config(config)
    assert isinstance(instance, ExampleSubclass)
    assert instance.foo == "foo"
    assert instance.bar == 1


def test_incorrect_subclass_from_config():
    config = ObjectConstructionConfig.model_validate(
        {
            "type": "ExampleWithNoDefaultModule",  # Not a subclass of ExampleClassWithConfigMixin
            "config": {"foo": "foo", "bar": 1},
        }
    )
    with pytest.raises(InvalidConfigError):
        ExampleClassWithConfigMixin.subclass_from_config(config)


def test_no_default_module():
    config = ObjectConstructionConfig.model_validate(
        {
            "type": "ExampleWithNoDefaultModule",
            "config": {"foo": "foo", "bar": 1},
        }
    )
    with pytest.raises(InvalidConfigError):
        ExampleWithNoDefaultModule.subclass_from_config(config)


def test_subclass_from_factory():
    instance = ExampleClassWithConfigMixin.subclass_from_factory("unit.utils.test_config_handling:example_factory")
    assert isinstance(instance, ExampleSubclass)
    assert instance.foo == "aligator"
    assert instance.bar == 42


def test_subclass_from_factory_incorrect_class():
    with pytest.raises(InvalidConfigError):
        ExampleWithNoDefaultModule.subclass_from_factory("unit.utils.test_config_handling:example_factory")


def test_preferred_subclass_factory_override():
    instance = ExampleClassWithConfigMixin.preferred_subclass(
        core_config, factory_path_override="unit.utils.test_config_handling:example_factory"
    )
    assert isinstance(instance, ExampleSubclass)
    assert instance.foo == "aligator"
    assert instance.bar == 42


def test_preferred_subclass_pyproject_factory():
    config = get_config_instance(
        CoreConfig,
        subproject="core",
        current_dir=projects_dir / "project_with_instance_factory",
    )
    instance = ExampleClassWithConfigMixin.preferred_subclass(config)
    assert isinstance(instance, ExampleSubclass)
    assert instance.foo == "aligator"
    assert instance.bar == 42


def test_preferred_subclass_instance_yaml():
    config = get_config_instance(
        CoreConfig,
        subproject="core",
        current_dir=projects_dir / "project_with_instances_yaml",
    )
    instance = ExampleClassWithConfigMixin.preferred_subclass(config)
    assert isinstance(instance, ExampleSubclass)
    assert instance.foo == "I am a foo"
    assert instance.bar == 122


def test_subclass_from_async_factory():
    """Test that async factory functions work correctly with subclass_from_factory."""
    instance = ExampleClassWithConfigMixin.subclass_from_factory(
        "unit.utils.test_config_handling:async_example_factory"
    )
    assert isinstance(instance, ExampleSubclass)
    assert instance.foo == "async_aligator"
    assert instance.bar == 84


def test_preferred_subclass_async_factory_override():
    """Test that async factory functions work correctly with preferred_subclass factory override."""
    instance = ExampleClassWithConfigMixin.preferred_subclass(
        core_config, factory_path_override="unit.utils.test_config_handling:async_example_factory"
    )
    assert isinstance(instance, ExampleSubclass)
    assert instance.foo == "async_aligator"
    assert instance.bar == 84


def parameterized_factory(foo: str, /, *, bar: int) -> ExampleClassWithConfigMixin:
    return ExampleSubclass(foo, bar)


async def async_parameterized_factory(foo: str, /, *, bar: int) -> ExampleClassWithConfigMixin:
    return ExampleSubclass(foo, bar)


@pytest.mark.parametrize("name", ["parameterized_factory", "async_parameterized_factory"])
def test_factory_arguments(name: str):
    instance = ExampleClassWithConfigMixin.subclass_from_factory(
        f"unit.utils.test_config_handling:{name}", factory_args=["fox"], factory_kwargs={"bar": 0}
    )
    assert (instance.foo, instance.bar) == ("fox", 0)


async def test_async_factory_arguments_in_running_loop():
    instance = ExampleClassWithConfigMixin.subclass_from_factory(
        "unit.utils.test_config_handling:async_parameterized_factory", factory_args=["fox"], factory_kwargs={"bar": 1}
    )
    assert (instance.foo, instance.bar) == ("fox", 1)


def test_preferred_factory_arguments(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.ragbits.core.component_preference_factories]
other = "unit.utils.test_config_handling:example_factory"

[tool.ragbits.core.component_preference_factories.example]
path = "unit.utils.test_config_handling:parameterized_factory"
args = ["otter"]
kwargs = { bar = 7 }
"""
    )
    config = get_config_instance(CoreConfig, subproject="core", current_dir=tmp_path)
    instance = ExampleClassWithConfigMixin.preferred_subclass(config)
    assert (instance.foo, instance.bar) == ("otter", 7)

    override = ExampleClassWithConfigMixin.preferred_subclass(
        config, factory_path_override="unit.utils.test_config_handling:example_factory"
    )
    assert (override.foo, override.bar) == ("aligator", 42)
