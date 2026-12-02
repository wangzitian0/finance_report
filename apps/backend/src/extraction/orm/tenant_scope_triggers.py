"""PostgreSQL tenant-scope triggers for cross-table financial anchors."""

from __future__ import annotations

from typing import Any

from sqlalchemy import event

from src.database import Base, split_postgresql_ddl


def _pair_trigger_fn(
    fn_name: str,
    v_left: str,
    v_right: str,
    left_sql: str,
    right_sql: str,
    msg: str,
    left_ref: str,
    right_ref: str,
    constraint: str,
) -> str:
    return f"""
CREATE OR REPLACE FUNCTION {fn_name}()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE {v_left} uuid; {v_right} uuid;
BEGIN
    {left_sql}
    {right_sql}
    IF {v_left} IS NULL OR {v_right} IS NULL THEN RETURN NEW; END IF;
    IF {v_left} <> {v_right} THEN
        RAISE EXCEPTION '{msg}', {left_ref}, {right_ref}
            USING ERRCODE = '23514', CONSTRAINT = '{constraint}';
    END IF;
    RETURN NEW;
END;
$$;"""


def _account_scope_fn(fn_name: str, fk_col: str, msg: str, constraint: str) -> str:
    return f"""
CREATE OR REPLACE FUNCTION {fn_name}()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_account_user_id uuid;
BEGIN
    IF NEW.{fk_col} IS NULL THEN RETURN NEW; END IF;
    SELECT user_id INTO v_account_user_id FROM accounts WHERE id = NEW.{fk_col};
    IF v_account_user_id IS NULL THEN RETURN NEW; END IF;
    IF NEW.user_id <> v_account_user_id THEN
        RAISE EXCEPTION '{msg}', NEW.id, NEW.{fk_col}
            USING ERRCODE = '23514', CONSTRAINT = '{constraint}';
    END IF;
    RETURN NEW;
END;
$$;"""


_PAIR_SPECS = (
    (
        "reconciliation_match_journal_entries",
        "trg_reconciliation_match_journal_entries_same_user",
        "fr_validate_reconciliation_match_journal_entry_user",
        "v_match_user_id",
        "v_entry_user_id",
        "SELECT atomic.user_id INTO v_match_user_id FROM reconciliation_matches match JOIN atomic_transactions atomic ON atomic.id = match.atomic_txn_id WHERE match.id = NEW.match_id;",
        "SELECT entry.user_id INTO v_entry_user_id FROM journal_entries entry WHERE entry.id = NEW.journal_entry_id;",
        "reconciliation match % cannot link cross-user journal entry %",
        "NEW.match_id",
        "NEW.journal_entry_id",
        "ck_reconciliation_match_journal_entries_same_user",
    ),
    (
        "atomic_transaction_source_documents",
        "trg_atomic_transaction_source_documents_same_user",
        "fr_validate_atomic_transaction_source_document_user",
        "v_atomic_user_id",
        "v_document_user_id",
        "SELECT user_id INTO v_atomic_user_id FROM atomic_transactions WHERE id = NEW.atomic_txn_id;",
        "SELECT user_id INTO v_document_user_id FROM uploaded_documents WHERE id = NEW.uploaded_document_id;",
        "atomic transaction % cannot link cross-user uploaded document %",
        "NEW.atomic_txn_id",
        "NEW.uploaded_document_id",
        "ck_atomic_transaction_source_documents_same_user",
    ),
    (
        "atomic_position_source_documents",
        "trg_atomic_position_source_documents_same_user",
        "fr_validate_atomic_position_source_document_user",
        "v_atomic_user_id",
        "v_document_user_id",
        "SELECT user_id INTO v_atomic_user_id FROM atomic_positions WHERE id = NEW.atomic_position_id;",
        "SELECT user_id INTO v_document_user_id FROM uploaded_documents WHERE id = NEW.uploaded_document_id;",
        "atomic position % cannot link cross-user uploaded document %",
        "NEW.atomic_position_id",
        "NEW.uploaded_document_id",
        "ck_atomic_position_source_documents_same_user",
    ),
    (
        "journal_lines",
        "trg_journal_lines_account_same_user",
        "fr_validate_journal_line_account_user",
        "v_entry_user_id",
        "v_account_user_id",
        "SELECT user_id INTO v_entry_user_id FROM journal_entries WHERE id = NEW.journal_entry_id;",
        "SELECT user_id INTO v_account_user_id FROM accounts WHERE id = NEW.account_id;",
        "journal line % cannot reference cross-user account %",
        "NEW.id",
        "NEW.account_id",
        "ck_journal_lines_account_same_user",
    ),
)

