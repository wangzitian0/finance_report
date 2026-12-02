from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
_DROPPED_LLM_TABLES = ("llm_providers", "llm_scene_bindings")
_DROPPED_EVIDENCE_TABLES = ("evidence_nodes", "evidence_edges")
_DROPPED_LLM_ENUMS = ("llm_protocol_family_enum", "llm_scene_enum", "llm_reasoning_effort_enum")


def test_missing_migrations_check():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    schema_block = workflow.split("  schema-migrations:", 1)[1].split("  backend:", 1)[0]
    assert "schema-migrations" in workflow
    assert "postgres:" in schema_block
    assert "uv run --frozen alembic upgrade head" in schema_block or "uv run alembic upgrade head" in schema_block
    assert "uv run --frozen alembic check" in schema_block or "uv run alembic check" in schema_block


@pytest.mark.no_db
def test_no_orm_model_maps_the_dropped_tables() -> None:
    import src.orm_registry  # noqa: F401
    from src.database import Base

    assert not (set(_DROPPED_LLM_TABLES) | set(_DROPPED_EVIDENCE_TABLES)) & set(Base.metadata.tables)
    assert not set(_DROPPED_LLM_ENUMS) & {
        c.type.name for t in Base.metadata.tables.values() for c in t.columns if hasattr(c.type, "name")
    }
