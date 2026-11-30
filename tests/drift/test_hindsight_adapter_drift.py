"""RetainHandle vs its dataclass block in contracts/hindsight-adapter.md.

Field names and types must match. Defaults are the code's choice; the contract states none.
"""

import ast
import inspect
import re
from dataclasses import fields
from typing import get_type_hints

from drift.contract_tools import CONTRACTS
from dv_api.memory.protocol import RetainHandle

ADAPTER = CONTRACTS / "hindsight-adapter.md"


def contract_fields(markdown: str, class_name: str) -> dict[str, str]:
    """Field name -> annotation of the one class with this name in the Python code blocks."""
    found = [
        node
        for block in re.findall(r"^```python\n(.*?)^```", markdown, re.M | re.S)
        for node in ast.parse(block).body
        if isinstance(node, ast.ClassDef) and node.name == class_name
    ]
    assert len(found) == 1, f"expected one {class_name} block, found {len(found)}"
    return {
        stmt.target.id: ast.unparse(stmt.annotation)
        for stmt in found[0].body
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
    }


def test_retain_handle_matches_the_contract() -> None:
    hints = get_type_hints(RetainHandle)
    code = {f.name: inspect.formatannotation(hints[f.name]) for f in fields(RetainHandle)}
    assert contract_fields(ADAPTER.read_text(encoding="utf-8"), "RetainHandle") == code
