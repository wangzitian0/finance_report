import json
import pytest
from sqlalchemy.dialects.postgresql import dialect
import src.extraction as extraction
import src.reconciliation as reconciliation
from src.extraction.orm.layer1 import UploadedDocument
from src.extraction.orm.layer2 import AtomicTransaction
from src.extraction.orm.statement_summary import StatementSummary
from src.reconciliation.orm.classification import ClassificationRule, TransactionClassification

_ORM_MODELS = {
    "UploadedDocument": UploadedDocument,
    "AtomicTransaction": AtomicTransaction,
    "StatementSummary": StatementSummary,
    "ClassificationRule": ClassificationRule,
    "TransactionClassification": TransactionClassification,
}

pytestmark = pytest.mark.no_db


@pytest.mark.parametrize(
    "domain,name,model,column,type_name,values",
    [
        (
            "extraction",
            "DocumentType",
            "UploadedDocument",
            "document_type",
            "document_type_enum",
            ["bank_statement", "brokerage_statement", "esop_grant", "property_appraisal"],
        ),
        (
            "extraction",
            "DocumentStatus",
            "UploadedDocument",
            "status",
            "document_status_enum",
            ["uploaded", "processing", "completed", "failed", "retired"],
        ),
        (
            "extraction",
            "TransactionDirection",
            "AtomicTransaction",
            "direction",
            "transaction_direction_enum",
            ["IN", "OUT"],
        ),
        (
            "reconciliation",
            "RuleType",
            "ClassificationRule",
            "rule_type",
            "rule_type_enum",
            ["keyword_match", "regex_match", "ml_model"],
        ),
        (
            "reconciliation",
            "ClassificationStatus",
            "TransactionClassification",
            "status",
            "classification_status_enum",
            ["draft", "applied", "superseded"],
        ),
        (
            "extraction",
            "BankStatementStatus",
            "StatementSummary",
            "status",
            "statement_summary_status_enum",
            ["uploaded", "parsing", "parsed", "approved", "rejected", "retired"],
        ),
        (
            "extraction",
            "Stage1Status",
            "StatementSummary",
            "stage1_status",
            "statement_summary_stage1_status_enum",
            ["pending_review", "approved", "rejected", "edited"],
        ),
    ],
)
def test_source_enum_persistence_compatibility(domain, name, model, column, type_name, values):
    from src.extraction.base import source_vocabulary
    from src.reconciliation.base import classification_vocabulary

    pkg = extraction if domain == "extraction" else reconciliation
    vocab = source_vocabulary if domain == "extraction" else classification_vocabulary
    enum = getattr(vocab, name)
    assert getattr(pkg, name) is enum
    sql_type = _ORM_MODELS[model].__table__.c[column].type
    assert sql_type.enum_class is enum
    assert sql_type.name == type_name
    assert sql_type.enums == values
    bind = sql_type.bind_processor(dialect())
    restore = sql_type.result_processor(dialect(), None)
    for value in values:
        member = enum(value)
        assert bind(member) == value
        assert restore(value) is member
        assert json.loads(json.dumps(member)) == value
