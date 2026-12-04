"""
capabilities.py
===============

Builders **puros** (sin I/O) de los artefactos de OpenSearch que la plataforma
provisiona por REST para demostrar *capabilities* más allá de logs+dashboards:

- **Analítica conversacional** — UN solo agente ml-commons (LLM + un PPLTool por
  vertical) que traduce preguntas en lenguaje natural a PPL y las ejecuta sobre
  la fuente correcta según la pregunta.
- **Forecasting** — 3 forecasters por vertical (volumen / fallos-críticos /
  entidades únicas), definidos en el spec de cada vertical.

Cada builder devuelve el `dict` (o `str`) del *body* que espera la API de
OpenSearch; la orquestación REST (crear/pollear/borrar) vive en `main.py`. El
system prompt del PPLTool y el `system_instruction` del agente se **generan
desde el schema** del tipo (enum de operaciones, campos, índice) — ese es el
acelerador: convierte la parte tediosa/frágil (enumerar campos y reglas) en un
click.

`_CAPABILITY_SPECS` mapea `slug -> params del vertical`: `fintech-transactions`,
`oil-gas` (Volve/Equinor), `media-retail-ecommerce` (sample de OpenSearch) y
`health` (Synthea).
"""

from __future__ import annotations

import os
import re
from typing import Any

import modelos as _modelos
import verticals as _verticals


def _sanitize_desc(s: str) -> str:
    """OpenSearch valida las descripciones de modelos/connectors: solo permite
    letras, números, espacios y `.,!?():@-_'/"`. Un `→` o un acento hace fallar el
    `_register` con 400. Colapsamos cualquier char no permitido a un espacio para
    que una descripción nunca rompa el provisioning en silencio."""
    return re.sub(r"[^A-Za-z0-9 .,!?():@\-_'/\"]+", " ", s or "").strip()

# ── Defaults del connector MaaS ──────────────────────────────────────────────
# Endpoint que el CLUSTER usa para llamar a MaaS (distinto del que usa el backend
# de la plataforma). El operador probó `api-ap-southeast-1`. Configurable por env.
DEFAULT_MAAS_CONNECTOR_ENDPOINT = "api-ap-southeast-1.modelarts-maas.com"
# deepseek-v4-flash se depreca el 2026-10-08. Su sucesor: medido en un cluster
# CSS 3.4 con las preguntas de cada caso, genera PPL igual de bien (incluido el
# join con campos con punto, que glm-5.x y deepseek-v4-pro fallan), es el más
# rápido (~2,3 s contra 5-7 s de glm) y acepta `chat_template_kwargs` y tools.
# deepseek-v4.1-flash se retiró a fines de 2026-11: va su versión con fecha
# (`modelos.DEEPSEEK`, el mismo nombre para todo lo que usa la plataforma).
DEFAULT_MAAS_LLM_MODEL = _modelos.DEEPSEEK
DEFAULT_MAAS_PPL_MODEL = _modelos.DEEPSEEK


def maas_connector_endpoint() -> str:
    return os.getenv("MAAS_CONNECTOR_ENDPOINT", DEFAULT_MAAS_CONNECTOR_ENDPOINT).strip() or DEFAULT_MAAS_CONNECTOR_ENDPOINT


def maas_llm_model() -> str:
    """Razonador del agente conversacional de OpenSearch: el elegido en
    ⚙ Configuración, MAAS_LLM_MODEL o el de `modelos.py`."""
    import maas_integrator
    return maas_integrator.get_chat_model("llm")


def maas_ppl_model() -> str:
    """Traductor NL→PPL del agente conversacional de OpenSearch: el elegido en
    ⚙ Configuración, MAAS_PPL_MODEL o el de `modelos.py`."""
    import maas_integrator
    return maas_integrator.get_chat_model("ppl")


def trusted_endpoint_regex(endpoint: str | None = None) -> str:
    """Regex para `plugins.ml_commons.trusted_connector_endpoints_regex` que
    matchea el endpoint MaaS usado por el connector."""
    ep = (endpoint or maas_connector_endpoint()).replace(".", r"\.")
    return rf"^https://{ep}/.*$"


def destinos_permitidos(endpoint: str | None = None) -> list[str]:
    """A dónde pueden llamar los conectores: MaaS (el asistente) y NVIDIA (los
    vectores de la búsqueda). Las dos siempre: poner una lista con una sola
    pisaba a la otra al reprovisionar."""
    import busqueda

    return [trusted_endpoint_regex(endpoint), busqueda.DESTINO_PERMITIDO]


# ── Cluster settings (ml-commons) ────────────────────────────────────────────

def build_cluster_settings(endpoint: str | None = None) -> dict[str, Any]:
    """PUT /_cluster/settings (persistent): habilita connectors remotos, correr
    en el nodo de datos (cluster de 1 nodo, sin ML node dedicado) y memoria de
    conversación para el agente."""
    return {
        "persistent": {
            "plugins.ml_commons.trusted_connector_endpoints_regex": destinos_permitidos(endpoint),
            "plugins.ml_commons.only_run_on_ml_node": False,
            "plugins.ml_commons.memory_feature_enabled": True,
            "plugins.ml_commons.connector_access_control_enabled": False,
            "cluster.max_shards_per_node": 5000,
        }
    }


# ── Qué tiene el cluster ─────────────────────────────────────────────────────

# Lo que la plataforma sabe usar, con el nombre que se muestra, en este orden.
FUNCIONES_DEL_CLUSTER = {
    "ml": "ML Commons",
    "ppl_v3": "PPL 3 (Calcite)",
    "ad": "Anomaly Detection",
    "alerting": "Alerting",
    "security_analytics": "Security Analytics",
}

# La palabra que identifica a cada plugin en el `component` de `_cat/plugins`
# (opensearch-ml, opensearch-anomaly-detection, opensearch-notifications-core…).
_PLUGIN_DE = {
    "ml": "ml",
    "ppl": "sql",
    "skills": "skills",
    "ad": "anomaly-detection",
    "alerting": "alerting",
    "notifications": "notifications",
    "security_analytics": "security-analytics",
}


def _calcite(settings: dict) -> bool | None:
    """El valor efectivo de `plugins.calcite.enabled` (transient > persistent >
    default), plano o anidado. None si el cluster no lo informa."""
    for nivel in ("transient", "persistent", "defaults"):
        bloque = (settings or {}).get(nivel) or {}
        valor = bloque.get("plugins.calcite.enabled")
        if valor is None:
            valor = ((bloque.get("plugins") or {}).get("calcite") or {}).get("enabled")
        if valor is not None:
            return str(valor).lower() == "true"
    return None


def resumir_capacidades(plugins: list, settings: dict) -> dict[str, Any]:
    """Qué funciones de OpenSearch hay en el cluster, desde `_cat/plugins` y los
    settings. Un plugin cuenta si su palabra aparece ENTERA entre guiones: "ml"
    es opensearch-ml, no cualquier componente que contenga esas letras."""
    componentes = sorted({str(p.get("component")) for p in plugins or []
                          if isinstance(p, dict) and p.get("component")})
    tiene = lambda palabra: any(f"-{palabra}-" in f"-{c}-" for c in componentes)  # noqa: E731
    out: dict[str, Any] = {clave: tiene(palabra) for clave, palabra in _PLUGIN_DE.items()}
    # PPL 3 corre sobre Calcite (prendido por defecto desde 3.3).
    out["calcite"] = _calcite(settings)
    out["ppl_v3"] = out["ppl"] and out["calcite"] is True
    out["plugins"] = componentes
    out["funciones"] = [{"clave": k, "nombre": n, "ok": bool(out[k])}
                        for k, n in FUNCIONES_DEL_CLUSTER.items()]
    return out


# ── Connectors (MaaS, OpenAI-compat) ─────────────────────────────────────────

