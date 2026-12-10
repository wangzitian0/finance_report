import ast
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


@pytest.mark.no_db
def test_no_db_marker_skips_database_session_patch(request):
    """Verify @pytest.mark.no_db skips DB engine setup and test session maker patching."""
    assert "db_engine" not in request.fixturenames
    assert "_schema_engine" not in request.fixturenames
    assert get_test_session_maker() is None


@pytest.mark.no_db
def test_extract_dirty_table_handles_comments_schemas_ctes_and_merges():
    from common.testing.db_isolation import extract_dirty_table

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

    repo_root = Path(__file__).resolve().parents[4]
    offenders: list[str] = []
    for path in sorted((repo_root / "apps/backend/src").rglob("*.py")):
        rel = path.relative_to(repo_root).as_posix()
        if rel in {
            "apps/backend/src/extraction/orm/retired_evidence_graph.py",
            "apps/backend/src/extraction/__init__.py",
        }:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (
                node.module == "src.extraction.orm.retired_evidence_graph"
                or any(a.name in {"EvidenceNode", "EvidenceEdge"} for a in node.names)
            ):
                offenders.append(f"{rel}:{node.lineno}")
            elif isinstance(node, ast.Import) and any("retired_evidence_graph" in a.name for a in node.names):
                offenders.append(f"{rel}:{node.lineno}")
    assert offenders == [], f"Unexpected Evidence Graph imports: {offenders}"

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

    repo_root = Path(__file__).resolve().parents[4]
    offenders: list[str] = []
    for path in sorted((repo_root / "apps/backend/src").rglob("*.py")):
        rel = path.relative_to(repo_root).as_posix()
        if rel in {
            "apps/backend/src/ledger/orm/retired_journal_audit_log.py",
            "apps/backend/src/ledger/__init__.py",
        }:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (
                node.module == "src.ledger.orm.retired_journal_audit_log"
                or any(a.name == "JournalAuditLog" for a in node.names)
            ):
                offenders.append(f"{rel}:{node.lineno}")
            elif isinstance(node, ast.Import) and any("retired_journal_audit_log" in a.name for a in node.names):
                offenders.append(f"{rel}:{node.lineno}")
    assert offenders == [], f"Unexpected JournalAuditLog imports: {offenders}"

    with pytest.raises(RuntimeError, match="retired"):
        _reject_retired_write(None, None, _RetiredJournalAuditLog())


_MOVED_SYMBOLS = frozenset({"ManagedPosition", "PositionStatus", "CostBasisMethod"})


