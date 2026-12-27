"""Read only recognized Core errors from release verification responses."""

import json

# Only report known Core 503 codes. HTTP reason phrases and error details can
# contain credentials, local paths, or plugin-controlled text.
MAX_ERROR_BYTES = 4096
CORE_503_CODES = {
    "host_closing",
    "core_state_unavailable",
    "core_state_ownership_lost",
    "plugin_reloading",
    "dependency_unavailable",
    "presentation_unavailable",
    "peer_closed",
    "cleanup_failed",
    "auth_unavailable",
    "auth_transition",
}


def service_error_code(body: bytes) -> str:
    if len(body) > MAX_ERROR_BYTES:
        return "unknown"
    try:
        payload = json.loads(body)
    except ValueError, RecursionError:
        return "unknown"
    match payload:
        case {"error": {"code": str(code)}} if code in CORE_503_CODES:
            return code
    return "unknown"