_ACCOUNT_SCOPE_SPECS = (
    (
        "statement_summaries",
        "trg_statement_summaries_account_same_user",
        "fr_validate_statement_summary_account_user",
        "account_id",
        "statement summary % cannot reference cross-user account %",
        "ck_statement_summaries_account_same_user",
    ),
    (
        "classification_rules",
        "trg_classification_rules_default_account_same_user",
        "fr_validate_classification_rule_account_user",
        "default_account_id",
        "classification rule % cannot reference cross-user default account %",
        "ck_classification_rules_default_account_same_user",
    ),
)

_CLASSIFICATION_FN_SQL = """
CREATE OR REPLACE FUNCTION fr_validate_transaction_classification_user_scope()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_atomic_user_id uuid; v_rule_user_id uuid; v_account_user_id uuid;
BEGIN
    SELECT user_id INTO v_atomic_user_id FROM atomic_transactions WHERE id = NEW.atomic_txn_id;
    SELECT user_id INTO v_rule_user_id FROM classification_rules WHERE id = NEW.rule_version_id;
    IF v_atomic_user_id IS NOT NULL AND v_rule_user_id IS NOT NULL AND v_atomic_user_id <> v_rule_user_id THEN
        RAISE EXCEPTION 'transaction classification % cannot link cross-user rule %', NEW.id, NEW.rule_version_id
            USING ERRCODE = '23514', CONSTRAINT = 'ck_transaction_classification_rule_same_user';
    END IF;
    IF NEW.account_id IS NULL THEN RETURN NEW; END IF;
    SELECT user_id INTO v_account_user_id FROM accounts WHERE id = NEW.account_id;
    IF v_atomic_user_id IS NOT NULL AND v_account_user_id IS NOT NULL AND v_atomic_user_id <> v_account_user_id THEN
        RAISE EXCEPTION 'transaction classification % cannot reference cross-user account %', NEW.id, NEW.account_id
            USING ERRCODE = '23514', CONSTRAINT = 'ck_transaction_classification_account_same_user';
    END IF;
    RETURN NEW;
END;
$$;"""

_ALL_TRIGGERS = (
    tuple((tbl, trg, fn) for tbl, trg, fn, *_ in _PAIR_SPECS)
    + tuple((tbl, trg, fn) for tbl, trg, fn, *_ in _ACCOUNT_SCOPE_SPECS)
    + (
        (
            "transaction_classification",
            "trg_transaction_classification_user_scope",
            "fr_validate_transaction_classification_user_scope",
        ),
    )
)

_AUDIT_ANCHOR_SCOPE_SQL = "\n".join(
    [
        *(
            _pair_trigger_fn(fn, vl, vr, l_sql, r_sql, msg, l_ref, r_ref, ck)
            for _, _, fn, vl, vr, l_sql, r_sql, msg, l_ref, r_ref, ck in _PAIR_SPECS
        ),
        *(_account_scope_fn(fn, fk, msg, ck) for _, _, fn, fk, msg, ck in _ACCOUNT_SCOPE_SPECS),
        _CLASSIFICATION_FN_SQL,
        *(
            f"DROP TRIGGER IF EXISTS {trg} ON {tbl};\n"
            f"CREATE TRIGGER {trg} BEFORE INSERT OR UPDATE ON {tbl} FOR EACH ROW EXECUTE FUNCTION {fn}();"
            for tbl, trg, fn in _ALL_TRIGGERS
        ),
    ]
)


def _install_audit_anchor_scope_ddl(target: Any, connection: Any, **_: Any) -> None:
    _ = target
    if connection.dialect.name != "postgresql":
        return
    for statement in split_postgresql_ddl(_AUDIT_ANCHOR_SCOPE_SQL):
        connection.exec_driver_sql(statement)


event.listen(Base.metadata, "after_create", _install_audit_anchor_scope_ddl)
