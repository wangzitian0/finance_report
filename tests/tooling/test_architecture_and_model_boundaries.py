"""Package layer boundaries, tier imports, dependency graph, base purity, and banned models."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from common.meta.extension import check_app_boundary
from common.meta.extension import check_tier_imports as tier_gate
from common.meta.extension.app_boundary import (
    APP_ENTRYPOINT_MODULES,
    APP_REMAINDER_SUBDIRS,
    cross_boundary_edges,
    discover_cross_domain_orm_imports,
    discover_l3_peer_internal_imports,
    discover_l4_inline_sql_imports,
    discover_layer_rank_violations,
    discover_private_root_exports,
    discover_root_orm_exports,
    l4_deep_import_edges,
    shrink_only_violations,
)
from common.meta.extension.base_purity import discover_impurities
from common.meta.extension.check_base_purity import BASELINE_BASE_IMPURITIES
from common.meta.extension.check_base_purity import violations as base_purity_violations

from common.testing import preflight

ROOT = Path(__file__).resolve().parents[2]
BANNED_MODEL_RE = preflight.BANNED_MODEL_RE
RECORDED_DATA = preflight.RECORDED_DATA_PREFIX


def _make_pkg(
    backend_src: Path, name: str, all_symbols: list[str], internal_body: str = ""
) -> None:
    pkg = backend_src / name
    (pkg / "extension").mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(f"__all__ = {all_symbols!r}\n", encoding="utf-8")
    (pkg / "extension" / "internal.py").write_text(
        internal_body or "SECRET = 1\n", encoding="utf-8"
    )


def test_AC26_7_1_tier_imports_real_and_synthetic(tmp_path: Path) -> None:
    """"""
    assert tier_gate.missing_protected_globs(ROOT) == []
    assert tier_gate.resolve_protected_files(ROOT), "protected set resolved to nothing"
    assert tier_gate.violations(ROOT) == []
    assert tier_gate.main(["--repo-root", str(ROOT)]) == 0

    for source, expected in (
        (
            "from src.llm.extension.client import LLMClient\n\ndef calc():\n    return 1\n",
            [("src.llm.extension.client", "src.llm")],
        ),
        ("import anthropic\n", [("anthropic", "anthropic")]),
        (
            "from apps.backend.src.llm.extension.factory import make\n",
            [("apps.backend.src.llm.extension.factory", "apps.backend.src.llm")],
        ),
        ("from src import llm\n", [("src.llm", "src.llm")]),
        (
            "from apps.backend.src import llm\n",
            [("apps.backend.src.llm", "apps.backend.src.llm")],
        ),
        (
            "from decimal import Decimal\nfrom src.audit.money.money import Money\nimport src.reporting.extension.reporting_calc as calc\n",
            [],
        ),
        ("import src.llmx\nfrom src.llm_helpers import noop\nimport openairy\n", []),
    ):
        assert tier_gate.forbidden_imports_in_source(source) == expected

    money_dir = tmp_path / "apps" / "backend" / "src" / "audit" / "money"
    money_dir.mkdir(parents=True)
    (money_dir / "money.py").write_text(
        "from src.llm.extension.client import LLMClient\n", encoding="utf-8"
    )
    for glob in tier_gate.PROTECTED_MODULE_GLOBS:
        target = tmp_path / glob.replace("/**/*.py", "/__init__.py")
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text("from decimal import Decimal\n", encoding="utf-8")
    assert tier_gate.missing_protected_globs(tmp_path) == []
    found = tier_gate.violations(tmp_path)
    assert (
        "apps/backend/src/audit/money/money.py",
        "src.llm.extension.client",
        "src.llm",
    ) in found
    assert tier_gate.main(["--repo-root", str(tmp_path)]) == 1

    empty_root = tmp_path / "_empty"
    empty_root.mkdir()
    assert set(tier_gate.missing_protected_globs(empty_root)) == set(
        tier_gate.PROTECTED_MODULE_GLOBS
    )
    assert tier_gate.main(["--repo-root", str(empty_root)]) == 1


def test_AC_llm_banned_models_1_no_tracked_file_names_glm_4_6v(
    tmp_path: Path,
) -> None:
    """"""
    (tmp_path / "apps/backend/src").mkdir(parents=True)
    (tmp_path / "apps/backend/src/ok.py").write_text(
        "MODEL = 'glm-5.3-flash'\n", encoding="utf-8"
    )
    (tmp_path / "docs").mkdir(parents=True)
    banned_model = "glm-" + "4.6v"
    (tmp_path / "docs/bad.md").write_text(
        f"legacy {banned_model} reference\n", encoding="utf-8"
    )
    (tmp_path / "docs/untracked.md").write_text(
        f"untracked {banned_model} reference\n", encoding="utf-8"
    )
    (tmp_path / "assets").mkdir(parents=True)
    (tmp_path / "assets/sample.png").write_bytes(b"\x89PNG\r\n")
    truth_dir = tmp_path / "tests/fixtures/readings/ground_truth"
    truth_dir.mkdir(parents=True)
    (truth_dir / "sample.truth.json").write_text(
        f'{{"model": "{banned_model}"}}\n', encoding="utf-8"
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "add",
            "apps/backend/src/ok.py",
            "docs/bad.md",
            "assets/sample.png",
            "tests/fixtures/readings/ground_truth/sample.truth.json",
        ],
        cwd=tmp_path,
        check=True,
    )
    tracked, live_hits, exempt = preflight.find_banned_model_hits(tmp_path)
    assert set(tracked) == {
        "apps/backend/src/ok.py",
        "docs/bad.md",
        "tests/fixtures/readings/ground_truth/sample.truth.json",
    }
    assert live_hits == {"docs/bad.md": [1]}
    assert exempt == {"tests/fixtures/readings/ground_truth/sample.truth.json"}

    for prefix, suffix in (
        ("glm-", "4.6v"),
        ("GLM-", "4.6V"),
        ("glm-", "4.6V"),
        ("glm", "4.6v"),
        ("zai/glm-", "4.6v"),
        ("openai/GLM-", "4.6V"),
    ):
        spelling = f"{prefix}{suffix}"
        assert BANNED_MODEL_RE.search(spelling), spelling
    for allowed in (
        "glm-4.5v",
        "glm-5.3-flash",
        "glm-5.2",
        "glm-4.6",
        "test-vision-model",
        "gpt-4o",
    ):
        assert not BANNED_MODEL_RE.search(allowed), allowed


def test_AC_meta_dependency_governance_3_app_boundary_and_l4_deep_imports(
    tmp_path: Path, monkeypatch
) -> None:
    """"""
    src = tmp_path / "apps/backend/src"
    (src / "services").mkdir(parents=True)
    _make_pkg(src, "extraction", ["PublicThing"])
    (src / "services" / "leaky.py").write_text(
        "from src.extraction.extension.internal import SECRET\n", encoding="utf-8"
    )
    edges = cross_boundary_edges(
        backend_src=src,
        carved={"extraction": "extraction"},
        published={"extraction": {"PublicThing"}},
        repo_root=tmp_path,
    )
    assert any(e.startswith("in::") and "SECRET" in e for e in edges)

    ok_tmp = tmp_path / "_ok"
    ok_src = ok_tmp / "apps/backend/src"
    (ok_src / "services").mkdir(parents=True)
    _make_pkg(ok_src, "extraction", ["PublicThing"])
    (ok_src / "services" / "ok.py").write_text(
        "from src.extraction import PublicThing\n", encoding="utf-8"
    )
    assert (
        cross_boundary_edges(
            backend_src=ok_src,
            carved={"extraction": "extraction"},
            published={"extraction": {"PublicThing"}},
            repo_root=ok_tmp,
        )
        == []
    )

    deep_src = tmp_path / "_deep/apps/backend/src"
    (deep_src / "routers").mkdir(parents=True)
    (deep_src / "audit").mkdir(parents=True)
    (deep_src / "routers" / "reports.py").write_text(
        "from src.audit.money import Money\n", encoding="utf-8"
    )
    (deep_src / "routers" / "health.py").write_text(
        "from src.audit import Money\n", encoding="utf-8"
    )
    assert l4_deep_import_edges(deep_src, {"audit"}) == [
        "routers/reports.py::from src.audit.money import Money"
    ]
    (deep_src / "routers" / "imports.py").write_text(
        "import src.audit.money\n", encoding="utf-8"
    )
    assert l4_deep_import_edges(deep_src, {"audit"}) == [
        "routers/imports.py::import src.audit.money",
        "routers/reports.py::from src.audit.money import Money",
    ]

    out_tmp = tmp_path / "_out"
    out_src = out_tmp / "apps/backend/src"
    (out_src / "services").mkdir(parents=True)
    _make_pkg(out_src, "extraction", ["PublicThing"])
    (out_src / "extraction" / "extension" / "reaches_up.py").write_text(
        "from src.services.storage import redact\n", encoding="utf-8"
    )
    out_edges = cross_boundary_edges(
        backend_src=out_src,
        carved={"extraction": "extraction"},
        published={"extraction": {"PublicThing"}},
        repo_root=out_tmp,
    )
    assert any(e.startswith("out::") and "src.services.storage" in e for e in out_edges)

    (out_src / "extraction" / "extension" / "reverse_leak.py").write_text(
        "def run():\n    from src.composition import compose_thing\n    return compose_thing()\n",
        encoding="utf-8",
    )
    comp_edges = cross_boundary_edges(
        backend_src=out_src,
        carved={"extraction": "extraction"},
        published={"extraction": {"PublicThing"}},
        repo_root=out_tmp,
    )
    assert any(
        e.startswith("out::") and "src.composition::compose_thing" in e
        for e in comp_edges
    )

    infra_tmp = tmp_path / "_infra"
    infra_src = infra_tmp / "apps/backend/src"
    (infra_src / "database").mkdir(parents=True)
    _make_pkg(infra_src, "ledger", ["Account"])
    (infra_src / "ledger" / "extension" / "repo.py").write_text(
        "from src.database import get_session\n", encoding="utf-8"
    )
    assert (
        cross_boundary_edges(
            backend_src=infra_src,
            carved={"ledger": "ledger"},
            published={"ledger": {"Account"}},
            repo_root=infra_tmp,
        )
        == []
    )
    (infra_src / "ledger" / "extension" / "bad_schema_import.py").write_text(
        "from src.schemas.account import AccountCreate\n", encoding="utf-8"
    )
    assert cross_boundary_edges(
        backend_src=infra_src,
        carved={"ledger": "ledger"},
        published={"ledger": {"Account"}},
        repo_root=infra_tmp,
    ) == [
        "out::apps/backend/src/ledger/extension/bad_schema_import.py::src.schemas.account::AccountCreate"
    ]

    assert APP_REMAINDER_SUBDIRS == frozenset(
        {"services", "routers", "prompts", "schemas"}
    )
    assert APP_ENTRYPOINT_MODULES == frozenset(
        {"composition", "statement_flow", "main", "deps"}
    )
    assert not (ROOT / "common/meta/data/delivery-layer-baseline.json").exists()

    monkeypatch.setattr(
        check_app_boundary,
        "discover_and_compute_edges",
        lambda _root: [
            "in::apps/backend/src/services/new_leak.py::src.extraction.extension.x::SECRET"
        ],
    )
    monkeypatch.setattr(
        check_app_boundary, "discover_l4_deep_import_edges", lambda _root: []
    )
    assert check_app_boundary.main(["--repo-root", str(tmp_path)]) == 1

    monkeypatch.setattr(
        check_app_boundary, "discover_and_compute_edges", lambda _root: []
    )
    monkeypatch.setattr(
        check_app_boundary,
        "discover_l4_deep_import_edges",
        lambda _root: ["routers/reports.py::from src.audit.money import Money"],
    )
    assert check_app_boundary.main(["--repo-root", str(tmp_path)]) == 1


def test_AC_meta_dependency_governance_4_base_impurity_is_exact(tmp_path: Path) -> None:
    """"""
    src = tmp_path / "apps/backend/src"
    (src / "ledger/base").mkdir(parents=True)
    (src / "ledger/base/rule.py").write_text(
        "from src.ledger.orm.journal import JournalEntry\n", encoding="utf-8"
    )
    (src / "ledger/base/pure.py").write_text(
        "from decimal import Decimal\n", encoding="utf-8"
    )
    assert discover_impurities(src) == [
        "ledger/base/rule.py::from src.ledger.orm.journal import JournalEntry"
    ]
    assert not (ROOT / "common/meta/data/base-purity-baseline.json").exists()
    assert len(BASELINE_BASE_IMPURITIES) == 0

    stale_tmp = tmp_path / "_stale"
    stale_src = stale_tmp / "apps/backend/src/ledger/base"
    stale_src.mkdir(parents=True)
    (stale_src / "rule.py").write_text("import src.config\n", encoding="utf-8")
    baseline = stale_tmp / "baseline.json"
    baseline.write_text(
        json.dumps(["retired/base.py::import src.config"]), encoding="utf-8"
    )
    findings = base_purity_violations(stale_tmp, baseline)
    assert any("new base impurity" in f for f in findings)
    assert any("stale base-purity baseline" in f for f in findings)

    empty_tmp = tmp_path / "_empty_base"
    empty_tmp.mkdir()
    empty_baseline = empty_tmp / "baseline.json"
    empty_baseline.write_text("[]\n", encoding="utf-8")
    assert any(
        "cannot scan package base layers" in f
        for f in base_purity_violations(empty_tmp, empty_baseline)
    )


def test_AC_meta_dependency_governance_5_ddd_shrink_only_guards(
    tmp_path: Path, monkeypatch
) -> None:
    """"""
    ddd_tmp = tmp_path / "_ddd"
    src = ddd_tmp / "apps/backend/src"
    (src / "extraction/orm").mkdir(parents=True)
    (src / "extraction/__init__.py").write_text(
        '__all__ = ["PublicDto", "_secret_helper"]\n', encoding="utf-8"
    )
    (src / "portfolio/extension").mkdir(parents=True)
    (src / "portfolio/__init__.py").write_text("__all__ = []\n", encoding="utf-8")
    (src / "portfolio/extension/reader.py").write_text(
        "from src.extraction.orm.layer2 import AtomicPosition\n", encoding="utf-8"
    )
    (src / "routers").mkdir(parents=True)
    (src / "routers/reports.py").write_text(
        "from sqlalchemy import select\n", encoding="utf-8"
    )
    assert discover_private_root_exports(ddd_tmp) == ["extraction::_secret_helper"]
    assert discover_l3_peer_internal_imports(ddd_tmp) == [
        "portfolio/extension/reader.py::src.extraction.orm.layer2::AtomicPosition"
    ]
    assert discover_l4_inline_sql_imports(ddd_tmp) == [
        "routers/reports.py::sqlalchemy.select"
    ]

    fail_findings = shrink_only_violations(
        "l3-peer-internal-import",
        ["portfolio/extension/new_leak.py::src.extraction.orm.layer2::AtomicPosition"],
        frozenset({"retired/old_leak.py::src.ledger.orm.journal::JournalEntry"}),
    )
    assert any("new l3-peer-internal-import" in msg for msg in fail_findings)
    assert any("stale l3-peer-internal-import" in msg for msg in fail_findings)

    monkeypatch.setattr(
        check_app_boundary,
        "discover_and_compute_edges",
        lambda _root: [],
    )
    monkeypatch.setattr(
        check_app_boundary,
        "discover_l4_deep_import_edges",
        lambda _root: [],
    )
    monkeypatch.setattr(
        check_app_boundary,
        "discover_private_root_exports",
        lambda _root: ["extraction::_new_private_leak"],
    )
    assert check_app_boundary.main(["--repo-root", str(tmp_path)]) == 1


def test_the_scan_of_test_only_imports_knows_each_import_form() -> None:
    """Product code reaches a model only through the entry point (#3153)."""
    imports_of_test_doubles_in = preflight._imports_of_test_doubles_in
    forms = [
        "import vcr",
        "from vcr import VCR",
        "import pytest_recording",
        "import pydantic_ai.models.function as x",
        "from pydantic_ai.models.function import FunctionModel",
        "from pydantic_ai.models import function",
        "from pydantic_ai.models import test as t",
        "from pydantic_ai.models import TestModel",
        "from pydantic_ai.models import *",
        "import pydantic_ai.models\nx = pydantic_ai.models.function.FunctionModel",
        'importlib.import_module("pydantic_ai.models.function")',
        '__import__("vcr")',
        "from infra2_sdk.llm import create_llm_agent",
        "import infra2_sdk.llm as r\nr.create_llm_model()",
        "from pydantic_ai import Agent",
        "import openai",
        "import anthropic.types",
        'importlib.import_module("openai")',
    ]
    assert [form for form in forms if not imports_of_test_doubles_in(form)] == []
    clean = "import json\nfrom infra2_sdk.llm import DecodingSpec\nx = 'vcrx'\ny = 'vcr.py cassette'\nz = 'openai-compatible'"
    assert imports_of_test_doubles_in(clean) == []
    assert (
        imports_of_test_doubles_in(
            "from infra2_sdk.llm import create_llm_agent", entry_point=True
        )
        == []
    )
    assert (
        imports_of_test_doubles_in(
            "from pydantic_ai import BinaryContent, ImageUrl", entry_point=True
        )
        == []
    )
    assert imports_of_test_doubles_in("import vcr", entry_point=True) != []


def test_product_code_imports_no_model_test_double_and_no_recorder(
    tmp_path: Path,
) -> None:
    """#3153: a fake model and a recording belong to tests; product code reaches a model through the entry point."""
    src = tmp_path / "apps/backend/src"
    (src / "llm/extension").mkdir(parents=True)
    (src / "llm/extension/agent.py").write_text(
        "from infra2_sdk.llm import create_llm_agent\n", encoding="utf-8"
    )
    for i in range(101):
        (src / f"m{i}.py").write_text("VALUE = 1\n", encoding="utf-8")
    assert preflight._gate_model_entry_boundary(tmp_path) == 0

    (src / "leaky.py").write_text("import vcr\n", encoding="utf-8")
    assert preflight._gate_model_entry_boundary(tmp_path) == 1

    empty = tmp_path / "_empty"
    (empty / "apps/backend/src/llm/extension").mkdir(parents=True)
    (empty / "apps/backend/src/llm/extension/agent.py").write_text("", encoding="utf-8")
    assert preflight._gate_model_entry_boundary(empty) == 1


def test_each_literal_path_of_gitattributes_exists() -> None:
    """Review of #3205: a rule for a renamed file (the readings baseline) silently stops applying."""
    missing = []
    for line in (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        pattern = line.split()[0]
        if not any(char in pattern for char in "*?[") and not (ROOT / pattern).exists():
            missing.append(pattern)
    assert missing == []


def test_package_to_governance_domain_covers_all_non_app_packages() -> None:
    """Every non-app package in PACKAGE_LAYER maps to one canonical Domain in user_cases_ssot.json."""
    from common.meta.base.layering import PACKAGE_LAYER, PACKAGE_TO_GOVERNANCE_DOMAIN

    ssot = json.loads(
        (ROOT / "common/meta/flows/user_cases_ssot.json").read_text(encoding="utf-8")
    )
    canonical_domains = {d["id"] for d in ssot["domains"]}
    non_app_packages = {pkg for pkg, layer in PACKAGE_LAYER.items() if layer != "app"}
    assert set(PACKAGE_TO_GOVERNANCE_DOMAIN) == non_app_packages
    assert set(PACKAGE_TO_GOVERNANCE_DOMAIN.values()).issubset(canonical_domains)


def test_app_boundary_and_base_purity_fail_closed_blind_spots(tmp_path: Path) -> None:
    """Relative imports, dynamic imports, SyntaxError, layer rank, L4 SQL, and root ORM exports fail closed."""
    repo = tmp_path / "repo"
    src = repo / "apps/backend/src"
    (src / "audit/orm").mkdir(parents=True)
    (src / "platform/orm").mkdir(parents=True)
    (src / "portfolio/extension").mkdir(parents=True)
    (src / "portfolio/base").mkdir(parents=True)
    (src / "routers").mkdir(parents=True)

    # 1. Relative import bypass in L3 peer and base_purity
    (src / "portfolio/extension/rel.py").write_text(
        "from ...extraction.orm.layer2 import AtomicPosition\n", encoding="utf-8"
    )
    assert any(
        "src.extraction.orm.layer2" in item
        for item in discover_l3_peer_internal_imports(repo)
    )
    (src / "portfolio/base/rel_impure.py").write_text(
        "from ..orm.holding import Holding\n", encoding="utf-8"
    )
    assert any("src.portfolio.orm.holding" in item for item in discover_impurities(src))

    # 2. Dynamic import bypass in L3, L4, and base_purity
    (src / "portfolio/extension/dyn.py").write_text(
        'import importlib\nimportlib.import_module("src.ledger.orm.journal")\n',
        encoding="utf-8",
    )
    assert any(
        "src.ledger.orm.journal" in item
        for item in discover_l3_peer_internal_imports(repo)
    )
    (src / "portfolio/base/dyn_impure.py").write_text(
        'import importlib\nimportlib.import_module("sqlalchemy")\n',
        encoding="utf-8",
    )
    assert any("dynamic sqlalchemy" in item for item in discover_impurities(src))

    # 3. SyntaxError fails closed instead of silent continue
    (src / "portfolio/base/broken.py").write_text("def (\n", encoding="utf-8")
    assert any("syntax-error" in item for item in discover_impurities(src))
    (src / "routers/broken.py").write_text("def (\n", encoding="utf-8")
    assert any("syntax-error" in item for item in discover_l4_inline_sql_imports(repo))
    (src / "portfolio/base/broken.py").unlink()
    (src / "routers/broken.py").unlink()

    # 4. L4 deep import & inline SQL in schemas/deps/main/statement_flow + selectinload/db.add/db.delete
    (src / "schemas").mkdir(parents=True)
    (src / "schemas/dto.py").write_text(
        "from src.ledger.extension.read_ports import x\nimport sqlalchemy.orm\n",
        encoding="utf-8",
    )
    (src / "deps.py").write_text(
        "from sqlalchemy.orm import selectinload\nfrom src.audit.money import Money\n"
        "def f(db, x):\n    db.add(x)\n    db.delete(x)\n",
        encoding="utf-8",
    )
    l4_deep = l4_deep_import_edges(src, {"ledger", "audit"})
    assert any("schemas/dto.py" in item for item in l4_deep)
    assert any("deps.py" in item for item in l4_deep)
    l4_sql = discover_l4_inline_sql_imports(repo)
    assert any("schemas/dto.py::import sqlalchemy.orm" in item for item in l4_sql)
    assert any("deps.py::sqlalchemy.selectinload" in item for item in l4_sql)
    assert any("deps.py::db.add" in item for item in l4_sql)
    assert any("deps.py::db.delete" in item for item in l4_sql)

    # 5. LAYER_RANK upward violation (infra -> domain)
    (src / "audit/upward.py").write_text(
        "from src.ledger import AccountType\n", encoding="utf-8"
    )
    assert discover_layer_rank_violations(repo) == [
        "audit/upward.py::audit(infra)->ledger(domain)"
    ]

    # 6. Cross-domain ORM import (allows platform.orm.base mixins only)
    (src / "platform/orm/base.py").write_text(
        "class TimestampMixin:\n    pass\nclass UserOwnedMixin:\n    pass\n",
        encoding="utf-8",
    )
    (src / "portfolio/orm_user.py").write_text(
        "from src.platform.orm.base import TimestampMixin\n"
        "from src.ledger.orm.journal import JournalEntry\n",
        encoding="utf-8",
    )
    assert discover_cross_domain_orm_imports(repo) == [
        "portfolio/extension/dyn.py::src.ledger.orm.journal::*",
        "portfolio/extension/rel.py::src.extraction.orm.layer2::AtomicPosition",
        "portfolio/orm_user.py::src.ledger.orm.journal::JournalEntry",
    ]

    # 7. Root ORM export detection via AnnAssign / AugAssign / _LAZY_MODULES
    (src / "audit/orm/models.py").write_text(
        "class FakeTable:\n    __tablename__ = 'fake'\n", encoding="utf-8"
    )
    (src / "audit/__init__.py").write_text(
        '__all__: list[str] = []\n__all__ += ["FakeTable"]\n', encoding="utf-8"
    )
    assert discover_root_orm_exports(repo) == ["audit::FakeTable"]
    (src / "audit/__init__.py").write_text(
        '__all__ = []\n_LAZY_MODULES = {"src.audit.orm.models": ("FakeTable",)}\n',
        encoding="utf-8",
    )
    assert discover_root_orm_exports(repo) == ["audit::FakeTable"]

    # Clean repo fails 0 across all new checks when only valid code exists
    assert check_app_boundary.main(["--repo-root", str(ROOT)]) == 0
    assert check_app_boundary.main(["--repo-root", str(repo)]) == 1
