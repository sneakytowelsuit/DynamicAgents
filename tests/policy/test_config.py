"""Config validation for authzen gates, PDPs and mappings."""

from __future__ import annotations

import pydantic
import pytest
from conftest import MAPPING, config

from hollow.core.config import HollowConfig
from hollow.core.gates import GateRegistry
from hollow.core.types import GateSpec
from hollow.policy.gate import MappingTable, register_authzen_gates


def test_unknown_pdp_fails_at_load():
    with pytest.raises(pydantic.ValidationError, match="unknown pdp 'nope'"):
        HollowConfig.model_validate(
            {
                "policy": {"pdps": {"a": {"url": "http://x"}}},
                "authzen_gates": {"g": {"pdp": "nope"}},
            }
        )


def test_bad_pdp_url_and_unknown_keys_fail():
    with pytest.raises(pydantic.ValidationError):
        HollowConfig.model_validate({"policy": {"pdps": {"a": {"url": "ftp://x"}}}})
    with pytest.raises(pydantic.ValidationError):
        HollowConfig.model_validate({"policy": {"pdps": {"a": {"url": "http://x", "oops": 1}}}})


def test_bad_mapping_fails_at_load():
    with pytest.raises(pydantic.ValidationError, match="trusted"):
        HollowConfig.model_validate(
            {
                "authzen_mappings": {
                    "Bash": {
                        "x-authzen-mapping": {"evaluation": {"subject": {"properties": {"a": 1}}}}
                    }
                }
            }
        )


def test_gate_names_clashing_with_python_gates_refuse_to_start():
    reg = GateRegistry()
    reg.register(GateSpec("pol", lambda c: True))
    with pytest.raises(ValueError, match="clashes"):
        register_authzen_gates(reg, config())


def test_reregistering_replaces_an_authzen_gate():
    reg = GateRegistry()
    register_authzen_gates(reg, config())
    register_authzen_gates(reg, config(on_deny="deny"))
    assert reg.get("pol").on_deny.value == "deny" and reg.get("pol").reevaluate


def test_env_override_of_pdp_url():
    from hollow.core.config import apply_env_overrides

    data = {"policy": {"pdps": {"cedar-demo": {"url": "http://localhost:8302"}}}}
    out = apply_env_overrides(data, {"HOLLOW_PDP_CEDAR_DEMO_URL": "http://pdp:8302"})
    assert out["policy"]["pdps"]["cedar-demo"]["url"] == "http://pdp:8302"


def test_approver_fields_come_from_the_mapping_only_when_opted_in():
    from conftest import SERVER, TOOL, call

    cfg = config()
    t = MappingTable.from_config(cfg)
    assert t.approver_fields_for(call()) == ()
    cfg.mcp_servers[0].authzen_mappings[TOOL].approvers_see_mapped_args = True
    assert MappingTable.from_config(cfg).approver_fields_for(call()) == ("older_than_days",)
    assert SERVER and MAPPING


def test_repo_hollow_yaml_declares_the_demo_gate():
    from pathlib import Path

    from hollow.core.config import load_config

    cfg = load_config(Path(__file__).resolve().parents[2] / "hollow.yaml")
    assert cfg.authzen_gates["ticket_policy"].pdp in cfg.policy.pdps
