"""
copywriter.py — Copywriter Node.

Genera mensajes de prospección en frío estilo "ingeniero a ingeniero"
usando la técnica de Relevancia Contextual: no vende, señala una
ineficiencia real detectada en la planta del contacto.

Procesamiento concurrente: todas las llamadas a Gemini se lanzan en
paralelo con asyncio.gather — la latencia total ≈ la de una sola llamada,
independientemente del número de leads.

Requiere: GEMINI_API_KEY en variables de entorno.
Opcional: GEMINI_MODEL (default: DEFAULT_GEMINI_MODEL, un modelo estable — no preview).
Si no se detecta la clave, o Gemini falla (p. ej. 404 de modelo inexistente),
el nodo usa un template determinista de fallback y deja el error en api_logs.
En modo "calls" (Empresas para llamadas) el nodo no llama a Gemini.
"""
import os
import asyncio
from typing import Dict, Any, Optional

from state import AgentState
from integrations.api_status import ApiStatus, ApiTally, from_exception

# Modelo estable por defecto. Sobrescribible con GEMINI_MODEL (env / st.secrets)
# para cambiar de modelo sin tocar código cuando Google retire uno.
DEFAULT_GEMINI_MODEL = "gemini-2.5-pro"


def get_gemini_model() -> str:
    """Nombre del modelo a usar: GEMINI_MODEL si está definida, si no el default estable."""
    return (os.getenv("GEMINI_MODEL") or "").strip() or DEFAULT_GEMINI_MODEL


def _api_label(model: str) -> str:
    return f"Gemini ({model})"


def _thinking_config(types, model: str):
    """Gemini 3.x usa `thinking_level`; 2.5 usa `thinking_budget` (Pro no permite 0)."""
    if model.startswith("gemini-3"):
        return types.ThinkingConfig(thinking_level="low")
    return types.ThinkingConfig(thinking_budget=128 if "pro" in model else 0)


# ---------------------------------------------------------------------------
# GENERACIÓN — Una llamada asíncrona por lead
# ---------------------------------------------------------------------------

def _fallback_message(lead: Dict[str, Any], pain_point: str) -> str:
    """Template determinista — no requiere API key."""
    saludo = lead["contact_name"] or f"Equipo de Ingeniería de {lead['company_name']}"
    return (
        f"{saludo},\n\n"
        f"Le escribo tras revisar los indicadores de manufactura en plantas dedicadas a "
        f"{lead['detected_signals'].lower()} en la región de Querétaro. "
        f"Específicamente, {pain_point.lower()} es un desafío recurrente que impacta "
        f"directamente en los tiempos de ciclo y en el índice de scrap en líneas como la suya.\n\n"
        f"Actualmente apoyamos a plantas metalmecánicas en el Bajío a reducir estos desvíos "
        f"mediante integración modular de automatización de procesos. "
        f"¿Tiene sentido que le comparta una hoja técnica con casos de éxito "
        f"implementados en plantas similares en Querétaro?\n\n"
        f"Saludos, AIO Strategy"
    )


