import ast
from pathlib import Path

ALLOWED = {
    "__future__",
    "dataclasses",
    "enum",
    "typing",
    "collections",
    "hashlib",
    "hmac",
    "json",
    "math",
    "itertools",
    "functools",
    "sluice",
}
CORE = Path(__file__).resolve().parents[2] / "src" / "sluice" / "core"


def _imports(tree: ast.AST) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append(node.module)
    return found


def test_core_imports_only_allowlist() -> None:
    files = sorted(CORE.glob("*.py"))
    assert files, f"no core modules found under {CORE.name}"
    for path in files:
        for module in _imports(ast.parse(path.read_text(encoding="utf-8"))):
            root = module.split(".")[0]
            assert root in ALLOWED, f"{path.name} imports {module}, which is not allowed in core"
            if root == "sluice":
                assert module == "sluice.core" or module.startswith("sluice.core."), (
                    f"{path.name} imports {module}, outside sluice.core"
                )
