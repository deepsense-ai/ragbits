"""Inspectable feature resolution, separate from frontend packaging and resource lifetime."""

from __future__ import annotations

import importlib.metadata
import json
import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rb2.core.extension import EXTENSION_GROUP, Extension, surface_extension_ids

if TYPE_CHECKING:
    from .application import RagbitsApp


@dataclass(frozen=True)
class FeatureDecision:
    """One feature's resolved state and the declarations that explain it."""

    id: str
    installed: bool
    enabled: bool
    overridden: bool
    configured: bool
    ui_required: bool
    bundled: bool | None
    sources: tuple[str, ...]


@dataclass(frozen=True)
class FeaturePlan:
    """A stable diagnostic snapshot; bundling never enables a feature."""

    features: tuple[FeatureDecision, ...]
    schema_version: int = 1
    frontend_manifest: str | None = None

    @classmethod
    def resolve(
        cls, application: RagbitsApp | None, extensions: Mapping[str, Extension], *, exact: bool = False
    ) -> FeaturePlan:
        installed = {
            entry.name: f"entry point {entry.value} ({entry.dist.name if entry.dist else 'unknown distribution'})"
            for entry in importlib.metadata.entry_points(group=EXTENSION_GROUP)
        }
        overrides = application._extension_overrides if application is not None else {}
        disabled = application._disabled_extensions if application is not None else set()
        flags = application.feature_flags() if application is not None else {}
        env_disabled = {name.strip() for name in os.getenv("RAGBITS_DISABLE_EXTENSIONS", "").split(",") if name.strip()}
        required = set(surface_extension_ids(extensions, "web"))
        decisions = []
        for name in sorted(set(installed) | set(extensions) | set(overrides) | disabled | env_disabled):
            sources = []
            if name in installed:
                sources.append(installed[name])
            if exact:
                sources.append("build extensions: included" if name in extensions else "build extensions: omitted")
            else:
                if name in overrides:
                    sources.append("app.use")
                if name in disabled:
                    sources.append("app.disable")
                if name in env_disabled:
                    sources.append("RAGBITS_DISABLE_EXTENSIONS")
            if name in flags:
                sources.append(f"behind_feature_flag (default {'on' if flags[name] else 'off'})")
            extension = extensions.get(name)
            if extension is not None and extension.configure is not None:
                sources.append("extension.configure")
            decisions.append(
                FeatureDecision(
                    id=name,
                    installed=name in installed,
                    enabled=extension is not None,
                    overridden=name in overrides and not exact,
                    configured=extension is not None and (name in overrides or extension.configure is not None),
                    ui_required=name in required,
                    bundled=None,
                    sources=tuple(sources),
                )
            )
        return cls(tuple(decisions))

    def explain(self, feature_id: str) -> FeatureDecision:
        """Return one feature's full diagnostic record, or raise KeyError for an unknown id."""
        for decision in self.features:
            if decision.id == feature_id:
                return decision
        raise KeyError(feature_id)

    def validate_frontend(
        self, manifest: str | Path, *, extensions: Mapping[str, Extension] | None = None
    ) -> FeaturePlan:
        """Return the plan with known bundle state, refusing missing or malformed required UI."""
        path = Path(manifest)
        required = {feature.id for feature in self.features if feature.enabled and feature.ui_required}
        payload: dict[str, Any] = {}
        if not path.is_file():
            if required:
                raise ValueError(f"Missing frontend manifest {path}; cannot verify required UI: {sorted(required)}")
            bundled: set[str] = set()
        else:
            try:
                payload = json.loads(path.read_text())
                plugins = payload["plugins"]
                if not isinstance(plugins, list) or not all(isinstance(name, str) and name for name in plugins):
                    raise ValueError("plugins must be a list of nonempty feature ids")
                if len(plugins) != len(set(plugins)):
                    raise ValueError("plugins contains duplicate feature ids")
                bundled = set(plugins)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"Invalid frontend manifest {path}: {exc}") from exc
        missing = required - bundled
        if missing and payload.get("runtimeApi") == 1 and extensions:
            from rb2.web.surface import runtime_modules

            missing.difference_update(runtime_modules(extensions))
        if missing:
            raise ValueError(f"Frontend manifest {path} does not bundle enabled feature UI: {sorted(missing)}")
        decisions = [replace(feature, bundled=feature.id in bundled) for feature in self.features]
        known = {feature.id for feature in decisions}
        decisions.extend(
            FeatureDecision(name, False, False, False, False, False, True, ("frontend manifest only",))
            for name in sorted(bundled - known)
        )
        return replace(
            self, features=tuple(sorted(decisions, key=lambda feature: feature.id)), frontend_manifest=str(path)
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a serializable copy of the diagnostic snapshot."""
        return asdict(self)
