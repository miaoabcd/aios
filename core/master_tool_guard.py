"""Load the administrator's local MCP policy and verify a tool inventory."""

from collections.abc import Hashable, Iterable
from pathlib import Path
from typing import cast

import yaml
from typing_extensions import override
from yaml.nodes import MappingNode, Node, ScalarNode

from core.documents import is_document, is_string_list

GATEWAY = "aios-orchestrator"
DEFAULT_POLICY = Path(__file__).resolve().parents[1] / "config" / "master_tools.yaml"


class _PolicyLoader(yaml.SafeLoader):
    @override
    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Hashable, object]:
        keys: set[str] = set()
        for key_node, _value in cast(list[tuple[Node, Node]], node.value):
            if not isinstance(key_node, ScalarNode) or key_node.tag != "tag:yaml.org,2002:str":
                raise ValueError("Policy keys must be unique strings")
            key = cast(str, key_node.value)
            if key in keys:
                raise ValueError("Policy keys must be unique strings")
            keys.add(key)
        return super().construct_mapping(node, deep)


def load_allowed_operations(path: Path) -> frozenset[str]:
    with path.open(encoding="utf-8") as stream:
        document = cast(object, yaml.load(stream, Loader=_PolicyLoader))
    if not is_document(document) or set(document) != {"master_tools"}:
        raise ValueError("Expected a master_tools policy")
    policy = document["master_tools"]
    required = {"default", "allowed_gateway", "allowed_operations", "native_tools", "fail_closed"}
    if not is_document(policy) or set(policy) != required:
        raise ValueError("Missing or unrecognized master_tools settings")
    if (policy["default"] != "deny" or policy["allowed_gateway"] != GATEWAY
            or policy["native_tools"] != [] or policy["fail_closed"] is not True):
        raise ValueError("Expected default deny, the orchestrator gateway, no native tools and fail_closed")
    names = policy["allowed_operations"]
    if not is_string_list(names) or any(not name for name in names):
        raise ValueError("allowed_operations must be a list of operation names")
    operations = frozenset(names)
    if len(names) != len(operations):
        raise ValueError("Duplicate allowed operation")
    return operations


def check_tool_list(allowed: frozenset[str], gateway: str, names: Iterable[str]) -> None:
    observed = list(names)
    actual = frozenset(observed)
    if gateway != GATEWAY or len(observed) != len(actual) or actual != allowed:
        raise ValueError(f"Unexpected tools from {gateway!r}: expected {sorted(allowed)}, got {sorted(observed)}")
