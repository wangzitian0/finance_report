import pytest
from pydantic import ValidationError
import src.reporting.base.package_types as reporting_schemas
from src.platform import validate_internal_action_href

pytestmark = pytest.mark.no_db

MESSAGE = "action_href must be an internal relative path"
EXTERNAL = ["https://external.example.com", "//protocol-relative.com", "relative/path", "javascript://alert(1)"]


@pytest.mark.parametrize("href", ["/reports/balance-sheet", "/api/v1/export?format=csv"])
def test_internal_href_passes_unchanged(href):
    assert validate_internal_action_href(href) == href


@pytest.mark.parametrize("href", EXTERNAL)
def test_external_href_is_rejected_by_the_report_schema(href):
    blocker = {"code": "c", "label": "l", "severity": "warning", "count": 1, "reason": "r"}
    with pytest.raises(ValueError, match=MESSAGE):
        validate_internal_action_href(href)
    with pytest.raises(ValidationError, match=MESSAGE):
        reporting_schemas.PersonalReportPackageReadinessBlocker(**blocker, action_href=href)


def test_the_report_schema_uses_the_platform_check():
    assert reporting_schemas.validate_internal_action_href is validate_internal_action_href
    assert not hasattr(reporting_schemas, "_validate_internal_action_href")
