from __future__ import annotations


def should_convert_skip_to_failure(
    *, strict_gates_enabled: bool, skipped: bool, when: str
) -> bool:
    return strict_gates_enabled and skipped and when in {"setup", "call", "teardown"}


def critical_skip_failure_message(node_id: str) -> str:
    return f"E2E gate skipped: {node_id}. E2E tests must fail instead of skip when STRICT_E2E_GATES=true."
