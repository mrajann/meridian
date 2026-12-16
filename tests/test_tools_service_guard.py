"""Every tool that takes a service name must check it through require_service().

Normalization is enforced by the ServiceName type (test_tools_identifiers).
Existence is not: a tool body that indexes the catalog directly raises KeyError
for an unknown service, and the model loses the "did you mean" message. This
sweeps the live registry, so a future tool is covered without being listed.
"""

import importlib
import sys

import pytest

from meridian.tools import Toolset, ToolError, registered_tools
from meridian.tools import catalog_tools
from meridian.tools.schema import _string_leaves
from meridian.tools.types import CatalogEntity


def service_params(tool) -> list[str]:
    return [
        p.name
        for p in tool.params.values()
        if any(
            isinstance(m, CatalogEntity) and m.kind == "service"
            for markers in _string_leaves(p.annotation)
            for m in markers
        )
    ]


SERVICE_TOOLS = sorted(name for name, tool in registered_tools().items() if service_params(tool))


def checked_names(monkeypatch, tool, ctx, arguments) -> list[str]:
    """Call the tool and return the names it passed to require_service()."""
    seen: list[str] = []
    real = catalog_tools.require_service

    def spy(context, name):
        seen.append(name)
        return real(context, name)

    # Tools import the function by name, so patch where each one looks it up.
    for module in {catalog_tools, sys.modules[tool.func.__module__]}:
        monkeypatch.setattr(module, "require_service", spy, raising=False)
    tool.call(ctx, arguments)
    return seen


def test_the_sweep_finds_the_known_service_tools():
    assert set(SERVICE_TOOLS) >= {
        "get_service", "get_dependencies", "get_dependents", "query_metrics", "get_deploy_history",
        "compute_error_budget",
    }


@pytest.mark.parametrize("name", SERVICE_TOOLS)
def test_every_service_tool_calls_require_service(name, monkeypatch, s_ctx, valid_args):
    tool = registered_tools()[name]
    assert name in valid_args(None), f"add valid arguments for {name} to the valid_args fixture in conftest.py"
    arguments = valid_args(None)[name]

    seen = checked_names(monkeypatch, tool, s_ctx, arguments)

    for param in service_params(tool):
        assert arguments[param] in seen, f"{name} did not check '{param}' with require_service()"


@pytest.mark.parametrize("name", SERVICE_TOOLS)
def test_every_service_tool_rejects_an_unknown_service_with_a_tool_error(name, s_ctx, valid_args):
    tool = registered_tools()[name]
    for param in service_params(tool):
        with pytest.raises(ToolError, match="No service named"):
            Toolset(s_ctx).call(name, {**valid_args(None)[name], param: "no-such-service"})


def test_the_sweep_catches_a_tool_that_skips_the_check(monkeypatch, s_ctx):
    registry = importlib.import_module("meridian.tools.registry")
    monkeypatch.setattr(registry, "_REGISTRY", {})

    def forgetful(ctx, service: catalog_tools.ServiceName) -> dict:
        return {"tier": ctx.catalog[service].tier}

    forgetful.__doc__ = "x" * 250 + "\n\nArgs:\n    service: a service.\n"
    registry.tool(forgetful)

    tool = registry.registered_tools()["forgetful"]
    assert checked_names(monkeypatch, tool, s_ctx, {"service": "checkout-api"}) == []