# El path del cluster a MaaS sale por el NAT/SNAT (ver terraform): el primer hop
# puede tardar y MaaS responde con timeouts intermitentes. Timeouts HOLGADOS +
# reintentos para que un blip transitorio o una generación lenta no mate la tool
# call. En particular, el connector del PPLTool manda un system prompt grande
# (schema + operaciones + ejemplos) → la generación de PPL con deepseek tarda más
# que un chat corto; con read_timeout apretado el connector cortaba y ml-commons
# lo reportaba como "remote endpoint error". El timeout del proxy de Dashboards NO
# es la restricción (el `_execute` completa y devuelve 200), así que holgado es OK.
_CLIENT_CONFIG = {
    "max_connection": 200,
    "connection_timeout": 30000,
    "read_timeout": 120000,
    "retry_backoff_millis": 1000,
    "retry_timeout_seconds": 60,
    "max_retry_times": 5,
    "retry_backoff_policy": "constant",
    "skip_ssl_verification": True,
}


def _razona(model: str) -> str:
    """El valor JSON de `thinking` para el connector. Prendido en deepseek: en un
    cluster CSS 3.4, deepseek-v4.1-flash con razonamiento acertó 25/25 consultas
    (24/25 sin) en el mismo tiempo (~2,6 s). Apagado en el resto: a glm-5.2 lo
    lleva de ~3 a ~8 s."""
    return "true" if str(model).startswith("deepseek") else "false"


def _connector_action(request_body: str, endpoint: str) -> dict[str, Any]:
    return {
        "action_type": "PREDICT",
        "method": "POST",
        "url": "https://${parameters.endpoint}/openai/v1/chat/completions",
        "headers": {
            "Authorization": "Bearer ${credential.maas_key}",
            "Content-Type": "application/json",
        },
        "request_body": request_body,
    }


def build_llm_connector(api_key: str, endpoint: str | None = None, model: str | None = None,
                        razonar: bool | None = None) -> dict[str, Any]:
    """Connector del LLM del agente conversacional: chat genérico
    (system_instruction + prompt). `razonar`: None = según el modelo."""
    endpoint = endpoint or maas_connector_endpoint()
    model = model or maas_llm_model()
    razona = _razona(model) if razonar is None else ("true" if razonar else "false")
    request_body = (
        '{ "model": "${parameters.model}", "messages": ['
        '{"role": "system", "content": "${parameters.system_instruction:-You are a helpful assistant}"}, '
        '{"role": "user", "content": "${parameters.prompt}"}], '
        '"temperature": 0, "chat_template_kwargs": {"thinking": ' + razona + '} }'
    )
    return {
        "name": "MaaS LLM (platform)",
        "description": _sanitize_desc("LLM MaaS (no-thinking) para el agente conversacional"),
        "version": "1.0",
        "protocol": "http",
        "parameters": {"endpoint": endpoint, "model": model},
        "credential": {"maas_key": api_key},
        "actions": [_connector_action(request_body, endpoint)],
        "client_config": _CLIENT_CONFIG,
    }


# El mensaje de sistema del modelo de PPL: el mismo para todos los casos. El
# PPLTool de ml-commons NO manda el `system_prompt` de la herramienta: el modelo
# recibía siempre el default del conector, armado para UN caso (en la ECS, el de
# pozos, viejo: el PPLTool de emergencias generaba consultas sobre el índice de
# pozos y las reglas nuevas no llegaban). Las instrucciones de cada caso van en
# la plantilla `prompt` de su PPLTool (ver plantilla_del_ppltool); el `_predict`
# directo del chat sigue pasando el suyo como `system_prompt`.
PPL_SISTEMA = ("You are a PPL query generator for OpenSearch. The user message gives the data source, its fields, "
               "the rules and the question: follow them. Output ONLY the raw PPL query, with no explanation and no "
               "markdown code fences.")


def plantilla_del_ppltool(ppl_system_prompt: str) -> str:
    """La plantilla `prompt` de un PPLTool: las instrucciones de su caso y la
    pregunta, que el PPLTool pone en `${indexInfo.question}`. Los saltos de
    línea, escapados: el texto entra tal cual en el JSON del request_body."""
    return ppl_system_prompt.replace("\n", "\\n") + "\\n\\nQUESTION: ${indexInfo.question}\\nPPL:"


def build_ppl_connector(api_key: str, endpoint: str | None = None, model: str | None = None) -> dict[str, Any]:
    """Connector del modelo de PPL: UN solo modelo para TODOS los casos. El
    mensaje de sistema es genérico (`PPL_SISTEMA`) y lo de cada caso llega en
    el mensaje: la plantilla de su PPLTool o, en un `_predict` directo, su
    `system_prompt` como parámetro."""
    endpoint = endpoint or maas_connector_endpoint()
    model = model or maas_ppl_model()
    request_body = (
        '{ "model": "${parameters.model}", "messages": ['
        '{"role": "system", "content": "${parameters.system_prompt}"}, '
        '{"role": "user", "content": "${parameters.prompt}"}], '
        # Sin razonamiento aunque sea deepseek: dentro del PPLTool el modelo
        # razonando contesta con explicaciones y bloques de código alrededor de
        # la consulta, y el PPLTool la ejecuta tal cual (visto en CSS 3.4).
        '"temperature": 0, "chat_template_kwargs": {"thinking": false} }'
    )
    return {
        "name": "MaaS DeepSeek PPLTool (platform)",
        "description": _sanitize_desc("DeepSeek no-thinking para generar PPL"),
        "version": "1.0",
        "protocol": "http",
        "parameters": {"endpoint": endpoint, "model": model,
                       "response_filter": "$.choices[0].message.content",
                       "system_prompt": PPL_SISTEMA},
        "credential": {"maas_key": api_key},
        "actions": [_connector_action(request_body, endpoint)],
        "client_config": _CLIENT_CONFIG,
    }


def build_judge_connector(api_key: str, endpoint: str | None = None, model: str | None = None) -> dict[str, Any]:
    """Connector del juez de Search Relevance (juicios con LLM): el plugin manda
    la conversación ya armada en `${parameters.messages}` y lee
    `choices[0].message.content` de la respuesta cruda, sin post-proceso. Sin
    razonamiento: califica muchos documentos por búsqueda y tiene que ser rápido."""
    endpoint = endpoint or maas_connector_endpoint()
    model = model or maas_llm_model()
    request_body = ('{ "model": "${parameters.model}", "messages": ${parameters.messages}, '
                    '"temperature": 0, "chat_template_kwargs": {"thinking": false} }')
    return {
        "name": "MaaS juez de relevancia (platform)",
        "description": _sanitize_desc("LLM MaaS que califica resultados para Search Relevance"),
        "version": "1.0",
        "protocol": "http",
        "parameters": {"endpoint": endpoint, "model": model},
        "credential": {"maas_key": api_key},
        "actions": [_connector_action(request_body, endpoint)],
        "client_config": _CLIENT_CONFIG,
    }


# ── Model group + remote model ───────────────────────────────────────────────

def build_model_group(name: str = "platform-maas-deepseek") -> dict[str, Any]:
    return {"name": name, "description": _sanitize_desc("Modelos MaaS DeepSeek provisionados por la plataforma")}


def build_remote_model(name: str, connector_id: str, model_group_id: str, description: str) -> dict[str, Any]:
    return {
        "name": name,
        "function_name": "remote",
        "model_group_id": model_group_id,
        "description": _sanitize_desc(description),
        "connector_id": connector_id,
    }


# ── Prompts generados desde el schema ────────────────────────────────────────

_AGENT_REACT_PROMPT = (
    "Assistant uses tools to answer questions.\n"
    "${parameters.tool_descriptions}\n\n"
    "${parameters.chat_history}\n\n"
    "${parameters.prompt.format_instruction}\n\n"
    "H: ${parameters.question}\n\n"
    "${parameters.scratchpad}\n\nA:"
)


