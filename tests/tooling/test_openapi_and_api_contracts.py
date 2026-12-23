"""OpenAPI specification, API types, generated references, vectors, and cross-layer contracts."""

from __future__ import annotations

import importlib
import json
import runpy
import sys
from pathlib import Path

import pytest

from common.platform import api_response_vectors as arv_impl
from common.platform import generate_api_reference
from common.platform import generate_openapi_spec as gen
from common.testing import preflight


def test_openapi_generator_emits_deterministic_schema(monkeypatch) -> None:
    """"""
    fake = {
        "openapi": "3.1.0",
        "paths": {"/accounts": {"get": {"responses": {"200": {}}}}},
        "components": {"schemas": {"ErrorResponse": {"type": "object"}}},
    }
    monkeypatch.setattr(gen, "load_openapi", lambda: fake)
    rendered = gen.generate()
    assert rendered == gen.render(fake)
    assert rendered.endswith("\n")
    assert '"ErrorResponse"' in rendered
    assert gen.render(fake) == gen.render(dict(reversed(list(fake.items()))))


def test_openapi_staleness_gate_and_json_pointer_diff(
    monkeypatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """"""
    output = tmp_path / "openapi.json"
    monkeypatch.setattr(gen, "generate", lambda: '{"openapi": "3.1.0"}\n')
    output.write_text('{"openapi": "3.1.0"}\n', encoding="utf-8")
    assert gen.main(["--output", str(output), "--check"]) == 0

    output.write_text('{"openapi": "3.0.0"}\n', encoding="utf-8")
    assert gen.main(["--output", str(output), "--check"]) == 1
    assert "stale" in capsys.readouterr().err

    current = {"paths": {"/api/health": {"get": {"description": "old"}}}}
    rendered = {"paths": {"/api/health": {"get": {"description": "new"}}}}
    assert gen.diff_json_paths(current, rendered) == [
        "/paths/~1api~1health/get/description"
    ]

    large_doc = {
        "openapi": "3.1.0",
        "info": {"title": "Test API", "version": "1.0.0"},
        "paths": {
            f"/items/{i}": {
                "get": {
                    "description": f"Description for item {i}",
                    "responses": {"200": {"description": f"Success {i}"}},
                }
            }
            for i in range(500)
        },
    }
    large_rendered = gen.render(large_doc)
    assert len(large_rendered) > 50000
    modified_doc = dict(large_doc)
    modified_doc["paths"] = dict(large_doc["paths"])
    modified_doc["paths"]["/items/42"] = {
        "get": {
            "description": "Changed description",
            "responses": {"200": {"description": "Success 42"}},
        }
    }
    output.write_text(gen.render(modified_doc), encoding="utf-8")
    monkeypatch.setattr(gen, "generate", lambda: large_rendered)
    exit_code = gen.main(["--output", str(output), "--check"])
    assert exit_code == 1
    err = capsys.readouterr().err
    assert "committed openapi.json is stale" in err
    assert "/paths/~1items~142/get/description" in err
    assert len(err) < 1000


def test_api_response_vectors_committed_and_cli(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """"""
    files = arv_impl.build_vector_files()
    assert len(files) == 3
    for path, payload in files.items():
        assert path.exists(), f"missing committed vector file: {path}"
        assert json.loads(path.read_text(encoding="utf-8")) == payload, (
            f"{path} drifted from common.platform.api_response_vectors output"
        )

    target = tmp_path / "pkg" / "conformance" / "vectors.json"
    monkeypatch.setattr(arv_impl, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(arv_impl, "build_vector_files", lambda: {target: {"probe": 1}})
    assert arv_impl.main() == 0
    assert json.loads(target.read_text(encoding="utf-8")) == {"probe": 1}
    assert capsys.readouterr().out.strip().startswith("wrote ")

    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(arv_impl.__file__), run_name="__main__")
    assert exc.value.code == 0

    backend_root = str(arv_impl.BACKEND_ROOT)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != backend_root])
    importlib.reload(arv_impl)
    assert backend_root in sys.path


def test_a_stale_or_missing_api_reference_fails_the_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gate = next(c for c in preflight.CHECKS if c.name == "api-reference")
    assert any("--check" in command for command in gate.commands)
    monkeypatch.setattr(generate_api_reference, "generate", lambda: "# API\n")
    target = tmp_path / "api.md"
    check = ["--output", str(target), "--check"]
    assert generate_api_reference.main(check) == 1
    target.write_text("# Old\n", encoding="utf-8")
    assert generate_api_reference.main(check) == 1
    target.write_text("# API\n", encoding="utf-8")
    assert generate_api_reference.main(check) == 0
