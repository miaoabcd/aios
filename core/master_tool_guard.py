"""Load the administrator's local MCP policy and verify a tool inventory."""

from collections.abc import Iterable
from pathlib import Path

import yaml


GATEWAY = "aios-orchestrator"
DEFAULT_POLICY = Path(__file__).resolve().parents[1] / "config" / "master_tools.yaml"


class _PolicyLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key) for key, _ in node.value]
        if any(not isinstance(key, str) for key in keys) or len(keys) != len(set(keys)):
            raise ValueError("Policy keys must be unique strings")
        return super().construct_mapping(node, deep)


def load_allowed_operations(path: Path) -> frozenset[str]:
    with path.open(encoding="utf-8") as stream:
        document = yaml.load(stream, Loader=_PolicyLoader)
    if not isinstance(document, dict) or set(document) != {"master_tools"}:
        raise ValueError("Expected a master_tools policy")
    policy = document["master_tools"]
    required = {"default", "allowed_gateway", "allowed_operations", "native_tools", "fail_closed"}
    if not isinstance(policy, dict) or set(policy) != required:
        raise ValueError("Missing or unrecognized master_tools settings")
    if (policy["default"] != "deny" or policy["allowed_gateway"] != GATEWAY
            or policy["native_tools"] != [] or policy["fail_closed"] is not True):
        raise ValueError("Expected default deny, the orchestrator gateway, no native tools and fail_closed")
    names = policy["allowed_operations"]
    if not isinstance(names, list) or any(not isinstance(name, str) or not name for name in names):
        raise ValueError("allowed_operations must be a list of operation names")
    if len(names) != len(set(names)):
        raise ValueError("Duplicate allowed operation")
    return frozenset(names)


def check_tool_list(allowed: frozenset[str], gateway: str, names: Iterable[str]) -> None:
    observed = list(names)
    actual = set(observed)
    if gateway != GATEWAY or len(observed) != len(actual) or actual != allowed:
        raise ValueError(f"Unexpected tools from {gateway!r}: expected {sorted(allowed)}, got {sorted(observed)}")
