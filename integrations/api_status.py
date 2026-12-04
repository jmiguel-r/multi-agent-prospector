"""
integrations/api_status.py — Estado normalizado de llamadas a APIs externas.

Objetivo: que ninguna integración devuelva una lista vacía sin una razón visible.
Cada llamada produce un `ApiStatus` con:
    - status:  OK | ZERO_RESULTS | REQUEST_DENIED | OVER_QUERY_LIMIT |
               INVALID_REQUEST | NOT_FOUND | SERVER_ERROR | NETWORK_ERROR |
               EMPTY_RESPONSE | NO_KEY | SKIPPED | HTTP_<code>
    - http:    código HTTP (si hubo respuesta)
    - message: mensaje de error de la API (redactado, sin claves)
    - query:   la consulta exacta enviada (sin claves)

Los nombres de status siguen la convención de Google Maps legacy para que sean
reconocibles; el status crudo de la API (p. ej. PERMISSION_DENIED en las APIs
nuevas de Google) se conserva al inicio de `message`.

SEGURIDAD: nunca se registra una API key. `redact()` elimina los valores de
las claves conocidas y cualquier parámetro `key=` / `api_key=` en URLs.
"""
import os
import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional

# Status que no son error (la API respondió bien)
_OK_STATUSES = {"OK", "ZERO_RESULTS"}
# Status que no son error porque la llamada no se hizo a propósito
_NEUTRAL_STATUSES = {"NO_KEY", "SKIPPED"}
# Status que justifican dejar de llamar a la API durante el resto del intento
BREAKER_STATUSES = {"REQUEST_DENIED", "OVER_QUERY_LIMIT", "NO_KEY"}

_SECRET_ENV_VARS = (
    "GOOGLE_MAPS_API_KEY", "GOOGLE_CSE_ID", "HUNTER_API_KEY",
    "GEMINI_API_KEY", "HUBSPOT_ACCESS_TOKEN",
)
_KEY_PARAM_RE = re.compile(r"((?:api_?key|key|cx)=)[^&\s'\"]+", re.IGNORECASE)
_MAX_MESSAGE_LEN = 300


def redact(text: str, extra_secrets: Iterable[Optional[str]] = ()) -> str:
    """Elimina claves de un texto (valores de env conocidos + params key=/api_key=/cx=)."""
    if not text:
        return ""
    secrets = [os.getenv(v) for v in _SECRET_ENV_VARS] + list(extra_secrets)
    for s in secrets:
        if s and len(s) >= 6:
            text = text.replace(s, "***")
    return _KEY_PARAM_RE.sub(r"\1***", text)


def status_from_http(code: Optional[int]) -> str:
    if code is None:
        return "NETWORK_ERROR"
    if 200 <= code < 300:
        return "OK"
    if code == 400:
        return "INVALID_REQUEST"
    if code in (401, 403):
        return "REQUEST_DENIED"
    if code == 404:
        return "NOT_FOUND"
    if code == 429:
        return "OVER_QUERY_LIMIT"
    if code >= 500:
        return "SERVER_ERROR"
    return f"HTTP_{code}"


@dataclass
class ApiStatus:
    api: str
    status: str
    query: str = ""
    http: Optional[int] = None
    message: str = ""
    count: Optional[int] = None

    @property
    def is_error(self) -> bool:
        return self.status not in _OK_STATUSES | _NEUTRAL_STATUSES

    @property
    def icon(self) -> str:
        if self.is_error:
            return "❌"
        return "✅" if self.status == "OK" else "⚪"

    def to_log(self) -> str:
        parts = [f"{self.icon} {self.api}: {self.status}"]
        if self.http is not None:
            parts[0] += f" (HTTP {self.http})"
        if self.count is not None:
            parts.append(f"{self.count} resultado(s)")
        if self.message:
            parts.append(self.message)
        if self.query:
            parts.append(f'consulta="{self.query}"')
        return " · ".join(parts)


def _extract_error_message(body) -> str:
    """Soporta el formato de error de Google ({error:{status,message}}) y Hunter ({errors:[...]})."""
    if not isinstance(body, dict):
        return ""
    err = body.get("error")
    if isinstance(err, dict):
        raw = err.get("status") or ""
        msg = err.get("message") or ""
        return f"{raw}: {msg}" if raw else msg
    if isinstance(err, str):
        return err
    errs = body.get("errors")
    if isinstance(errs, list) and errs:
        e = errs[0] if isinstance(errs[0], dict) else {}
        raw = e.get("id") or e.get("code") or ""
        msg = e.get("details") or e.get("message") or ""
        return f"{raw}: {msg}" if raw else str(msg)
    return ""


def from_response(api: str, response, query: str = "", count: Optional[int] = None) -> ApiStatus:
    """Construye un ApiStatus desde un `requests.Response`."""
    code = getattr(response, "status_code", None)
    status = status_from_http(code)
    message = ""
    if status != "OK":
        try:
            body = response.json()
        except Exception:
            body = None
        message = _extract_error_message(body) or (getattr(response, "text", "") or "")[:200]
    elif count == 0:
        status = "ZERO_RESULTS"
    return ApiStatus(
        api=api, status=status, query=redact(query), http=code,
        message=redact(message)[:_MAX_MESSAGE_LEN], count=count,
    )


def from_exception(api: str, exc: Exception, query: str = "") -> ApiStatus:
    """ApiStatus para excepciones (red, timeout, o errores tipados de SDKs como google-genai)."""
    code = getattr(exc, "code", None)
    code = code if isinstance(code, int) else None
    status = status_from_http(code)
    raw = getattr(exc, "status", None)
    msg = getattr(exc, "message", None) or str(exc)
    message = f"{type(exc).__name__}: {raw + ': ' if isinstance(raw, str) and raw else ''}{msg}"
    return ApiStatus(
        api=api, status=status, query=redact(query), http=code,
        message=redact(message)[:_MAX_MESSAGE_LEN],
    )


@dataclass
class ApiTally:
    """Agrega muchas llamadas a una misma API en una sola línea del Audit Log."""
    api: str
    counts: Dict[str, int] = field(default_factory=dict)
    examples: Dict[str, ApiStatus] = field(default_factory=dict)
    note: str = ""

    def add(self, st: ApiStatus) -> None:
        self.counts[st.status] = self.counts.get(st.status, 0) + 1
        self.examples.setdefault(st.status, st)

    @property
    def calls(self) -> int:
        return sum(self.counts.values())

    @property
    def errors(self) -> List[ApiStatus]:
        return [ex for ex in self.examples.values() if ex.is_error]

    def to_logs(self) -> List[str]:
        if not self.counts:
            return [f"⚪ {self.api}: sin llamadas{' · ' + self.note if self.note else ''}"]
        dist = ", ".join(f"{k} ×{v}" for k, v in self.counts.items())
        icon = "❌" if self.errors else "✅"
        head = f"{icon} {self.api}: {self.calls} llamada(s) → {dist}"
        if self.note:
            head += f" · {self.note}"
        lines = [head]
        # Detalle (incluye consulta exacta) del primer ejemplo de cada status no-OK
        for status, ex in self.examples.items():
            if status != "OK":
                lines.append("    ↳ " + ex.to_log())
        return lines
