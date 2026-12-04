# CLAUDE.md — Multi-Agent B2B Prospector

## Qué es este proyecto
Sistema multi-agente construido con LangGraph que automatiza la prospección B2B
de PyMEs manufactureras en el Bajío (México) para AIO Strategy.

Dado un criterio de prospección, el sistema:
1. Encuentra empresas físicas en la región (Google Maps)
2. Enriquece cada empresa con el tomador de decisión (Hunter Domain Search — estrategia Zero Cost)
   — o, en modo "Empresas para llamadas", entrega solo empresas con teléfono (solo Maps)
3. Genera mensajes de outreach personalizados "ingeniero a ingeniero" (Gemini, modelo configurable vía `GEMINI_MODEL`)

## Arquitectura — Patrón Supervisor Puro (LangGraph)
```
START → Planner → lead_finder → Planner → copywriter → Planner → END
```
El Planner es el ÚNICO punto de decisión. Ningún agente enruta directamente a otro.

## Estado actual de los archivos

| Archivo | Estado | Notas |
|---------|--------|-------|
| `state.py` | ✅ Completo | Contrato de datos — cambios solo aditivos y revisados (dic 2026: `phone`, `api_logs`, `lead_mode`, filtros de Maps, `hunter_max_calls`) |
| `main.py` | ✅ Completo | Grafo ensamblado y probado end-to-end |
| `planner.py` | ✅ Completo | Routing determinista, no requiere LLM |
| `lead_finder.py` | ✅ Completo | Maps → Pre-Hunter → Hunter Domain Search → CSE opcional → Email Finder; modo `calls`; registra estado de cada API en `api_logs` |
| `copywriter.py` | ✅ Completo | Async, Gemini (`GEMINI_MODEL`, default estable `gemini-2.5-pro`), fallback sin key o ante cualquier error (p. ej. 404 de modelo); no invoca Gemini en modo `calls` |
| `app.py` | ✅ Completo | Streamlit UI: tabla de leads, drafts editables, export a HubSpot |
| `integrations/google_maps.py` | ✅ Completo | Places API (New) — filtros configurables, teléfono, consulta distinta por intento, nunca lanza: reporta status |
| `integrations/api_status.py` | ✅ Completo | `ApiStatus`/`ApiTally`: status normalizado (OK, ZERO_RESULTS, REQUEST_DENIED, OVER_QUERY_LIMIT…) + `redact()` de claves |
| `integrations/hunter.py` | ✅ Completo | `find_public_contact()` (0 créditos) + `find_decision_maker()` (Domain Search, caché por dominio) + `enrich_with_hunter()` (Email Finder) |
| `integrations/hubspot.py` | ✅ Completo | `push_leads_to_hubspot()`: upsert contacto + nota con draft; tolerante a fallos por lead |
| `integrations/apollo.py` | 🗄 Deprecado | Reemplazado por Hunter.io — conservado como referencia histórica |
| `tests/test_pipeline.py` | ✅ Completo | Tests verdes: validación, routing, filtro de calidad, e2e |
| `tests/test_api_failures.py` | ✅ Completo | Errores de API, cero resultados, CSE 403, Domain Search, modo llamadas, Gemini (error, 404 de modelo, modo llamadas sin Gemini) |

## Reglas de arquitectura — NO cambiar sin revisar el diseño

1. **Reducer de `leads`**: usa `Annotated[List[LeadInfo], add]` — acumulación entre
   iteraciones. Si el Copywriter necesita modificar leads existentes, NO devuelva
   la lista completa — usa `outreach_drafts` (campo separado, sin reducer).

2. **`outreach_drafts`**: sin `Annotated` — LangGraph reemplaza el campo completo
   en cada ejecución del Copywriter. Esto es intencional (el Copywriter genera
   todos los drafts en una sola pasada).

3. **Planner como single point of control**: nunca añadir aristas directas entre
   `lead_finder` y `copywriter`. Ambos siempre regresan al Planner.

4. **`copywriter_node` es `async def`**: el grafo se invoca con `app.ainvoke()`.
   No cambiar a `app.invoke()` o se rompe la concurrencia del Copywriter.

5. **Filtro de calidad en Lead Finder**: en modo `decision_makers` un lead se
   descarta si no tiene `contact_email` NI `linkedin_profile`. No bajar este umbral.
   El modo `calls` es un producto distinto (lista para llamar): exige teléfono y
   el Planner lo trata como `report_only`.

6. **Anti-loop**: `search_attempts` en el State + `MAX_SEARCH_ATTEMPTS = 3`
   en `planner.py`. Si Lead Finder no encuentra nada en 3 intentos, el Planner
   termina con `error_message`.

7. **Nunca una lista vacía sin razón visible**: toda llamada externa produce un
   `ApiStatus` que va a `api_logs` (con la consulta exacta, sin claves). Si un
   intento termina sin leads, `lead_finder` escribe el diagnóstico en
   `error_message` y el Planner lo cita. Las claves de Hunter van en header
   (`X-API-KEY`), nunca en la URL.

## Variables de entorno requeridas

```bash
GEMINI_API_KEY=...        # Copywriter
GEMINI_MODEL=...          # OPCIONAL — default `gemini-2.5-pro` (estable, nunca "preview")
GOOGLE_MAPS_API_KEY=...   # integrations/google_maps.py + _find_contact_name() en lead_finder.py
GOOGLE_CSE_ID=...         # OPCIONAL — Custom Search (LinkedIn). Respondía 403 en dic 2026
HUNTER_API_KEY=...        # integrations/hunter.py — Domain Search + Email Finder
HUBSPOT_ACCESS_TOKEN=...  # integrations/hubspot.py
```

**Nota:** Apollo.io fue reemplazado por Hunter.io (1 jul 2026).
Razones: tier gratuito (25 Email Finder/mes vs Apollo $49+/mes),
endpoint más simple (domain + first_name + last_name → email),
y estrategia "Zero Cost" que protege créditos con scraping previo.

Sin estas claves el sistema degrada graciosamente:
- Sin `GOOGLE_CSE_ID` (o si responde REQUEST_DENIED/OVER_QUERY_LIMIT): CSE se omite el resto del intento; el decisor viene de Hunter Domain Search.
- Sin `HUNTER_API_KEY`: se activa `_enrich_mock()` (fallback hard-coded para tests).
- Sin `GEMINI_API_KEY`, o si Gemini falla (modelo inexistente, cuota, red): el Copywriter usa el template de fallback y registra el error en `api_logs`.

## Único mock restante

| Función | Propósito | Cuándo se activa |
|---------|-----------|-----------------|
| `_enrich_mock(domain)` en `lead_finder.py` | Simula respuesta de Hunter.io | Solo cuando `HUNTER_API_KEY` no está definida |

## Estado del pipeline — todo en producción

Todas las integraciones reales están implementadas y conectadas:

```
Google Maps Places API (New)
    ↓  empresas + dominio + snippet
Pre-Hunter scraping (find_public_contact)
    ↓  correo público si existe (0 créditos)
Hunter Domain Search (dominio de Maps)
    ↓  decisor: nombre, puesto, email, LinkedIn (tope hunter_max_calls por intento, default 2 → máx. 6 créditos por corrida; plan gratuito = 25/mes)
Google Custom Search → LinkedIn   [OPCIONAL, solo si responde bien]
    ↓  nombre/rol si Hunter no encontró decisor
Hunter.io Email Finder
    ↓  correo (solo con nombre de CSE y sin correo público)
Filtro de calidad (email OR linkedin requerido)
    ↓
HubSpot CRM (upsert contacto + nota con outreach draft)
```
