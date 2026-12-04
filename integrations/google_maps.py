"""
integrations/google_maps.py — Google Maps Places API (New)

Contrato público:
    search_companies(industry, region, max_results, *, attempt, filtros..., report) -> List[Dict]

Cada Dict devuelto tiene la forma:
    {
        "title":   str,        # nombre de la empresa
        "website": str,        # dominio (sin https://), "" si no tiene
        "snippet": str,        # descripción del lugar
        "phone":   str | None, # nationalPhoneNumber (o internationalPhoneNumber)
    }

Documentación:
    https://developers.google.com/maps/documentation/places/web-service/text-search
"""
import os
import re
from typing import List, Dict, Any, Optional

import requests

from integrations.api_status import ApiStatus, from_exception, from_response

API_NAME = "Google Maps Places (New)"

# ---------------------------------------------------------------------------
# Mapeo industria → términos reconocidos por Google Maps Places API
# ---------------------------------------------------------------------------

_INDUSTRY_MAPS_TERMS: Dict[str, str] = {
  # Manufactura
    "manufactura metalmecánica": "taller metalmecánico",
    "manufactura automotriz": "maquiladora",
    "proveedor automotriz": "maquiladora",
    "planta de manufactura automotriz": "parque industrial",
    "manufactura": "planta industrial",
    "maquinados": "taller de maquinados",
    "maquinados metalmecánica": "taller de maquinados",
    # Agroindustria
    "agroindustria": "empresa procesadora de alimentos",
    "empresa procesadora de alimentos": "procesadora de alimentos",
    "alimentos": "empacadora de alimentos",
    # Logística
    "logística": "empresa de logística",
    "logística y distribución": "almacén y distribución",
    "empresa de logística y almacenamiento": "almacén industrial",
    # Otros
    "farmacéutica": "laboratorio farmacéutico",
    "química": "empresa química",
    "construcción": "constructora",
}

def _normalize_industry(industry: str) -> str:
    """Traduce el término de industria del usuario a uno que Maps reconoce."""
    key = industry.lower().strip()
    return _INDUSTRY_MAPS_TERMS.get(key, industry)


def build_query_variants(industry: str, region: str) -> List[str]:
    """
    Consultas alternativas para que cada reintento del Planner pruebe algo distinto
    (antes los 3 intentos repetían exactamente la misma consulta).

    Orden: término normalizado → término del usuario → "empresas de ..." →
    primera palabra clave (más amplio). Sin duplicados.
    """
    raw = industry.strip()
    region = region.strip()
    candidates = [
        f"{_normalize_industry(raw)} en {region}",
        f"{raw} en {region}",
        f"empresas de {raw} en {region}",
    ]
    words = raw.split()
    if len(words) > 1:
        candidates.append(f"{words[0]} en {region}")

    seen, variants = set(), []
    for q in candidates:
        if q.lower() not in seen:
            seen.add(q.lower())
            variants.append(q)
    return variants


def query_for_attempt(industry: str, region: str, attempt: int) -> str:
    variants = build_query_variants(industry, region)
    return variants[min(attempt, len(variants) - 1)]


_TEXTSEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
# nationalPhoneNumber / internationalPhoneNumber son del mismo SKU (Enterprise) que
# websiteUri y userRatingCount; editorialSummary ya usa el SKU más alto, así que
# pedir el teléfono no incrementa el costo por llamada.
_FIELD_MASK = (
    "places.displayName,places.websiteUri,places.editorialSummary,"
    "places.businessStatus,places.userRatingCount,"
    "places.nationalPhoneNumber,places.internationalPhoneNumber"
)
_HTTPS_PREFIX = re.compile(r"^https?://", re.IGNORECASE)

# Filtro de calidad (default) — descarta negocios muy pequeños/informales o cerrados.
# Umbral bajo (3 reseñas) a propósito: una planta B2B real puede tener poca
# presencia en Maps si no atiende consumidor final. Configurable desde la UI.
DEFAULT_MIN_USER_RATING_COUNT = 3


def search_companies(
    industry: str,
    region: str,
    max_results: int = 10,
    *,
    attempt: int = 0,
    min_rating_count: int = DEFAULT_MIN_USER_RATING_COUNT,
    require_operational: bool = True,
    require_website: bool = True,
    require_phone: bool = False,
    report: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Busca empresas físicas de una industria en una región usando Google Maps Places API (New).

    Salida:
        [{"title": str, "website": str (dominio o ""), "snippet": str, "phone": str | None}, ...]

    Nunca lanza excepción por errores de la API: si `report` (dict) se pasa, se
    llena con:
        report["status"]:  ApiStatus (status, HTTP, mensaje, consulta exacta)
        report["raw"]:     nº de lugares devueltos por la API
        report["dropped"]: {"sin website": n, "no operativo": n, "<N reseñas": n, "sin teléfono": n}

    Args:
        attempt:            índice de intento (0-based) → elige la variante de consulta
        min_rating_count:   mínimo de reseñas (0 = desactivado)
        require_operational: descartar lugares que no estén OPERATIONAL
        require_website:    descartar lugares sin website (necesario para Hunter)
        require_phone:      descartar lugares sin teléfono (modo llamadas)
    """
    report = report if report is not None else {}
    query = query_for_attempt(industry, region, attempt)
    report["raw"] = 0
    report["dropped"] = {}

    api_key = os.getenv("GOOGLE_MAPS_API_KEY")
    if not api_key:
        report["status"] = ApiStatus(
            api=API_NAME, status="NO_KEY", query=query,
            message="GOOGLE_MAPS_API_KEY no está definida en el entorno",
        )
        return []

    payload = {"textQuery": query, "maxResultCount": max(1, min(max_results, 20))}
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": _FIELD_MASK,
    }

    try:
        response = requests.post(_TEXTSEARCH_URL, json=payload, headers=headers, timeout=10)
    except Exception as exc:
        report["status"] = from_exception(API_NAME, exc, query)
        return []

    if response.status_code != 200:
        report["status"] = from_response(API_NAME, response, query)
        return []

    try:
        places = response.json().get("places", []) or []
    except Exception as exc:
        report["status"] = from_exception(API_NAME, exc, query)
        return []

    report["raw"] = len(places)
    report["status"] = from_response(API_NAME, response, query, count=len(places))

    dropped: Dict[str, int] = {}

    def _drop(reason: str) -> None:
        dropped[reason] = dropped.get(reason, 0) + 1

    results: List[Dict[str, Any]] = []
    for place in places:
        website_raw = place.get("websiteUri") or ""
        phone = place.get("nationalPhoneNumber") or place.get("internationalPhoneNumber")

        if require_website and not website_raw:
            _drop("sin website"); continue
        if require_operational and place.get("businessStatus") != "OPERATIONAL":
            _drop("no operativo"); continue
        if place.get("userRatingCount", 0) < min_rating_count:
            _drop(f"<{min_rating_count} reseñas"); continue
        if require_phone and not phone:
            _drop("sin teléfono"); continue

        domain = _HTTPS_PREFIX.sub("", website_raw).rstrip("/")
        title = place.get("displayName", {}).get("text", "")
        snippet = place.get("editorialSummary", {}).get("text", "")

        results.append({"title": title, "website": domain, "snippet": snippet, "phone": phone})

    report["dropped"] = dropped
    return results
