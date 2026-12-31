"""Find the probes. Each function is one case and its docstring is the public title."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "tests" / "probes"


def find(root=ROOT):
    probes = {}
    for path in sorted(root.glob("test_*.py")):
        shard = "probe-" + path.stem.removeprefix("test_")
        for node in ast.parse(path.read_text()).body:
            if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
                continue
            case = node.name.removeprefix("test_").replace("_", "-")
            title = ast.get_docstring(node)
            if case in probes or not title or "\n" in title or "|" in title:
                raise ValueError(f"{case} needs a unique ID and a one-line docstring")
            probes[case] = (shard, title)
    return probes


PROBES = find()
