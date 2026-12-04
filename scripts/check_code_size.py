"""Enforce the production source size limits from the project rules."""

import ast
from pathlib import Path


def main() -> int:
    source = Path(__file__).resolve().parents[1] / "cloud_idaas" / "core"
    failures = []
    for path in sorted(source.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if len(text.splitlines()) > 500:
            failures.append(f"{path}: file exceeds 500 lines")
        for node in ast.walk(ast.parse(text, filename=str(path))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                limit = 800 if isinstance(node, ast.ClassDef) else 80
                length = node.end_lineno - node.lineno + 1
                if length > limit:
                    failures.append(f"{path}:{node.lineno}: {node.name} has {length} lines (limit {limit})")
    for failure in failures:
        print(failure)
    if not failures:
        print("Production source size checks passed")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
