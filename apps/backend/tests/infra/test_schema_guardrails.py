from pathlib import Path
import pytest
from sqlalchemy.types import Enum
import src.orm_registry
from src.database import Base, get_test_session_maker
from src.portfolio import CostBasisMethod, PositionStatus
from src.portfolio.orm.portfolio import ManagedPosition
from src.pricing.orm.manual_valuation import ManualValuationSnapshot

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


_DROPPED_LLM_TABLES = ("llm_providers", "llm_scene_bindings")
_DROPPED_LLM_ENUMS = ("llm_protocol_family_enum", "llm_scene_enum", "llm_reasoning_effort_enum")


@pytest.mark.no_db
def test_no_orm_model_maps_the_dropped_tables() -> None:
    assert not set(_DROPPED_LLM_TABLES) & set(Base.metadata.tables)
    assert not set(_DROPPED_LLM_ENUMS) & {
        c.type.name for t in Base.metadata.tables.values() for c in t.columns if hasattr(c.type, "name")
    }


@pytest.mark.no_db
def test_retired_evidence_graph_tables_are_dormant_expand_contract_tombstones() -> None:
    import src.extraction as extraction_pkg
    from src.extraction.orm.retired_evidence_graph import _RetiredEvidenceNode, _reject_retired_write

    assert {"evidence_nodes", "evidence_edges"} <= set(Base.metadata.tables)
    assert not hasattr(extraction_pkg, "EvidenceNode")
    assert not hasattr(extraction_pkg, "EvidenceEdge")

    with pytest.raises(RuntimeError, match="retired"):
        _reject_retired_write(None, None, _RetiredEvidenceNode())


@pytest.mark.no_db
def test_retired_journal_audit_log_is_dormant_expand_contract_tombstone() -> None:
    import src.ledger as ledger_pkg
    from src.ledger.orm import journal as journal_orm
    from src.ledger.orm.retired_journal_audit_log import _RetiredJournalAuditLog, _reject_retired_write

    assert "journal_audit_log" in Base.metadata.tables
    assert not hasattr(ledger_pkg, "JournalAuditLog")
    assert not hasattr(journal_orm, "JournalAuditLog")

    with pytest.raises(RuntimeError, match="retired"):
        _reject_retired_write(None, None, _RetiredJournalAuditLog())
