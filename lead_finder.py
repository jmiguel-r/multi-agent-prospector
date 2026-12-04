"""
lead_finder.py — Lead Finder Node

Dos modos (criteria.lead_mode):

  "decision_makers" (default) — pipeline "Zero Cost" en cascada:
    [Google Maps Places (New)]
        ↓  empresa física + dominio + snippet + teléfono
    [Pre-Hunter: scraping público]           0 créditos
        ↓  correo público si existe
    [Hunter Domain Search]                   1 crédito, con tope por intento
        ↓  tomador de decisión (nombre, puesto, email, LinkedIn)
    [Google Custom Search → LinkedIn]        OPCIONAL: solo si está configurado
        ↓  y responde bien (se desactiva tras REQUEST_DENIED / OVER_QUERY_LIMIT)
    [Hunter Email Finder]                    solo si CSE dio nombre y no hay email
        ↓
    [Filtro de calidad] → descarta leads sin email ni LinkedIn

  "calls" — "Empresas para llamadas": solo Google Maps. Requiere teléfono.
    No depende de Custom Search ni de Hunter.

Observabilidad: cada intento escribe en `api_logs` el estado de cada API
(OK, ZERO_RESULTS, REQUEST_DENIED, OVER_QUERY_LIMIT, ...), el mensaje de error
y la consulta exacta, y en `error_message` un diagnóstico de por qué no hubo
leads (qué API falló, o si el resultado fue legítimamente cero) que el Planner
cita en su decisión.
"""
import os
from contextvars import ContextVar
from dataclasses import replace
from typing import Dict, Any, List, Optional

import requests

from state import AgentState, LeadInfo
from integrations.api_status import (
    ApiStatus, ApiTally, BREAKER_STATUSES, from_exception, from_response,
)
from integrations.google_maps import search_companies, query_for_attempt, API_NAME as MAPS_API
from integrations.hunter import (
    find_public_contact,
    find_decision_maker,
    enrich_with_hunter,
    split_name,
    DOMAIN_SEARCH_API,
    EMAIL_FINDER_API,
)

_CSE_URL = "https://www.googleapis.com/customsearch/v1"
CSE_API = "Google Custom Search"

# Estado de la última llamada a CSE. ContextVar (y no un valor de retorno extra)
# para conservar la firma de 3-tupla de _find_contact_name.
_last_cse_status: ContextVar[Optional[ApiStatus]] = ContextVar("_last_cse_status", default=None)


# ---------------------------------------------------------------------------
# Google Custom Search — tomador de decisión vía LinkedIn (OPCIONAL)
# ---------------------------------------------------------------------------

