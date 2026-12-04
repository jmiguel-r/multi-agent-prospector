"""
tests/test_api_failures.py — Observabilidad de APIs externas

Cubre:
    1. Google Maps devuelve error (403 / 429 / red) → status visible, sin claves en logs
    2. Google Maps devuelve cero resultados → ZERO_RESULTS legítimo
    3. Filtros de Maps configurables + teléfono + consultas distintas por intento
    4. Custom Search 403 (causa raíz del incidente) → diagnóstico explícito + breaker
    5. Hunter Domain Search como fuente del decisor (OK / error / cero)
    6. Modo "Empresas para llamadas" sin Custom Search ni Hunter
    7. Planner cita el diagnóstico; Copywriter reporta fallos de Gemini
"""
import pytest

from state import LeadGenerationTarget
from planner import planner_node, MAX_SEARCH_ATTEMPTS
from lead_finder import lead_finder_node
from main import build_graph
import integrations.google_maps as gmaps
import integrations.hunter as hunter
import lead_finder

FAKE_MAPS_KEY   = "fake-maps-key-SECRET-123"
FAKE_HUNTER_KEY = "fake-hunter-key-SECRET-456"
FAKE_CSE_ID     = "fake-cse-id-SECRET-789"


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = str(self._body)

    def json(self):
        return self._body


def _place(name, web="https://planta.mx", status="OPERATIONAL", reviews=10, phone="442 123 4567"):
    p = {"displayName": {"text": name}, "businessStatus": status, "userRatingCount": reviews}
    if web:
        p["websiteUri"] = web
    if phone:
        p["nationalPhoneNumber"] = phone
    return p


_GOOGLE_403 = {"error": {"code": 403, "status": "PERMISSION_DENIED",
                         "message": "Requests to this API are blocked."}}


def _state(attempts=0, **criteria):
    base = dict(industry="maquinados metalmecánica", region="Querétaro",
                pain_point="automatización", output_type="both")
    base.update(criteria)
    return {
        "target_criteria": LeadGenerationTarget(**base),
        "next_step": "", "plan_logs": [], "api_logs": [], "leads": [],
        "outreach_drafts": {}, "search_attempts": attempts, "error_message": None,
    }


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ("GOOGLE_MAPS_API_KEY", "GOOGLE_CSE_ID", "HUNTER_API_KEY", "GEMINI_API_KEY", "GEMINI_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", FAKE_MAPS_KEY)
    monkeypatch.setattr("lead_finder.find_public_contact", lambda *a, **kw: None)
    hunter._DOMAIN_SEARCH_CACHE.clear()
    yield
    hunter._DOMAIN_SEARCH_CACHE.clear()


def _maps_returns(monkeypatch, response=None, exc=None, calls=None):
    def fake_post(url, json=None, headers=None, timeout=None):
        if calls is not None:
            calls.append(json["textQuery"])
        if exc:
            raise exc
        return response
    monkeypatch.setattr(gmaps.requests, "post", fake_post)


def _no_secrets(*texts):
    blob = " ".join(t or "" for t in texts)
    for secret in (FAKE_MAPS_KEY, FAKE_HUNTER_KEY, FAKE_CSE_ID):
        assert secret not in blob


# ---------------------------------------------------------------------------
# 1. MAPS — API devuelve error
# ---------------------------------------------------------------------------

