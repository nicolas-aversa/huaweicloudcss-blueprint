"""Los modelos de MaaS se eligen en ⚙ Configuración, de la lista que da MaaS.

Estaban fijos en el código y MaaS los retira: con deepseek-v4.1-flash (404) el
chat de todos los entornos dejó de andar hasta un deploy. Ahora se elige uno
que existe, se ve la fecha de baja del que está en uso, y antes de guardarlo se
prueba como lo va a llamar la plataforma."""
import pathlib
import types

import pytest
from fastapi.testclient import TestClient

import capabilities as caps
import main
import maas_integrator as mi
import modelos

_INDEX = pathlib.Path(__file__).resolve().parent.parent / "static" / "index.html"
LISTA = [{"id": "deepseek-v4.1-flash-1017", "estado": "active", "baja": "", "version": "20261017"},
         {"id": "glm-5.3", "estado": "active", "baja": "2027-01-15", "version": "20260814"}]


@pytest.fixture(autouse=True)
def _sin_variables(monkeypatch):
    for v in ("MAAS_LLM_MODEL", "MAAS_PPL_MODEL", "MAAS_PIPELINE_MODEL"):
        monkeypatch.delenv(v, raising=False)


def test_el_elegido_gana_a_la_variable_y_la_variable_al_default(monkeypatch):
    assert caps.maas_llm_model() == caps.maas_ppl_model() == modelos.DEEPSEEK
    assert mi.get_pipeline_model() == mi.DEFAULT_MODEL
    monkeypatch.setenv("MAAS_PPL_MODEL", "otro-ppl")
    assert caps.maas_ppl_model() == "otro-ppl" and caps.maas_llm_model() == modelos.DEEPSEEK
    mi.set_modelo_elegido("chat", "elegido-chat")
    mi.set_modelo_elegido("pipeline", "elegido-filtro")
    assert caps.maas_llm_model() == caps.maas_ppl_model() == "elegido-chat"
    assert mi.get_pipeline_model() == "elegido-filtro"
    assert caps.build_llm_connector("K")["parameters"]["model"] == "elegido-chat", "lo graba el conector"
    mi.set_modelo_elegido("chat", "")
    assert caps.maas_llm_model() == modelos.DEEPSEEK, "vacío = vuelve a seguir al de la plataforma"
    with pytest.raises(ValueError):
        mi.set_modelo_elegido("otro", "x")


def test_el_analisis_y_las_reglas_usan_el_elegido():
    import semantica
    import seguridad_derivada

    assert semantica._modelo() == seguridad_derivada._modelo() == modelos.DEEPSEEK
    mi.set_modelo_elegido("chat", "elegido-chat")
    assert semantica._modelo() == seguridad_derivada._modelo() == "elegido-chat"


def test_el_aviso_del_que_esta_en_uso():
    assert mi.aviso_de_modelo("deepseek-v4.1-flash-1017", LISTA) == ""
    assert "ya no está en MaaS" in mi.aviso_de_modelo("deepseek-v4.1-flash", LISTA)
    assert "se da de baja el 2027-01-15" in mi.aviso_de_modelo("glm-5.3", LISTA)
    assert mi._fecha_de_baja(None) == "" and mi._fecha_de_baja("2027-01-15T00:00:00Z") == "2027-01-15"
    assert mi._fecha_de_baja(1799971200) == "2027-01-15" == mi._fecha_de_baja(1799971200000)


class _Cliente:
    """Un cliente de MaaS: el modelo que no existe da 404; glm-5.3 rechaza
    `chat_template_kwargs` (como en MaaS); el resto contesta."""
    def __init__(self):
        self.pedidos = []
        self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=self._create))
        self.models = types.SimpleNamespace(list=lambda: [types.SimpleNamespace(model_dump=lambda d=d: {
            "id": d["id"], "status": d["estado"], "shutdown_date": d["baja"] or None, "version": d["version"]})
            for d in LISTA])

    def with_options(self, **kw):
        return self

    def _create(self, model, messages, max_tokens=None, extra_body=None):
        from openai import APIStatusError
        import httpx
        self.pedidos.append((model, extra_body))
        req = httpx.Request("POST", "https://maas/chat/completions")
        if model not in {d["id"] for d in LISTA}:
            raise APIStatusError("The model specified by the model parameter in the request does not exist.",
                                 response=httpx.Response(404, request=req), body=None)
        if model == "glm-5.3" and extra_body:
            raise APIStatusError("ModelArts.81001 unsupported parameter chat_template_kwargs",
                                 response=httpx.Response(400, request=req), body=None)
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="listo"))])