def _find_contact_name(domain: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Busca el tomador de decisión de una empresa en LinkedIn via Google Custom Search.

    Returns:
        (full_name, role, linkedin_url) — cualquiera puede ser None.
        El estado de la llamada queda en `_last_cse_status`.
    """
    api_key = os.getenv("GOOGLE_MAPS_API_KEY")
    cse_id  = os.getenv("GOOGLE_CSE_ID")

    query = (
        f'Gerente Planta OR Director Operaciones OR "Director General" '
        f'site:linkedin.com "{domain}"'
    )

    if not api_key or not cse_id:
        _last_cse_status.set(ApiStatus(CSE_API, "NO_KEY", query=query,
                                       message="GOOGLE_CSE_ID o GOOGLE_MAPS_API_KEY no definida"))
        return None, None, None

    try:
        resp = requests.get(
            _CSE_URL,
            params={"key": api_key, "cx": cse_id, "q": query, "num": 1},
            timeout=8,
        )
    except Exception as exc:
        _last_cse_status.set(from_exception(CSE_API, exc, query))
        return None, None, None

    if resp.status_code != 200:
        _last_cse_status.set(from_response(CSE_API, resp, query))
        return None, None, None

    items = resp.json().get("items", []) or []
    _last_cse_status.set(from_response(CSE_API, resp, query, count=len(items)))
    if not items:
        return None, None, None

    item  = items[0]
    title = item.get("title", "")
    link  = item.get("link")

    # LinkedIn title: "Nombre Apellido - Rol en Empresa | LinkedIn"
    name = title.split(" - ")[0].strip() or None

    role = None
    if " - " in title:
        after_dash = title.split(" - ", 1)[1]
        role_raw   = after_dash.split(" en ")[0].split(" | ")[0].strip()
        role = role_raw or None

    return name, role, link


# ---------------------------------------------------------------------------
# MOCK — Hunter.io (solo activo en tests sin HUNTER_API_KEY)
# ---------------------------------------------------------------------------

_HUNTER_MOCK_DB: Dict[str, Dict[str, Any]] = {
    "metalurgicamarques.mx": {
        "email":      "c.mendoza@metalurgicamarques.mx",
        "confidence": 92,
        "linkedin":   "https://linkedin.com/in/carlos-mendoza-qro",
    },
    "maquinadosbajio.com": {
        "email":      "aruiz@maquinadosbajio.com",
        "confidence": 85,
        "linkedin":   "https://linkedin.com/in/alejandro-ruiz-bajio",
    },
}


def _enrich_mock(domain: str) -> Dict[str, Any]:
    """Fallback mock cuando HUNTER_API_KEY no está disponible."""
    return _HUNTER_MOCK_DB.get(domain, {"email": None, "confidence": 0, "linkedin": None})


# ---------------------------------------------------------------------------
# Helpers de diagnóstico
# ---------------------------------------------------------------------------

def _format_dropped(dropped: Dict[str, int]) -> str:
    return ", ".join(f"{v} {k}" for k, v in dropped.items()) or "ninguno"


def _maps_log(st: ApiStatus, report: Dict[str, Any], kept: int) -> str:
    if st.is_error or not report.get("raw"):
        return st.to_log()
    line = replace(st, count=None).to_log()
    return (line + f" · {report['raw']} resultado(s) → {kept} tras filtros "
            f"(descartados: {_format_dropped(report.get('dropped', {}))})")


def _diagnose_empty(
    st: ApiStatus,
    report: Dict[str, Any],
    n_companies: int,
    tallies: List[ApiTally],
    mode: str,
) -> str:
    """Explica por qué el intento terminó sin leads."""
    if st.is_error or st.status == "NO_KEY":
        return (f"{MAPS_API} falló: {st.status}"
                f"{f' (HTTP {st.http})' if st.http else ''} — {st.message or 'sin mensaje'} "
                f'· consulta="{st.query}"')
    if st.status == "ZERO_RESULTS":
        return f'{MAPS_API} respondió OK con 0 resultados (ZERO_RESULTS legítimo) para consulta="{st.query}".'
    if n_companies == 0:
        return (f"{MAPS_API} devolvió {report.get('raw', 0)} resultado(s) pero ninguno pasó los "
                f"filtros ({_format_dropped(report.get('dropped', {}))}) · consulta=\"{st.query}\".")

    requirement = "teléfono" if mode == "calls" else "email ni LinkedIn"
    failures = [
        f"{ex.api} {ex.status}{f' (HTTP {ex.http})' if ex.http else ''}: {ex.message}"
        for t in tallies for ex in t.errors
    ]
    base = f"{n_companies} empresa(s) pasaron Maps, pero ninguna tuvo {requirement}."
    if failures:
        return base + " APIs con error: " + " | ".join(failures)
    return base + " Ninguna API reportó error: resultado legítimamente cero."


# ---------------------------------------------------------------------------
# NODO PRINCIPAL
# ---------------------------------------------------------------------------

def lead_finder_node(state: AgentState) -> Dict[str, Any]:
    print("--- EJECUTANDO: LEAD FINDER NODE ---")

    criteria = state["target_criteria"]
    attempt  = state.get("search_attempts", 0)
    mode     = getattr(criteria, "lead_mode", "decision_makers")
    calls_mode = mode == "calls"
    tag = f"[Intento {attempt + 1}]"

    # PASO 1 — Descubrir empresas en la región
    report: Dict[str, Any] = {}
    raw_results = search_companies(
        criteria.industry,
        criteria.region,
        getattr(criteria, "maps_max_results", 10),
        attempt=attempt,
        min_rating_count=getattr(criteria, "maps_min_rating_count", 3),
        require_operational=getattr(criteria, "maps_require_operational", True),
        require_website=not calls_mode,
        require_phone=calls_mode,
        report=report,
    )
    # Si search_companies está mockeado, no llena `report`: asumir OK
    maps_status: ApiStatus = report.get("status") or ApiStatus(
        MAPS_API, "OK" if raw_results else "ZERO_RESULTS",
        query=query_for_attempt(criteria.industry, criteria.region, attempt),
        count=len(raw_results),
    )
    report.setdefault("raw", len(raw_results))
    api_logs: List[str] = [f"{tag} " + _maps_log(maps_status, report, len(raw_results))]

    hunter_ds = ApiTally(DOMAIN_SEARCH_API)
    hunter_ef = ApiTally(EMAIL_FINDER_API)
    cse       = ApiTally(CSE_API)
    tallies   = [hunter_ds, cse, hunter_ef]

    use_mock      = not bool(os.getenv("HUNTER_API_KEY"))
    hunter_budget = getattr(criteria, "hunter_max_calls", 5)
    hunter_calls  = 0
    hunter_ok     = not use_mock
    cse_ok        = True
    if use_mock:
        hunter_ds.note = "HUNTER_API_KEY no definida → Domain Search omitido (modo mock)"

    enriched_leads: List[LeadInfo] = []
    discarded = 0

    for company in raw_results:
        domain  = company.get("website") or ""
        snippet = company.get("snippet") or ""
        phone   = company.get("phone")

        lead: LeadInfo = {
            "company_name":        company["title"],
            "website":             f"https://{domain}" if domain else "",
            "estimated_employees": 0,  # TODO: fuente adicional (Clearbit, LinkedIn)
            "detected_signals":    snippet,
            "contact_name":        None,
            "contact_role":        None,
            "contact_email":       None,
            "linkedin_profile":    None,
            "phone":               phone,
        }

        # ── Modo "Empresas para llamadas": solo Maps ─────────────────────────
        if calls_mode:
            if phone:
                enriched_leads.append(lead)
            else:
                discarded += 1
            continue

        # ── Modo "Decisores" ────────────────────────────────────────────────
        # PASO 2 — Pre-Hunter: correo público (0 créditos)
        public_email = find_public_contact(domain, snippet)

        full_name = role = linkedin = hunter_email = None
        hunter_conf = 0

        # PASO 3 — Hunter Domain Search (fuente principal del decisor)
        if hunter_ok and hunter_calls < hunter_budget:
            person, st = find_decision_maker(domain)
            hunter_calls += 1
            hunter_ds.add(st)
            if st.status in BREAKER_STATUSES:
                hunter_ok = False
                hunter_ds.note = f"desactivado tras {st.status}"
            if person:
                full_name, role, linkedin = person["name"], person["role"], person["linkedin"]
                hunter_email, hunter_conf = person["email"], person["confidence"]
        elif hunter_ok and hunter_calls >= hunter_budget:
            hunter_ds.note = f"tope de {hunter_budget} llamada(s) por intento alcanzado"

        # PASO 4 — Custom Search (opcional; solo si responde bien)
        if not full_name and cse_ok:
            _last_cse_status.set(None)
            cse_name, cse_role, cse_link = _find_contact_name(domain)
            st = _last_cse_status.get()
            if st is not None:
                cse.add(st)
                if st.status in BREAKER_STATUSES:
                    cse_ok = False
                    cse.note = f"desactivado tras {st.status}"
            full_name, role = cse_name, cse_role
            linkedin = linkedin or cse_link

            # PASO 5 — Email Finder con el nombre de CSE (si no hay correo)
            if full_name and not public_email and not hunter_email:
                first, last = split_name(full_name)
                if first and last:
                    result: Dict[str, Any] = {}
                    if use_mock:
                        result = _enrich_mock(domain)
                    elif hunter_ok and hunter_calls < hunter_budget:
                        result = enrich_with_hunter(domain, first, last)
                        hunter_calls += 1
                        if result.get("status"):
                            hunter_ef.add(result["status"])
                            if result["status"].status in BREAKER_STATUSES:
                                hunter_ok = False
                    hunter_email = result.get("email")
                    hunter_conf  = result.get("confidence", 0)
                    linkedin = result.get("linkedin") or linkedin

        # Resolver email final: público > Hunter (con advertencia si confianza < 70)
        final_email = public_email
        if not final_email and hunter_email:
            if hunter_conf < 70:
                print(f"  ⚠ Hunter: {domain} — email con baja confianza "
                      f"({hunter_conf}%), incluido con cautela.")
            final_email = hunter_email

        lead.update({
            "contact_name":     full_name,
            "contact_role":     role,
            "contact_email":    final_email,
            "linkedin_profile": linkedin,
        })

        # PASO 6 — Filtro de calidad (sin cambios: email OR LinkedIn)
        if lead["contact_email"] or lead["linkedin_profile"]:
            enriched_leads.append(lead)
            print(f"  ✓ Lead calificado: {lead['company_name']} → "
                  f"{lead['contact_name']} <{lead['contact_email']}>")
        else:
            discarded += 1
            print(f"  ✗ Descartado (sin contacto): {lead['company_name']}")

    if not calls_mode and raw_results:
        for t in tallies:
            if t.calls or t.note:
                api_logs.extend(f"{tag} {line}" for line in t.to_logs())

    if raw_results:
        requirement = "teléfono" if calls_mode else "email o LinkedIn"
        api_logs.append(f"{tag} Resultado: {len(enriched_leads)} lead(s) con {requirement}, "
                        f"{discarded} descartado(s).")

    error_message = None
    if not enriched_leads:
        error_message = _diagnose_empty(maps_status, report, len(raw_results), tallies, mode)
        api_logs.append(f"{tag} Diagnóstico: {error_message}")

    for line in api_logs:
        print("  " + line)

    return {
        "leads":           enriched_leads,
        "search_attempts": attempt + 1,
        "api_logs":        api_logs,
        "error_message":   error_message,
    }