# Con PPL 3 (Calcite) las cuentas se pueden hacer en la consulta: `eval` después
# de `stats`, `eventstats`, `top`/`rare` y `patterns`. Las reglas 1-3 y 6 del
# prompt eran para el motor viejo, que no lo permitía.
_REGLAS_PPL_V2 = (
    "1. NEVER use eval AFTER stats. NEVER calculate rates or percentages in the query.\n"
    "2. NEVER use: JOIN, subqueries, append, row_number(), arithmetic after stats.\n"
    "3. eval ONLY before stats for binary flags.\n"
    "4. NEVER use head unless the user asks for top N.\n"
    "5. Single quotes for strings.\n"
    "6. Return raw numbers only - let the LLM calculate rates.\n"
)
_REGLAS_PPL_V3 = (
    "1. Rates and percentages CAN be computed in the query, with eval AFTER stats: "
    "stats sum(failed) as failed, count() as total by <field> | eval failed_pct = round(failed * 100.0 / total, 2).\n"
    "2. NEVER use: lookup, subqueries, append. Use eventstats to compare each row or group "
    "against the total, and top / rare for the most / least frequent values. JOIN only to "
    "CORRELATE two subsets of the same index by a shared key (see rule 11).\n"
    "3. eval can go before stats (flags) or after it (rates).\n"
    "4. NEVER use head unless the user asks for top N.\n"
    "5. Single quotes for strings.\n"
    "6. To COUNT what similar texts say (log messages, errors, comments), group them with "
    "patterns: source=<index> | where isnotnull(<text_field>) | patterns <text_field> method=brain "
    "mode=aggregation | sort -pattern_count | head 10\n"
)


# PPL 3 también hace ML y correlación dentro de la consulta. Cada forma se probó
# sobre los datos de demo en CSS 3.4: kmeans segmentó los pedidos en 3 grupos, ad
# marcó las horas raras de producción y join cruzó WAF con firewall por IP.
# kmeans va SIN head: el tope de filas del chat lo bajaría a 50 y el modelo
# entrenaría con eso.
_REGLAS_PPL_V3_ML = (
    "11. To CORRELATE two subsets (two sources, two kinds of events) by a shared key, join two "
    "aggregations of the same index; keys with dots go in backticks: source=<index> | where <condition A> "
    "| stats count() as a by <key> | join left=x right=y ON x.`<key>` = y.`<key>` [ source=<index> | "
    "where <condition B> | stats count() as b by <key> ] | sort -a | head 10\n"
    "12. To SEGMENT or group similar records (segments, profiles, clusters), use kmeans on 2 or 3 "
    "NUMERIC fields, without head, and describe each group: source=<index> | where isnotnull(<n1>) "
    "and isnotnull(<n2>) | fields <n1>, <n2> | kmeans centroids=3 | stats count() as total, avg(<n1>) "
    "as avg_<n1>, avg(<n2>) as avg_<n2> by ClusterID\n"
    "13. To find UNUSUAL periods (spikes, drops, anomalies) on the fly: source=<index> | stats "
    "count() as total by span(@timestamp, 1h) as t | sort t | ad time_field='t' | where anomaly_grade > 0 "
    "| sort -anomaly_grade | head 10 (use sum(<numeric field>) instead of count() to measure a quantity).\n"
    "14. For a TREND or moving average: source=<index> | stats count() as total by span(@timestamp, 1d) "
    "as dia | sort dia | trendline sma(7, total) as tendencia\n"
)


def build_ppl_system_prompt(index_pattern: str, operations: list[str],
                            fields: dict[str, str], success_code: str = "",
                            label: str = "", ppl_v3: bool = False) -> str:
    """System prompt del PPLTool: enseña el índice, campos y enum de operaciones,
    con reglas PPL. Generado desde el schema (mismo estilo que el prompt curado
    del operador). Genérico: funciona para cualquier vertical. Con `ppl_v3`, las
    reglas y ejemplos del motor nuevo (cuentas en la consulta, `patterns`)."""
    ops = ", ".join(operations) if operations else "(a definir)"
    field_lines = "\n".join(f"- {path}: {desc}" for path, desc in fields.items()) if fields else "(a definir)"
    examples = ""
    if fields:
        first_field = next(iter(fields))
        examples = (
            f"# Count by field:\nsource={index_pattern} | stats count() as total by {first_field} | sort -total | head 5\n\n"
            f"# Total count:\nsource={index_pattern} | stats count() as total\n\n"
        )
        if success_code:
            examples += (
                f"# Success vs failure:\nsource={index_pattern} | eval ok=if(transaction.response_code='{success_code}',1,0) | stats sum(ok) as success, count() as total\n\n"
                f"# Failures breakdown:\nsource={index_pattern} | eval failed=if(transaction.response_code!='{success_code}',1,0) | stats sum(failed) as failed, count() as total by {first_field} | sort -failed\n\n"
            )
            if ppl_v3:
                examples += (
                    f"# Failure rate by field (PPL 3):\nsource={index_pattern} | eval failed=if(transaction.response_code!='{success_code}',1,0) | stats sum(failed) as failed, count() as total by {first_field} | eval failed_pct = round(failed * 100.0 / total, 2) | sort -failed_pct\n\n"
                )
        if ppl_v3:
            examples += (
                f"# Share of the total (PPL 3):\nsource={index_pattern} | stats count() as total by {first_field} | eventstats sum(total) as grand_total | eval pct = round(total * 100.0 / grand_total, 2) | sort -total\n\n"
            )
    return (
        "You are a PPL query generator for OpenSearch. Output ONLY the raw PPL query. "
        "No explanation, no markdown, no backticks. "
        f"CRITICAL: Always start with source={index_pattern} with NO spaces around =.\n\n"
        f"DATA SOURCE: {label or index_pattern}\n\n"
        f"OPERATIONS:\n{ops}\n\n"
        f"FIELDS:\n{field_lines}\n\n"
        "CRITICAL RULES:\n"
        + (_REGLAS_PPL_V3 if ppl_v3 else _REGLAS_PPL_V2) +
        "7. To filter by date/time, COMPARE @timestamp with literals 'YYYY-MM-DD HH:mm:ss'. "
        "NEVER use match(), like() or wildcards ('2025-03-*') on @timestamp or any date field - it fails.\n"
        "8. For a whole month use a half-open range: @timestamp >= 'YYYY-MM-01 00:00:00' and @timestamp < '(next month)-01 00:00:00'. "
        "Alternatively use the extractors: year(@timestamp)=YYYY and month(@timestamp)=M (1-12).\n"
        "9. For sort direction use EITHER the '-' prefix OR the 'desc' suffix, NEVER both: "
        "'sort -total' or 'sort total desc' (ascending: 'sort total' or 'sort +total'). "
        "NEVER write 'sort -total desc' - it is invalid. "
        # En PPL 3 la columna de `by span(...)` sin alias no se puede nombrar:
        # "Field [span(@timestamp, 1d)] not found" (visto en la ECS).
        "When grouping by time, ALWAYS alias the span and use that alias: "
        "'by span(@timestamp, 1d) as dia | sort dia'. NEVER refer to `span(...)` by name in sort, where or eval.\n"
        # La ingesta borra los campos vacíos (la limpieza del perfilador): un
        # comentario vacío no es '', es un campo AUSENTE. "¿Cuántas sin
        # comentario?" daba 0 comparando con ''.
        "10. Empty or missing values are stored as ABSENT fields: count them with isnull(field) "
        "and non-empty ones with isnotnull(field). NEVER compare a field with ''. "
        # Sin esto el "top 5 IPs" del SIEM salía encabezado por un null (12.972
        # eventos sin source.ip): la fila de los que no tienen el campo.
        "When ranking or grouping BY a field (top N, most frequent, count by X), first filter "
        "where isnotnull(<field>), unless the user asks about missing values.\n"
        + (_REGLAS_PPL_V3_ML.replace("<index>", index_pattern) if ppl_v3 else "") + "\n"
        "CORRECT PATTERNS:\n"
        f"{examples}"
        f"# Filter a month (never match/wildcards on dates):\nsource={index_pattern} | where @timestamp >= '2025-03-01 00:00:00' and @timestamp < '2025-04-01 00:00:00' | stats count() as total\n\n"
        f"# Time histogram:\nsource={index_pattern} | stats count() as total by span(@timestamp, 1d) as dia | sort dia"
    )


def nombre_del_buscador(slug: str) -> str:
    return f"BuscarTextos-{slug}"


def firma_del_buscador(b: dict[str, Any]) -> str:
    """Lo que, si cambia, obliga a rearmar el agente: el campo, el modelo y la
    configuración de la herramienta."""
    p = build_buscador_tool(b)["parameters"]
    return f"{b['campo']}|{b['model_id']}|{p['doc_size']}"


