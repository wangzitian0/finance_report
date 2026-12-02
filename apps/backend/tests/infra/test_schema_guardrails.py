from pathlib import Path
import pytest
from sqlalchemy.types import Enum
import src.orm_registry
from src.database import Base, get_test_session_maker

get_all_models = lambda: [mapper.class_ for mapper in Base.registry.mappers]


def test_enums_have_explicit_names():
    models_to_check = get_all_models()
    assert any((model.__name__ == "User" for model in models_to_check)), (
        "known mapped classes missing — the enum guardrail is scanning nothing"
    )
    violations = []
    [
        [
            (violations.append(f"{model.__name__}.{column.name}") if column.type.name is None else None)
            if isinstance(column.type, Enum)
            else None
            for column in model.__mapper__.columns
        ]
        for model in models_to_check
    ]
    assert not violations, (
        f"The following Enum columns lack an explicit 'name=' parameter:\n{violations}\nPlease add name='enum_name' to the Enum definition."
    )


def test_migration_filenames_length():
    backend_root = Path(__file__).resolve().parents[2]
    migrations_dir = backend_root / "migrations" / "versions"
    assert migrations_dir.is_dir(), f"Missing migrations dir: {migrations_dir}"
    violations = []
    [violations.append(file.name) if len(file.name) > 120 else None for file in migrations_dir.glob("*.py")]
    assert not violations, (
        f"The following migration filenames are too long (>120 chars):\n{violations}\nPlease rename them to be shorter."
    )


@pytest.mark.no_db
def test_no_db_marker_skips_database_session_patch(request):
    """Verify @pytest.mark.no_db skips DB engine setup and test session maker patching."""
    assert "db_engine" not in request.fixturenames
    assert "_schema_engine" not in request.fixturenames
    assert get_test_session_maker() is None


@pytest.mark.no_db
def test_extract_dirty_table_handles_comments_schemas_ctes_and_merges():
    from tests._support.db_isolation import extract_dirty_table

    known = frozenset({"users", "accounts"})
    assert extract_dirty_table("SELECT * FROM users", known) is None
    assert extract_dirty_table("WITH x AS (SELECT 1) SELECT * FROM x", known) is None
    assert extract_dirty_table('INSERT INTO "public"."users" (id) VALUES (1)', known) == "users"
    assert (
        extract_dirty_table("-- leading comment\n/* block */\nUPDATE public.accounts SET name = 'a'", known)
        == "accounts"
    )
    assert extract_dirty_table("WITH d AS (DELETE FROM users RETURNING id) SELECT * FROM d", known) == "__ALL__"
    assert extract_dirty_table("MERGE INTO users USING src ON ...", known) == "__ALL__"
    assert extract_dirty_table("TRUNCATE TABLE users, accounts", known) == "__ALL__"
    assert extract_dirty_table("INSERT INTO unknown_table VALUES (1)", known) == "__ALL__"


_DROPPED_LLM_TABLES = ("llm_providers", "llm_scene_bindings")
_DROPPED_EVIDENCE_TABLES = ("evidence_nodes", "evidence_edges")
_DROPPED_LLM_ENUMS = ("llm_protocol_family_enum", "llm_scene_enum", "llm_reasoning_effort_enum")


@pytest.mark.no_db
def test_no_orm_model_maps_the_dropped_tables() -> None:
    assert not (set(_DROPPED_LLM_TABLES) | set(_DROPPED_EVIDENCE_TABLES)) & set(Base.metadata.tables)
    assert not set(_DROPPED_LLM_ENUMS) & {
        c.type.name for t in Base.metadata.tables.values() for c in t.columns if hasattr(c.type, "name")
    }