class TestMapsApiError:

    def test_403_reports_request_denied_with_query(self, monkeypatch):
        _maps_returns(monkeypatch, FakeResponse(403, _GOOGLE_403))
        report = {}
        out = gmaps.search_companies("maquinados metalmecánica", "Querétaro", report=report)
        st = report["status"]
        assert out == []
        assert st.status == "REQUEST_DENIED" and st.http == 403
        assert "PERMISSION_DENIED" in st.message
        assert "Querétaro" in st.query

    def test_429_reports_over_query_limit(self, monkeypatch):
        _maps_returns(monkeypatch, FakeResponse(429, {"error": {"status": "RESOURCE_EXHAUSTED",
                                                                 "message": "Quota exceeded"}}))
        report = {}
        gmaps.search_companies("x", "y", report=report)
        assert report["status"].status == "OVER_QUERY_LIMIT"

    def test_network_error_is_reported_and_key_redacted(self, monkeypatch):
        _maps_returns(monkeypatch, exc=ConnectionError(
            f"Max retries exceeded with url: /v1?key={FAKE_MAPS_KEY}"))
        report = {}
        gmaps.search_companies("x", "y", report=report)
        st = report["status"]
        assert st.status == "NETWORK_ERROR"
        _no_secrets(st.to_log())

    def test_node_error_message_names_maps_api(self, monkeypatch):
        _maps_returns(monkeypatch, FakeResponse(403, _GOOGLE_403))
        result = lead_finder_node(_state())
        assert result["leads"] == []
        assert "Google Maps" in result["error_message"]
        assert "REQUEST_DENIED" in result["error_message"]
        assert "consulta=" in result["error_message"]
        assert any("❌" in l and "Google Maps" in l for l in result["api_logs"])
        _no_secrets(result["error_message"], *result["api_logs"])

    def test_missing_key_is_visible_not_silent(self, monkeypatch):
        monkeypatch.delenv("GOOGLE_MAPS_API_KEY")
        result = lead_finder_node(_state())
        assert "NO_KEY" in result["error_message"]

    @pytest.mark.asyncio
    async def test_pipeline_end_message_cites_maps_failure(self, monkeypatch):
        queries = []
        _maps_returns(monkeypatch, FakeResponse(403, _GOOGLE_403), calls=queries)
        final = await build_graph().ainvoke(_state())
        assert final["leads"] == []
        assert "Google Maps" in final["error_message"] and "REQUEST_DENIED" in final["error_message"]
        # Cada reintento usa una consulta distinta
        assert len(queries) == MAX_SEARCH_ATTEMPTS
        assert len(set(queries)) == MAX_SEARCH_ATTEMPTS


# ---------------------------------------------------------------------------
# 2. MAPS — cero resultados / todo filtrado
# ---------------------------------------------------------------------------

class TestMapsZeroResults:

    def test_empty_body_is_zero_results(self, monkeypatch):
        _maps_returns(monkeypatch, FakeResponse(200, {}))
        report = {}
        assert gmaps.search_companies("x", "y", report=report) == []
        assert report["status"].status == "ZERO_RESULTS"
        assert not report["status"].is_error

    def test_node_says_zero_is_legitimate(self, monkeypatch):
        _maps_returns(monkeypatch, FakeResponse(200, {}))
        result = lead_finder_node(_state())
        assert "ZERO_RESULTS legítimo" in result["error_message"]

    def test_all_filtered_is_explained(self, monkeypatch):
        _maps_returns(monkeypatch, FakeResponse(200, {"places": [
            _place("A", web=None), _place("B", reviews=1), _place("C", status="CLOSED_PERMANENTLY"),
        ]}))
        result = lead_finder_node(_state())
        msg = result["error_message"]
        assert "ninguno pasó los filtros" in msg
        assert "1 sin website" in msg and "1 no operativo" in msg and "1 <3 reseñas" in msg


# ---------------------------------------------------------------------------
# 3. MAPS — filtros configurables, teléfono, variantes de consulta
# ---------------------------------------------------------------------------

