"""MaaS retira modelos (deepseek-v4-flash el 2026-10-08, deepseek-v4.1-flash a
fines de 2026-11): los entornos se crean con el de `modelos.DEEPSEEK`."""
import capabilities as caps
import modelos


def test_el_modelo_por_defecto_es_el_sucesor():
    assert caps.DEFAULT_MAAS_LLM_MODEL == caps.DEFAULT_MAAS_PPL_MODEL == modelos.DEEPSEEK == "deepseek-v4.1-flash-1017"
    assert caps.build_llm_connector("K")["parameters"]["model"] == modelos.DEEPSEEK
    assert caps.build_ppl_connector("K")["parameters"]["model"] == modelos.DEEPSEEK


def test_los_rankings_descartan_los_vacios():
    """El "top 5 IPs" del SIEM salía encabezado por un null: los eventos sin
    source.ip. Vale para cualquier dataset, también en las tools del agente."""
    p = caps.build_ppl_system_prompt("x*", [], {"a": "b"}, ppl_v3=True)
    assert "When ranking or grouping BY a field (top N, most frequent, count by X), first filter where isnotnull(<field>)" in p
    assert "unless the user asks about missing values" in caps.build_ppl_system_prompt("x*", [], {})


def test_razona_solo_con_deepseek():
    """deepseek-v4.1-flash con razonamiento: 25/25 en el mismo tiempo. glm: de ~3 a ~8 s."""
    for armar in (lambda m: caps.build_llm_connector("K", model=m), lambda m: caps.build_agent_connector("K", model=m)):
        assert '"chat_template_kwargs": {"thinking": true}' in armar(modelos.DEEPSEEK)["actions"][0]["request_body"]
        assert '"chat_template_kwargs": {"thinking": false}' in armar("glm-5.2")["actions"][0]["request_body"]



def test_el_ppl_nunca_razona():
    """Dentro del PPLTool, razonando contestaba con explicaciones y bloques de
    código alrededor de la consulta, y el PPLTool la ejecutaba tal cual."""
    for m in (modelos.DEEPSEEK, "glm-5.2"):
        assert '"chat_template_kwargs": {"thinking": false}' in caps.build_ppl_connector("K", model=m)["actions"][0]["request_body"]


def _agente():
    v = [{"tool_name": "PPLTool-x", "label": "X", "index_pattern": "x*", "ppl_system_prompt": "p"}]
    return caps.build_conversational_agent("L", "P", caps.build_agent_system_instruction(v), v)


def test_el_agente_le_pasa_al_ppltool_solo_su_parte():
    """Sin el JSON el PPLTool toma la pregunta original entera: con una que
    mezclaba varias cosas, el modelo de PPL contestaba con texto."""
    ppl = next(t for t in _agente()["tools"] if t["type"] == "PPLTool")
    assert 'El input es un JSON con SOLO la parte de la pregunta que se responde con estos datos: {"question": "<esa pregunta>"}.' in ppl["description"]


def test_el_agente_solo_consulta_datos():
    """La base de conocimiento (Documentos) salió: el agente tiene un PPLTool
    por caso y nada más."""
    a = _agente()
    assert {t["type"] for t in a["tools"]} == {"PPLTool"}
    assert "Documentos" not in a["llm"]["parameters"]["system_instruction"]
    assert a["llm"]["parameters"]["max_iteration"] == "10", "con 5 no llegaba a consultar, corregir y volver a consultar"


class _R:
    def __init__(self, status, data=None):
        import json
        self.status_code, self._d = status, data or {}
        self.text = json.dumps(self._d)

    def json(self):
        return self._d


def test_volver_a_activar_pone_el_modelo_nuevo_en_los_conectores(monkeypatch):
    """Cuando MaaS retiró deepseek-v4.1-flash (404), el chat de los entornos ya
    desplegados dejó de andar: el nombre vive en sus conectores. Se cambia en
    los que piden otro (con su prompt y la clave intactos); el que ya está, no
    se toca."""
    import main
    import maas_integrator
    import text2viz

    conectores = {"C-PPL": {"model": "deepseek-v4.1-flash", "system_prompt": caps.PPL_SISTEMA},
                  "C-LLM": {"model": "deepseek-v4.1-flash", "endpoint": "e"},
                  "C-T2V": {"model": modelos.DEEPSEEK}}
    de_modelo = {"PPL": "C-PPL", "LLM": "C-LLM", "T2V": "C-T2V"}
    puts, replegados = {}, []

    def req(m, url, user, password, json_body=None, timeout=30):
        ruta = url.split(":9200", 1)[1]
        if m == "POST" and ruta == "/_plugins/_ml/models/_search":
            assert json_body["query"]["term"]["name.keyword"] == text2viz.NOMBRE_DEL_MODELO
            return _R(200, {"hits": {"hits": [{"_id": "T2V"}]}})
        if m == "GET" and ruta.startswith("/_plugins/_ml/models/"):
            return _R(200, {"connector_id": de_modelo[ruta.rsplit("/", 1)[1]], "model_state": "DEPLOYED"})
        if m == "GET" and ruta.startswith("/_plugins/_ml/connectors/"):
            return _R(200, {"parameters": dict(conectores[ruta.rsplit("/", 1)[1]])})
        if m == "PUT":
            puts[ruta.rsplit("/", 1)[1]] = json_body
        if ruta.endswith("/_undeploy"):
            replegados.append(ruta.split("/")[-2])
        return _R(200, {})

    monkeypatch.setattr(main, "_os_req", req)
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    monkeypatch.setattr(maas_integrator, "get_maas_api_key", lambda: "CLAVE")
    hechos = main._modelos_de_maas_al_dia("http://x:9200", "a", "p",
                                          {"caso": {"ppl_model_id": "PPL", "llm_model_id": "LLM"}})
    assert hechos == [("de PPL", modelos.DEEPSEEK, ""), ("del asistente", modelos.DEEPSEEK, "")]
    assert puts["C-PPL"] == {"parameters": {"model": modelos.DEEPSEEK, "system_prompt": caps.PPL_SISTEMA},
                             "credential": {"maas_key": "CLAVE"}}
    assert puts["C-LLM"]["parameters"] == {"model": modelos.DEEPSEEK, "endpoint": "e"}
    assert "C-T2V" not in puts and replegados == ["PPL", "LLM"], "el que ya tiene el nuevo no se repliega"
