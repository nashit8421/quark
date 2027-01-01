"""Opt-in framework adapters for read-only workspace capabilities."""

from pathlib import Path
from typing import NotRequired, TypedDict

from .workspace import list_directory, read_snapshot


class WorkspaceState(TypedDict):
    path: str
    start_line: NotRequired[int]
    end_line: NotRequired[int]
    observation: NotRequired[dict]


def workspace_root(workspace: Path) -> Path:
    root = Path(workspace).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Framework tools require an explicit workspace directory.")
    return root


def langchain_tools(workspace: Path) -> list:
    """Create read-only tools bound to a workspace, without installing a model."""
    from langchain_core.tools import StructuredTool

    root = workspace_root(workspace)

    def read(path: str, start_line: int = 1, end_line: int | None = None) -> dict:
        """Read a UTF-8 file or line range in the bound workspace."""
        return read_snapshot(root, path, start_line, end_line)

    def list_files(path: str = ".") -> dict:
        """List visible entries in a directory within the bound workspace."""
        return list_directory(root, path)

    return [StructuredTool.from_function(read), StructuredTool.from_function(list_files)]


def langgraph_workspace(workspace: Path, *, checkpointer=None):
    """Build a deterministic workspace reader that can be composed into a graph."""
    from langgraph.graph import END, START, StateGraph

    root = workspace_root(workspace)

    def read(state: WorkspaceState) -> dict:
        return {"observation": read_snapshot(root, state["path"], state.get("start_line", 1), state.get("end_line"))}

    builder = StateGraph(WorkspaceState)
    builder.add_node("read_workspace", read)
    builder.add_edge(START, "read_workspace")
    builder.add_edge("read_workspace", END)
    return builder.compile(checkpointer=checkpointer)