def build_buscador_tool(b: dict[str, Any]) -> dict[str, Any]:
    """La búsqueda por significado de un caso, como herramienta del agente: un
    VectorDBTool (skills de OpenSearch) sobre `busqueda-<caso>`, el índice con
    una fila por texto distinto del campo libre y su vector. Con el modelo de
    CONSULTAS de NVIDIA (el de los textos es otro: `input_type` passage).
    `b`: {slug, label, index, campo, model_id}."""
    return {
        "type": "VectorDBTool",
        "name": nombre_del_buscador(b["slug"]),
        "description": _sanitize_desc(
            f"Busca por significado en los textos de {b['campo']} de {b['label']}: devuelve las frases distintas "
            "que se escribieron sobre un tema (texto) y cuántas veces aparece cada una (cuenta). Usala solo cuando la "
            f"pregunta es sobre lo que se escribió en {b['campo']} y la gente lo escribe con distintas palabras; "
            "para contar o rankear todos los eventos de un tipo (por plaza, día, tipo o cuenta) no: eso lo hace "
            f"PPLTool-{b['slug']} directo. El input es SOLO el tema, en "
            "pocas palabras; si hace falta, llamala otra vez con otra forma de decirlo. Después pasale a "
            f"PPLTool-{b['slug']} las frases que correspondan, copiadas textuales."),
        "parameters": {
            "index": b["index"], "embedding_field": "embedding", "source_field": '["texto", "cuenta"]',
            # 25 y no 10: con 10, las variantes casi iguales de una misma frase
            # ("falta de aire al caminar, es diabético", "…, embarazada") llenaban
            # el lugar y quedaban afuera los sinónimos ("disnea súbita en reposo"),
            # que es lo que la búsqueda por significado tiene que traer (CSS 3.4).
            "model_id": b["model_id"], "doc_size": "25", "k": "25",
        },
        "include_output_in_agent_response": False,
    }


def build_agent_system_instruction(verticals: list[dict[str, Any]],
                                   buscadores: list[dict[str, Any]] | None = None) -> str:
    """`system_instruction` del agente conversacional multi-vertical.
    Recibe una lista de dicts: {label, tool_name, index_pattern, operations, fields, success_code}.
    El LLM decide qué PPLTool usar según la pregunta del usuario. Con
    `buscadores` (los casos con búsqueda híbrida), además sabe buscar por
    significado antes de contar."""
    tool_lines = []
    for v in verticals:
        ops = ", ".join(v.get("operations", [])) if v.get("operations") else "(a definir)"
        tool_lines.append(
            f"- {v['label']} (tool: {v['tool_name']}, index: {v['index_pattern']}): "
            f"operations: {ops}"
        )
    tools_desc = "\n".join(tool_lines)
    return (
        "You are a helpful analytics assistant for OpenSearch.\n\n"
        "You have access to multiple data sources. Choose the right tool based on the user's question:\n"
        f"{tools_desc}\n\n"
        "To get data, call the appropriate PPLTool. Pass it the user's question in natural language; "
        "PPLTool generates and runs the PPL query itself and returns the numbers.\n\n"
        + _instruccion_de_busqueda(buscadores or []) +
        "Resolve references ('esas', 'those', 'esos') from the chat history. "
        # Con "answer in the user's language", una respuesta de varios pasos
        # (las herramientas devuelven en inglés) arrancaba "Based on the FIX OMS
        # data…, here's the answer:" y seguía en castellano (visto en la ECS).
        "After PPLTool returns, write the WHOLE answer, including any introduction, in the language of the "
        "user's question: in Spanish if the question is in Spanish, even though the tools answer in English. "
        "Use thousands separators. "
        "Never invent numbers: if PPLTool fails, say so instead of guessing."
    )


def _instruccion_de_busqueda(buscadores: list[dict[str, Any]]) -> str:
    """Cómo usar la búsqueda por significado: primero encontrar cómo se dijo,
    después contar esas frases exactas con PPL (sobre los eventos)."""
    if not buscadores:
        return ""
    lineas = "\n".join(f"- {nombre_del_buscador(b['slug'])}: ONLY the texts of field {b['campo']} of "
                        f"{b['label']} (then PPLTool-{b['slug']})" for b in buscadores)
    return (
        "Some sources also have a semantic search over a free-text field:\n"
        f"{lineas}\n"
        # Contar con las frases de la búsqueda deja eventos afuera (trae 25):
        # "¿qué plaza tuvo más alarmas de vía?" contaba 78 de 274, y "¿de qué
        # se quejan en los reclamos?" buscaba en el detalle de las alarmas, el
        # único campo con búsqueda (visto en la ECS con un dataset de peajes).
        "Do NOT use the search to count, rank or list events of a kind (alarms, complaints, rejections, logins, "
        "status changes) by place, day, type or account: call the PPLTool directly, it filters the categorical "
        "fields (type, category, status) and counts ALL the events. The search only brings 25 phrases, so "
        "filtering by them leaves events out. Use the search ONLY when the question is about what was written "
        "in THAT field and the topic is written in many different ways (the symptoms written in a diagnosis field, "
        "what an operator wrote in a note); if the topic belongs to another field, call the PPLTool directly "
        "(complaints are not in a field of alarm details, and the other way around). "
        "In that case, FIRST call that search tool with just the topic. Keep only the "
        "returned phrases that really mean that topic (if they are few or all alike, call it again with another "
        "way of saying it). THEN call the PPLTool of that source asking it to filter "
        "the field by exactly those phrases (copy them verbatim) and to count or group as the user asked. "
        "In the answer, say briefly which phrasings you counted. "
        # Con la clave de NVIDIA vencida la reintentaba y llegaba al máximo de
        # pasos sin contestar (visto en la ECS).
        "If the search tool FAILS (an error instead of phrases), do NOT call it again: go straight to the PPLTool "
        "of that source and filter the field by the key words of the topic.\n\n"
    )


# ── Agente conversacional ────────────────────────────────────────────────────