class TestMapsOptions:

    def test_min_rating_count_is_configurable(self, monkeypatch):
        _maps_returns(monkeypatch, FakeResponse(200, {"places": [_place("Taller", reviews=1)]}))
        assert gmaps.search_companies("x", "y") == []
        assert len(gmaps.search_companies("x", "y", min_rating_count=0)) == 1

    def test_operational_filter_can_be_disabled(self, monkeypatch):
        _maps_returns(monkeypatch, FakeResponse(200, {"places": [_place("T", status=None)]}))
        assert len(gmaps.search_companies("x", "y", require_operational=False)) == 1

    def test_phone_is_extracted(self, monkeypatch):
        _maps_returns(monkeypatch, FakeResponse(200, {"places": [_place("T", phone="442 555 0000")]}))
        assert gmaps.search_companies("x", "y")[0]["phone"] == "442 555 0000"

    def test_field_mask_requests_phone(self):
        assert "places.nationalPhoneNumber" in gmaps._FIELD_MASK

    def test_query_variants_differ_per_attempt(self):
        qs = [gmaps.query_for_attempt("maquinados metalmecánica", "Querétaro", i) for i in range(3)]
        assert len(set(qs)) == 3
        assert all("Querétaro" in q for q in qs)


# ---------------------------------------------------------------------------
# 4. CUSTOM SEARCH 403 — causa raíz del incidente
# ---------------------------------------------------------------------------

