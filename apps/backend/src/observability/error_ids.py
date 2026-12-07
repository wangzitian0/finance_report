"""Error ID constants for Sentry tracking and error aggregation."""


class ErrorIds:
    """Centralized error IDs for production monitoring and debugging."""

    # OpenRouter Streaming (ERR_OR_xxx)
    OPENROUTER_HTTP_ERROR = "ERR_OR_002"
    OPENROUTER_TIMEOUT = "ERR_OR_004"

    # Extraction Service (ERR_EXT_xxx)
    EXTRACTION_EMPTY_RESPONSE = "ERR_EXT_001"
    EXTRACTION_JSON_PARSE = "ERR_EXT_002"
    EXTRACTION_ALL_MODELS_FAILED = "ERR_EXT_003"

    # AI Advisor (ERR_AI_xxx)
    AI_STREAMING_FAILED = "ERR_AI_001"
    AI_ALL_MODELS_FAILED = "ERR_AI_002"

    # Storage (ERR_STORAGE_xxx)
    STORAGE_DELETE_FAILED = "ERR_STORAGE_003"

    # Reporting (ERR_RPT_xxx)
    REPORT_GENERATION_FAILED = "ERR_RPT_001"
    REPORT_FX_FALLBACK = "ERR_RPT_002"

    # System & Runtime (ERR_SYS_xxx)
    HEALTH_CHECK_FAILED = "ERR_SYS_001"
    UNHANDLED_EXCEPTION = "ERR_SYS_002"
