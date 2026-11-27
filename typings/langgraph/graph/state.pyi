"""Used signatures of langgraph 1.2.24's graph builder and compiled graph."""

from collections.abc import Callable, Hashable, Mapping
from typing import Generic, TypeVar

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Durability, StateSnapshot
from typing_extensions import Self

_State = TypeVar("_State")
_Context = TypeVar("_Context")
_Input = TypeVar("_Input")
_Output = TypeVar("_Output")

class StateGraph(Generic[_State, _Context, _Input, _Output]):
    def __init__(self, state_schema: type[_State]) -> None: ...
    def add_node(self, node: str, action: Callable[[_State], Mapping[str, object]]) -> Self: ...
    def add_edge(self, start_key: str, end_key: str) -> Self: ...
    def add_conditional_edges(
        self, source: str, path: Callable[[_State], Hashable], path_map: list[str] | dict[str, str]
    ) -> Self: ...
    def compile(self, *, checkpointer: BaseCheckpointSaver[int]) -> CompiledStateGraph[_State, _Context, _Input, _Output]: ...

class CompiledStateGraph(Generic[_State, _Context, _Input, _Output]):
    def get_state(self, config: RunnableConfig) -> StateSnapshot: ...
    def invoke(self, input: _Input | None, config: RunnableConfig, *, durability: Durability) -> object: ...