class TestCustomSearchDenied:

    def test_cse_403_is_named_in_diagnosis_and_breaker_trips(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_CSE_ID", FAKE_CSE_ID)
        _maps_returns(monkeypatch, FakeResponse(200, {"places": [
            _place("A", web="https://a.mx"), _place("B", web="https://b.mx"),
        ]}))
        cse_calls = []

        def fake_get(url, params=None, timeout=None, **kw):
            cse_calls.append(params["q"])
            return FakeResponse(403, _GOOGLE_403)
        monkeypatch.setattr(lead_finder.requests, "get", fake_get)

        result = lead_finder_node(_state())
        msg = result["error_message"]
        assert result["leads"] == []
        assert "Google Custom Search REQUEST_DENIED (HTTP 403)" in msg
        assert len(cse_calls) == 1  # no se vuelve a llamar tras el 403
        assert any('consulta="' in l and "site:linkedin.com" in l for l in result["api_logs"])
        _no_secrets(msg, *result["api_logs"])


# ---------------------------------------------------------------------------
# 5. HUNTER DOMAIN SEARCH
# ---------------------------------------------------------------------------

def _hunter_returns(monkeypatch, response, calls=None, cse_response=None):
    """`requests` es un único módulo compartido: enrutar por URL (Hunter vs Custom Search)."""
    cse_response = cse_response or FakeResponse(403, _GOOGLE_403)  # CSE caído, como en producción

    def fake_get(url, params=None, headers=None, timeout=None):
        if "customsearch" in url:
            return cse_response
        if calls is not None:
            calls.append(params)
        assert FAKE_HUNTER_KEY not in str(params)  # la clave va en header, no en la URL
        return response
    monkeypatch.setattr(hunter.requests, "get", fake_get)


class TestHunterDomainSearch:

    @pytest.fixture(autouse=True)
    def hunter_env(self, monkeypatch):
        monkeypatch.setenv("HUNTER_API_KEY", FAKE_HUNTER_KEY)
        monkeypatch.setenv("GOOGLE_CSE_ID", FAKE_CSE_ID)
        _maps_returns(monkeypatch, FakeResponse(200, {"places": [_place("Planta A", web="https://a.mx")]}))

    def test_finds_decision_maker_without_custom_search(self, monkeypatch):
        _hunter_returns(monkeypatch, FakeResponse(200, {"data": {"emails": [
            {"value": "ventas@a.mx", "first_name": "Ana", "last_name": "Pérez",
             "position": "Ejecutiva de ventas", "seniority": "junior", "confidence": 95},
            {"value": "jlopez@a.mx", "first_name": "Juan", "last_name": "López",
             "position": "Gerente de Planta", "seniority": "executive",
             "department": "operations", "confidence": 88,
             "linkedin": "https://linkedin.com/in/jlopez"},
        ]}}))
        result = lead_finder_node(_state())
        lead = result["leads"][0]
        assert lead["contact_name"] == "Juan López"
        assert lead["contact_role"] == "Gerente de Planta"
        assert lead["contact_email"] == "jlopez@a.mx"
        assert lead["phone"] == "442 123 4567"
        assert result["error_message"] is None

    def test_hunter_401_is_reported_and_breaker_trips(self, monkeypatch):
        calls = []
        _maps_returns(monkeypatch, FakeResponse(200, {"places": [
            _place("A", web="https://a.mx"), _place("B", web="https://b.mx"),
        ]}))
        _hunter_returns(monkeypatch, FakeResponse(401, {"errors": [
            {"id": "authentication_failed", "details": "No user found for the API key supplied"}]}),
            calls=calls)
        result = lead_finder_node(_state())
        assert len(calls) == 1
        assert "Hunter Domain Search REQUEST_DENIED (HTTP 401)" in result["error_message"]
        _no_secrets(result["error_message"], *result["api_logs"])

    def test_hunter_zero_results_is_legitimate(self, monkeypatch):
        monkeypatch.delenv("GOOGLE_CSE_ID")  # CSE no configurado → NO_KEY, no es error
        _hunter_returns(monkeypatch, FakeResponse(200, {"data": {"emails": []}}))
        result = lead_finder_node(_state())
        assert any("Hunter Domain Search" in l and "ZERO_RESULTS" in l for l in result["api_logs"])
        assert "legítimamente cero" in result["error_message"]

    def test_budget_limits_hunter_calls(self, monkeypatch):
        calls = []
        _maps_returns(monkeypatch, FakeResponse(200, {"places": [
            _place(f"P{i}", web=f"https://p{i}.mx") for i in range(4)]}))
        _hunter_returns(monkeypatch, FakeResponse(200, {"data": {"emails": []}}), calls=calls)
        result = lead_finder_node(_state(hunter_max_calls=2))
        assert len(calls) == 2
        assert any("tope de 2" in l for l in result["api_logs"])


# ---------------------------------------------------------------------------
# 6. MODO "EMPRESAS PARA LLAMADAS"
# ---------------------------------------------------------------------------

class TestCallsMode:

    def test_calls_mode_uses_only_maps(self, monkeypatch):
        monkeypatch.setenv("HUNTER_API_KEY", FAKE_HUNTER_KEY)
        _maps_returns(monkeypatch, FakeResponse(200, {"places": [
            _place("Con tel", web=None, phone="442 111 2222"),
            _place("Sin tel", phone=None),
        ]}))

        def boom(*a, **kw):
            raise AssertionError("no debe llamar a Hunter/CSE en modo llamadas")
        monkeypatch.setattr(lead_finder, "find_decision_maker", boom)
        monkeypatch.setattr(lead_finder, "_find_contact_name", boom)
        monkeypatch.setattr(lead_finder, "find_public_contact", boom)

        result = lead_finder_node(_state(lead_mode="calls"))
        assert [l["company_name"] for l in result["leads"]] == ["Con tel"]
        assert result["leads"][0]["phone"] == "442 111 2222"

    def test_planner_skips_copywriter_in_calls_mode(self):
        st = _state(lead_mode="calls")
        st["leads"] = [{"company_name": "X"}]
        assert planner_node(st)["next_step"] == "END"


# ---------------------------------------------------------------------------
# 7. PLANNER + COPYWRITER
# ---------------------------------------------------------------------------

class TestPlannerAndCopywriterDiagnostics:

    def test_planner_retry_message_cites_last_diagnosis(self):
        st = _state(attempts=1)
        st["error_message"] = "Google Custom Search REQUEST_DENIED (HTTP 403)"
        out = planner_node(st)
        assert out["next_step"] == "lead_finder"
        assert "REQUEST_DENIED" in out["plan_logs"][0]

    def test_planner_end_message_cites_last_diagnosis(self):
        st = _state(attempts=MAX_SEARCH_ATTEMPTS)
        st["error_message"] = "respondió OK con 0 resultados (ZERO_RESULTS legítimo)"
        out = planner_node(st)
        assert out["next_step"] == "END"
        assert "ZERO_RESULTS legítimo" in out["error_message"]

    @pytest.mark.asyncio
    async def test_gemini_error_falls_back_and_is_logged(self, monkeypatch):
        from copywriter import copywriter_node
        import google.genai

        class FakeApiError(Exception):
            code, status, message = 403, "PERMISSION_DENIED", "API key not valid"

        class FakeModels:
            def generate_content(self, **kw):
                raise FakeApiError()

        class FakeClient:
            def __init__(self, api_key=None):
                self.models = FakeModels()

        monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key-SECRET")
        monkeypatch.setattr(google.genai, "Client", FakeClient)
        st = _state()
        st["leads"] = [{"company_name": "Planta A", "contact_name": None, "contact_role": None,
                        "detected_signals": "Maquinado CNC"}]
        out = await copywriter_node(st)
        assert "Planta A" in out["outreach_drafts"]  # template de fallback
        log = "\n".join(out["api_logs"])
        assert "REQUEST_DENIED" in log and "Planta A" in log
        assert "fake-gemini-key-SECRET" not in log

    @pytest.mark.asyncio
    async def test_gemini_model_404_falls_back_and_is_logged(self, monkeypatch):
        """Modelo retirado/inexistente (404 NOT_FOUND) → fallback + error en Audit Log."""
        from copywriter import copywriter_node
        import google.genai
        from google.genai import errors

        retired = "gemini-3.1-pro-preview"
        body = {"error": {"code": 404, "status": "NOT_FOUND",
                          "message": f"models/{retired} is not found for API version v1, "
                                     "or is not supported for generateContent."}}
        seen = {}

        class FakeModels:
            def generate_content(self, **kw):
                seen["model"] = kw["model"]
                raise errors.ClientError(404, body)

        class FakeClient:
            def __init__(self, api_key=None):
                self.models = FakeModels()

        monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key-SECRET")
        monkeypatch.setenv("GEMINI_MODEL", retired)
        monkeypatch.setattr(google.genai, "Client", FakeClient)
        st = _state()
        st["leads"] = [{"company_name": "Planta A", "contact_name": None, "contact_role": None,
                        "detected_signals": "Maquinado CNC"}]
        out = await copywriter_node(st)
        assert seen["model"] == retired                       # respeta GEMINI_MODEL
        assert "AIO Strategy" in out["outreach_drafts"]["Planta A"]  # template de fallback
        log = "\n".join(out["api_logs"])
        assert "NOT_FOUND" in log and retired in log and "fallback" in log
        assert "fake-gemini-key-SECRET" not in log

    def test_gemini_model_default_is_stable_and_configurable(self, monkeypatch):
        from copywriter import get_gemini_model, DEFAULT_GEMINI_MODEL
        assert "preview" not in DEFAULT_GEMINI_MODEL and "exp" not in DEFAULT_GEMINI_MODEL
        assert get_gemini_model() == DEFAULT_GEMINI_MODEL
        monkeypatch.setenv("GEMINI_MODEL", "  gemini-x-test  ")
        assert get_gemini_model() == "gemini-x-test"

    @pytest.mark.asyncio
    async def test_calls_mode_never_invokes_gemini(self, monkeypatch):
        from copywriter import copywriter_node
        import google.genai

        def boom(*a, **kw):
            raise AssertionError("Gemini no debe invocarse en modo llamadas")

        monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key-SECRET")
        monkeypatch.setattr(google.genai, "Client", boom)
        st = _state(lead_mode="calls")
        st["leads"] = [{"company_name": "Planta A", "contact_name": None, "contact_role": None,
                        "detected_signals": "Maquinado CNC", "phone": "+52 442 000 0000"}]
        out = await copywriter_node(st)
        assert out["outreach_drafts"] == {}
        assert "SKIPPED" in out["api_logs"][0]
        # y el Planner nunca enruta a copywriter en modo llamadas
        assert planner_node(st)["next_step"] == "END"