@pytest.mark.no_db
def test_portfolio_managed_position_ownership() -> None:
    """ManagedPosition, PositionStatus, and CostBasisMethod live in portfolio, not extraction."""
    import src.extraction as extraction_pkg

    repo_root = Path(__file__).resolve().parents[4]
    assert not (repo_root / "apps/backend/src/extraction/orm/layer3.py").exists()
    assert ManagedPosition.__tablename__ == "managed_positions"
    assert Base.metadata.tables["managed_positions"] is ManagedPosition.__table__
    assert ManagedPosition.__module__ == "src.portfolio.orm.portfolio"
    assert PositionStatus.__module__ == "src.portfolio.base.types"
    assert CostBasisMethod.__module__ == "src.portfolio.base.types"

    for sym in _MOVED_SYMBOLS:
        assert not hasattr(extraction_pkg, sym), f"src.extraction still exports {sym}"

    offenders: list[str] = []
    for search_root in (repo_root / "apps/backend/src", repo_root / "apps/backend/tests"):
        for path in sorted(search_root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            rel = path.relative_to(repo_root).as_posix()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module in {
                    "src.extraction",
                    "src.extraction.orm.layer3",
                }:
                    for alias in node.names:
                        if alias.name in _MOVED_SYMBOLS or alias.name == "*":
                            offenders.append(f"{rel}:{node.lineno} imports {alias.name} from {node.module}")
    assert offenders == [], f"Unexpected extraction imports of portfolio position symbols: {offenders}"


def _dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else None
    return None


@pytest.mark.no_db
def test_pricing_manualvaluation_10_pricing_owns_the_manual_valuation_mapping() -> None:
    repo_root = Path(__file__).resolve().parents[4]
    assert (
        ManualValuationSnapshot.__tablename__,
        Base.metadata.tables["manual_valuation_snapshots"] is ManualValuationSnapshot.__table__,
    ) == ("manual_valuation_snapshots", True)
    offenders: set[str] = set()
    for path in (repo_root / "apps/backend/src").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "layer3" not in text:
            continue
        tree = ast.parse(text, filename=str(path))
        aliases: set[str] = set()
        rel = path.relative_to(repo_root).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                aliases.update(a.asname or a.name for a in node.names if a.name == "src.extraction.orm.layer3")
            elif isinstance(node, ast.ImportFrom):
                if node.module == "src.extraction.orm.layer3" and any(
                    a.name == "*" or a.name.startswith("ManualValuation") for a in node.names
                ):
                    offenders.add(rel)
                if node.module == "src.extraction.orm":
                    aliases.update(a.asname or a.name for a in node.names if a.name == "layer3")
            elif (
                isinstance(node, ast.Attribute)
                and (q := _dotted_name(node))
                and any(q.startswith(f"{b}.ManualValuation") for b in aliases)
            ):
                offenders.add(rel)
    assert offenders == set()


@pytest.mark.no_db
def test_reconciliation_classification_correction_feedback_fx_ownership() -> None:
    """Classification, AI feedback, correction logs, and FX conversions belong to reconciliation."""
    import src.extraction as extraction_pkg
    import src.pricing as pricing_pkg
    from src.reconciliation.orm.ai_feedback import AiFeedback
    from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification
    from src.reconciliation.orm.correction import CorrectionLog
    from src.reconciliation.orm.fx_conversion import FxConversion

    expected = (
        (ClassificationRule, "classification_rules", "src.reconciliation.orm.classification", extraction_pkg),
        (
            TransactionClassification,
            "transaction_classification",
            "src.reconciliation.orm.classification",
            extraction_pkg,
        ),
        (AiFeedback, "ai_feedback", "src.reconciliation.orm.ai_feedback", extraction_pkg),
        (CorrectionLog, "correction_logs", "src.reconciliation.orm.correction", extraction_pkg),
        (FxConversion, "fx_conversions", "src.reconciliation.orm.fx_conversion", pricing_pkg),
    )
    for model_cls, table_name, module_name, old_pkg in expected:
        assert model_cls.__tablename__ == table_name
        assert Base.metadata.tables[table_name] is model_cls.__table__
        assert model_cls.__module__ == module_name
        assert not hasattr(old_pkg, model_cls.__name__), f"{old_pkg.__name__} still exports {model_cls.__name__}"


@pytest.mark.no_db
def test_workflow_cqrs_read_projection_invariants() -> None:
    """workflow is an L3 CQRS read projection owning zero FKs to write tables and zero inbound write-domain edges."""
    from common.meta.base.layering import CQRS_PROJECTION_PACKAGES, PACKAGE_LAYER

    assert CQRS_PROJECTION_PACKAGES == frozenset({"workflow"})
    assert PACKAGE_LAYER["workflow"] == "domain"

    allowed_fk_targets = frozenset({"users", "workflow_sessions", "workflow_events", "workflow_sync_states"})
    workflow_tables = [t for name, t in Base.metadata.tables.items() if name.startswith("workflow_")]
    assert {t.name for t in workflow_tables} == {"workflow_sessions", "workflow_events", "workflow_sync_states"}
    fk_violations = [
        f"{t.name}.{fk.column.table.name}"
        for t in workflow_tables
        for fk in t.foreign_keys
        if fk.column.table.name not in allowed_fk_targets
    ]
    assert fk_violations == [], f"Unexpected CQRS FK dependencies: {fk_violations}"

    repo_root = Path(__file__).resolve().parents[4]
    write_domains = ("identity", "ledger", "extraction", "reconciliation", "portfolio", "pricing", "reporting")
    inbound_violations: list[str] = []
    for pkg in write_domains:
        for path in sorted((repo_root / "apps/backend/src" / pkg).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.module
                    and (node.module == "src.workflow" or node.module.startswith("src.workflow."))
                ):
                    inbound_violations.append(f"{path.relative_to(repo_root).as_posix()}:{node.lineno}")
                elif isinstance(node, ast.Import) and any(
                    a.name == "src.workflow" or a.name.startswith("src.workflow.") for a in node.names
                ):
                    inbound_violations.append(f"{path.relative_to(repo_root).as_posix()}:{node.lineno}")
    assert inbound_violations == [], (
        f"Write-model domains must not import workflow CQRS projection: {inbound_violations}"
    )


@pytest.mark.no_db
def test_orm_registry_and_root_all_orm_export_guardrail() -> None:
    """Explicit orm_registry registers all 50 tables and cleaned package roots export zero ORM tables."""
    import importlib

    import src.extraction as extraction_pkg
    import src.ledger as ledger_pkg

    assert len(Base.metadata.tables) == 50
    assert {"counter_tally", "report_snapshots", "users", "outbox"} <= set(Base.metadata.tables)
    assert "JournalAuditLog" not in ledger_pkg.__all__
    assert not hasattr(ledger_pkg, "JournalLine")
    assert not hasattr(ledger_pkg, "_OpeningPositionRecord")
    assert "AtomicPosition" not in extraction_pkg.__all__
    for hidden_attr in (
        "AtomicPosition",
        "AtomicTransaction",
        "ReviewedStatementEnvelope",
        "StatementExtractionResultRecord",
        "_StatementRun",
        "_BankCustodyBinding",
    ):
        assert not hasattr(extraction_pkg, hidden_attr), f"Unexpected ORM attr on src.extraction: {hidden_attr}"

    cleaned = (
        "advisor",
        "audit",
        "extraction",
        "identity",
        "ledger",
        "platform",
        "portfolio",
        "pricing",
        "reconciliation",
        "reporting",
        "workflow",
    )
    leaks: list[str] = []
    for pkg_name in cleaned:
        pkg = importlib.import_module(f"src.{pkg_name}")
        for sym in getattr(pkg, "__all__", ()):
            val = getattr(pkg, sym)
            if isinstance(val, type) and issubclass(val, Base) and hasattr(val, "__tablename__"):
                leaks.append(f"src.{pkg_name}.{sym}")
    assert leaks == [], f"Unexpected ORM table exports in package __all__: {leaks}"