def test_se_prueba_como_lo_llama_la_plataforma(monkeypatch):
    cliente = _Cliente()
    monkeypatch.setattr(mi, "_build_client", lambda: cliente)
    r = mi.probar_modelo("chat", "deepseek-v4.1-flash-1017")
    assert r["ok"], r
    assert cliente.pedidos == [("deepseek-v4.1-flash-1017", {"chat_template_kwargs": {"thinking": True}}),
                               ("deepseek-v4.1-flash-1017", {"chat_template_kwargs": {"thinking": False}})], \
        "razonando, como el del asistente, y sin razonar, como el de PPL"
    malo = mi.probar_modelo("chat", "glm-5.3")
    assert not malo["ok"] and "conectores del chat" in malo["detail"]
    assert mi.probar_modelo("pipeline", "glm-5.3")["ok"], "para el filtro va sin esos parámetros"
    no_esta = mi.probar_modelo("chat", "deepseek-v4.1-flash")
    assert not no_esta["ok"] and "MaaS no tiene ese modelo" in no_esta["detail"]


def test_los_endpoints(monkeypatch):
    cliente = _Cliente()
    monkeypatch.setattr(mi, "_build_client", lambda: cliente)
    c = TestClient(main.app)
    d = c.get("/api/v1/settings/maas/modelos").json()
    assert [m["id"] for m in d["disponibles"]] == ["deepseek-v4.1-flash-1017", "glm-5.3"] and d["error"] == ""
    assert d["usos"]["chat"] == {"actual": modelos.DEEPSEEK, "elegido": "", "por_defecto": modelos.DEEPSEEK, "aviso": ""}
    assert "se da de baja el 2027-01-15" in d["usos"]["pipeline"]["aviso"]
    # Uno que no anda no se guarda.
    r = c.post("/api/v1/settings/maas/modelos", json={"uso": "chat", "modelo": "glm-5.3"})
    assert r.status_code == 400 and "conectores del chat" in r.json()["detail"]["message"]
    assert mi.modelo_elegido("chat") == ""
    r = c.post("/api/v1/settings/maas/modelos", json={"uso": "pipeline", "modelo": "deepseek-v4.1-flash-1017"})
    assert r.status_code == 200 and mi.get_pipeline_model() == "deepseek-v4.1-flash-1017"
    r = c.post("/api/v1/settings/maas/modelos", json={"uso": "pipeline", "modelo": ""})
    assert r.status_code == 200 and mi.get_pipeline_model() == mi.DEFAULT_MODEL
    assert c.post("/api/v1/settings/maas/modelos", json={"uso": "otro", "modelo": "x"}).status_code == 400
    # Sin lista (MaaS no contesta), igual se ve lo que está en uso.
    monkeypatch.setattr(mi, "_build_client", lambda: (_ for _ in ()).throw(RuntimeError("No hay API Key de MaaS")))
    d = c.get("/api/v1/settings/maas/modelos").json()
    assert d["disponibles"] == [] and "No hay API Key" in d["error"] and d["usos"]["chat"]["actual"] == modelos.DEEPSEEK


def test_el_front_elige_de_la_lista_y_el_default_no_se_fija():
    html = _INDEX.read_text(encoding="utf-8")
    assert 'id="settings-modelo-chat"' in html and 'id="settings-modelo-pipeline"' in html
    assert "fetch('/api/v1/settings/maas/modelos'" in html
    assert "elegido === sel.dataset.porDefecto ? '' : elegido" in html, \
        "elegir el por defecto lo deja siguiendo al de la plataforma"
    assert "refreshModelosDeMaas();" in html[html.index("function renderSettingsView()"):][:800]
