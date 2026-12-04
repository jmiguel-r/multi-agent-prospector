"""
app.py — Interfaz Streamlit para Multi-Agent B2B Prospector

Uso:
    streamlit run app.py

Deploy:
    1. Push al repo de GitHub (ya existente).
    2. Conectar en streamlit.io/cloud → seleccionar repo → main file: app.py
    3. Agregar secrets en Streamlit Cloud (Settings → Secrets):
       GEMINI_API_KEY = "..."
       GEMINI_MODEL = "gemini-2.5-pro"   # opcional — default estable en copywriter.py
       GOOGLE_MAPS_API_KEY = "..."
       HUNTER_API_KEY = "..."
       HUBSPOT_ACCESS_TOKEN = "..."
"""
import asyncio
import os
import pandas as pd
import streamlit as st

from main import build_graph
from state import LeadGenerationTarget, AgentState
from integrations.hubspot import push_leads_to_hubspot

# ---------------------------------------------------------------------------
# Configuración de página
# ---------------------------------------------------------------------------

st.set_page_config(
    page_title="AIO Strategy — Prospector",
    page_icon="🏭",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Inyectar secrets de Streamlit Cloud a variables de entorno (solo si existe secrets.toml)
try:
    for key in ["GEMINI_API_KEY", "GEMINI_MODEL", "GOOGLE_MAPS_API_KEY", "GOOGLE_CSE_ID",
                "HUNTER_API_KEY", "HUBSPOT_ACCESS_TOKEN"]:
        if key in st.secrets:
            os.environ[key] = st.secrets[key]
except Exception:
    pass  # Local sin secrets.toml — usa variables de entorno del sistema o modo mock

# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------

st.title("🏭 Multi-Agent B2B Prospector")
st.caption("AIO Strategy · Prospección automatizada para PyMEs del Bajío")
st.divider()

# ---------------------------------------------------------------------------
# Sidebar — Criterios de búsqueda
# ---------------------------------------------------------------------------

with st.sidebar:
    st.header("⚙️ Criterios de Prospección")

    industry = st.text_input(
        "Industria",
        value="manufactura metalmecánica",
        help="Sector industrial a prospectar.",
    )
    region = st.text_input(
        "Región",
        value="Querétaro",
        help="Ciudad o zona geográfica.",
    )
    pain_point = st.text_area(
        "Pain Point",
        value="automatización de procesos de soldadura y control de calidad en línea",
        help="Problema operativo que AIO Strategy resuelve.",
        height=100,
    )
    lead_mode = st.radio(
        "Modo de búsqueda",
        options=["decision_makers", "calls"],
        format_func=lambda x: {
            "decision_makers": "Decisores (email / LinkedIn)",
            "calls":           "Empresas para llamadas (solo Maps)",
        }[x],
        help=(
            "Decisores: Maps → Hunter Domain Search (→ Custom Search si responde). "
            "Empresas para llamadas: solo Google Maps, requiere teléfono; "
            "no usa Custom Search ni Hunter y no genera outreach."
        ),
    )
    output_type = st.selectbox(
        "Tipo de output",
        options=["both", "report_only", "outreach_only"],
        format_func=lambda x: {
            "both":          "Leads + Outreach",
            "report_only":   "Solo Leads (sin outreach)",
            "outreach_only": "Solo Outreach (sin búsqueda)",
        }[x],
        disabled=lead_mode == "calls",
        help="En modo 'Empresas para llamadas' siempre es 'Solo Leads'.",
    )

    with st.expander("🔧 Filtros de Google Maps"):
        maps_max_results = st.slider("Máx. resultados por búsqueda", 1, 20, 10)
        maps_min_rating_count = st.number_input(
            "Mín. reseñas en Maps", min_value=0, max_value=100, value=3,
            help="0 = sin filtro. Plantas B2B suelen tener pocas reseñas.",
        )
        maps_require_operational = st.checkbox(
            "Solo negocios operativos (OPERATIONAL)", value=True,
        )
    hunter_max_calls = 2
    if lead_mode == "decision_makers":
        hunter_max_calls = st.number_input(
            "Máx. llamadas Hunter por intento", min_value=0, max_value=20, value=2,
            help="Protege los créditos de Hunter (1 crédito por búsqueda con resultados; plan gratuito = 25/mes). Máx. por corrida = este valor × 3 intentos.",
        )

    st.divider()
    run_btn = st.button("🚀 Iniciar Prospección", type="primary", width='stretch')

    st.divider()
    st.header("🔗 Integraciones")
    sync_hubspot = st.checkbox(
        "Sincronizar leads a HubSpot",
        value=False,
        help=(
            "Cuando está activo, al terminar el pipeline se crean/actualizan "
            "contactos en el HubSpot de AIO Strategy (portal 51492182). "
            "Déjalo desactivado para compartir el link de pruebas sin riesgo "
            "de escribir en el CRM real."
        ),
    )
    if sync_hubspot and not os.getenv("HUBSPOT_ACCESS_TOKEN"):
        st.warning("HUBSPOT_ACCESS_TOKEN no está configurado — el sync fallará.")

    st.divider()
    st.caption("**API Keys activas**")
    for key, label in [
        ("GEMINI_API_KEY",        "Gemini (Copywriter)"),
        ("GOOGLE_MAPS_API_KEY",   "Google Maps"),
        ("GOOGLE_CSE_ID",         "Custom Search (opcional)"),
        ("HUNTER_API_KEY",        "Hunter.io"),
        ("HUBSPOT_ACCESS_TOKEN",  "HubSpot"),
    ]:
        icon = "🟢" if os.getenv(key) else "🔴"
        st.caption(f"{icon} {label}")

# ---------------------------------------------------------------------------
# Lógica de ejecución
# ---------------------------------------------------------------------------

def _run_pipeline(industry, region, pain_point, output_type, **options) -> AgentState:
    criteria = LeadGenerationTarget(
        industry=industry,
        region=region,
        pain_point=pain_point,
        output_type=output_type,
        **options,
    )
    initial_state: AgentState = {
        "target_criteria":  criteria,
        "next_step":        "",
        "plan_logs":        [],
        "api_logs":         [],
        "leads":            [],
        "outreach_drafts":  {},
        "search_attempts":  0,
        "error_message":    None,
    }
    app = build_graph()
    return asyncio.run(app.ainvoke(initial_state))


if run_btn:
    with st.spinner("Buscando empresas, enriqueciendo contactos y generando outreach..."):
        try:
            result = _run_pipeline(
                industry, region, pain_point, output_type,
                lead_mode=lead_mode,
                maps_max_results=int(maps_max_results),
                maps_min_rating_count=int(maps_min_rating_count),
                maps_require_operational=maps_require_operational,
                hunter_max_calls=int(hunter_max_calls),
            )
            st.session_state["result"] = result
            # Inicializar drafts editables con los generados
            st.session_state["edited_drafts"] = dict(result.get("outreach_drafts", {}))
            st.session_state.pop("hubspot_pushed", None)
            # Auto-push a HubSpot al finalizar pipeline — solo si el toggle está activo
            if sync_hubspot and result.get("leads"):
                if os.getenv("HUBSPOT_ACCESS_TOKEN"):
                    pushed = push_leads_to_hubspot(
                        result["leads"], result.get("outreach_drafts", {})
                    )
                    st.session_state["hubspot_pushed"] = pushed
                else:
                    st.warning("HUBSPOT_ACCESS_TOKEN no configurado. Agrega la clave en Secrets.")
        except Exception as e:
            st.error(f"Error al ejecutar el pipeline: {e}")
            st.stop()

# ---------------------------------------------------------------------------
# Resultados
# ---------------------------------------------------------------------------

if "result" in st.session_state:
    result: AgentState = st.session_state["result"]

    # --- Métricas ---
    col1, col2, col3 = st.columns(3)
    col1.metric("Leads calificados",   len(result["leads"]))
    col2.metric("Outreach generados",  len(result.get("outreach_drafts", {})))
    col3.metric("Decisiones Planner",  len(result["plan_logs"]))

    if st.session_state.get("hubspot_pushed"):
            pushed = st.session_state["hubspot_pushed"]
            st.success(f"✅ HubSpot: {len(pushed)} contacto(s) sincronizados — {', '.join(pushed.keys())}")

    if result.get("error_message"):
        st.warning(f"⚠️ {result['error_message']}")

    api_errors = [l for l in result.get("api_logs", []) if "❌" in l and not l.lstrip().startswith("↳")]
    if api_errors and result["leads"]:
        st.info(f"ℹ️ {len(api_errors)} API(s) reportaron errores en esta corrida — ver pestaña Audit Log.")

    st.divider()

    # --- Tabs ---
    tab_leads, tab_outreach, tab_audit = st.tabs(["📋 Leads", "✉️ Outreach Drafts", "🔍 Audit Log"])

    # TAB 1 — LEADS
    with tab_leads:
        leads = result["leads"]
        if not leads:
            st.info("No se encontraron leads calificados con los criterios actuales.")
        else:
            df = pd.DataFrame(leads)
            if "phone" not in df.columns:
                df["phone"] = None
            # Teléfono junto a la Web para que quede visible sin hacer scroll
            cols = ["company_name", "website", "phone"] + [
                c for c in df.columns if c not in ("company_name", "website", "phone")
            ]
            df = df[cols].rename(columns={
                "company_name":        "Empresa",
                "website":             "Web",
                "phone":               "Teléfono",
                "estimated_employees": "Empleados",
                "detected_signals":    "Señales detectadas",
                "contact_name":        "Contacto",
                "contact_role":        "Puesto",
                "contact_email":       "Email",
                "linkedin_profile":    "LinkedIn",
            })
            # Sin fuente real de headcount conectada (ver TODO en lead_finder.py) —
            # el pipeline solo produce 0. Mostrarlo tal cual se lee como dato real.
            df["Empleados"] = df["Empleados"].replace(0, "N/D")
            df["Teléfono"] = df["Teléfono"].fillna("N/D")
            st.dataframe(df, width='stretch', hide_index=True)

            # Descarga CSV
            csv = df.to_csv(index=False).encode("utf-8")
            st.download_button(
                label="⬇️ Descargar CSV",
                data=csv,
                file_name="leads_aio_strategy.csv",
                mime="text/csv",
            )

    # TAB 2 — OUTREACH DRAFTS
    with tab_outreach:
        drafts = st.session_state.get("edited_drafts", {})

        if not drafts:
            st.info("No hay outreach generados (output_type=report_only o pipeline sin leads).")
        else:
            st.caption("Los mensajes son editables antes de exportar a HubSpot.")

            for company in drafts:
                with st.expander(f"📨 {company}", expanded=True):
                    st.session_state["edited_drafts"][company] = st.text_area(
                        label="Mensaje",
                        value=drafts[company],
                        height=220,
                        key=f"draft_{company}",
                        label_visibility="collapsed",
                    )

            st.divider()

            if not sync_hubspot:
                st.info(
                    "Activa el toggle **\"Sincronizar leads a HubSpot\"** en la "
                    "barra lateral para habilitar la exportación manual."
                )
            else:
                hubspot_btn = st.button("📤 Exportar a HubSpot", type="primary")
                if hubspot_btn:
                    if not os.getenv("HUBSPOT_ACCESS_TOKEN"):
                        st.warning("HUBSPOT_ACCESS_TOKEN no configurado. Agrega la clave en Secrets.")
                    else:
                        with st.spinner("Exportando a HubSpot..."):
                            edited = st.session_state.get("edited_drafts", drafts)
                            pushed = push_leads_to_hubspot(result["leads"], edited)
                        if pushed:
                            st.success(f"✅ {len(pushed)} contacto(s) exportados a HubSpot.")
                            for company, cid in pushed.items():
                                st.caption(f"• {company} → ID `{cid}`")
                        else:
                            st.warning("Ningún lead fue exportado. Revisa los logs en la consola.")

    # TAB 3 — AUDIT LOG
    with tab_audit:
        st.subheader("Decisiones del Planner")
        st.caption("Cada línea es una decisión del Planner Supervisor.")
        for i, log in enumerate(result["plan_logs"], 1):
            st.write(f"**[{i}]** {log}")

        st.subheader("Estado de APIs")
        st.caption(
            "Status de cada API por intento (OK, ZERO_RESULTS, REQUEST_DENIED, "
            "OVER_QUERY_LIMIT…), mensaje de error y consulta exacta enviada."
        )
        api_logs = result.get("api_logs", [])
        if api_logs:
            st.code("\n".join(api_logs), language=None, wrap_lines=True)
        else:
            st.write("Sin llamadas a APIs registradas.")
