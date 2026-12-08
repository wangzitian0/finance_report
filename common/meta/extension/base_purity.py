"""Pure AST discovery of forbidden dependencies in package ``base`` layers."""

from __future__ import annotations

import ast
from pathlib import Path

from common.meta.base.gate_util import parse_ast_cached
from common.meta.extension.app_boundary import _resolve_relative_module

FORBIDDEN_SEGMENTS = frozenset({"orm", "observability", "database", "session"})
FORBIDDEN_MODULES = frozenset({"sqlalchemy", "httpx", "requests", "aiohttp"})


def _forbidden(module: str) -> bool:
    parts = module.split(".")
    return (
        parts[0] in FORBIDDEN_MODULES
        or module == "src.config"
        or any(part in FORBIDDEN_SEGMENTS for part in parts)
    )


def discover_impurities(backend_src: Path) -> list[str]:
    """Return canonical forbidden import statements under production ``*/base``."""
    findings: list[str] = []
    for path in sorted(backend_src.glob("*/base/**/*.py")):
        rel = path.relative_to(backend_src)
        try:
            tree = parse_ast_cached(path)
        except SyntaxError as exc:
            findings.append(f"{rel}::syntax-error::{exc.msg}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                resolved = (
                    _resolve_relative_module(backend_src, path, node.level, node.module)
                    if node.level > 0
                    else node.module
                )
                if resolved and _forbidden(resolved):
                    names = ", ".join(alias.name for alias in node.names)
                    findings.append(f"{rel}::from {resolved} import {names}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if _forbidden(alias.name):
                        findings.append(f"{rel}::import {alias.name}")
            elif isinstance(node, ast.Call):
                fn = node.func
                fn_name = (
                    fn.id
                    if isinstance(fn, ast.Name)
                    else (fn.attr if isinstance(fn, ast.Attribute) else "")
                )
                if fn_name in {"import_module", "__import__"}:
                    arg = (
                        node.args[0].value
                        if node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                        else "<dynamic>"
                    )
                    findings.append(f"{rel}::dynamic {arg}")
    return sorted(set(findings))