async def _generate_single_outreach(
    lead: Dict[str, Any],
    pain_point: str,
    use_mock: bool = False,
) -> tuple[str, str, ApiStatus]:
    """
    Genera el copy para UN lead. Devuelve (company_name, mensaje, estado de Gemini).
    Si Gemini falla o responde vacío, usa el template de fallback y lo reporta.
    """
    saludo = lead["contact_name"] or f"Equipo de Ingeniería de {lead['company_name']}"
    role_ctx = f"en su rol de {lead['contact_role']}" if lead.get("contact_role") else ""
    model = get_gemini_model()
    api = _api_label(model)
    query = f"model={model} lead=\"{lead['company_name']}\""

    if use_mock:
        return (lead["company_name"], _fallback_message(lead, pain_point),
                ApiStatus(api, "NO_KEY", query=query,
                          message="GEMINI_API_KEY no definida → template de fallback"))

    # Llamada real a Gemini (import dentro del try: un fallo del SDK también cae al fallback)
    prompt = f"""
Eres un Ingeniero de Soluciones de Automatización Industrial Senior.
Redacta un mensaje de prospección en frío, técnico y de alta relevancia.

DATOS DEL CONTACTO:
- Nombre: {saludo}
- Puesto: {role_ctx}
- Empresa: {lead['company_name']}
- Contexto técnico detectado: {lead['detected_signals']}
- Problema a resolver: {pain_point}

REGLAS ESTRICTAS (Estilo "Ingeniero a Ingeniero"):
1. TONO: Profesional, pragmático. Sin adjetivos corporativos exagerados.
   Habla de procesos, scrap, tiempos de ciclo, uptime, repetibilidad.
2. ESTRUCTURA:
   - Saludo directo personalizado.
   - Referencia inmediata al contexto técnico de su planta.
   - Planteamiento del problema y su impacto operativo.
   - CTA de bajo impacto (compartir hoja técnica, no pedir reunión de 30 min).
3. EXTENSIÓN: Máximo 3 párrafos cortos.
4. IDIOMA: Español de México, industrial y profesional.
"""

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
        loop = asyncio.get_running_loop()
        response = await loop.run_in_executor(
            None,
            lambda: client.models.generate_content(
                model=model,
                contents=prompt,
                # Sin `temperature`: default del modelo (Google lo recomienda en 3.x).
                # max_output_tokens incluye los tokens de thinking → margen holgado.
                config=types.GenerateContentConfig(
                    max_output_tokens=2048,
                    thinking_config=_thinking_config(types, model),
                ),
            ),
        )
    except Exception as exc:
        st = from_exception(api, exc, query)
        st.message += " → template de fallback"
        return lead["company_name"], _fallback_message(lead, pain_point), st

    text = getattr(response, "text", None)
    if not text:
        finish = None
        try:
            finish = response.candidates[0].finish_reason
        except Exception:
            pass
        return (lead["company_name"], _fallback_message(lead, pain_point),
                ApiStatus(api, "EMPTY_RESPONSE", query=query,
                          message=f"finish_reason={finish} → template de fallback"))

    return lead["company_name"], text, ApiStatus(api, "OK", query=query, count=1)


# ---------------------------------------------------------------------------
# NODO PRINCIPAL (async — compatible con app.ainvoke de LangGraph)
# ---------------------------------------------------------------------------

async def copywriter_node(state: AgentState) -> Dict[str, Any]:
    print("--- EJECUTANDO: COPYWRITER NODE (procesamiento concurrente) ---")

    leads      = state["leads"]
    pain_point = state["target_criteria"].pain_point
    use_mock   = not bool(os.getenv("GEMINI_API_KEY"))
    api        = _api_label(get_gemini_model())

    # Modo "Empresas para llamadas": producto sin outreach escrito → nunca llamar a Gemini.
    # (El Planner ya lo trata como report_only; esta guarda es defensa en profundidad.)
    if getattr(state["target_criteria"], "lead_mode", "decision_makers") == "calls":
        print("  lead_mode=calls — sin outreach escrito, Gemini no se invoca.")
        return {"outreach_drafts": {},
                "api_logs": [f"[Copywriter] ⚪ {api}: SKIPPED · modo llamadas, sin outreach escrito"]}

    if not leads:
        print("  Sin leads en el estado — omitiendo generación.")
        return {"outreach_drafts": {},
                "api_logs": [f"⚪ {api}: SKIPPED · sin leads en el estado"]}

    if use_mock:
        print("  GEMINI_API_KEY no detectada → usando template de fallback.")

    # Lanzar todas las generaciones en paralelo
    tasks = [
        _generate_single_outreach(lead, pain_point, use_mock=use_mock)
        for lead in leads
    ]
    results = await asyncio.gather(*tasks)

    outreach_drafts = {company: message for company, message, _ in results}

    tally = ApiTally(api)
    for _, _, st in results:
        tally.add(st)
    api_logs = [f"[Copywriter] {line}" for line in tally.to_logs()]
    for line in api_logs:
        print("  " + line)

    print(f"  {len(outreach_drafts)} mensaje(s) generado(s).")
    return {"outreach_drafts": outreach_drafts, "api_logs": api_logs}