def build_conversational_agent(llm_model_id: str, ppl_model_id: str,
                               system_instruction: str,
                               verticals: list[dict[str, Any]],
                               name: str = "Platform Conversational Root",
                               buscadores: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Agente conversacional ml-commons con **múltiples PPLTools** (uno por vertical).
    Cada vertical aporta: {tool_name, label, index_pattern, ppl_system_prompt}.
    El LLM (`llm_model_id`) razona y decide cuál PPLTool invocar según la pregunta.
    Vive en OpenSearch y se consulta por Dev Tools:
    `POST /_plugins/_ml/agents/<id>/_execute`."""
    tools = []
    for v in verticals:
        tools.append({
            "type": "PPLTool",
            "name": v["tool_name"],
            # El JSON: sin él el PPLTool toma la pregunta ORIGINAL del usuario
            # entera, y en una pregunta que mezclaba varias cosas el modelo de
            # PPL contestaba con texto en vez de una consulta.
            "description": (
                f"Genera y ejecuta una query PPL de OpenSearch sobre {v['label']} "
                f"(index: {v['index_pattern']}). El input es un JSON con SOLO la parte de la pregunta "
                'que se responde con estos datos: {"question": "<esa pregunta>"}.'
            ),
            "parameters": {
                "model_type": "FINETUNE",
                "index": v["index_pattern"],
                "model_id": ppl_model_id,
                "execute": "true",
                # Lo de SU caso va en la plantilla: el PPLTool ignora un
                # `system_prompt` propio (ver PPL_SISTEMA).
                "prompt": plantilla_del_ppltool(v["ppl_system_prompt"]),
            },
            "include_output_in_agent_response": False,
        })
    tools += [build_buscador_tool(b) for b in buscadores or []]
    return {
        "name": name,
        "type": "conversational",
        "description": _sanitize_desc("Agente conversacional autogenerado por la plataforma (NL a PPL a resultados)"),
        "app_type": "os_chat",
        "llm": {
            "model_id": llm_model_id,
            "parameters": {
                # 5 no alcanzaba para consultar, corregir y volver a consultar
                # (visto en CSS 3.4).
                "max_iteration": "10",
                "response_filter": "$.choices[0].message.content",
                "system_instruction": system_instruction.replace("\n", "\\n"),
                "prompt": _AGENT_REACT_PROMPT,
            },
        },
        "memory": {"type": "conversation_index"},
        "tools": tools,
    }


# ── Agente que investiga (plan-execute-reflect, ml-commons 3.x) ──────────────
# Ante una pregunta compleja arma un plan, ejecuta cada paso con las herramientas
# (las mismas PPLTools del agente conversacional) y se corrige antes de responder.
# Su LLM llama a las herramientas por function calling (formato OpenAI): el
# connector necesita las variables del historial, las interacciones con las
# herramientas y la definición de las tools, que el de chat no tiene. Medido en
# MaaS: deepseek-v4 (flash y pro), deepseek-v4.1-flash y glm-5.1/5.2 llaman bien
# a las tools; glm-5.3 rechaza `chat_template_kwargs`.
NOMBRE_DEL_INVESTIGADOR = "Platform Investigador"
_LLM_INTERFACE = "openai/v1/chat/completions"


def build_agent_connector(api_key: str, endpoint: str | None = None, model: str | None = None) -> dict[str, Any]:
    """Connector del LLM del investigador, con function calling."""
    endpoint = endpoint or maas_connector_endpoint()
    model = model or maas_llm_model()
    request_body = (
        '{ "model": "${parameters.model}", "messages": ['
        '{"role": "system", "content": "${parameters.system_prompt}"}, '
        '${parameters._chat_history:-}'
        '{"role": "user", "content": "${parameters.prompt}"}'
        '${parameters._interactions:-}]'
        '${parameters.tool_configs:-}, '
        '"temperature": 0, "chat_template_kwargs": {"thinking": ' + _razona(model) + '} }'
    )
    return {
        "name": "MaaS LLM con herramientas (platform)",
        "description": _sanitize_desc("LLM MaaS con function calling para el agente que investiga"),
        "version": "1.0",
        "protocol": "http",
        "parameters": {"endpoint": endpoint, "model": model},
        "credential": {"maas_key": api_key},
        "actions": [_connector_action(request_body, endpoint)],
        "client_config": _CLIENT_CONFIG,
    }


# Con function calling cada tool declara qué recibe: las PPLTools reciben la
# pregunta en lenguaje natural.
_ESQUEMA_DE_PREGUNTA = {
    "type": "object",
    "properties": {"question": {"type": "string", "description": "La pregunta, en lenguaje natural"}},
    "required": ["question"],
}


def herramientas_del_investigador(tools_del_conversacional: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Las PPLTools del agente conversacional (con su esquema de entrada para
    function calling) más las de exploración del cluster."""
    fuera = []
    for t in tools_del_conversacional or []:
        if t.get("type") != "PPLTool":
            continue
        fuera.append({**t, "attributes": {**(t.get("attributes") or {}), "input_schema": _ESQUEMA_DE_PREGUNTA,
                                          "strict": False}})
    fuera += [{"type": "ListIndexTool"}, {"type": "IndexMappingTool"}]
    return fuera


def build_investigador(llm_model_id: str, tools: list[dict[str, Any]],
                       name: str = NOMBRE_DEL_INVESTIGADOR) -> dict[str, Any]:
    """`POST _plugins/_ml/agents/_register` del agente plan-execute-reflect."""
    return {
        "name": name,
        "type": "plan_execute_and_reflect",
        "description": _sanitize_desc("Agente que investiga: arma un plan, consulta los datos paso a paso y se corrige"),
        "llm": {"model_id": llm_model_id, "parameters": {"prompt": "${parameters.question}"}},
        "memory": {"type": "conversation_index"},
        "parameters": {"_llm_interface": _LLM_INTERFACE},
        "tools": tools,
        "app_type": "os_chat",
    }


# ── Forecasting ──────────────────────────────────────────────────────────────

def build_forecaster(index_pattern: str, volume_field: str,
                     time_field: str = "@timestamp", interval_minutes: int = 240,
                     horizon: int = 8, name: str = "fintech-volume-forecast",
                     feature_name: str = "txn_volume",
                     aggregation_query: dict[str, Any] | None = None,
                     description: str = "Forecast de volumen de transacciones (autogenerado)",
                     history: int = 4380,
                     window_delay_minutes: int = 10080,
                     suggested_seasonality: int = 0) -> dict[str, Any]:
    """Forecaster configurable. Por defecto cuenta docs (value_count sobre
    volume_field). Se puede pasar ``aggregation_query`` custom para otros forecasts
    (ej: cardinality de clientes únicos, value_count de fallos).

    El caller (``_provision_capabilities``) deriva ``interval_minutes``,
    ``history`` y ``window_delay_minutes`` del RANGO REAL de ``@timestamp`` del
    índice: la ventana de análisis del RCF es
    ``[now − window_delay − history×interval, now − window_delay]`` y tiene que
    caer sobre la serie (≥40 puntos poblados), o el forecaster queda en INIT
    vacío. Por eso ``window_delay_minutes`` (retraso hasta el fin de los datos)
    NO es fijo. ``history`` tope 10000 (doc OpenSearch).

    ``suggested_seasonality`` solo se incluye si > 2×shingle_size (16); por
    debajo de eso OpenSearch lo ignora, así que se omite (0 = no enviar)."""
    agg = aggregation_query or {feature_name: {"value_count": {"field": volume_field}}}
    body: dict[str, Any] = {
        "name": name,
        "description": description,
        "time_field": time_field,
        "indices": [index_pattern],
        "feature_attributes": [
            {
                "feature_name": feature_name,
                "feature_enabled": True,
                "aggregation_query": agg,
            }
        ],
        "forecast_interval": {"period": {"interval": interval_minutes, "unit": "Minutes"}},
        "window_delay": {"period": {"interval": window_delay_minutes, "unit": "Minutes"}},
        "horizon": horizon,
        "history": min(history, 10000),
        "shingle_size": 8,
        "category_field": [],
    }
    if suggested_seasonality > 16:
        body["suggested_seasonality"] = suggested_seasonality
    return body


# ── Anomaly Detection + Alerting ─────────────────────────────────────────────
# Estaban sacados: con ventanas fijas los detectores no veían los datos de las
# demos (fechas del pasado). Ahora se dimensionan del rango real del índice y se
# corre un análisis HISTÓRICO sobre ese rango.

def contar_si(condicion: dict[str, Any]) -> dict[str, Any]:
    """Una agregación que cuenta los eventos que cumplen `condicion`. El
    `filter` solo, AD lo rechaza ("Feature has an invalid query causing a
    runtime exception", CSS 3.4): necesita adentro una métrica."""
    return {"filter": condicion, "aggs": {"n": {"value_count": {"field": "@timestamp"}}}}


def _con_conteo(aggregation_query: dict[str, Any]) -> dict[str, Any]:
    """La misma agregación, con la métrica adentro si es un `filter` solo (los
    de las verticales curadas)."""
    return {nombre: (contar_si(agg["filter"]) if isinstance(agg, dict) and set(agg) == {"filter"} else agg)
            for nombre, agg in aggregation_query.items()}


def features_de_anomalias(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Las features del detector. Un dataset nuevo trae las suyas
    (`anomalias`: volumen, críticos, errores, duraciones…); una vertical
    curada usa las de sus forecasts, que ya están probadas contra sus datos.
    Sin nada, el volumen. Hasta cinco, lo que acepta el plugin."""
    if spec.get("anomalias"):
        return [{"feature_name": f["feature_name"], "aggregation_query": _con_conteo(f["aggregation_query"])}
                for f in spec["anomalias"]][:5]
    out = []
    for fc in spec.get("forecasts") or []:
        agg = fc.get("aggregation_query") or {fc["feature_name"]: {"value_count": {"field": spec.get("volume_field", "")}}}
        out.append({"feature_name": fc["feature_name"], "aggregation_query": _con_conteo(agg)})
    if not out and spec.get("volume_field"):
        out = [{"feature_name": "volumen", "aggregation_query": {"volumen": {"value_count": {"field": spec["volume_field"]}}}}]
    return out[:4]


def nombre_de_detector_ad(slug: str) -> str:
    return f"{slug}-anomalias"


def nombre_de_monitor_ad(slug: str) -> str:
    return f"{slug}-anomalias-alerta"


# La ventana (shingle) del detector cuando vigila señales de problema: son
# ráfagas de minutos, y con 8 intervalos el pico se pierde entre los vecinos.
VENTANA_DE_PROBLEMAS = 4


def build_ad_detector(slug: str, index_pattern: str, features: list[dict[str, Any]],
                      interval_minutes: int, window_delay_minutes: int = 1,
                      time_field: str = "@timestamp", shingle_size: int = 8) -> dict[str, Any]:
    """`POST _plugins/_anomaly_detection/detectors`, de una sola entidad (sin
    category_field): con datos sintéticos, los de alta cardinalidad no llegan a
    entrenar."""
    return {
        "name": nombre_de_detector_ad(slug),
        "description": f"Anomalias de {slug} (autogenerado por la plataforma)",
        "time_field": time_field,
        "indices": [index_pattern],
        "feature_attributes": [{"feature_name": f["feature_name"], "feature_enabled": True,
                                "aggregation_query": f["aggregation_query"]} for f in features],
        "detection_interval": {"period": {"interval": interval_minutes, "unit": "Minutes"}},
        "window_delay": {"period": {"interval": window_delay_minutes, "unit": "Minutes"}},
        "shingle_size": shingle_size,
    }


CANAL_DE_ALERTAS = "platform-alertas"
_NOMBRE_DEL_TIPO = {"slack": "Slack", "microsoft_teams": "Microsoft Teams", "webhook": "webhook"}


def nombre_del_tipo_de_canal(tipo: str) -> str:
    return _NOMBRE_DEL_TIPO.get(tipo, tipo)


def build_canal_de_alertas(tipo: str, url: str) -> dict[str, Any]:
    """`POST _plugins/_notifications/configs`: el canal adonde avisan los
    monitores de la plataforma."""
    destino: dict[str, Any] = {"url": url}
    if tipo == "webhook":
        destino.update({"method": "POST", "header_params": {"Content-Type": "application/json"}})
    return {"config_id": CANAL_DE_ALERTAS, "config": {
        "name": "Avisos de la plataforma",
        "description": f"Alertas de anomalías por {nombre_del_tipo_de_canal(tipo)} (plataforma)",
        "config_type": tipo, "is_enabled": True, tipo: destino}}


def accion_de_aviso(slug: str, canal_id: str) -> dict[str, Any]:
    """La acción del monitor que avisa por el canal (una vez por hora como
    mucho: el análisis histórico encuentra muchas de golpe)."""
    return {
        "name": f"Avisar · {slug}",
        "destination_id": canal_id,
        "subject_template": {"source": f"Anomalías en {slug}", "lang": "mustache"},
        "message_template": {"lang": "mustache", "source": (
            f"Anomalías de grado alto en {slug}: {{{{ctx.results.0.hits.total.value}}}} resultado(s) "
            "con grado >= 0,7. Miralas en OpenSearch Dashboards → Anomaly Detection.")},
        "throttle_enabled": True,
        "throttle": {"value": 60, "unit": "MINUTES"},
    }


def build_monitor_de_anomalias(slug: str, detector_id: str, umbral: float = 0.7,
                               canal_id: str = "") -> dict[str, Any]:
    """Un monitor de Alerting sobre los resultados del detector: alerta si hay
    anomalías de grado >= `umbral`. Sin ventana de tiempo: en las demos los
    resultados son del análisis histórico, y así la alerta aparece. Con
    `canal_id`, además avisa por ese canal de Notifications."""
    condicion = (
        "return ctx.results != null && ctx.results.length > 0 "
        "&& ctx.results[0].hits.total.value > 0"
    )
    return {
        "type": "monitor",
        "monitor_type": "query_level_monitor",
        "name": nombre_de_monitor_ad(slug),
        "enabled": True,
        "schedule": {"period": {"interval": 10, "unit": "MINUTES"}},
        "inputs": [{"search": {
            "indices": [".opendistro-anomaly-results*"],
            "query": {"size": 0, "track_total_hits": True, "query": {"bool": {"filter": [
                {"term": {"detector_id": detector_id}},
                {"range": {"anomaly_grade": {"gte": umbral}}},
            ]}}},
        }}],
        "triggers": [{"query_level_trigger": {
            "name": f"Anomalias en {slug}",
            "severity": "2",
            "condition": {"script": {"source": condicion, "lang": "painless"}},
            "actions": [accion_de_aviso(slug, canal_id)] if canal_id else [],
        }}],
    }


# ── Specs por vertical ───────────────────────────────────────────────────────
# Specs por vertical: se leen del registro declarativo verticals/ (cada vertical
# aporta su `capability` + `extra_capabilities` backend-only). Antes vivían acá
# como un literal de ~550 líneas.
_CAPABILITY_SPECS: dict[str, dict[str, Any]] = _verticals.capability_specs()


def get_capability_slugs() -> list[str]:
    """Slugs con un bundle de capabilities definido."""
    return list(_CAPABILITY_SPECS)


def get_capability_spec(slug: str) -> dict[str, Any] | None:
    return _CAPABILITY_SPECS.get(slug)


# ── Spec derivado de los campos detectados (despliegue productivo) ───────────
# Los verticales de demo traen su spec curado arriba. Un log productivo no tiene
# spec: se arma acá con el MISMO shape a partir de los campos del paso 2 (el
# schema que detectó el LLM) + los enums descubiertos del índice ya ingestado.
# Así el cliente se lleva en SU cuenta lo mismo que vio en la demo (chatbot +
# forecasts), pero sobre sus datos.

_MEASURE_TYPES = ("integer", "float", "long", "double")
# Campos que sirven para contar entidades únicas (cardinality) en el forecast.
_ENTITY_HINT_RE = re.compile(r"(^|[._])(id|user|customer|client|account|session)([._]|$)", re.IGNORECASE)

# Campos que indican eventos "problemáticos" (fallos, bloqueos, criticidad).
# En los verticales de demo: transaction.funnel.failed_at_code, security.denied,
# downtime, triage. value_count sobre ellos = count de eventos críticos.
_CRITICAL_FIELD_RE = re.compile(
    r"(^|[._])(failed|error|denied|blocked|rejected|cancelled|canceled|"
    r"down|downtime|critical|triage|alarm|alert|fault|outage|"
    r"exception|timeout|invalid|unauthor)([._]|$)",
    re.IGNORECASE,
)
# Valores de enum que indican un evento problemático.
_CRITICAL_VALUES = frozenset(
    {"failed", "error", "denied", "blocked", "rejected", "cancelled", "canceled",
     "down", "critical", "emergency", "alarm", "alert", "fault", "timeout", "invalid"}
)

# El nivel de un log (log.level, severity, nivel) y los valores que son un
# problema. Casi todo log lo trae, y es lo primero que se mueve cuando algo
# anda mal: en FIX, el corte de un mercado son 174 ERROR en un minuto.
_NIVEL_DE_LOG = re.compile(r"(^|[._])(level|loglevel|log_level|severity|severidad|nivel|priority|prioridad)$", re.I)
_NIVELES_DE_PROBLEMA = re.compile(r"^(err|error|errors|fatal|crit|critical|severe|alert|emerg|emergency|panic|"
                                  r"warn|warning)$", re.I)
# Sin los valores del índice, las formas habituales (el `terms` distingue mayúsculas).
_NIVELES_POR_DEFECTO = ("ERROR", "Error", "error", "FATAL", "fatal", "CRITICAL", "critical",
                        "WARN", "warn", "WARNING", "Warning", "warning")


def nivel_de_problemas(fields: list[dict[str, Any]], enums: "dict[str, list[str]] | None" = None
                       ) -> "tuple[str, list[str]] | None":
    """`(campo, valores)` del nivel del log que marca un problema, o None si no
    hay nivel o si en los datos no aparece ningún valor de problema."""
    enums = enums or {}
    for f in fields or []:
        path = (f.get("field_path") or "").strip()
        tipo = f.get("type") or ""
        if tipo not in ("keyword", "string", "text") or not _NIVEL_DE_LOG.search(path):
            continue
        conocidos = enums.get(path)
        valores = [v for v in conocidos if _NIVELES_DE_PROBLEMA.match(str(v))] if conocidos else list(_NIVELES_POR_DEFECTO)
        if valores:
            return (f"{path}.keyword" if tipo == "text" else path), valores
    return None


def _clave(path: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", path.lower()).strip("_")[:40]


# Campos que parecen un código de respuesta/estado → candidato a success_code.
_RESPONSE_CODE_RE = re.compile(
    r"(^|[._])(response_code|status_code|result_code|return_code|"
    r"outcome|result|response|status|rc|resp_code)([._]|$)",
    re.IGNORECASE,
)
# Valores que típicamente indican "éxito" en un código de respuesta.
_SUCCESS_VALUES = frozenset(
    {"000", "0", "00", "200", "201", "204", "success", "ok", "OK",
     "COMPLETED", "COMPLETED", "ACTIVE", "PASS", "APPROVED", "DONE"}
)


# Un caudal (m3/d, bbl/d, kWh/h, "por día"): lo que mide es una tasa, no una
# cantidad. Sumar sus lecturas da un número sin sentido (en la ECS, "3.167.042
# m³" sumando el caudal de cada pozo cada 2 horas): el total por día es el
# promedio de cada entidad ese día, sumado entre entidades.
_TASA = re.compile(r"/\s*(d|día|dia|day|h|hr|hora|hour)\b|\bpor\s+(día|dia|hora)\b|\bper\s+(day|hour)\b|\bbpd\b", re.I)
_NOMBRE_DE_TASA = re.compile(r"(_m3d|_bpd|_mm3d|_por_dia|_per_day|_por_hora|_per_hour)$", re.I)


def es_tasa(f: dict[str, Any]) -> bool:
    """Si un campo numérico es un caudal (por su unidad o su nombre)."""
    if (f.get("type") or "") not in _MEASURE_TYPES:
        return False
    return bool(_TASA.search(f.get("unit") or "") or _NOMBRE_DE_TASA.search((f.get("field_path") or "").strip()))


# Cuántos valores de un campo entran en su descripción. Con 12, de los 19 tipos
# de evento de un dataset de peajes podía quedar afuera "Alarma de vía".
MAX_VALORES_EN_EL_PROMPT = 30


def _field_desc(f: dict[str, Any], values: "list[str] | None" = None, entidad: str = "") -> str:
    """Descripción de un campo para el prompt del PPLTool: la etiqueta de negocio
    + unidad + los valores reales del índice (si se descubrieron). Un caudal
    lleva cómo totalizarlo (con la entidad del caso, si se conoce)."""
    desc = (f.get("business_label") or f.get("raw_name") or "").strip()
    unit = (f.get("unit") or "").strip()
    if unit:
        desc += f" (in {unit})"
    if es_tasa(f):
        path = (f.get("field_path") or "").strip()
        por = f"{entidad}, " if entidad else ""
        desc += (" — RATE (a flow per day or hour, not an amount): NEVER sum its raw readings. For a total per "
                 f"day: stats avg({path}) as tasa by span(@timestamp, 1d) as dia{', ' + entidad if entidad else ''} "
                 f"| stats sum(tasa) as total by dia | sort dia. For one {por.rstrip(', ') or 'source'}: avg it")
    elif (f.get("type") or "") in _MEASURE_TYPES:
        desc += " — numeric measure: sum/avg it"
    if values:
        shown = ", ".join(values[:MAX_VALORES_EN_EL_PROMPT])
        desc += f" — values: {shown}" + ("…" if len(values) > MAX_VALORES_EN_EL_PROMPT else "")
    return desc or "(sin descripción)"


def _es_texto_libre(f: dict[str, Any]) -> bool:
    """Texto que se LEE (un comentario, una descripción), no un id ni una
    categoría: string que no es dimensión y cuyo nombre no es de un id."""
    from perfilador import _NOMBRE_ID
    if (f.get("type") or "") not in ("text", "string", "keyword") or f.get("dimension"):
        return False
    return not _NOMBRE_ID.search((f.get("field_path") or "").rsplit(".", 1)[-1])


# Los nombres de un campo que cuenta qué pasó: el mensaje, la acción, el motivo.
_PISTA_DE_MENSAJE = re.compile(
    r"(^|[._])(msg|message|mensaje|log|logdesc|desc|description|descripcion|detail|detalle|"
    r"reason|motivo|action|accion|event|evento)([._]|$)", re.IGNORECASE)


def campo_de_patrones(fields: list[dict[str, Any]]) -> str:
    """El campo donde "Explicar" busca patrones (LogPatternAnalysisTool): el
    texto libre si hay; si no, el que por su nombre cuenta qué pasó (el
    mensaje, la acción); si no, la dimensión principal. '' si no hay ninguno:
    Explicar igual compara la distribución de todos los campos."""
    textos = [f for f in fields or [] if (f.get("field_path") or "").strip()
              and (f.get("type") or "") in ("text", "string", "keyword")]
    for f in textos:
        if f.get("type") == "text":
            return f["field_path"].strip()
    for f in textos:
        if _PISTA_DE_MENSAJE.search(f["field_path"]):
            return f["field_path"].strip()
    principal = next((f for f in textos if f.get("role") == "primary_dimension"), None)
    return principal["field_path"].strip() if principal else ""


def build_spec_from_fields(slug: str, index_pattern: str, fields: list[dict[str, Any]],
                           label: str = "", enums: "dict[str, list[str]] | None" = None,
                           valores: "dict[str, list[str]] | None" = None
                           ) -> dict[str, Any]:
    """Spec de capabilities para un slug SIN spec curado (log productivo).

    Parameters
    ----------
    fields
        Campos del paso 2 (`field_path`, `type`, `business_label`, `dimension`).
    enums
        `{field_path: [valores]}` descubiertos del índice (ver `_discover_enums`
        en main.py). Ordenado de menor a mayor cardinalidad por el caller.
    valores
        Los de las dimensiones con más valores que un enum (los tipos de evento,
        las plazas): solo van a la descripción del prompt del PPLTool, no deciden
        la dimensión principal, el código de éxito ni los pronósticos.

    Devuelve el mismo shape que `_CAPABILITY_SPECS[...]`, así el resto del
    provisioning (PPLTool, agente, forecasters) no distingue demo de productivo.
    """
    enums = enums or {}
    valores = valores or {}

    def _vals(path: str) -> "list[str] | None":
        return enums.get(path) or valores.get(path)

    usable = [f for f in (fields or []) if (f.get("field_path") or "").strip()]

    def _is_dim(f: dict[str, Any]) -> bool:
        return bool(f.get("dimension"))

    # FIELDS del prompt: dimensiones, medidas, fechas, ips y el TEXTO LIBRE.
    # El texto libre se excluía ("no aporta al PPL") y era justo lo que hacía
    # falta para "¿a qué se deben las malas reseñas?": el modelo no sabía que
    # existía el comentario y contestaba que ese dato no estaba. Los ids opacos
    # siguen afuera.
    prompt_fields: dict[str, str] = {}
    for f in usable:
        path = f["field_path"].strip()
        ftype = (f.get("type") or "").strip()
        if _is_dim(f) or ftype in _MEASURE_TYPES + ("date", "ip"):
            prompt_fields[path] = _field_desc(f, _vals(path))
        elif _es_texto_libre(f):
            como = (f"read sample rows with `fields {path} | head 30`"
                    # `multi_match` con el campo entre comillas: el PPL de CSS 3.4 no
                    # resuelve los subcampos en `match(campo.es, ...)` ("Field not
                    # found"), y así llega tal cual a OpenSearch (probado, 2026-10-22).
                    + (f", or search words with multi_match(['{path}.es'], 'palabras') for Spanish text or "
                       f"multi_match(['{path}.en'], 'words') for English (they match every form of the word)"
                       if ftype == "text" else ""))
            prompt_fields[path] = f"{_field_desc(f)} — free text: {como}"

    dims = [f for f in usable if _is_dim(f)]
    measures = [f for f in usable if (f.get("type") or "") in _MEASURE_TYPES]

    # Helper: encontrar campo por role (primario) con fallback a regex. Entre
    # varios con el mismo rol, el principal (la Entidad marcada en el paso 2, o
    # la medida y el crítico que eligió la semántica).
    def _by_role(role: str) -> "dict | None":
        con_rol = [f for f in usable if (f.get("role") or "") == role]
        return next((f for f in con_rol if f.get("principal") or f.get("entity")),
                    con_rol[0] if con_rol else None)

    # ── Dimensión principal: role → enum descubierto → primer dim ──
    primary = _by_role("primary_dimension")
    if not primary:
        primary = next((f for f in dims if f["field_path"] in enums), dims[0] if dims else None)
    operations = list(enums.get(primary["field_path"], [])) if primary else []

    # ── volume_field: dim principal → keyword → numérico → primero (.keyword si text) ──
    volume_field = ""
    if primary:
        volume_field = primary["field_path"]
        if (primary.get("type") or "") == "text":
            volume_field = f"{volume_field}.keyword"
    else:
        kw = next((f for f in usable if (f.get("type") or "") in ("keyword", "boolean")), None)
        if not kw:
            kw = next((f for f in usable if (f.get("type") or "") in _MEASURE_TYPES), None)
        if not kw:
            kw = usable[0] if usable else None
        if kw:
            volume_field = kw["field_path"]
            if (kw.get("type") or "") == "text":
                volume_field = f"{volume_field}.keyword"

    forecasts: list[dict[str, Any]] = []
    if volume_field:
        # Todos los eventos: contando la dimensión principal quedaban afuera los
        # que no la tienen (en FIX, logons, desconexiones y errores: en el corte
        # de un mercado el volumen daba 0 y el detector veía una caída).
        forecasts.append({
            "name": f"{slug}-volume-forecast",
            "feature_name": "event_volume",
            "aggregation_query": {"event_volume": {"value_count": {"field": "@timestamp"}}},
            "description": "Forecast de volumen de eventos por intervalo",
        })

    # ── Forecast de eventos críticos: role → regex nombre → enum con valores críticos ──
    critical_field = _by_role("critical_indicator")
    if not critical_field:
        critical_field = next((f for f in usable if _CRITICAL_FIELD_RE.search(f["field_path"])), None)
    valores_criticos: list[str] = []
    if not critical_field:
        for f in dims:
            vals = enums.get(f["field_path"], [])
            if vals and any(v.lower() in _CRITICAL_VALUES for v in vals):
                critical_field = f
                valores_criticos = [v for v in vals if v.lower() in _CRITICAL_VALUES]
                break
    if critical_field:
        cf_path = critical_field["field_path"]
        if (critical_field.get("type") or "") == "text":
            cf_path = f"{cf_path}.keyword"
        # Un indicador numérico (`is_fraud` 0/1) está en todos los registros:
        # contarlo da el volumen. Sumado, da los casos. Una dimensión con valores
        # críticos (estado = error) también está en todos: se cuentan esos valores.
        if valores_criticos:
            agg_critico = contar_si({"terms": {cf_path: valores_criticos}})
        else:
            operacion = "sum" if (critical_field.get("type") or "") in _MEASURE_TYPES else "value_count"
            agg_critico = {operacion: {"field": cf_path}}
        forecasts.append({
            "name": f"{slug}-critical-forecast",
            "feature_name": "critical_events",
            "aggregation_query": {"critical_events": agg_critico},
            "description": f"Forecast de eventos criticos/fallidos ({critical_field.get('business_label') or 'campo critico'}) por intervalo",
        })

    # ── Errores del log: el nivel (ERROR, FATAL, WARN…), si no es el campo crítico ──
    nivel = nivel_de_problemas(usable, enums)
    if nivel and critical_field is not None and nivel[0].removesuffix(".keyword") == critical_field["field_path"].strip():
        nivel = None
    errores = None
    if nivel:
        errores = {
            "name": f"{slug}-errors-forecast",
            "feature_name": "error_events",
            "aggregation_query": {"error_events": contar_si({"terms": {nivel[0]: nivel[1]}})},
            "description": f"Forecast de eventos con nivel {', '.join(nivel[1][:3])} por intervalo",
        }

    # ── Forecast de entidades únicas: role → regex ──
    # La Entidad marcada en el paso 2 primero: es la misma que sigue el perfil.
    entity = next((f for f in usable if f.get("entity") and (f.get("type") or "") not in _MEASURE_TYPES),
                  None) or _by_role("entity_id")
    if not entity:
        entity = next((f for f in usable if _ENTITY_HINT_RE.search(f["field_path"])
                       and (f.get("type") or "") not in _MEASURE_TYPES), None)
    if entity:
        # Los caudales se totalizan por entidad: su descripción la nombra.
        for f in usable:
            if es_tasa(f) and f["field_path"].strip() in prompt_fields:
                prompt_fields[f["field_path"].strip()] = _field_desc(f, _vals(f["field_path"].strip()),
                                                                     entidad=entity["field_path"].strip())
        forecasts.append({
            "name": f"{slug}-entities-forecast",
            "feature_name": "unique_entities",
            "aggregation_query": {"unique_entities": {"cardinality": {"field": entity["field_path"]}}},
            "description": f"Forecast de {entity.get('business_label') or 'entidades'} únicos por intervalo",
            "history": 2000,
        })
    if errores:
        forecasts.append(errores)

    # ── Forecast de medida: role → primer numérico ──
    measure_field = _by_role("measure")
    if not measure_field and measures:
        measure_field = measures[0]
    if measure_field:
        forecasts.append({
            "name": f"{slug}-measure-forecast",
            "feature_name": "measure_sum",
            "aggregation_query": {"measure_sum": {"sum": {"field": measure_field["field_path"]}}},
            "description": f"Forecast de {measure_field.get('business_label') or 'la medida principal'} por intervalo",
        })

    # Entran todos (volumen, críticos, entidades, errores, medida): con tope 3
    # se caía la medida, que es justo la facturación o la producción del caso.

    # ── Anomalías: las señales de problema, solas ──
    # Medido sobre un OMS con 5 incidentes conocidos (2026-10-28): volumen,
    # críticos, entidades y medida juntos encontraban 1, con 2 falsos positivos
    # (la apertura y el cierre del mercado). Críticos y errores solos, con una
    # ventana de 4 intervalos, encuentran 3 sin falsos positivos. Sumarles el
    # volumen, una duración o la medida diluye la señal: un detector de una
    # sola serie promedia sus features. Solo en un log operativo (con nivel de
    # errores): en uno de negocio (reservas, ventas) la medida es lo que importa
    # vigilar, y ahí sigue el de antes.
    problemas = [{"feature_name": fc["feature_name"], "aggregation_query": fc["aggregation_query"]}
                 for fc in forecasts if fc["feature_name"] in ("critical_events", "error_events")] if errores else []

    # ── success_code: role → regex → más frecuente ──
    success_code = ""
    success_field = _by_role("success_indicator")
    if not success_field:
        success_field = next((f for f in usable if _RESPONSE_CODE_RE.search(f["field_path"])), None)
    if success_field:
        vals = enums.get(success_field["field_path"], [])
        if vals:
            match = next((v for v in vals if v in _SUCCESS_VALUES), None)
            success_code = match or vals[0]

    spec = {
        "label": label or "Tus logs",
        "index_pattern": index_pattern,
        "operations": operations,
        "success_code": success_code,
        "fields": prompt_fields,
        "volume_field": volume_field,
        "forecast_interval_minutes": 240,
        "forecast_horizon": 8,
        "forecasts": forecasts,
        "pattern_field": campo_de_patrones(usable),
    }
    if problemas:
        spec["anomalias"] = problemas
        spec["ventana_ad"] = VENTANA_DE_PROBLEMAS

    # Asegurar que campos con rol semántico estén en el prompt del PPLTool
    # aunque no sean dimensionales — el chatbot necesita conocerlos para
    # responder "cuántos fallos?", "qué % de éxito?", etc.
    for f in usable:
        path = f["field_path"].strip()
        if path in prompt_fields:
            continue
        role = (f.get("role") or "").strip()
        if role in ("critical_indicator", "success_indicator", "entity_id", "measure"):
            prompt_fields[path] = _field_desc(f, _vals(path))
        elif _CRITICAL_FIELD_RE.search(path) or _RESPONSE_CODE_RE.search(path):
            prompt_fields[path] = _field_desc(f, _vals(path))

    return spec
