"""
main.py
=======

API FastAPI del "AI-Driven Onboarding" del Solution Blueprint de analítica
transaccional para el sector financiero en Huawei Cloud (arquitectura
Single-Tenant).

Flujo orquestado por dos endpoints:

    1. `/api/v1/onboarding/generate-filter`: recibe el log crudo del nodo
       Input y devuelve el bloque `filter {}` generado por el LLM glm-5.2
       vía MaaS. El frontend lo dispara con el botón "Transformar con LLM"
       del nodo Filter.
    2. `/api/v1/onboarding/generate-pipeline`: recibe el `filter_code` ya
       generado más los configs de Input/Output y devuelve el `.conf`
       completo, listo para pegar en Logstash de CSS.

La validación sintáctica con Logstash efímero quedó deprecada. El comentario que
estaba acá decía que `/validate-mapping` seguía activa para la validación
semántica: esa ruta no existe entre las que registra este módulo.

Ejecución local:

    uvicorn main:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


def _salida_utf8(*streams) -> None:
    """La salida del proceso en UTF-8, pase lo que pase con la consola.

    En Windows, stdout de un pipe (uvicorn lanzado desde una terminal, el
    output de un IDE) viene en cp1252, y un `print` con `→`, `…` o `FALLÓ`
    levanta `UnicodeEncodeError`. Pasó adentro de un endpoint: el print del
    timepicker explotó, el `except` imprimió el error —que traía la misma
    flecha— y volvió a explotar afuera del try: un 500 con texto plano por una
    línea de log. En Docker (Linux, UTF-8) es un no-op. `backslashreplace` en
    vez de fallar: un log nunca justifica tumbar un request.
    """
    for s in streams:
        try:
            if hasattr(s, "reconfigure") and (s.encoding or "").lower().replace("-", "") != "utf8":
                s.reconfigure(encoding="utf-8", errors="backslashreplace")
        except Exception:  # noqa: BLE001 — es un stream raro; seguimos como estaba
            pass


_salida_utf8(sys.stdout, sys.stderr)
from fastapi import Body, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AliasChoices, BaseModel, Field, field_validator

# Ejecución NATIVA (uvicorn en el host, sin contenedor que envuelva la app):
# nada carga el .env automáticamente, así que lo hacemos aquí, antes de que
# cualquier módulo lea variables de entorno.
load_dotenv()

from maas_integrator import (  # noqa: E402
    generate_logstash_filter,
    get_huawei_project_id,
    get_huawei_settings,
    get_region,
    strip_logstash_comments,
)
from index_template import (  # noqa: E402
    build_index_template,
    index_pattern_from_name,
    put_snippet,
    sin_codec,
    tiene_codec,
)
from ecs_validator import classify_field, spec_loaded, spec_size  # noqa: E402
import verticals  # noqa: E402  (registro declarativo de los verticales de demo)
# OBSClient se importa lazy dentro de cada función que lo usa para que el resto
# del backend arranque aunque esdk-obs-python no esté instalado.

# Sanity check del validador ECS al arrancar. Si docs/fields.csv falta o
# está vacío, el step 2 va a marcar TODO como custom — preferimos warnear
# explícito en stdout para que el operador se entere antes de la primera
# demo, en vez de descubrirlo viendo badges naranjas por todos lados.
if spec_loaded():
    print(f"[ecs] Spec ECS cargada: {spec_size()} fields disponibles para validación.")
else:
    print("[ecs] ⚠ docs/fields.csv no encontrado o vacío — el step 2 marcará TODOS los fields como custom.")

# Directorio de la SPA estática (servida por la propia API -> mismo origen,
# sin necesidad de CORS).
STATIC_DIR = Path(__file__).parent / "static"

app = FastAPI(
    title="Blueprint - Logstash Pipeline Generator",
    description=(
        "Genera y valida automáticamente la configuración de Logstash a "
        "partir de un log de muestra, usando un LLM en Huawei Cloud MaaS."
    ),
    version="1.0.0",
)

# Servir assets estáticos (logos, etc.) desde static/ en /static. El index.html
# se sigue sirviendo aparte en "/" (ver index()). Mountar acá no colisiona con
# las rutas /api/v1/* ni con "/".
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# ── Multi-usuario hosteado (opcional) ────────────────────────────────────────
# Si hay APP_SECRET_KEY en el entorno, auth queda ACTIVO: cada SA entra con
# email+password y trabaja en su propio workspace aislado (settings + terraform
# + state). Sin esa var, el middleware es passthrough y la app corre single-user
# como siempre (dev local, tests, nativo). Ver auth.py.
import auth  # noqa: E402
import audit  # noqa: E402
# Casos de demo creados desde la UI (se mergean con los de `verticals/`).
import custom_cases  # noqa: E402
# Historial persistido de ejecuciones (vista Actividad + cola de jobs del deploy).
import runs  # noqa: E402
import plugins_vista  # noqa: E402
import busqueda  # noqa: E402

import tfstate  # noqa: E402  (lectura del state de Terraform, local o en OBS)
# Lectura del .conf de Logstash sin regex (bloques, settings, máscara de strings).
import conf_lint  # noqa: E402
# Coordenadas de un dataset nuevo → un campo geo_point que se pueda mapear.
import geo_fields  # noqa: E402
# Tipos, formatos y .conf de una tabla, decididos por las filas reales.
import perfilador  # noqa: E402
# Etiquetas, roles y unidades de esa tabla (el LLM, sin poder romper nada).
import semantica  # noqa: E402
# Las diez preguntas de ejemplo del chat de un dataset nuevo.
import preguntas  # noqa: E402
# Los campos de un dataset nuevo van a la raíz, como en los casos de ejemplo.
import raiz  # noqa: E402
# El progreso del `terraform apply`, por componente y global, que solo avanza.
import progreso_tf  # noqa: E402

app.add_middleware(auth.AuthMiddleware)


def _active_terraform_dir() -> Path:
    """Directorio de trabajo de Terraform: el del usuario logueado (hosteado) o
    el global `terraform/` (single-user). Aísla state/marker/registro por SA."""
    return auth.current_terraform_dir() or (Path(__file__).parent / "terraform")


# ── Lock de deploy/destroy por usuario ───────────────────────────────────────
# Un mismo SA no debe correr dos deploys/destroys a la vez (corrompería SU state).
# SAs distintos corren en paralelo (dirs y states separados). Lock in-process
# (un worker de uvicorn); en single-user la clave es "_global".
import contextlib as _contextlib  # noqa: E402
import threading as _threading  # noqa: E402

_deploy_locks: "dict[str, _threading.Lock]" = {}
_deploy_locks_guard = _threading.Lock()


def _deploy_lock_for_current() -> "_threading.Lock":
    ctx = auth.current_user_var.get()
    key = ctx.user_id if ctx is not None else "_global"
    with _deploy_locks_guard:
        return _deploy_locks.setdefault(key, _threading.Lock())


@_contextlib.contextmanager
def _deploy_guard():
    """Adquiere el lock del usuario o corta con 409 si ya hay uno en curso."""
    lock = _deploy_lock_for_current()
    if not lock.acquire(blocking=False):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"stage": "deploy_lock",
                    "message": "Ya hay un despliegue o destroy en curso para tu usuario. "
                               "Esperá a que termine antes de lanzar otro."})
    try:
        yield
    finally:
        lock.release()


# ===========================================================================
# Modelos por plugin
# ===========================================================================
# Convención de clasificación (Logstash 7.10 + CSS UG part 3):
#   - Sin default => OBLIGATORIO (lo pide el form como "Básico").
#   - Con default => OPCIONAL con valor sensato (va a "Avanzado" en el form).
# Cuando CSS UG y Logstash 7.10 difieren, prevalece Logstash 7.10 (decisión
# del operador) y el default refleja lo más útil para el caso de onboarding.


def _default_obs_endpoint() -> str:
    """Endpoint OBS de la región efectiva (⚙ Configuración > env > la-south-2)."""
    return f"https://obs.{get_region()}.myhuaweicloud.com"

# --- INPUTS ----------------------------------------------------------------
class S3InputConfig(BaseModel):
    """Input s3/OBS (logstash-input-s3 — Logstash 7.10).

    Los nombres de campo siguen la spec de Logstash (`access_key_id`,
    `secret_access_key`). Para back-compat con clientes/tests viejos que
    enviaban `access_key`/`secret_key`, ambos alias se aceptan en la entrada.
    """

    # Básicos (sin default sensato para el operador)
    bucket: str = ""
    access_key_id: str = Field(
        default="",
        validation_alias=AliasChoices("access_key_id", "access_key"),
    )
    secret_access_key: str = Field(
        default="",
        validation_alias=AliasChoices("secret_access_key", "secret_key"),
    )
    # Avanzados (con default sensato — la región sale de ⚙ Configuración)
    region: str = Field(default_factory=get_region)
    endpoint: str = Field(default_factory=lambda: _default_obs_endpoint())
    prefix: str = ""
    codec: str = "plain"
    charset: str = "UTF-8"
    # Regex con que empieza cada registro, cuando los registros tienen varias
    # líneas (un CSV con comentarios entre comillas que traen saltos de línea).
    # La calcula el perfilador sobre la muestra; vacío = una línea, un evento.
    multiline_pattern: str = ""
    interval: int = 60
    temporary_directory: str = "/opt/data/tmp/"
    # CSS UG (docs/logstash-llm-context.md, regla 8) recomienda delete=true
    # para evitar reprocesar archivos ya consumidos.
    delete: bool = True
    # CSS UG recomienda watch_for_new_files=true para que el plugin descubra
    # archivos nuevos en el bucket sin reiniciar Logstash.
    watch_for_new_files: bool = True
    # Backup: el plugin copia cada archivo procesado a este bucket antes de
    # borrarlo del origen. Para CTS apunta a `backup-mi-tracker-cts`.
    backup_to_bucket: str = ""


class BeatsInputConfig(BaseModel):
    """Input beats (logstash-input-beats — CSS Table 4-27)."""

    # Básico
    port: int = 5044
    # Avanzados
    host: str = "0.0.0.0"
    ssl: bool = False
    codec: str = "plain"


class FileInputConfig(BaseModel):
    """Input file (logstash-input-file — Logstash 7.10)."""

    # Básico
    path: str = ""
    # Avanzados
    start_position: str = "beginning"
    sincedb_path: str = "/dev/null"
    codec: str = "plain"


class KafkaInputConfig(BaseModel):
    """Input kafka (logstash-input-kafka — CSS Table 4-26)."""

    # Básicos
    bootstrap_servers: str = ""
    topics: list[str] = Field(default_factory=lambda: ["logs"])
    # Avanzados (CSS los marca Yes pero LS tiene defaults sensatos)
    group_id: str = "logstash"
    auto_offset_reset: str = "earliest"
    codec: str = "plain"
    consumer_threads: int = 1
    # SASL_SSL — Kafka con autenticación (self-hosted, Confluent, MSK, DMS…).
    # Vacío => plaintext (puerto 9092, sin auth). Con security_protocol=SASL_SSL
    # se emite el bloque SASL: mecanismo, credenciales (jaas inline) y truststore.
    security_protocol: str = ""  # "" | "SASL_SSL"
    sasl_mechanism: str = "PLAIN"  # PLAIN | SCRAM-SHA-256 | SCRAM-SHA-512
    sasl_username: str = ""
    sasl_password: str = ""
    ssl_truststore_location: str = ""
    ssl_truststore_password: str = ""

    @field_validator("topics", mode="before")
    @classmethod
    def _coerce_topics(cls, v: Any) -> Any:
        """El frontend legacy manda `topics` como string coma-separado; el plugin
        espera una lista. Toleramos ambos: str → lista (split por coma)."""
        if isinstance(v, str):
            return [t.strip() for t in v.split(",") if t.strip()] or ["logs"]
        return v


class HttpInputConfig(BaseModel):
    """Input http (logstash-input-http — Logstash 7.10, todo opcional)."""

    # Básico (UX): el operador debe saber qué puerto se expone
    port: int = 8080
    # Avanzados
    host: str = "0.0.0.0"
    codec: str = "plain"
    response_code: int = 200


class JdbcInputConfig(BaseModel):
    """Input jdbc (logstash-input-jdbc — CSS Table 4-25)."""

    # Básicos (CSS marca los 6 como Yes)
    jdbc_driver_library: str = ""
    jdbc_driver_class: str = ""
    jdbc_connection_string: str = ""
    jdbc_user: str = ""
    jdbc_password: str = ""
    statement: str = ""
    # Avanzados
    schedule: str = "* * * * *"
    clean_run: bool = False
    tracking_column: str = ""
    use_column_value: bool = False
    jdbc_paging_enabled: bool = False


# --- OUTPUTS ---------------------------------------------------------------
class ElasticsearchOutputConfig(BaseModel):
    """Output elasticsearch (logstash-output-elasticsearch — CSS Table 4-23)."""

    # Básicos. Logstash acepta `hosts` como string o lista (multi-host); el
    # frontend manda siempre lista (lo natural para CSS multi-nodo) pero
    # aceptamos string también para back-compat con el formato legacy.
    hosts: list[str] | str = Field(default_factory=lambda: ["http://localhost:9200"])
    index: str = "log-%{+YYYY.MM}"
    # Sólo obligatorios para clúster en security-mode
    user: str = ""
    password: str = ""
    # Avanzados
    action: str = "index"
    document_id: str = ""
    manage_template: bool = False  # CSS recomienda false para evitar permisos
    ilm_enabled: bool = False  # idem
    ssl: bool = False
    # Default = path interno del CSS-managed Logstash (docs/logstash-llm-context.md:60).
    # El bloque `output { elasticsearch { ... cacert => ... } }` solo se emite
    # cuando ssl=true, así que en modo HTTP este valor se ignora.
    cacert: str = "/rds/datastore/logstash/v7.10.0/package/logstash-7.10.0/extend/certs"
    ssl_certificate_verification: bool = True


class S3OutputConfig(BaseModel):
    """Output s3/OBS (logstash-output-s3 — Logstash 7.10).

    Mismos aliases que S3InputConfig (`access_key_id`/`secret_access_key`).
    """

    # Básicos
    bucket: str = ""
    access_key_id: str = Field(
        default="",
        validation_alias=AliasChoices("access_key_id", "access_key"),
    )
    secret_access_key: str = Field(
        default="",
        validation_alias=AliasChoices("secret_access_key", "secret_key"),
    )
    # Avanzados
    region: str = Field(default_factory=get_region)
    endpoint: str = Field(default_factory=lambda: _default_obs_endpoint())
    prefix: str = "transactions/year=%{+YYYY}/month=%{+MM}/day=%{+dd}/"
    codec: str = "json_lines"
    encoding: str = "gzip"
    time_file: int = 15
    restore: bool = True


class StdoutOutputConfig(BaseModel):
    """Output stdout (logstash-output-stdout — todo opcional)."""

    codec: str = "rubydebug"


class KafkaOutputConfig(BaseModel):
    """Output kafka (logstash-output-kafka — Logstash 7.10)."""

    # Básicos
    bootstrap_servers: str = ""
    topic_id: str = ""
    # Avanzados
    codec: str = "plain"
    compression_type: str = "gzip"
    acks: str = "1"
    client_id: str = ""


class MongoDBOutputConfig(BaseModel):
    """Output mongodb (logstash-output-mongodb — community plugin)."""

    # Básicos
    uri: str = ""
    database: str = ""
    collection: str = ""
    # Avanzados
    generateId: bool = False
    isodate: bool = False
    action: str = "insert"


class PostgreSQLOutputConfig(BaseModel):
    """Output postgresql (logstash-output-jdbc + driver Postgres)."""

    # Básicos
    connection_string: str = ""
    driver_jar_path: str = ""
    statement: str = ""
    # Avanzados (driver_class queda autocompletado, no se expone en el form)
    driver_class: str = "org.postgresql.Driver"
    user: str = ""
    password: str = ""
    flush_size: int = 1000
    idle_flush_time: int = 1


# ===========================================================================
# Generadores de bloques Logstash (uno por plugin)
# ===========================================================================
def _kv(key: str, val: Any) -> str:
    """Formatea un par key => value como línea de config de Logstash."""
    if isinstance(val, bool):
        return f'    {key} => {"true" if val else "false"}'
    if isinstance(val, (int, float)):
        return f'    {key} => {val}'
    if isinstance(val, list):
        items = ", ".join(f'"{v}"' for v in val)
        return f'    {key} => [{items}]'
    return f'    {key} => "{val}"'


def _wrap(plugin_name: str, lines: list[str]) -> str:
    """Envuelve líneas dentro de `<plugin_name> { ... }`."""
    body = "\n".join(lines) if lines else ""
    return f"  {plugin_name} {{\n{body}\n  }}"


# --- INPUTS ----------------------------------------------------------------
def gen_input_s3(c: S3InputConfig) -> str:
    lines = [
        _kv("access_key_id", c.access_key_id),
        _kv("secret_access_key", c.secret_access_key),
        _kv("bucket", c.bucket),
        _kv("region", c.region),
    ]
    if c.endpoint:
        lines.append(_kv("endpoint", c.endpoint))
    if c.prefix:
        lines.append(_kv("prefix", c.prefix))
    lines.append(_kv("interval", c.interval))
    if c.multiline_pattern and "'" not in c.multiline_pattern:
        # Cada línea que NO empieza un registro se pega a la anterior: sin
        # esto, un comentario de tres líneas eran tres documentos (dos sin
        # puntaje, con basura en los campos). Comillas simples: el patrón
        # lleva `"` y `config.support_escapes` está apagado. `auto_flush`
        # suelta el último registro del archivo, que no tiene quién lo cierre.
        lines += ["    codec => multiline {",
                  f"      pattern => '{c.multiline_pattern}'",
                  "      negate => true",
                  '      what => "previous"',
                  "      auto_flush_interval => 2",
                  "      max_lines => 1000"]
        if c.charset != "UTF-8":
            lines.append(f'      charset => "{c.charset}"')
        lines.append("    }")
    elif c.codec == "plain" and c.charset != "UTF-8":
        lines.append(f'    codec => plain {{ charset => "{c.charset}" }}')
    else:
        lines.append(f'    codec => {c.codec}')
    if c.temporary_directory:
        lines.append(_kv("temporary_directory", c.temporary_directory))
    # Emitir SIEMPRE (no solo cuando es true): el default del plugin para
    # watch_for_new_files es true, así que para apagarlo (CTS one-shot read-only)
    # hay que escribirlo explícito. delete default del plugin es false.
    lines.append(f"    delete => {'true' if c.delete else 'false'}")
    lines.append(f"    watch_for_new_files => {'true' if c.watch_for_new_files else 'false'}")
    if c.backup_to_bucket:
        lines.append(_kv("backup_to_bucket", c.backup_to_bucket))
    return _wrap("s3", lines)


def gen_input_beats(c: BeatsInputConfig) -> str:
    lines = [_kv("port", c.port), _kv("host", c.host)]
    if c.ssl:
        lines.append(_kv("ssl", True))
    lines.append(f'    codec => {c.codec}')
    return _wrap("beats", lines)


def gen_input_file(c: FileInputConfig) -> str:
    lines = [
        _kv("path", c.path),
        _kv("start_position", c.start_position),
        _kv("sincedb_path", c.sincedb_path),
        f'    codec => {c.codec}',
    ]
    return _wrap("file", lines)


def gen_input_kafka(c: KafkaInputConfig) -> str:
    lines = [
        _kv("bootstrap_servers", c.bootstrap_servers),
        _kv("topics", c.topics),
        _kv("group_id", c.group_id),
        _kv("auto_offset_reset", c.auto_offset_reset),
        f'    codec => {c.codec}',
        _kv("consumer_threads", c.consumer_threads),
    ]
    # Kafka con SASL_SSL (cualquier broker con auth): mecanismo + credenciales
    # (jaas inline, sin archivo jaas aparte) + truststore del broker.
    if c.security_protocol == "SASL_SSL":
        # ScramLoginModule para SCRAM-*, PlainLoginModule para PLAIN.
        module = ("org.apache.kafka.common.security.scram.ScramLoginModule"
                  if c.sasl_mechanism.upper().startswith("SCRAM")
                  else "org.apache.kafka.common.security.plain.PlainLoginModule")
        # Comillas simples externas: el valor lleva comillas dobles adentro.
        jaas = (f'{module} required '
                f'username="{c.sasl_username}" password="{c.sasl_password}";')
        lines.append(_kv("security_protocol", "SASL_SSL"))
        lines.append(_kv("sasl_mechanism", c.sasl_mechanism))
        lines.append(f"    sasl_jaas_config => '{jaas}'")
        if c.ssl_truststore_location:
            lines.append(_kv("ssl_truststore_location", c.ssl_truststore_location))
        if c.ssl_truststore_password:
            lines.append(_kv("ssl_truststore_password", c.ssl_truststore_password))
    return _wrap("kafka", lines)


def gen_input_http(c: HttpInputConfig) -> str:
    lines = [
        _kv("port", c.port),
        _kv("host", c.host),
        f'    codec => {c.codec}',
        _kv("response_code", c.response_code),
    ]
    return _wrap("http", lines)


def gen_input_jdbc(c: JdbcInputConfig) -> str:
    # Los opcionales solo se emiten si tienen valor: `jdbc_driver_library => ""`
    # o `jdbc_user => ""` hacen que el plugin falle al arrancar, y antes se
    # emitían siempre (el form no los pedía y viajaban vacíos).
    lines = [_kv("jdbc_connection_string", c.jdbc_connection_string)]
    for key, val in (("jdbc_driver_library", c.jdbc_driver_library),
                     ("jdbc_driver_class", c.jdbc_driver_class),
                     ("jdbc_user", c.jdbc_user),
                     ("jdbc_password", c.jdbc_password)):
        if val:
            lines.append(_kv(key, val))
    lines += [
        _kv("statement", c.statement),
        _kv("schedule", c.schedule),
    ]
    if c.clean_run:
        lines.append(_kv("clean_run", True))
    if c.tracking_column:
        lines.append(_kv("tracking_column", c.tracking_column))
        lines.append(_kv("use_column_value", c.use_column_value))
    if c.jdbc_paging_enabled:
        lines.append(_kv("jdbc_paging_enabled", True))
    return _wrap("jdbc", lines)


# --- OUTPUTS ---------------------------------------------------------------
def gen_output_elasticsearch(c: ElasticsearchOutputConfig) -> str:
    # Normalizar `hosts` a lista para emitir siempre el formato `["h1","h2"]`,
    # que es lo que recomienda CSS para clusters multi-nodo.
    hosts_list = c.hosts if isinstance(c.hosts, list) else [c.hosts]
    
    # Filtrar hosts vacíos
    hosts_list = [h for h in hosts_list if h and h.strip()]
    
    # Normalizar protocolo en hosts según ssl
    # Asegurar que el protocolo en hosts coincida con ssl
    normalized_hosts = []
    for h in hosts_list:
        h = h.strip()
        has_https = h.startswith("https://")
        has_http = h.startswith("http://")
        
        if c.ssl:
            # ssl=true → debe ser https
            if has_http:
                h = "https://" + h[7:]
            elif not has_https:
                h = f"https://{h}"
        else:
            # ssl=false → debe ser http
            if has_https:
                h = "http://" + h[8:]
            elif not has_http:
                h = f"http://{h}"
        normalized_hosts.append(h)
    hosts_list = normalized_hosts
    
    # Si no hay hosts, generar marcador para Terraform: hosts => []
    # Terraform lo reemplazará con el endpoint real del OpenSearch
    if not hosts_list:
        hosts_str = ""
    else:
        hosts_formatted = []
        for h in hosts_list:
            hosts_formatted.append(f'"{h}"')
        hosts_str = ", ".join(hosts_formatted)
    
    lines = [
        f'    hosts => [{hosts_str}]',
        _kv("index", c.index),
        _kv("action", c.action),
    ]
    if c.document_id:
        lines.append(_kv("document_id", c.document_id))
    lines.append(_kv("manage_template", c.manage_template))
    lines.append(_kv("ilm_enabled", c.ilm_enabled))
    if c.user:
        lines.append(_kv("user", c.user))
    if c.password:
        lines.append(_kv("password", c.password))
    if c.ssl:
        lines.append(_kv("ssl", True))
        # `cacert` y `ssl_certificate_verification => false` son mutuamente
        # excluyentes: cacert valida contra un CA específico, mientras que el
        # flag false saltea TODA verificación (y hace que Logstash ignore el
        # cacert). docs/logstash-llm-context.md:73 lo confirma: el `false` es
        # el fallback "no tengo cert". Por eso:
        #   - cacert presente → emitimos cacert SOLO. Logstash queda en
        #     `ssl_certificate_verification => true` (default) y valida.
        #   - cacert vacío   → emitimos el flag que mandó el frontend
        #     (típicamente false para cluster con cert self-signed).
        if c.cacert:
            lines.append(_kv("cacert", c.cacert))
        else:
            lines.append(_kv("ssl_certificate_verification", c.ssl_certificate_verification))
    return _wrap("elasticsearch", lines)


def gen_output_s3(c: S3OutputConfig) -> str:
    lines = [
        _kv("access_key_id", c.access_key_id),
        _kv("secret_access_key", c.secret_access_key),
        _kv("bucket", c.bucket),
        _kv("region", c.region),
    ]
    if c.endpoint:
        lines.append(_kv("endpoint", c.endpoint))
    if c.prefix:
        lines.append(_kv("prefix", c.prefix))
    lines.append(f'    codec => {c.codec}')
    lines.append(_kv("encoding", c.encoding))
    lines.append(_kv("time_file", c.time_file))
    lines.append(_kv("restore", c.restore))
    return _wrap("s3", lines)


def gen_output_stdout(c: StdoutOutputConfig) -> str:
    return _wrap("stdout", [f'    codec => {c.codec}'])


def gen_output_kafka(c: KafkaOutputConfig) -> str:
    lines = [
        _kv("bootstrap_servers", c.bootstrap_servers),
        _kv("topic_id", c.topic_id),
        f'    codec => {c.codec}',
        _kv("compression_type", c.compression_type),
        _kv("acks", c.acks),
    ]
    if c.client_id:
        lines.append(_kv("client_id", c.client_id))
    return _wrap("kafka", lines)


def gen_output_mongodb(c: MongoDBOutputConfig) -> str:
    lines = [
        _kv("uri", c.uri),
        _kv("database", c.database),
        _kv("collection", c.collection),
        _kv("action", c.action),
    ]
    if c.generateId:
        lines.append(_kv("generateId", True))
    if c.isodate:
        lines.append(_kv("isodate", True))
    return _wrap("mongodb", lines)


def gen_output_postgresql(c: PostgreSQLOutputConfig) -> str:
    """logstash-output-jdbc apuntando a Postgres."""
    lines = [
        _kv("driver_jar_path", c.driver_jar_path),
        _kv("driver_class", c.driver_class),
        _kv("connection_string", c.connection_string),
        _kv("statement", [c.statement]),
        _kv("flush_size", c.flush_size),
        _kv("idle_flush_time", c.idle_flush_time),
    ]
    if c.user:
        lines.append(_kv("username", c.user))
    if c.password:
        lines.append(_kv("password", c.password))
    return _wrap("jdbc", lines)


# --- Dispatchers -----------------------------------------------------------
_INPUT_DISPATCH = {
    "s3":    (S3InputConfig,    gen_input_s3),
    "beats": (BeatsInputConfig, gen_input_beats),
    "file":  (FileInputConfig,  gen_input_file),
    "kafka": (KafkaInputConfig, gen_input_kafka),
    "http":  (HttpInputConfig,  gen_input_http),
    "jdbc":  (JdbcInputConfig,  gen_input_jdbc),
}

_OUTPUT_DISPATCH = {
    "elasticsearch": (ElasticsearchOutputConfig, gen_output_elasticsearch),
    "s3":            (S3OutputConfig,            gen_output_s3),
    "stdout":        (StdoutOutputConfig,        gen_output_stdout),
    "kafka":         (KafkaOutputConfig,         gen_output_kafka),
    "mongodb":       (MongoDBOutputConfig,       gen_output_mongodb),
    "postgresql":    (PostgreSQLOutputConfig,    gen_output_postgresql),
}

# Alias UI → nombre canónico del plugin de Logstash. El frontend usa nombres
# amigables al cliente (`opensearch` en vez de `elasticsearch`, `obs` en vez
# de `s3`) porque queda mejor en la demo, pero Logstash espera los nombres
# canónicos. Estos mapeos se aplican antes de buscar en _*_DISPATCH.
_INPUT_ALIASES  = {"obs": "s3"}
_OUTPUT_ALIASES = {"opensearch": "elasticsearch", "obs": "s3"}


def _canonical_input(name: str) -> str:
    return _INPUT_ALIASES.get(name, name)


def _canonical_output(name: str) -> str:
    return _OUTPUT_ALIASES.get(name, name)


def _guard_state_bucket(sub: dict) -> None:
    """Impide que Logstash lea a la raíz del bucket que guarda el terraform state.

    El input s3 lista POR PREFIJO, así que un pipeline sobre `<slug>-logs/` nunca
    ve `tfstate/` y los dos pueden convivir en el mismo bucket. Pero el prefijo
    por default es `""`, y con `delete => true` (también default, recomendado por
    la UG de CSS) un input sin prefijo listaría el bucket entero **y borraría lo
    que lee** — incluido el estado de Terraform, que es lo único capaz de
    destruir los clusters CSS.

    Es un 400 y no un warning a propósito: el daño no se puede deshacer.
    """
    bucket = (sub.get("bucket") or "").strip()
    if not bucket or (sub.get("prefix") or "").strip():
        return
    if bucket != tfstate.state_bucket():
        return      # bucket ajeno (el del cliente): leer desde la raíz es válido
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "stage": "input_config",
            "message": (
                f"Sin prefijo, Logstash leería «{bucket}» entero y borraría lo que "
                f"lee — incluido el estado de Terraform, que vive en "
                f"«{tfstate.STATE_PREFIX}/» de ese mismo bucket. Indicá un prefijo "
                f"(por ejemplo «mis-logs/»)."),
        },
    )


def generate_input_block(raw: dict | None) -> str:
    """Genera el bloque `input { ... }`.

    Acepta dos formas en `raw`:
    - Nuevo: ``{"plugin_type": "kafka", "kafka": {...}}`` o
      ``{"plugin_type": "obs", "obs": {...}}`` (obs es alias UI de s3).
    - Legacy: dict con campos flat sin `plugin_type` => asume `s3`.
    """
    if not raw:
        return ""

    ui_name = raw.get("plugin_type", "s3")
    canonical = _canonical_input(ui_name)
    model_cls, gen_fn = _INPUT_DISPATCH.get(canonical, _INPUT_DISPATCH["s3"])

    # Sub-config: la clave anidada usa el nombre UI tal como vino del
    # frontend (`obs`, `kafka`, etc.). Fallback al shape flat legacy.
    if ui_name in raw and isinstance(raw[ui_name], dict):
        sub = raw[ui_name]
    else:
        sub = {k: v for k, v in raw.items() if k != "plugin_type"}
    sub = dict(sub or {})
    # El input s3 necesita las credenciales reales para que Logstash pueda leer el
    # bucket, pero el front ya no las tiene (el SK no baja al navegador): se
    # completan acá con las de la cuenta. Si el body las trae, ganan.
    if canonical == "s3":
        import maas_integrator as _mi
        ak, sk = _mi.resolve_obs_creds(
            sub.get("access_key_id", "") or sub.get("access_key", ""),
            sub.get("secret_access_key", "") or sub.get("secret_key", ""))
        if ak:
            sub["access_key_id"] = ak
        if sk:
            sub["secret_access_key"] = sk
        _guard_state_bucket(sub)
    cfg = model_cls(**sub)
    return f"input {{\n{gen_fn(cfg)}\n}}"


def generate_output_block(raw: dict | None) -> str:
    """Genera el bloque `output { ... }`.

    Soporta tres shapes (en este orden de preferencia):

    1. Multi-output (frontend actual)::

           {"plugins": ["opensearch", "obs"],
            "opensearch": {...}, "obs": {...}}

       Itera la lista y emite un bloque Logstash por cada plugin, todos
       envueltos en un solo ``output { ... }``.

    2. Single con `plugin_type`::

           {"plugin_type": "opensearch", "opensearch": {...}}

       Mapea el nombre UI a canónico (opensearch→elasticsearch, obs→s3) y
       genera un único bloque.

    3. Legacy dual: ``{"elasticsearch": {...}, "s3": {...}}`` sin
       ``plugin_type`` ni ``plugins`` — se mantiene por compatibilidad con
       payloads viejos.
    """
    if not raw:
        return ""

    plugin_blocks: list[str] = []

    # Forma 1: multi-output con lista `plugins`.
    if isinstance(raw.get("plugins"), list) and raw["plugins"]:
        for ui_name in raw["plugins"]:
            sub = raw.get(ui_name)
            if not isinstance(sub, dict):
                continue
            canonical = _canonical_output(ui_name)
            entry = _OUTPUT_DISPATCH.get(canonical)
            if not entry:
                continue
            model_cls, gen_fn = entry
            cfg = model_cls(**sub)
            plugin_blocks.append(gen_fn(cfg))
        if plugin_blocks:
            return "output {\n" + "\n".join(plugin_blocks) + "\n}"
        return ""

    # Forma 2: single con plugin_type.
    if "plugin_type" in raw:
        ui_name = raw["plugin_type"]
        canonical = _canonical_output(ui_name)
        model_cls, gen_fn = _OUTPUT_DISPATCH.get(
            canonical, _OUTPUT_DISPATCH["elasticsearch"]
        )
        if ui_name in raw and isinstance(raw[ui_name], dict):
            sub = raw[ui_name]
        else:
            sub = {k: v for k, v in raw.items() if k != "plugin_type"}
        cfg = model_cls(**(sub or {}))
        return f"output {{\n{gen_fn(cfg)}\n}}"

    # Forma 3: legacy dual elasticsearch + s3.
    blocks: list[str] = []
    if "elasticsearch" in raw and raw["elasticsearch"]:
        blocks.append(gen_output_elasticsearch(
            ElasticsearchOutputConfig(**raw["elasticsearch"])
        ))
    if "s3" in raw and raw["s3"]:
        blocks.append(gen_output_s3(S3OutputConfig(**raw["s3"])))
    if not blocks:
        return ""
    return "output {\n" + "\n".join(blocks) + "\n}"


# ===========================================================================
# Payloads del endpoint
# ===========================================================================
class GenerateFilterRequest(BaseModel):
    """Payload del endpoint que invoca al LLM para transformar el log."""

    raw_log: str = Field(
        ...,
        min_length=1,
        description="Log crudo de muestra (lo provee el nodo Input del canvas).",
    )
    namespace: str = Field(
        default="",
        description=("Parent bajo el cual viven los campos parseados. Vacío (el default) = "
                     "en la raíz del documento, como los casos de ejemplo."),
    )
    ecs_overlay: bool = Field(
        default=False,
        description="Si True, agrega un overlay opcional de campos ECS estándar.",
    )
    feedback: str = Field(
        default="",
        description="Errores de la validación en sandbox (o notas del SA). Si viene, el LLM corrige el filter anterior en vez de generar de cero.",
    )
    previous_filter: str = Field(
        default="",
        description="El filter que falló la validación (acompaña a feedback).",
    )
    input_type: str = Field(
        default="",
        description="Tipo de input (obs, kafka, beats, jdbc). Para jdbc el LLM usa un prompt distinto (datos estructurados, sin grok/kv).",
    )


class FieldMapping(BaseModel):
    """Un campo detectado en el log por el LLM, con su mapeo a ECS.

    Lo consume el frontend en el step 2 (Visual Mapping) para mostrar la
    tabla "Detectamos la siguiente estructura en tus transacciones" — el
    cliente la valida con un click sin tener que mirar grok ni `mutate`.

    Los últimos tres campos (``is_ecs``, ``ecs_type_official``,
    ``normalized_path``) los completa el backend después de la respuesta del
    LLM cruzando el ``ecs_path`` contra la spec real (ECS 8.11). El LLM nunca
    los manda; son post-procesamiento.
    """

    raw_name: str = Field(..., description="Nombre del campo en el log original.")
    field_path: str = Field(
        default="",
        description="Path namespaced del campo (ej. data.trxl_resp). Es el path real en el evento.",
    )
    ecs_path: str = Field(
        default="",
        description="Back-compat: = field_path en modo namespaced; path ECS en formatos del catálogo.",
    )
    ecs_overlay_path: str | None = Field(
        default=None,
        description="Si el overlay ECS está activo y el campo mapea, su path ECS (ej. source.ip).",
    )
    type: str = Field(..., description="Tipo: string | integer | float | boolean | date | ip | geo_point.")
    business_label: str = Field(..., description="Etiqueta amigable en español.")
    unit: str | None = Field(default=None, description="Unidad si aplica (ms, USD, ...) o null.")
    is_ecs: bool = Field(
        default=False,
        description="True si `ecs_path` existe en la spec oficial de ECS 8.11 (formatos del catálogo).",
    )
    ecs_type_official: str | None = Field(
        default=None,
        description="Tipo declarado por la spec ECS (puede diferir del que dijo el LLM).",
    )
    normalized_path: str = Field(
        default="",
        description="Path en forma dot (ej. transaction.id), normalizado por el backend.",
    )
    # Estos cinco NO estaban declarados, y Pydantic descarta lo que el modelo no
    # conoce: `dimension` y `role` se perdían en esta respuesta, así que el paso 2,
    # el caso guardado, las capabilities y el dashboard de TODO dataset nuevo
    # trabajaban sin los roles que el generador había detectado. Las reglas de
    # visualización por rol nunca se disparaban para un dataset nuevo.
    dimension: bool | None = Field(
        default=None, description="¿Sirve para agrupar (Top-N, tortas, preguntas del chat)?")
    role: str | None = Field(
        default=None,
        description="primary_dimension | success_indicator | critical_indicator | entity_id | measure | timestamp.")
    date_format: str | None = Field(
        default=None,
        description="Patrón de la fecha (el del `date` filter). El index template lo usa para no descartarla.")
    sample: str | None = Field(default=None, description="Un valor de ejemplo de la muestra.")
    frecuentes: list[str] = Field(
        default_factory=list, description="Valores más frecuentes (para las preguntas de ejemplo).")
    # Lo que propone la semántica, con las mismas marcas que el paso 2 (y que
    # el usuario puede cambiar ahí): sin declararlas, Pydantic las descartaba.
    entity: bool | None = Field(default=None, description="La entidad del perfil (columna Entidad del paso 2).")
    sensitive: bool | None = Field(default=None, description="Dato personal: el analista lo ve enmascarado.")
    principal: bool | None = Field(
        default=None, description="La medida o el indicador crítico principal, entre varios con el mismo rol.")
    derivado_de: str | None = Field(
        default=None, description="Campo armado por el .conf: el campo del que sale (p. ej. la falla de `status`).")
    falla_si: dict | None = Field(
        default=None, description="Cómo se reconoce la falla: {modo: ok | falla, valores}.")


class Verificacion(BaseModel):
    """Qué tan bien le va al .conf con las filas de muestra."""

    fuente: str = Field(description=("Quién armó el .conf: perfilador (desde las filas) | "
                                     "determinista (JSON, clave=valor) | catalogo (syslog, CEF, "
                                     "Apache, log4j) | llm"))
    formato: str = Field(default="", description="delimitado | json | kv (si lo armó el perfilador).")
    filas: int = 0
    filas_ok: int = 0
    problemas: list[str] = Field(default_factory=list)
    semantica: str = Field(default="", description="llm | heuristica: quién puso etiquetas y roles.")
    multilinea: bool = Field(default=False, description=(
        "Hay registros de varias líneas (un campo entre comillas con saltos de línea)."))


class GenerateFilterResponse(BaseModel):
    """Respuesta del endpoint LLM: filter deployable + mapeo de campos."""

    filter_code: str
    fields: list[FieldMapping] = Field(default_factory=list)
    verificacion: Verificacion | None = None
    questions: list[str] = Field(default_factory=list)
    # Para el `codec => multiline` del input: con qué empieza cada registro.
    # Vacío si cada línea es un registro (o si no se encontró un inicio fiable).
    inicio_registro: str = ""
    # Reglas Sigma propuestas sobre los campos, si es un log de seguridad.
    seguridad: dict | None = None


class IndexTemplateRequest(BaseModel):
    """Payload para generar el index template de OpenSearch (fuente de verdad
    de tipos). Lo arma el frontend con los campos del step 2."""
    fields: list[dict] = Field(default_factory=list, description="Campos del step 2 (raw_name + type).")
    namespace: str = Field(default="data", description="Parent bajo el cual viven los campos.")
    opensearch_index: str = Field(default="logs-%{+YYYY.MM}", description="Índice del output (para derivar el pattern).")
    project_name: str = Field(default="log-analytics", description="Nombre del template (_index_template/<name>).")
    slug: str = Field(default="", description="Slug del caso (ej. fintech-transactions). Si tiene template curado, se previsualiza ese verbatim en vez del auto-generado. Vacío = derivar del índice.")


class IndexTemplateResponse(BaseModel):
    """El index template generado + el snippet listo para Kibana Dev Tools."""
    template_name: str
    index_pattern: str
    template: dict
    put_snippet: str


class OnboardingRequest(BaseModel):
    """Payload para armar el pipeline `.conf` completo.

    El flujo nuevo es de dos pasos: primero el frontend llama a
    `/generate-filter` con el `raw_log` del nodo Input y guarda el resultado.
    Después llama a este endpoint con ese `filter_code` ya generado más los
    configs de Input/Output. Sin embargo, por compatibilidad con clientes
    viejos seguimos aceptando `raw_log` y generando el filter on-the-fly si
    no llega `filter_code`.
    """

    raw_log: str | None = Field(
        default=None,
        description=(
            "Log crudo. Sólo necesario si no se manda `filter_code` "
            "(compatibilidad: el endpoint llamará al LLM en ese caso)."
        ),
    )
    filter_code: str | None = Field(
        default=None,
        description=(
            "Bloque filter {} ya generado por el LLM. Si viene, se usa "
            "directo y se omite la llamada al LLM."
        ),
    )
    # Aceptamos dict genérico para soportar tanto el formato nuevo (con
    # `plugin_type`) como el legacy. La normalización vive en los
    # generadores.
    input_config: dict | None = Field(
        default=None,
        description="Config del nodo input. Formato: {plugin_type, <plugin>: {...}}."
    )
    output_config: dict | None = Field(
        default=None,
        description="Config del nodo output. Formato: {plugin_type, <plugin>: {...}}."
    )


class PipelineResponse(BaseModel):
    """Respuesta exitosa: el pipeline generado."""

    status: str = Field(default="success")
    filter_code: str = Field(..., description="Bloque filter {} usado en el pipeline.")
    pipeline_code: str | None = Field(
        default=None,
        description="Pipeline completo (input + filter + output) si se proveyó config."
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
_VERTICALS_MARKER = "/*__VERTICALS_JSON__*/null"


def _front_payload() -> dict:
    """Catálogo que ve el front: los verticales built-in (`verticals/`) MÁS los
    casos creados desde la plataforma (`custom_cases`).

    El merge se hace acá y no dentro de `verticals/` a propósito: ese paquete es
    el registro declarativo del repo (con su inventario fijo y sus tests), y los
    casos de runtime viven en el volumen de datos. Cada caso custom aporta su
    card; el grupo "Mis casos" se agrega solo si hay al menos uno.
    """
    payload = verticals.front_payload()
    entries = custom_cases.front_entries()
    if not entries:
        return payload
    payload["verticals"] = payload["verticals"] + entries
    by_group: dict[str, list[str]] = {}
    for e in entries:
        by_group.setdefault(e["group"], []).append(e["slug"])
    for g in payload["groups"]:
        if g["id"] in by_group:
            g["members"] = g["members"] + by_group.pop(g["id"])
    if by_group:
        payload["groups"] = payload["groups"] + [
            {**custom_cases.GROUP, "members": sum(by_group.values(), [])}]
    return payload


# Lo que cambia en el nav cuando hay sesión (ver `_con_la_sesion`): el mismo
# HTML que deja el front después de /auth/me.
_NAV_SIN_SESION = {
    "marca": ('<img class="app-nav__logo" id="nav-marca-logo"', '<img class="app-nav__logo hidden" id="nav-marca-logo"'),
    "texto": ('<div class="app-nav__brand-text" id="nav-marca-texto">', '<div class="app-nav__brand-text hidden" id="nav-marca-texto">'),
    "cuenta": ('<button class="app-nav__cuenta hidden" id="nav-user"', '<button class="app-nav__cuenta" id="nav-user"'),
}
_NAV_ADMIN = ('<button class="nav-item hidden" data-view="control" id="nav-control"',
              '<button class="nav-item" data-view="control" id="nav-control"')


def _con_la_sesion(html: str, request: Request) -> str:
    """En modo hosteado, la página sale con la cuenta ya puesta en el nav (el
    email y, si es admin, el Panel de control). Antes lo ponía el front recién
    cuando volvía /auth/me: con la ECS lejos, después de cada F5 se veía un rato
    la marca sola, sin usuario ni panel, como si se hubiera perdido la sesión.
    El front lo sigue haciendo igual (arma el menú de la cuenta y el panel)."""
    if not auth.AUTH_ENABLED:
        return html
    email = auth.read_session_token(request.cookies.get(auth.COOKIE_NAME))
    if not email:
        return html
    import html as _html

    e = _html.escape(email)
    for viejo, nuevo in _NAV_SIN_SESION.values():
        html = html.replace(viejo, nuevo, 1)
    html = html.replace('<span class="app-nav__user-email" id="nav-user-email"></span>',
                        f'<span class="app-nav__user-email" id="nav-user-email">{e}</span>', 1)
    html = html.replace('<strong id="nav-user-email-full"></strong>', f'<strong id="nav-user-email-full">{e}</strong>', 1)
    if auth.is_admin(email):
        html = html.replace(*_NAV_ADMIN, 1)
    return html


@app.get("/", include_in_schema=False)
def index(request: Request) -> Response:
    """Sirve la página de onboarding con los verticales inyectados.

    El front deriva LOG_EXAMPLES/EXAMPLE_DATA/etc. de `window.__VERTICALS__`.
    Lo inyectamos server-side (reemplazando `_VERTICALS_MARKER`) para que la
    data esté disponible SINCRÓNICAMENTE al parsear el script — sin reordenar
    el boot a un fetch async. `no-cache` fuerza revalidar siempre el index.html.
    """
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    payload = json.dumps(_front_payload(), ensure_ascii=False)
    html = html.replace(_VERTICALS_MARKER, payload, 1)
    html = _con_la_sesion(html, request)
    return Response(
        content=html,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/login", include_in_schema=False)
def login_page() -> Response:
    """Compat: el login ahora es un overlay dentro de la SPA (con la app blureada
    detrás). Redirigimos a `/`, que muestra ese overlay si no hay sesión."""
    return RedirectResponse(url="/", status_code=307)


@app.post("/auth/login", include_in_schema=False)
async def auth_login(request: Request) -> Response:
    """Body JSON ``{email, password}``. Valida contra allowlist + store de
    usuarios (alta en el primer login) y setea la cookie de sesión firmada."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    ip = request.client.host if request.client else None
    if not auth.AUTH_ENABLED:
        return JSONResponse({"ok": True, "auth": False})
    if not auth.check_login(email, password):
        audit.record("login_failed", email or "(vacío)", user=email or "-", ip=ip)
        return JSONResponse({"ok": False, "error": "Credenciales inválidas o email no autorizado."},
                            status_code=401)
    audit.record("login", email, user=email, ip=ip)
    resp = JSONResponse({"ok": True, "email": email})
    resp.set_cookie(auth.COOKIE_NAME, auth.make_session_token(email), max_age=auth.SESSION_TTL,
                    httponly=True, samesite="lax", secure=auth.secure_for_request(request), path="/")
    return resp


@app.post("/auth/logout", include_in_schema=False)
def auth_logout(request: Request) -> Response:
    email = auth.read_session_token(request.cookies.get(auth.COOKIE_NAME)) if auth.AUTH_ENABLED else None
    if email:
        audit.record("logout", email, user=email)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE_NAME, path="/")
    return resp


@app.get("/auth/me", include_in_schema=False)
def auth_me(request: Request) -> dict:
    """Quién está logueado (para la UI). Lee la cookie directo (el endpoint es
    público, no liga contexto). En modo single-user devuelve auth:false."""
    if not auth.AUTH_ENABLED:
        return {"auth": False}
    email = auth.read_session_token(request.cookies.get(auth.COOKIE_NAME))
    return {"auth": True, "logged_in": bool(email), "email": email, "is_admin": auth.is_admin(email)}


# ── Panel de admin (solo hosteado, emails en SA_ADMINS) ──────────────────────
def _require_admin() -> str:
    """Devuelve el email del admin actual o corta con 403. Usa el contexto que
    liga el middleware (los /api/* están protegidos)."""
    ctx = auth.current_user_var.get()
    email = ctx.email if ctx is not None else None
    if not auth.is_admin(email):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail={"stage": "admin", "message": "Requiere permisos de administrador."})
    return email


@app.get("/api/v1/admin/users", tags=["admin"], summary="Usuarios registrados (admin)")
def admin_list_users() -> dict:
    _require_admin()
    return {"users": auth.list_users(), "admins": sorted(auth._admins())}


@app.post("/api/v1/admin/users/reset", tags=["admin"], summary="Resetea la contraseña de un usuario (admin)")
def admin_reset_user(request: dict) -> dict:
    admin_email = _require_admin()
    target = str(request.get("email", "") or "").strip().lower()
    if not target:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "admin", "message": "Falta el email a resetear."})
    ok = auth.admin_reset_user(target)
    audit.record("admin_reset_user", f"{admin_email} → {target} ({'ok' if ok else 'no existía'})", user=admin_email)
    return {"ok": ok, "email": target}


@app.get("/api/v1/admin/audit", tags=["admin"], summary="Audit log (admin)")
def admin_audit(limit: int = 200) -> dict:
    _require_admin()
    return {"entries": audit.tail(max(1, min(1000, limit)))}


@app.get("/api/v1/admin/allowlist", tags=["admin"], summary="Allowlist de emails (admin)")
def admin_allowlist() -> dict:
    _require_admin()
    return auth.allowlist_info()


@app.post("/api/v1/admin/allowlist/add", tags=["admin"], summary="Agrega un email a la allowlist (admin)")
def admin_allowlist_add(request: dict) -> dict:
    admin_email = _require_admin()
    email = str(request.get("email", "") or "").strip().lower()
    ok = auth.add_allowed(email)
    if not ok:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "admin", "message": "Email inválido."})
    audit.record("allowlist_add", f"{admin_email} → {email}", user=admin_email)
    return auth.allowlist_info()


@app.post("/api/v1/admin/allowlist/remove", tags=["admin"], summary="Quita un email de la allowlist (admin)")
def admin_allowlist_remove(request: dict) -> dict:
    admin_email = _require_admin()
    email = str(request.get("email", "") or "").strip().lower()
    ok = auth.remove_allowed(email)
    audit.record("allowlist_remove", f"{admin_email} → {email} ({'ok' if ok else 'no estaba'})", user=admin_email)
    return auth.allowlist_info()


@app.get("/api/v1/admin/people", tags=["admin"], summary="Vista unificada de usuarios (admin)")
def admin_people() -> dict:
    """Un email = una fila, con sus tres dimensiones: si puede entrar (allowlist),
    si ya tiene cuenta y si administra. Reemplaza las tres listas separadas."""
    _require_admin()
    rows = auth.people()
    for r in rows:
        # Se marca acá y no en auth para no leer el tfstate de todos en cada request
        # innecesariamente: solo importa para los que se pueden borrar.
        r["active_env"] = auth.has_active_env(r["email"]) if r["registered"] else False
    return {"people": rows, "allowlist_open": all(p["allow_source"] == "open" for p in rows) if rows else True}


@app.post("/api/v1/admin/users/delete", tags=["admin"], summary="Borra una cuenta (admin)")
def admin_delete_user(request: dict) -> dict:
    """Borra la credencial, el acceso y el rol. **No** borra el workspace: ahí vive
    el estado de Terraform, lo único que puede destruir un entorno ya desplegado."""
    admin_email = _require_admin()
    email = str(request.get("email", "") or "").strip().lower()
    ok, reason = auth.delete_user(email, actor=admin_email)
    if not ok:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "admin", "message": reason})
    audit.record("user_delete", f"{admin_email} → {email}", user=admin_email)
    return {"status": "deleted", "email": email}


# ── Administradores ─────────────────────────────────────────────────────────
# Mismo patrón que la allowlist: `SA_ADMINS` (env) es la base no-removible y lo
# promovido desde el Panel de control se persiste en el volumen. Sin esto, una
# instancia donde el bootstrap le dio el admin a otra cuenta no se podía corregir
# sin editar el env y recrear el contenedor.
@app.get("/api/v1/admin/admins", tags=["admin"], summary="Administradores (admin)")
def admin_admins() -> dict:
    _require_admin()
    return auth.admins_info()


@app.post("/api/v1/admin/admins/add", tags=["admin"], summary="Promueve un usuario a admin")
def admin_admins_add(request: dict) -> dict:
    admin_email = _require_admin()
    email = str(request.get("email", "") or "").strip().lower()
    if not auth.add_admin(email):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "admin", "message": "Email inválido."})
    audit.record("admin_add", f"{admin_email} → {email}", user=admin_email)
    return auth.admins_info()


@app.post("/api/v1/admin/admins/remove", tags=["admin"], summary="Quita el rol de admin")
def admin_admins_remove(request: dict) -> dict:
    admin_email = _require_admin()
    email = str(request.get("email", "") or "").strip().lower()
    ok, reason = auth.remove_admin(email)
    if not ok:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "admin", "message": reason})
    audit.record("admin_remove", f"{admin_email} → {email}", user=admin_email)
    return auth.admins_info()


@app.get("/api/v1/verticals", tags=["verticals"], summary="Registro de verticales de demo")
def get_verticals() -> dict:
    """Payload declarativo de los verticales (grupos + specs de front). El mismo
    que se inyecta en `GET /`. El front lo re-consulta después de crear o borrar
    un caso para refrescar el grid sin recargar la página."""
    return _front_payload()


# ── Cotizador ───────────────────────────────────────────────────────────────
# La cotización de un cluster CSS OpenSearch para cualquier escenario de logs
# (una o varias fuentes, hardware automático o elegido, precios de lista o de
# otra región). El cálculo está en cotizador.py.
@app.post("/api/v1/cotizador", tags=["cotizador"], summary="Cotiza un cluster CSS OpenSearch")
def cotizar_cluster(request: dict) -> dict:
    """Body: `fuentes` (lista de `cotizador.FUENTE`), el resto de
    `cotizador.DEFAULTS` y, si se quiere, `precios`. Lo que falta toma su valor
    por defecto. Devuelve el cluster, el costo por mes, el primer año mes a mes,
    los avisos y los supuestos con su fuente."""
    import cotizador

    try:
        return cotizador.cotizar(request or {})
    except cotizador.DatoInvalido as exc:
        raise HTTPException(status_code=400, detail={"stage": "cotizador", "message": str(exc)}) from exc


@app.get("/api/v1/cotizador/valores", tags=["cotizador"], summary="Valores por defecto, flavors y precios del cotizador")
def valores_del_cotizador() -> dict:
    import cotizador

    return cotizador.valores()


# ── Casos de demo creados desde la plataforma ───────────────────────────────
# Alta desde el Builder: el SA sube su .log, GLM-5.2 arma el filter y detecta los
# campos, y acá el caso queda persistido como uno más del flujo de demo. Ver
# custom_cases.py. Son compartidos por instancia; borra el creador o un admin.
@app.get("/api/v1/cases", tags=["verticals"], summary="Casos de demo creados desde la plataforma")
def list_custom_cases() -> dict:
    """Metadata de los casos guardados (sin el dataset)."""
    ctx = auth.current_user_var.get()
    email = ctx.email if ctx is not None else None
    cases = []
    for c in custom_cases.list_cases():
        cases.append({
            "slug": c["slug"], "label": c.get("label", ""),
            "description": c.get("description", ""), "icon": c.get("icon", "box"),
            "group": c.get("group", ""), "created_by": c.get("created_by", ""),
            "created_at": c.get("created_at", 0), "lines": c.get("lines", 0),
            "can_delete": custom_cases.can_delete(c["slug"], email),
        })
    return {"cases": cases, "icons": custom_cases.ICONS,
            "groups": [{"id": g["id"], "label": g["label"]} for g in verticals.GROUPS]
                      + [{"id": custom_cases.GROUP["id"], "label": custom_cases.GROUP["label"]}]}


@app.post("/api/v1/cases", tags=["verticals"], summary="Crea un caso de demo nuevo")
def create_custom_case(request: dict) -> dict:
    """Body: ``{label, description?, icon?, group?, slug?, sample?, filter_code,
    fields, questions?, log_content}``.

    Persiste el caso + su dataset y, best-effort, sube el `.log` al bucket de
    demos del creador para que quede desplegable en el acto (los demás usuarios
    lo suben al suyo con "Preparar bucket", igual que un caso built-in)."""
    ctx = auth.current_user_var.get()
    email = ctx.email if ctx is not None else ""
    try:
        case = custom_cases.save_case(
            {
                "label": request.get("label", ""),
                "slug": request.get("slug", ""),
                "description": request.get("description", ""),
                "origen": request.get("origen", ""),
                "icon": request.get("icon", ""),
                "group": request.get("group", ""),
                "sample": request.get("sample", ""),
                "filter_code": request.get("filter_code", ""),
                "fields": request.get("fields") or [],
                "suggested_questions": request.get("questions") or [],
                "input_config": request.get("input_config") or {},
                # Del plan del cluster (paso 2) y, si se subieron varios
                # archivos juntos, de qué dataset es esta fuente.
                "seguridad": request.get("seguridad"),
                "excluir": request.get("excluir") or [],
                "retencion_dias": request.get("retencion_dias") or 0,
                "volumen": request.get("volumen") or {},
                "familia": request.get("familia", ""),
                "familia_label": request.get("familia_label", ""),
            },
            str(request.get("log_content", "") or ""),
            created_by=email,
            filename=str(request.get("log_filename", "") or ""),
        )
    except custom_cases.CaseError as exc:
        raise HTTPException(status_code=400,
                            detail={"stage": "case", "message": str(exc)}) from exc

    audit.record("case_create", f"{case['slug']} ({case.get('lines', 0)} líneas)", user=email or None)
    uploaded, upload_error = _upload_case_dataset(case["slug"])
    return {"case": case, "uploaded": uploaded, "upload_error": upload_error}


def _datos_para_exportar(slug: str) -> dict:
    """Lo que hace falta para exportar un dataset: sus campos y lo decidido en
    el paso 2, del caso guardado o de lo desplegado. Nunca el pipeline .conf
    entero: lleva las credenciales del bucket y del cluster."""
    guardado = custom_cases.get_case(slug) or verticals.get_vertical(slug) or {}
    entrada = _read_pipelines_registry(_active_terraform_dir()).get(slug) or {}
    fields = entrada.get("fields") or guardado.get("fields") or []
    if not fields:
        raise HTTPException(status_code=404, detail={"stage": "export",
                                                     "message": f"No hay un dataset '{slug}' con campos para exportar."})
    base = guardado.get("index_base") or slug
    return {
        "fields": fields,
        "label": guardado.get("label") or entrada.get("label") or slug,
        "index_name": entrada.get("index") or f"{base}-%{{+YYYY.MM}}",
        "seguridad_propuesta": guardado.get("seguridad"),
        # Lo desplegado manda, aunque no se haya apagado nada.
        "excluir": list(entrada["excluir"] if "excluir" in entrada else guardado.get("excluir") or []),
        "retencion_dias": entrada.get("retencion_dias") or guardado.get("retencion_dias") or 0,
        "filter_code": guardado.get("filter_code") or "",
    }


@app.get("/api/v1/cases/{slug}/export", tags=["verticals"],
         summary="La configuración del dataset como requests de Dev Tools, para llevársela")
def export_case(slug: str) -> Response:
    """Index template, asistente, pronósticos, anomalías, alerta, perfil,
    analista y Security Analytics del dataset, para pegar en Dev Tools de otro
    cluster. Sin secretos: la API key, las contraseñas y los IDs van como
    `<PLACEHOLDER>` (ver `exportar.py`)."""
    import exportar

    datos = _datos_para_exportar(slug)
    terraform_dir = _active_terraform_dir()
    desplegado = _read_pipelines_registry(terraform_dir).get(slug)
    if desplegado is not None:
        datos["decidido"] = _lo_que_aplica(slug, desplegado or {}, terraform_dir)
    texto = exportar.devtools(slug, **datos)
    return Response(content=texto, media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{slug}-devtools.txt"'})


@app.get("/api/v1/cases/{slug}/traspaso", tags=["verticals"],
         summary="El documento de traspaso del dataset (Markdown)")
def traspaso_del_caso(slug: str) -> Response:
    """Qué se configuró y por qué, cómo quedó en el cluster, cuánto cluster
    hace falta en producción y cómo se opera y se replica (ver traspaso.py)."""
    import ciclo_de_vida as cdv
    import dimensionamiento
    import plan_de_cluster
    import traspaso

    datos = _datos_para_exportar(slug)
    plan = plan_de_cluster.plan(slug, datos["fields"], datos["label"], seguridad=datos["seguridad_propuesta"],
                                retencion_dias=datos["retencion_dias"])
    tarjetas, url = None, ""
    terraform_dir = _active_terraform_dir()
    entrada = _read_pipelines_registry(terraform_dir).get(slug)
    if entrada:
        try:
            url = _build_dashboards_url(_cluster_with_public_access(terraform_dir))
            tarjetas = _plugins_de_la_vista(terraform_dir, {slug: entrada}, url).get(slug)
        except Exception as exc:  # noqa: BLE001 — sin el estado, el documento igual sale
            print(f"[traspaso] '{slug}': sin el estado del cluster ({exc!r})")
    caso = custom_cases.get_case(slug) or verticals.get_vertical(slug) or {}
    volumen = caso.get("volumen") or {}
    dim = None
    if volumen.get("eventos_por_dia"):
        dim = dimensionamiento.dimensionar(dimensionamiento.bytes_por_evento(caso.get("sample") or ""),
                                           volumen["eventos_por_dia"], cdv.retencion(datos["retencion_dias"]),
                                           volumen.get("alta_disponibilidad", True))
    md = traspaso.documento(slug, datos["label"], plan, excluir=datos["excluir"], tarjetas=tarjetas,
                            dimensionamiento=dim, dashboards_url=plugins_vista.base_de_dashboards(url))
    return Response(content=md, media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{slug}-traspaso.md"'})


@app.get("/api/v1/cases/{slug}/export/dashboards", tags=["verticals"],
         summary="Los dashboards del dataset, para importar en Saved objects")
def export_case_dashboards(slug: str) -> Response:
    return Response(content=_ndjson_de_dashboards(slug, _datos_para_exportar(slug)), media_type="application/x-ndjson",
                    headers={"Content-Disposition": f'attachment; filename="{slug}-dashboards.ndjson"'})


def _ndjson_de_dashboards(slug: str, datos: dict) -> str:
    """Los dashboards del dataset, como se importan al desplegar: con la tabla
    del perfil y las búsquedas de Discover."""
    import dashboards

    import capabilities as caps
    from index_template import index_pattern_from_name

    ndjson = dashboards.build_ndjson_from_fields(slug, datos["index_name"], datos["fields"], datos["label"])
    entrada = {"fields": datos["fields"], "excluir": datos["excluir"]}
    ndjson = dashboards.con_panel_de_perfil(ndjson, slug, _perfil_de(slug, entrada))
    spec = caps.build_spec_from_fields(slug, index_pattern_from_name(datos["index_name"]), datos["fields"], datos["label"])
    return dashboards.con_busquedas_guardadas(ndjson, slug, spec, datos["fields"], datos["label"])


# ── El runbook: para que el cliente lo despliegue, sin la plataforma ─────────
# El despliegue productivo no lo hace el cliente con esta herramienta: se lleva
# los pasos y los archivos (ver runbook.py). Sale de lo que ya está guardado
# del caso (campos, filter, fuente): no hace falta desplegarlo antes.
def _entrada_del_runbook(input_config: "dict | None") -> str:
    """El `input {}` del runbook: de dónde lee Logstash, sin nada de la cuenta
    del SA. Con un archivo (OBS) el origen es del cliente: bucket, prefijo,
    región y credenciales van como <MARCADOR>. De una fuente en vivo quedan
    los valores que no son secretos (servidores, tópicos, puerto) y los
    secretos van como <MARCADOR>."""
    raw = dict(input_config or {})
    ui = raw.get("plugin_type") or "obs"
    model_cls, gen_fn = _INPUT_DISPATCH.get(_canonical_input(ui), _INPUT_DISPATCH["s3"])
    sub = raw.get(ui) if isinstance(raw.get(ui), dict) else {}
    sub = {k: v for k, v in (sub or {}).items() if k in model_cls.model_fields}
    for k in custom_cases._SECRET_FIELDS:
        if k in model_cls.model_fields:
            sub[k] = f"<{k.upper()}>"
    if model_cls is S3InputConfig:
        sub.update({"bucket": "<BUCKET>", "prefix": "<PREFIJO>/", "region": "<REGION>",
                    "endpoint": "https://obs.<REGION>.myhuaweicloud.com", "backup_to_bucket": ""})
    obligatorios = {KafkaInputConfig: ("bootstrap_servers",),
                    JdbcInputConfig: ("jdbc_connection_string", "jdbc_user", "jdbc_driver_library",
                                      "jdbc_driver_class", "statement")}.get(model_cls, ())
    for k in obligatorios:
        if not sub.get(k):
            sub[k] = f"<{k.upper()}>"
    try:
        cfg = model_cls(**sub)
    except ValueError:
        cfg = model_cls()
    return f"input {{\n{gen_fn(cfg)}\n}}"


def _conf_del_runbook(input_config: "dict | None", filter_code: str, index_name: str) -> str:
    """El pipeline de Logstash del runbook: el origen y tu cluster con
    <MARCADORES>, y el filter que salió del análisis de la muestra."""
    salida = gen_output_elasticsearch(ElasticsearchOutputConfig(
        hosts=["<ENDPOINT_DEL_CLUSTER>:9200"], index=index_name, user="<USUARIO>", password="<CONTRASEÑA>", ssl=True))
    return "\n\n".join([
        "# Pipeline de Logstash del dataset: en la consola de CSS → Logstash → Configuration file.\n"
        "# Completá lo que va entre <>: de dónde lee (input) y tu cluster (output).",
        _entrada_del_runbook(input_config),
        (filter_code or "").strip() or "filter {\n}",
        f"output {{\n{salida}\n}}",
    ]) + "\n"


@app.get("/api/v1/runbook", tags=["verticals"],
         summary="El runbook de uno o más datasets: los pasos y los archivos para desplegarlo sin la plataforma")
def runbook_de_casos(slugs: str, nombre: str = "") -> Response:
    """Un ZIP con `LEEME.md` (los pasos, en orden) y, por dataset, el index
    template y los plugins (Dev Tools), el pipeline de Logstash y los
    dashboards. Sin secretos: lo que el cliente completa va entre <>."""
    import ciclo_de_vida as cdv
    import dimensionamiento
    import exportar
    import plan_de_cluster
    import runbook
    from index_template import index_pattern_from_name

    lista = [s for s in dict.fromkeys(x.strip() for x in slugs.split(",")) if s]
    if not lista:
        raise HTTPException(status_code=400, detail={"stage": "runbook", "message": "Falta el dataset."})
    terraform_dir = _active_terraform_dir()
    registro = _read_pipelines_registry(terraform_dir)
    datasets, muestras, volumen, retencion = [], [], {}, 0
    for slug in lista:
        datos = _datos_para_exportar(slug)
        caso = custom_cases.get_case(slug) or verticals.get_vertical(slug) or {}
        sin_logstash = {**datos, "filter_code": ""}   # va en su propio archivo
        if slug in registro:
            sin_logstash["decidido"] = _lo_que_aplica(slug, registro[slug] or {}, terraform_dir)
        template, plugins = exportar.partes(slug, **sin_logstash)
        datasets.append({
            "slug": slug, "label": datos["label"], "excluir": datos["excluir"],
            "plan": plan_de_cluster.plan(slug, datos["fields"], datos["label"], seguridad=datos["seguridad_propuesta"],
                                         retencion_dias=datos["retencion_dias"]),
            "index_pattern": index_pattern_from_name(datos["index_name"]),
            "template": template, "plugins": plugins,
            "logstash": _conf_del_runbook(caso.get("input_config"), datos["filter_code"], datos["index_name"]),
            "dashboards": _ndjson_de_dashboards(slug, datos),
        })
        muestras.append(caso.get("sample") or "")
        volumen = volumen or caso.get("volumen") or {}
        retencion = retencion or datos["retencion_dias"]
    dim = None
    if volumen.get("eventos_por_dia"):
        dim = dimensionamiento.dimensionar(dimensionamiento.bytes_por_evento("\n".join(muestras)), volumen["eventos_por_dia"],
                                           cdv.retencion(retencion), volumen.get("alta_disponibilidad", True))
    nombre = nombre.strip() or (datasets[0]["label"] if len(datasets) == 1 else "datasets")
    archivo = f"runbook-{custom_cases.slugify(nombre) or lista[0]}.zip"
    return Response(content=runbook.paquete(nombre, datasets, dimensionamiento=dim), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{archivo}"'})


@app.delete("/api/v1/cases/{slug}", tags=["verticals"], summary="Borra un caso de demo creado")
def delete_custom_case(slug: str) -> dict:
    ctx = auth.current_user_var.get()
    email = ctx.email if ctx is not None else None
    if custom_cases.get_case(slug) is None:
        raise HTTPException(status_code=404,
                            detail={"stage": "case", "message": f"No existe el caso '{slug}'."})
    if not custom_cases.can_delete(slug, email):
        raise HTTPException(
            status_code=403,
            detail={"stage": "case",
                    "message": "Solo quien creó el caso (o un admin) puede borrarlo."})
    custom_cases.delete_case(slug)
    audit.record("case_delete", slug, user=email or None)
    return {"status": "deleted", "slug": slug}


@app.post("/api/v1/cases/{slug}/dataset", tags=["verticals"],
          summary="Reemplaza el dataset de un caso por otro con la misma estructura")
def replace_case_dataset(slug: str, request: dict) -> dict:
    """Body: ``{log_content, forzar?}``. Cambia SOLO el archivo del caso: la
    definición (campos, roles, nombres, plugins) y los dashboards guardados
    quedan como están, y con la misma estructura todo eso se adapta solo a los
    datos nuevos. Si la estructura no coincide, 400 con qué difiere; si el
    formato no se puede verificar (un log que parsea el grok del caso), 409 y
    hay que confirmar con ``forzar``. Lo sube al bucket de quien lo reemplaza;
    a los demás se lo avisa Configuración y se los sube el deploy."""
    ctx = auth.current_user_var.get()
    email = ctx.email if ctx is not None else None
    case = custom_cases.get_case(slug)
    if case is None:
        raise HTTPException(status_code=404,
                            detail={"stage": "case", "message": f"No existe el caso '{slug}'."})
    if not custom_cases.can_delete(slug, email):
        raise HTTPException(status_code=403, detail={
            "stage": "case", "message": "Solo quien creó el caso (o un admin) puede reemplazarle el dataset."})
    nuevo = str(request.get("log_content", "") or "")
    src = custom_cases.dataset_path(slug)
    actual = src.read_text(encoding="utf-8", errors="replace") if src is not None else ""
    comp = custom_cases.comparar_estructura(actual, nuevo)
    if not comp["verificable"] and not request.get("forzar"):
        raise HTTPException(status_code=409, detail={
            "stage": "dataset_sin_verificar", "comparacion": comp,
            "message": "No se puede verificar automáticamente que el archivo nuevo tenga la misma estructura "
                       "(el formato de este caso lo lee el filtro de Logstash, no el perfilador). "
                       "Si estás seguro de que tiene los mismos campos, confirmá para reemplazarlo igual."})
    if comp["verificable"] and not comp["compatible"]:
        raise HTTPException(status_code=400, detail={
            "stage": "dataset_incompatible", "comparacion": comp,
            "message": custom_cases.explicar_diferencias(comp)})
    try:
        case = custom_cases.replace_dataset(slug, nuevo, replaced_by=email or "")
    except custom_cases.CaseError as exc:
        raise HTTPException(status_code=400, detail={"stage": "case", "message": str(exc)}) from exc
    antes = case["dataset_reemplazado"]["lineas_antes"]
    audit.record("case_dataset", f"{slug}: {antes} → {case['lines']} líneas", user=email or None)
    uploaded, upload_error = _upload_case_dataset(slug)
    return {"case": case, "comparacion": comp, "lineas_antes": antes,
            "uploaded": uploaded, "upload_error": upload_error}


def _upload_case_dataset(slug: str) -> tuple[bool, str]:
    """Sube el dataset del caso a `<slug>-logs/` en el bucket de demos del
    usuario actual. Best-effort: si faltan creds o falla OBS devuelve el motivo y
    el caso queda igual (el guard del deploy pide "Preparar bucket")."""
    from obs_client import OBSClient, OBSConfigError, OBSUploadError
    import maas_integrator as _mi

    src = custom_cases.dataset_path(slug)
    if src is None:
        return False, "el caso no tiene dataset"
    creds = _mi.get_obs_creds() or {}
    ak, sk = creds.get("ak", ""), creds.get("sk", "")
    bucket = get_huawei_settings().get("demo_bucket", "")
    if not (ak and sk and bucket):
        return False, "faltan AK/SK o el bucket de demos en ⚙ Configuración"
    region = get_region()
    client = None
    try:
        client = OBSClient(access_key_id=ak, secret_access_key=sk,
                           endpoint=_default_obs_endpoint(), bucket=bucket)
        client.ensure_bucket(region=region)
        client.put_file(f"{slug}-logs/{src.name}", str(src))   # con su nombre original
        return True, ""
    except (OBSConfigError, OBSUploadError) as exc:
        return False, str(exc)
    finally:
        if client is not None:
            client.close()


@app.get("/health", tags=["infra"])
def health_check() -> dict:
    """Liveness probe para balanceadores / Kubernetes en Huawei Cloud."""
    return {"status": "ok"}


def _error_de_maas(exc: Exception) -> HTTPException:
    """Traduce un fallo del LLM a algo que el usuario pueda accionar.

    Antes esto miraba si el mensaje contenía `MAAS_API_KEY` y, si no, lo mandaba
    tal cual con un 502. Resultado: un 401 de ModelArts llegaba a la pantalla como
    un volcado de JSON (`{'error': {'code': 'ModelArts.81003', ...}}`) que no le
    decía a nadie que el problema era la API key ni dónde arreglarlo.
    """
    mensaje = str(exc)
    es_auth = any(m in mensaje for m in ("401", "Unauthorized", "81003",
                                         "Invalid authorization"))
    if es_auth:
        return HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=("MaaS rechazó la API key. Andá a ⚙ Configuración, volvé a pegar "
                    "la MaaS API key y usá el botón Probar para confirmarla."))
    # 500 = problema de configuración de ESTA instancia, no de MaaS. Los dos
    # marcadores: el texto que levanta `_build_client` y el nombre de la env var,
    # por si el mensaje viene de otro llamador.
    if "No hay API Key de MaaS" in mensaje or "MAAS_API_KEY" in mensaje:
        return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                             detail=mensaje)
    return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=mensaje)


def _llm_filter(raw_log: str, namespace: str = "data", ecs_overlay: bool = False,
                feedback: str = "", previous_filter: str = "",
                input_type: str = "") -> dict:
    """Llama al generador y mapea sus errores a HTTPException.

    Devuelve ``{"filter_code": str, "fields": list[dict]}`` en modo namespaced
    (ECS opcional vía ``ecs_overlay``). Con ``feedback``, el LLM corrige el
    ``previous_filter`` en vez de generar de cero.
    """
    try:
        return generate_logstash_filter(
            raw_log, namespace=namespace, ecs_overlay=ecs_overlay,
            feedback=feedback, previous_filter=previous_filter,
            input_type=input_type,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except RuntimeError as exc:
        raise _error_de_maas(exc) from exc


@app.post(
    "/api/v1/onboarding/generate-filter",
    response_model=GenerateFilterResponse,
    tags=["onboarding"],
    summary="Genera filter Logstash + tabla de campos (LLM glm-5.2)",
)
def generate_filter_endpoint(request: GenerateFilterRequest) -> GenerateFilterResponse:
    """Invoca al LLM para parsear el log y devolver tanto el filter como la
    tabla de mapeo de campos a ECS.

    El frontend usa esto al pasar de step 1 (Raw log) a step 2 (Mapping):
    el cliente ve los campos en su idioma y los confirma sin tocar Logstash.
    El `filter_code` queda guardado en el state del wizard para componerlo
    después con `/generate-pipeline`.

    Cada field que devuelve el LLM se enriquece acá con tres atributos
    derivados de la spec ECS 8.11 (``docs/fields.csv``):
      - ``is_ecs``: ``True`` si el path está en la spec oficial.
      - ``ecs_type_official``: tipo declarado por ECS (puede no coincidir
        con el que dijo el LLM — en ese caso el frontend puede marcarlo).
      - ``normalized_path``: el path en forma dot (``transaction.id``)
        canónica, para que el frontend muestre consistente.

    Códigos de error:
    - **400**: el LLM rechazó la entrada (ValueError).
    - **500**: error de configuración (p. ej. MAAS_API_KEY ausente).
    - **502**: la llamada al LLM falló o devolvió JSON inválido.
    """
    # Una tabla (CSV, TSV, JSONL, clave=valor) la arma el perfilador, mirando las
    # filas reales: separador, tipos, formato de fecha y locale de los números
    # salen de los datos y no de la imaginación de un modelo que veía solo el
    # header. Lo demás —logs con envoltorio, texto libre— sigue yendo al LLM. Los
    # formatos conocidos (CEF, syslog, Apache, log4j) el perfilador no los toma
    # como tabla y mantienen sus generadores curados, y una muestra sin filas de
    # datos (solo el header) también va al LLM: sin valores no hay nada que
    # perfilar.
    lineas = request.raw_log.splitlines()
    # Sin namespace pedido, los campos van a la raíz como en los casos de
    # ejemplo. Los generadores igual arman todo bajo `data` —ahí está todo lo
    # probado contra la gramática— y al final `raiz.promover` lo vacía en la
    # raíz y reescribe los paths.
    a_la_raiz = not (request.namespace or "").strip()
    ns = (request.namespace or "").strip() or raiz.AREA
    perfil = None
    if (request.input_type or "").strip().lower() != "jdbc" and not request.feedback:
        perfil = perfilador.perfilar(lineas)
    candidatas: list[str] = []
    filas_de = ""      # qué es cada fila ("las facturas"), para las preguntas
    if perfil is not None and perfil.estructurado and perfil.filas > 0:
        # La semántica va ANTES de armar el .conf: en un CSV sin header puede
        # renombrar `columna_7`, y el filter tiene que salir con ese nombre.
        sem = semantica.enriquecer(perfil)
        if sem.nota:
            print(f"[semantica] sin LLM, quedan las heurísticas: {sem.nota}")
        candidatas, filas_de = sem.preguntas, sem.filas
        result = {"filter_code": perfilador.armar_filter(perfil, ns),
                  "fields": perfilador.campos(perfil, ns)}
        prueba = perfilador.verificar(perfil)
        problemas = list(prueba.problemas)
        if perfil.multilinea and not perfil.inicio_registro:
            # Sin un inicio fiable no hay codec multiline posible, y Logstash
            # partiría cada registro de varias líneas en varios documentos.
            problemas.insert(0, "hay registros de varias líneas y no encontré con qué empieza "
                                "cada uno: Logstash los va a partir en varios documentos")
        verificacion = Verificacion(fuente="perfilador", formato=perfil.formato,
                                    filas=prueba.total, filas_ok=prueba.ok, problemas=problemas,
                                    semantica=sem.fuente, multilinea=perfil.multilinea)
    else:
        result = _llm_filter(
            request.raw_log,
            namespace=ns,
            ecs_overlay=request.ecs_overlay,
            feedback=request.feedback,
            # El bloque que vacía `data` en la raíz lo agregamos nosotros: el
            # LLM corrige el filter sin él, y se vuelve a poner al final.
            previous_filter=raiz.sacar(request.previous_filter),
            input_type=request.input_type,
        )
        # Quién lo armó: un parser fijo (JSON, clave=valor), el generador de un
        # formato conocido (syslog, CEF, Apache, log4j) o el LLM.
        verificacion = Verificacion(fuente=result.get("generador") or "llm")
    # En modo namespaced los campos NO son ECS (is_ecs=False, field_path bajo el
    # namespace). Solo enriquecemos con classify_field los campos que vienen
    # de un detector del catálogo (Apache/Syslog/CEF) — esos sí traen ecs_path
    # ECS y `is_ecs=True` desde el generador.
    enriched_fields = []
    for f in result.get("fields", []):
        if f.get("is_ecs"):
            info = classify_field(f.get("ecs_path", ""))
            # ECS ya sabe que `source.geo.location` y sus siete hermanos son
            # `geo_point`; ese dato se venía tirando y el campo terminaba como
            # keyword, o sea sin mapa posible.
            tipo = f.get("type")
            if info["ecs_type"] == "geo_point":
                tipo = "geo_point"
            enriched_fields.append({
                **f,
                "type": tipo,
                "is_ecs": info["is_ecs"],
                "ecs_type_official": info["ecs_type"],
                "normalized_path": info["normalized"],
            })
        else:
            enriched_fields.append(f)

    # Coordenadas: si el log trae latitud y longitud, se arma acá el campo
    # `geo_point` que las junta. Va en el endpoint y no adentro del generador
    # porque por acá pasan TODOS los caminos —el LLM y los tres detectores
    # determinísticos, que retornan antes de cualquier post-proceso—, y porque
    # el campo tiene que existir ya en el paso 2 para viajar en el body del
    # deploy hasta el index template y el dashboard.
    filter_code, enriched_fields, nota = geo_fields.aplicar(
        result["filter_code"], enriched_fields, ns)
    if nota:
        print(f"[geo] {nota}")

    # Último, para que también se lleve el `geo_point` que acaba de armarse. Si
    # el filter no parsea, se queda bajo `data`: filter y campos siguen diciendo
    # lo mismo, y el chequeo de compilación del deploy es el que avisa.
    if a_la_raiz:
        try:
            filter_code, enriched_fields = raiz.promover(filter_code, enriched_fields)
        except ValueError as exc:
            print(f"[raiz] los campos quedan bajo `{raiz.AREA}.`: {exc}")

    # La fecha del evento que el .conf lleva a `@timestamp` (un `date` del
    # catálogo o del LLM) sin un campo que la declare: se declara `@timestamp`.
    # Sin esto el plan creía que no había fecha y no ofrecía pronósticos.
    if (not any(f.get("role") == "timestamp" for f in enriched_fields)
            and re.search(r"date\s*\{[^}]*target\s*=>\s*\"@timestamp\"", filter_code)):
        enriched_fields.append({"raw_name": "@timestamp", "field_path": "@timestamp", "ecs_path": "@timestamp",
                                "normalized_path": "@timestamp", "type": "date", "role": "timestamp",
                                "business_label": "Fecha del evento", "is_ecs": True, "ecs_type_official": "date"})

    # Si es un log de seguridad, sus reglas para Security Analytics (validadas
    # contra los campos y la muestra). Va al final: con los paths definitivos.
    import seguridad_derivada
    propuesta = seguridad_derivada.proponer(enriched_fields, lineas) if not request.feedback else None

    return GenerateFilterResponse(
        filter_code=filter_code,
        fields=enriched_fields,
        verificacion=verificacion,
        questions=preguntas.armar(enriched_fields, candidatas, filas_de),
        inicio_registro=(perfil.inicio_registro if perfil is not None else ""),
        seguridad=propuesta,
    )


@app.post(
    "/api/v1/onboarding/index-template",
    response_model=IndexTemplateResponse,
    tags=["onboarding"],
    summary="Genera el index template de OpenSearch (tipos) + snippet Dev Tools",
)
def index_template_endpoint(request: IndexTemplateRequest) -> IndexTemplateResponse:
    """Construye el index template a partir de los campos del step 2.

    El mapeo de TIPOS vive acá (template), no en Logstash: keyword-by-default
    vía dynamic template + propiedades explícitas para medidas/ip/date. El
    operador aplica el `put_snippet` en Kibana Dev Tools sobre el cluster
    vacío, ANTES de iniciar la ingesta (ver deploy en dos fases).

    Precedencia (misma que `_apply_index_templates`, para que el PREVIEW del
    paso 2 sea fiel a lo que realmente se aplica): si el `slug` (o el derivado
    del índice) tiene un template curado en ``templates/<slug>.json``, se
    previsualiza ese **verbatim**; si no, el auto-generado desde los campos.
    Esto además hace que un tipo curado (ej. fintech-transactions) se vea
    idéntico cargándolo solo o junto a otros — antes divergía porque el
    auto-generado dependía de los `fields` que llegaban (crudos vs. enriquecidos
    por el paso de mapping del wizard).
    """
    template_name = request.project_name or "log-analytics"
    slug = (request.slug or "").strip() or _slug_from_index(request.opensearch_index)
    bundled = _bundled_index_template(slug)
    if bundled is not None:
        template = bundled
        patterns = bundled.get("index_patterns") or [index_pattern_from_name(request.opensearch_index)]
        index_pattern = patterns[0]
    else:
        template = build_index_template(
            request.fields, request.namespace, request.opensearch_index
        )
        index_pattern = index_pattern_from_name(request.opensearch_index)
    return IndexTemplateResponse(
        template_name=template_name,
        index_pattern=index_pattern,
        template=template,
        put_snippet=put_snippet(template_name, template),
    )


@app.post(
    "/api/v1/onboarding/generate-pipeline",
    response_model=PipelineResponse,
    tags=["onboarding"],
    summary="Arma el pipeline .conf con input + filter + output",
)
def generate_pipeline(request: OnboardingRequest) -> PipelineResponse:
    """Compone el pipeline `.conf` final.

    - Si viene `filter_code`, lo usa directo (no llama al LLM).
    - Si no, llama al LLM con `raw_log` (compat con clientes viejos).
    """
    if request.filter_code:
        filter_code = request.filter_code
    elif request.raw_log:
        # _llm_filter ahora devuelve {filter_code, fields}; acá sólo usamos
        # el filter_code porque el endpoint de assemble no expone fields.
        filter_code = _llm_filter(request.raw_log)["filter_code"]
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Falta `filter_code` o `raw_log`.",
        )

    # Defensa en profundidad: el filter_code puede venir de tres orígenes
    # distintos — LLM (ya saneado), cached example hardcodeado en el
    # frontend, o textarea editado por el operador. Solo el primero pasa
    # por el strip de `generate_logstash_filter`. Aplicamos el strip acá
    # como catch-all para garantizar que el .conf final nunca tiene
    # comentarios sin importar el origen. Idempotente: ya saneado pasa OK.
    filter_code = strip_logstash_comments(filter_code)

    pipeline_code = None
    if request.input_config or request.output_config:
        parts: list[str] = []
        input_block = generate_input_block(request.input_config)
        if input_block:
            parts.append(input_block)
        parts.append(filter_code)
        output_block = generate_output_block(request.output_config)
        if output_block:
            parts.append(output_block)
        # `generate_input_block` acaba de inyectar las credenciales de la cuenta y
        # este `.conf` va al navegador (preview del paso 4 y modal "ver
        # configuration file"): el AK/SK de OBS se enmascaran antes de salir. El
        # front lo reenvía tal cual como `pipeline_conf` del deploy y ahí
        # `_fill_obs_creds` los repone. Solo esos dos: esta pipeline todavía no se
        # desplegó, así que no hay un `.conf` guardado contra el cual restaurar el
        # resto (una password de Kafka enmascarada acá se perdería).
        pipeline_code = mask_obs_creds("\n\n".join(parts))

        # Único punto por el que pasan TODOS los caminos que arman un .conf (el
        # LLM, los generadores determinísticos, el catálogo de formatos y el
        # ejemplo cacheado en el navegador), así que acá se normaliza y se
        # chequea: lo que salga roto de acá llega intacto a Terraform, que lo
        # acepta, y la pipeline no arranca sin que nada lo diga.
        pipeline_code, notas = conf_lint.normalizar(pipeline_code)
        for nota in notas:
            print(f"[generate-pipeline] {nota}")
        errores = [str(p) for p in conf_lint.lint(pipeline_code) if p.nivel == conf_lint.ERROR]
        if errores:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"stage": "pipeline_conf",
                        "message": "El configuration file no es válido para Logstash: "
                                   + "; ".join(errores)})

    return PipelineResponse(
        status="success",
        filter_code=filter_code,
        pipeline_code=pipeline_code,
    )


# NOTE: el endpoint POST /api/v1/demo/deploy (con synthetic_logs +
# opensearch_client) fue removido. La vía actual del wizard es
# POST /api/v1/terraform/deploy (más abajo), que sube el log REAL del paso 1
# a OBS y deja que Logstash/CSS lo procesen end-to-end con terraform apply.


# NOTE: El copiloto (RAG de docs DeepSeek-3.2) fue removido de la plataforma: el chatbot
# ahora vive 100% en OpenSearch (agente conversacional provisionado por capabilities,
# se consulta desde Dev Tools). Se quitaron los endpoints /api/v1/chatbot/* y sus
# modelos. `chatbot.py`/`document_loader.py` quedan en el repo por si se reexpone.


@app.post(
    "/api/v1/obs/read-sample",
    tags=["onboarding"],
    summary="Lee una muestra del primer objeto bajo un prefijo OBS",
)
def obs_read_sample(request: dict) -> dict:
    """Primera línea no vacía del primer objeto real bajo bucket + prefijo.

    Es la vía "Llegan en vivo → Bucket OBS" del paso 1: el SA mira una muestra
    de los datos del cliente para que el paso 2 detecte los campos, y despliega
    UNA vez. No descarga el dataset ni lo guarda como caso —eso queda vedado a
    propósito para datos de un tercero (ver `custom_cases.save_case`)—.

    Body: ``{access_key?, secret_key?, endpoint?, region?, bucket, prefix?}``.
    Las credenciales vacías se completan con las de la cuenta: el SK nunca baja
    al navegador. Returns: ``{sample_line, total_objects, object_key}``.
    """
    from obs_client import OBSClient, OBSConfigError, OBSUploadError
    import maas_integrator as _mi

    ak, sk = _mi.resolve_obs_creds(str(request.get("access_key", "") or ""),
                                   str(request.get("secret_key", "") or ""))
    endpoint = str(request.get("endpoint", "") or "") or _default_obs_endpoint()
    bucket = str(request.get("bucket", "") or "").strip()
    prefix = str(request.get("prefix", "") or "").strip()

    if not ak or not sk:
        raise HTTPException(status_code=400,
                            detail="Faltan credenciales OBS: cargalas en ⚙ Configuración.")
    if not bucket:
        raise HTTPException(status_code=400, detail="Falta el nombre del bucket.")

    try:
        client = OBSClient(access_key_id=ak, secret_access_key=sk,
                           endpoint=endpoint, bucket=bucket)
    except OBSConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    try:
        sample_line, total_objects, object_key = client.read_sample(prefix)
    except OBSUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        client.close()
    lineas = sample_line.split("\n")
    # `sample_line` se muestra (tres líneas alcanzan para mirar); `sample_lines`
    # se analiza: el perfilador necesita filas para decidir tipos y formatos.
    return {"sample_line": "\n".join(lineas[:3]), "sample_lines": lineas,
            "total_objects": total_objects, "object_key": object_key}


@app.get(
    "/api/v1/settings/maas",
    tags=["settings"],
    summary="Estado de la API key de MaaS (configurada en la plataforma o del env)",
)
def get_maas_settings() -> dict:
    """Nunca devuelve la key entera — solo si está configurada, de dónde sale
    ('settings' = ⚙ Configuración, 'env' = MAAS_API_KEY) y los últimos 4 chars.
    `models` = qué modelo usa cada consumo real de LLM (para la vista
    Configuración). El copiloto quedó fuera: sus endpoints se removieron."""
    import capabilities as caps
    import maas_integrator as _mi

    key = _mi.get_maas_api_key()
    return {
        "configured": bool(key),
        "source": _mi.maas_key_source(),
        "masked": f"••••{key[-4:]}" if key else "",
        # Motivo por el que la key GUARDADA no sirve (o ''). Sin esto, una key
        # corrupta se veía igual que una sana: el campo mostraba puntitos en los
        # dos casos y el único síntoma era un 401 al analizar un log.
        "problem": _mi.maas_key_problem(),
        # Modelo que usa cada consumo (se eligen en /settings/maas/modelos).
        "models": {
            # Paso 2 del wizard: análisis del log + generación del filter. El
            # EFECTIVO: si la key no tiene habilitado el configurado (403 del
            # MaaS), se generó con el de fallback y decir otra cosa sería mentir.
            "pipeline": _mi.modelo_efectivo(),
            # Chatbot de OpenSearch (capabilities): razonador + generador PPL.
            "chatbot_llm": caps.maas_llm_model(),
            "chatbot_ppl": caps.maas_ppl_model(),
        },
    }


@app.post(
    "/api/v1/settings/maas",
    tags=["settings"],
    summary="Configura la API key de MaaS que usan TODOS los consumos de modelos",
)
def set_maas_settings(request: dict) -> dict:
    """Body: ``{api_key}``. Vacía → se borra la configurada y se vuelve a la del
    env (si hay). La usan: el análisis del log y los connectors del chatbot de
    OpenSearch (queda embebida en el cluster al provisionar)."""
    from maas_integrator import (InvalidApiKey, get_maas_api_key, maas_key_source,
                                 set_maas_api_key)

    try:
        set_maas_api_key(str(request.get("api_key", "") or ""))
    except InvalidApiKey as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "settings_maas", "message": str(exc)}) from exc
    key = get_maas_api_key()
    audit.record("settings_maas", "MaaS API key actualizada" if key else "MaaS API key borrada")
    return {"configured": bool(key), "source": maas_key_source()}


def _usos_de_modelo(disponibles: list[dict]) -> dict:
    """Por uso: el que va, el elegido ('' = no eligió), el default y el aviso."""
    import maas_integrator as _mi
    import modelos

    actuales = {"chat": _mi.get_chat_model("llm"), "pipeline": _mi.get_pipeline_model()}
    defaults = {"chat": modelos.DEEPSEEK, "pipeline": _mi.DEFAULT_MODEL}
    return {uso: {"actual": actuales[uso], "elegido": _mi.modelo_elegido(uso), "por_defecto": defaults[uso],
                  "aviso": _mi.aviso_de_modelo(actuales[uso], disponibles) if disponibles else ""}
            for uso in _mi.USOS_DE_MODELO}


@app.get("/api/v1/settings/maas/modelos", tags=["settings"],
         summary="Los modelos que ofrece MaaS a la key y el que usa cada parte de la plataforma")
def get_modelos_de_maas() -> dict:
    """`{disponibles: [{id, estado, baja, version}], usos: {chat, pipeline}, error}`.
    La lista sale de la API de MaaS (`GET /models`): así se elige uno que existe
    y se ve antes la fecha de baja del que está en uso."""
    import maas_integrator as _mi

    try:
        disponibles, error = _mi.modelos_de_maas(), ""
    except Exception as exc:  # noqa: BLE001 — sin lista igual se muestra lo que está en uso
        disponibles, error = [], f"No se pudo pedir la lista a MaaS: {str(exc)[:200]}"
    return {"disponibles": disponibles, "usos": _usos_de_modelo(disponibles), "error": error}


@app.post("/api/v1/settings/maas/modelos", tags=["settings"],
          summary="Prueba un modelo de MaaS y, si anda, lo deja para el chat o para el filtro")
def set_modelo_de_maas(request: dict) -> dict:
    """Body: ``{uso: "chat" | "pipeline", modelo}``. Vacío → vuelve al default
    (o a la variable de entorno). Antes de guardar lo prueba como lo va a llamar
    la plataforma; si no anda, no se guarda. Los entornos ya desplegados lo toman
    con "Volver a activar los plugins" (sus conectores tienen grabado el anterior)."""
    import maas_integrator as _mi

    uso = str(request.get("uso", "") or "")
    modelo = str(request.get("modelo", "") or "").strip()
    if uso not in _mi.USOS_DE_MODELO:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "settings_modelo", "message": f"Uso desconocido: «{uso}»."})
    prueba = {"ok": True, "detail": "Vuelve al modelo por defecto."}
    if modelo:
        prueba = _mi.probar_modelo(uso, modelo)
        if not prueba["ok"]:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail={"stage": "settings_modelo", "message": prueba["detail"]})
    _mi.set_modelo_elegido(uso, modelo)
    audit.record("settings_maas_modelo", f"{uso}: {modelo or 'por defecto'}")
    return {"ok": True, "detail": prueba["detail"], "usos": _usos_de_modelo([])}


@app.post(
    "/api/v1/settings/maas/test",
    tags=["settings"],
    summary="Prueba la API key de MaaS contra el modelo real",
)
def test_maas_settings() -> dict:
    """Devuelve ``{ok, detail}``. Nunca 4xx/5xx: el resultado de la prueba ES el
    contenido, no el status — así el front lo pinta igual en los dos casos sin
    tratar un fallo esperado como un error de la app."""
    import maas_integrator as _mi

    return _mi.probar_api_key()


@app.get("/api/v1/settings/nvidia", tags=["settings"],
         summary="Estado de la API key de NVIDIA (vectores de la búsqueda por significado)")
def get_nvidia_settings() -> dict:
    """Nunca devuelve la key: si está, de dónde sale y los últimos 4."""
    import maas_integrator as _mi

    key = _mi.get_nvidia_api_key()
    return {"configured": bool(key), "source": _mi.nvidia_key_source(), "masked": f"••••{key[-4:]}" if key else "",
            "modelo": busqueda.PROVEEDOR["modelo"]}


@app.post("/api/v1/settings/nvidia", tags=["settings"],
          summary="Configura la API key de NVIDIA (vacía la borra)")
def set_nvidia_settings(request: dict) -> dict:
    import maas_integrator as _mi

    try:
        _mi.set_nvidia_api_key(str(request.get("api_key", "") or ""))
    except _mi.InvalidApiKey as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "settings_nvidia", "message": str(exc)}) from exc
    key = _mi.get_nvidia_api_key()
    audit.record("settings_nvidia", "API key de NVIDIA actualizada" if key else "API key de NVIDIA borrada")
    return {"configured": bool(key), "source": _mi.nvidia_key_source()}


@app.post("/api/v1/settings/nvidia/test", tags=["settings"],
          summary="Prueba la API key de NVIDIA pidiendo un vector")
def test_nvidia_settings() -> dict:
    import maas_integrator as _mi

    return _mi.probar_nvidia_api_key()


@app.get(
    "/api/v1/settings/huawei",
    tags=["settings"],
    summary="Cuenta Huawei Cloud del SA (project id, región, VPC, bucket de demos)",
)
def get_huawei_settings_endpoint() -> dict:
    """Valores guardados por UI (ninguno es secreto). `source` indica si el
    deploy va a usar estos settings ('settings') o el terraform.tfvars estático
    como fallback ('tfvars')."""
    import maas_integrator as _mi

    values = _mi.get_huawei_settings()
    infra_configured = all(
        values.get(f) for f in ("vpc_id", "subnet_id", "security_group_id"))
    return {
        "values": values,
        "source": "settings" if infra_configured else "tfvars",
        "effective_region": _mi.get_region(),
    }


@app.post(
    "/api/v1/settings/huawei",
    tags=["settings"],
    summary="Configura la cuenta Huawei Cloud que usan los deploys de Terraform",
)
def set_huawei_settings_endpoint(request: dict) -> dict:
    """Body: dict con project_id/region/vpc_id/subnet_id/security_group_id/
    availability_zone/demo_bucket (los vacíos se borran). Los IDs de infra
    pisan el terraform.tfvars al armar el deploy."""
    import maas_integrator as _mi

    values = {k: str(v or "") for k, v in dict(request).items()}
    # Validación de formato (defensa del backend, además del front): project_id 32 hex.
    pid = (values.get("project_id") or "").strip()
    if pid and not re.fullmatch(r"[0-9a-fA-F]{32}", pid):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "settings", "message": "Project ID inválido: deben ser 32 caracteres hex."})
    _mi.set_huawei_settings(values)
    audit.record("settings_huawei", "Infraestructura general actualizada")
    return get_huawei_settings_endpoint()


class CanalDeAlertasRequest(BaseModel):
    tipo: str = Field(default="slack", max_length=40)
    url: str = Field(default="", max_length=2000)


@app.get("/api/v1/settings/alertas", tags=["settings"],
         summary="Adónde avisan las alertas (Slack, Teams o webhook)")
def get_canal_de_alertas_endpoint() -> dict:
    """Sin la URL (lleva el token del webhook): solo el tipo y el host."""
    import maas_integrator as _mi
    from urllib.parse import urlparse

    c = _mi.get_canal_de_alertas()
    return {"configurado": bool(c), "tipo": c.get("tipo", ""), "host": urlparse(c.get("url", "")).hostname or ""}


@app.post("/api/v1/settings/alertas", tags=["settings"],
          summary="Configura adónde avisan las alertas (URL vacía: lo borra)")
def set_canal_de_alertas_endpoint(request: CanalDeAlertasRequest) -> dict:
    import maas_integrator as _mi

    try:
        _mi.set_canal_de_alertas(request.tipo, request.url)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "settings", "message": str(exc)}) from exc
    audit.record("settings_alertas", "Canal de alertas actualizado" if request.url else "Canal de alertas borrado")
    return get_canal_de_alertas_endpoint()


@app.get(
    "/api/v1/settings/obs",
    tags=["settings"],
    summary="OBS AK/SK guardadas en la cuenta del usuario (por-usuario en modo hosteado)",
)
def get_obs_settings() -> dict:
    """Devuelve las AK/SK guardadas del usuario logueado (protegido por auth en modo
    hosteado). Permite prefilar la card y que el deploy funcione al entrar desde otro
    navegador / con el login del owner, sin re-tipear las claves."""
    import maas_integrator as _mi

    creds = _mi.get_obs_creds()
    sk = creds.get("sk", "")
    # El SK NO se devuelve: el navegador no lo necesita para nada. Cuando hay que
    # usarlo (deploy, leer un bucket, preparar datasets) el front manda el campo
    # vacío y el servidor completa con lo guardado — ver `resolve_obs_creds`.
    return {
        "configured": bool(creds.get("ak") and sk),
        "ak": creds.get("ak", ""),
        "sk_configured": bool(sk),
        "sk_last4": sk[-4:] if sk else "",
    }


@app.post(
    "/api/v1/settings/obs",
    tags=["settings"],
    summary="Guarda las OBS AK/SK en la cuenta del usuario",
)
def set_obs_settings(request: dict) -> dict:
    """Body: ``{access_key, secret_key}`` (ambas vacías = borra). Se guardan por-usuario
    en el settings file del servidor.

    Con AK y **sin** SK se conserva el SK guardado: como el SK no baja al
    navegador, el campo se muestra con un relleno decorativo y llega vacío si el
    usuario no lo re-tipeó. Sin esta excepción, guardar la card para cambiar solo
    el AK borraría el SK. Para borrar las credenciales hay que vaciar las dos.
    """
    import maas_integrator as _mi

    ak = str(request.get("access_key", "") or "").strip()
    sk = str(request.get("secret_key", "") or "").strip()
    if ak and not sk:
        sk = _mi.get_obs_creds().get("sk", "")
    _mi.set_obs_creds(ak, sk)
    creds = _mi.get_obs_creds()
    audit.record("settings_obs", "OBS AK/SK actualizadas" if creds.get("ak") else "OBS AK/SK borradas")
    return {"configured": bool(creds.get("ak") and creds.get("sk"))}


# ── Pre-carga de datasets de demo al bucket del SA ──────────────────────────
# Cada demo lee su dataset de `<slug>-logs/` en el bucket configurado. El mapa
# (slug → archivos de datasets/) sale del registro declarativo verticals/ y
# reemplaza la pre-carga manual con obsutil: el botón "Preparar bucket" de
# ⚙ Configuración sube lo que falte.
_DEMO_DATASET_FILES: dict[str, list[str]] = verticals.demo_dataset_files()


def _demo_dataset_files() -> dict[str, list[str]]:
    """`slug -> [archivos]` a pre-cargar en OBS: los datasets bundleados del repo
    MÁS los `.log` de los casos creados desde la plataforma. Es función (y no
    constante) porque los casos custom se dan de alta en runtime."""
    return {**_DEMO_DATASET_FILES, **custom_cases.dataset_files()}


def _dataset_source(slug: str, fname: str) -> Path | None:
    """Ruta en disco del dataset `fname` del caso `slug`: `datasets/` para los
    built-in, el store de casos para los creados desde la UI."""
    src = _DATASETS_DIR / fname
    if src.is_file():
        return src
    return custom_cases.dataset_path(slug)


# ── ¿El bucket del SA está al día con los casos? ────────────────────────────
# Los casos se crean una vez y los ve toda la instancia, pero el dataset vive en
# el bucket de CADA SA. Quien preparó su bucket hace un mes no tiene los casos
# nuevos, ni la versión nueva de un caso que se rehízo con el mismo nombre. El
# deploy se arregla solo en parte (sube el custom que falte; un built-in que
# falte lo corta); esto lo dice ANTES, en ⚙ Configuración.
def _nombre_del_caso(slug: str) -> str:
    return custom_cases.label_for(slug) or (verticals.get_vertical(slug) or {}).get("label") or slug


def _comparar_bucket(catalogo: dict[str, list[str]], en_el_bucket: dict[str, dict[str, int]],
                     locales: dict[str, dict[str, int]]) -> dict:
    """Qué le falta al bucket. `catalogo`: slug → archivos que debería tener;
    `en_el_bucket`: slug → {key: bytes} de `<slug>-logs/`; `locales`: slug →
    {archivo: bytes} de los casos creados desde la plataforma, los únicos que
    cambian de contenido bajo el mismo nombre (los `.log` del repo no). Un caso
    al que le falta un archivo va a `faltan`; uno custom con otro tamaño, a
    `desactualizados`."""
    faltan, desactualizados = [], []
    for slug, archivos in sorted(catalogo.items()):
        objetos = en_el_bucket.get(slug) or {}
        prefijo = f"{slug}-logs/"
        sin_subir = [a for a in archivos if prefijo + a not in objetos]
        if sin_subir:
            faltan.append({"slug": slug, "nombre": _nombre_del_caso(slug), "archivos": sin_subir})
        elif slug in locales and any(objetos.get(prefijo + a) != locales[slug].get(a) for a in archivos):
            desactualizados.append({"slug": slug, "nombre": _nombre_del_caso(slug)})
    return {"faltan": faltan, "desactualizados": desactualizados,
            "al_dia": len(catalogo) - len(faltan) - len(desactualizados)}


# (AK, bucket) → (cuándo, firma del catálogo, resultado). Mirar el bucket son
# ~25 listados; la vista lo pide al cargar y al entrar a Configuración.
_ESTADO_BUCKET: dict[tuple[str, str], tuple[float, tuple, dict]] = {}
_ESTADO_BUCKET_TTL_S = 600


def _olvidar_estado_del_bucket(bucket: str) -> None:
    for clave in [c for c in _ESTADO_BUCKET if c[1] == bucket]:
        _ESTADO_BUCKET.pop(clave, None)


@app.get("/api/v1/datasets/estado", tags=["settings"],
         summary="Qué casos le faltan (o tienen viejos) al bucket de demos del SA")
def estado_de_datasets(refrescar: bool = False) -> dict:
    """`{configurado, bucket, faltan: [{slug, nombre, archivos}], desactualizados:
    [{slug, nombre}], al_dia, error}`. Sin credenciales o sin bucket no mira nada
    (`configurado: false`). Si OBS falla, lo dice en `error` y no inventa faltantes."""
    from obs_client import OBSClient, OBSConfigError, OBSUploadError

    import maas_integrator as _mi2
    ak, sk = _mi2.resolve_obs_creds("", "")
    bucket = get_huawei_settings().get("demo_bucket", "")
    vacio = {"faltan": [], "desactualizados": [], "al_dia": 0}
    if not ak or not sk or not bucket:
        return {"configurado": False, "bucket": bucket, "error": None, **vacio}
    catalogo = _demo_dataset_files()
    locales: dict[str, dict[str, int]] = {}
    for slug, archivos in custom_cases.dataset_files().items():
        src = custom_cases.dataset_path(slug)
        if src is not None:
            locales[slug] = {a: src.stat().st_size for a in archivos}
    firma = (tuple(sorted((s, tuple(a)) for s, a in catalogo.items())),
             tuple(sorted((s, tuple(sorted(t.items()))) for s, t in locales.items())))
    guardado = _ESTADO_BUCKET.get((ak, bucket))
    if not refrescar and guardado and guardado[1] == firma and time.time() - guardado[0] < _ESTADO_BUCKET_TTL_S:
        return guardado[2]
    region = get_region()
    try:
        client = OBSClient(access_key_id=ak, secret_access_key=sk,
                           endpoint=f"https://obs.{region}.myhuaweicloud.com", bucket=bucket)
        try:
            en_el_bucket = {slug: client.objetos_bajo(f"{slug}-logs/") for slug in catalogo}
        finally:
            client.close()
    except (OBSConfigError, OBSUploadError) as exc:
        return {"configurado": True, "bucket": bucket, "error": str(exc), **vacio}
    resultado = {"configurado": True, "bucket": bucket, "error": None,
                 **_comparar_bucket(catalogo, en_el_bucket, locales)}
    _ESTADO_BUCKET[(ak, bucket)] = (time.time(), firma, resultado)
    return resultado


@app.post(
    "/api/v1/datasets/preload",
    tags=["settings"],
    summary="Sube los datasets de demo al bucket del SA (SSE con progreso)",
)
def preload_datasets(request: dict):
    """Body: ``{access_key, secret_key, bucket?, endpoint?, region?,
    only_missing?=true}``. Crea el bucket si no existe y sube cada dataset a
    su prefijo ``<slug>-logs/`` streameando el progreso por archivo (SSE,
    mismo formato que el deploy: eventos ``file`` y ``complete``)."""
    from obs_client import OBSClient, OBSConfigError, OBSUploadError

    import maas_integrator as _mi2
    ak, sk = _mi2.resolve_obs_creds(str(request.get("access_key", "") or ""),
                                    str(request.get("secret_key", "") or ""))
    region = str(request.get("region", "") or "") or get_region()
    endpoint = str(request.get("endpoint", "") or "") or f"https://obs.{region}.myhuaweicloud.com"
    bucket = (str(request.get("bucket", "") or "")
              or get_huawei_settings().get("demo_bucket", ""))
    only_missing = bool(request.get("only_missing", True))
    if not ak or not sk:
        raise HTTPException(status_code=400, detail="Faltan credenciales OBS (AK/SK).")
    if not bucket:
        raise HTTPException(
            status_code=400,
            detail="Falta el bucket de demos (⚙ Configuración → Cuenta Huawei Cloud).")

    def _gen():
        try:
            client = OBSClient(access_key_id=ak, secret_access_key=sk,
                               endpoint=endpoint, bucket=bucket)
        except OBSConfigError as exc:
            yield _sse({"type": "error", "message": str(exc)})
            return
        try:
            try:
                created = client.ensure_bucket(region=region)
                if created:
                    yield _sse({"type": "bucket", "message": f"Bucket {bucket} creado en {region}"})
            except OBSConfigError as exc:
                yield _sse({"type": "error", "message": str(exc)})
                return
            uploaded = skipped = errors = 0
            # Los datasets de los casos creados desde la plataforma se re-suben
            # siempre, aunque `only_missing` esté activo: un `.log` bundleado del
            # repo no cambia nunca bajo el mismo nombre, pero un caso custom sí —
            # se borra y se vuelve a crear con el mismo slug y otro contenido. Con
            # el atajo de `object_exists` el bucket se quedaba con la versión vieja
            # y la demo mostraba datos que ya no son los del caso.
            custom = set(custom_cases.dataset_files())
            for slug, files in _demo_dataset_files().items():
                for fname in files:
                    key = f"{slug}-logs/{fname}"
                    src = _dataset_source(slug, fname)
                    if src is None:
                        errors += 1
                        yield _sse({"type": "file", "slug": slug, "key": key,
                                    "state": "error", "detail": f"falta datasets/{fname} en el repo"})
                        continue
                    try:
                        if only_missing and slug not in custom and client.object_exists(key):
                            skipped += 1
                            yield _sse({"type": "file", "slug": slug, "key": key, "state": "skipped"})
                            continue
                        yield _sse({"type": "file", "slug": slug, "key": key, "state": "uploading",
                                    "size_mb": round(src.stat().st_size / 1e6, 1)})
                        client.put_file(key, str(src))
                        uploaded += 1
                        yield _sse({"type": "file", "slug": slug, "key": key, "state": "done"})
                    except (OBSUploadError, OBSConfigError) as exc:
                        errors += 1
                        yield _sse({"type": "file", "slug": slug, "key": key,
                                    "state": "error", "detail": str(exc)})
            # Los casos `live` no tienen dataset: leen de su fuente (un bucket
            # propio, Kafka, Beats…) en cada deploy. No hay nada que subir, pero
            # si no se los lista el SA ve que "su caso no se subió" y no sabe
            # por qué. Van al final, con la fuente y sin secretos.
            for case in custom_cases.list_cases():
                if case.get("case_type") != "live":
                    continue
                yield _sse({"type": "file", "slug": case["slug"], "key": case["slug"],
                            "state": "live",
                            "detail": "lee de " + custom_cases.source_label(case["slug"])
                                      + " en cada deploy: no hay dataset que subir"})
            # Lo que se sabía del bucket ya no vale: el aviso de Configuración
            # tiene que volver a mirarlo.
            _olvidar_estado_del_bucket(bucket)
            yield _sse({"type": "complete",
                        "uploaded": uploaded, "skipped": skipped, "errors": errors})
        finally:
            client.close()

    return StreamingResponse(_gen(), media_type="text/event-stream")


# ---------------------------------------------------------------------------
# Terraform Deploy
# ---------------------------------------------------------------------------
import subprocess
import json
import re
import tempfile
import os


class PipelineCase(BaseModel):
    """Un caso de pipeline para deploy múltiple."""
    slug: str = Field(..., description="Identificador del caso (firewall, fintech-transactions, etc.)")
    raw_log: str = Field(default="", description="Log original del paso 1")
    filter_code: str = Field(default="", description="Bloque filter {} generado")
    fields: list[dict] = Field(default_factory=list, description="Campos del step 2")
    index_name: str = Field(default="logs-%{+YYYY.MM}", description="Índice del output")
    obs_prefix: str = Field(default="logs/", description="Prefijo OBS para este caso")
    obs_bucket: str = Field(
        default="",
        description=(
            "Bucket propio del caso. VACÍO = el del request, que es lo que usan todos los "
            "casos de demo (su dataset vive en el bucket de demos del SA). Lo declara un "
            "vertical cuyo dato NO es un dataset que la plataforma sube, sino uno que ya "
            "existe en otro bucket — hoy solo CTS, que lee trazas reales de mi-tracker-cts."),
    )
    read_existing_bucket: bool = Field(default=False, description="El caso lee datos reales ya presentes en su prefijo (ej. CTS → CloudTraces/); no subir sintéticos/dataset encima.")
    log_file_content: str = Field(default="", description="Contenido completo del archivo importado por el usuario (custom). Se sube tal cual a OBS, sin sintéticos.")
    document_id: str = Field(default="", description="document_id de dedup para read_existing (ej. CTS → %{trace_id}, fintech → %{[@metadata][generated_id]}). Vacío = ids auto de Logstash.")
    input_config: dict = Field(default_factory=dict, description="Fuente propia del caso (`{plugin_type, <plugin>: {...}}`) para casos que NO leen de OBS (Kafka/Beats/JDBC del cliente). Vacío = input s3 sobre el bucket de demos.")
    excluir: list[str] = Field(default_factory=list, description="Plugins del plan del cluster que se apagaron en el paso 2 (forecasting, anomalias, alertas, perfil, analista).")
    seguridad: dict = Field(default_factory=dict, description="Reglas de Security Analytics que propuso el Builder (`seguridad_derivada`). Vacío = las del caso guardado, si tiene.")
    retencion_dias: int = Field(default=0, ge=0, le=36500, description="Días que se conservan los datos (ciclo de vida). 0 = los del caso guardado, o 90.")


class TerraformDeployRequest(BaseModel):
    """Request para deploy con Terraform."""
    project_name: str = Field(default="log-analytics")
    pipeline_conf: str = Field(..., description="Pipeline .conf generado")
    raw_log: str = Field(default="", description="Log original del paso 1")
    obs_access_key: str = Field(default="")
    obs_secret_key: str = Field(default="")
    obs_bucket: str = Field(default="")
    obs_endpoint: str = Field(default_factory=lambda: _default_obs_endpoint())
    obs_region: str = Field(default_factory=get_region)
    obs_prefix: str = Field(default="logs/")
    opensearch_password: str = Field(default="")
    opensearch_user: str = Field(default="admin")
    opensearch_index: str = Field(default="logs-%{+YYYY.MM}")
    pipeline_slug: str = Field(default="")
    read_existing_bucket: bool = Field(default=False)
    https_enabled: bool = Field(default=True, description="Habilitar HTTPS para OpenSearch")
    fields: list[dict] = Field(default_factory=list)
    excluir: list[str] = Field(default_factory=list, description="Plugins del plan del cluster que se apagaron en el paso 2.")
    retencion_dias: int = Field(default=0, ge=0, le=36500, description="Días que se conservan los datos (ciclo de vida). 0 = 90.")
    namespace: str = Field(default="data", description="Namespace de los campos (para el index template).")
    log_file_content: str = Field(default="", description="Contenido del archivo importado (custom single-case). Se sube tal cual a OBS, sin sintéticos.")
    start_ingestion: bool = Field(default=False)
    # Borrar los índices de los casos antes de ingestar (fase 2). "Reiniciar
    # ingesta" manda False: borrarlos solo sirve si Logstash vuelve a leer los
    # archivos, y si recuerda los que ya leyó, el índice quedaría vacío.
    clear_indices: bool = Field(default=True)
    cases: list[PipelineCase] = Field(default_factory=list, description="Casos múltiples para deploy en paralelo")
    fresh_deploy: bool = Field(default=False, description="Si True, limpia el registro de pipelines antes de agregar los nuevos. SOLO se respeta sin entorno activo (sin marcador de plataforma): con un entorno andando siempre se mergea, porque el for_each de Terraform destruye toda pipeline que no esté en el mapa.")
    existing_opensearch_endpoint: str = Field(default="", description="Endpoint de un cluster OpenSearch existente (ip:port). Si no está vacío, se saltea la creación del cluster OS y se usa este. Solo para demos con chatbot ya habilitado.")


class TerraformDeployResponse(BaseModel):
    """Response del deploy."""
    opensearch_endpoint: str
    logstash_endpoint: str
    dashboards_url: str
    status: str
    dashboards_imported: bool = False
    index_template_applied: bool = False


class ApplySchemaResponse(BaseModel):
    """Response del paso 2: aplicar index template + importar dashboards al cluster
    existente (sin terraform). Disparado por el operador desde el wizard."""
    status: str
    index_template_applied: bool = False
    dashboards_imported: bool = False
    capabilities: dict = Field(default_factory=dict, description="Capabilities provisionadas por slug (conversacional, anomalías, forecast, alerting).")
    message: str = ""


class TerraformDestroyRequest(BaseModel):
    """Creds opcionales para el teardown. Si el deploy persistió las creds
    (`destroy.auto.tfvars.json`), no hace falta mandarlas. Para entornos
    legacy (creds ya borradas) el frontend las reenvía desde el form."""
    obs_access_key: str = ""
    obs_secret_key: str = ""
    opensearch_password: str = ""


class TerraformDestroyResponse(BaseModel):
    """Response del destroy. status=noop si no había entorno activo."""
    status: str
    message: str = ""


class TerraformStatusResponse(BaseModel):
    """Status del entorno (lectura idempotente del tfstate).

    El frontend lo consume al cargar la página para decidir si mostrar
    el banner global "Entorno activo" — así los botones Dashboards y
    Destruir sobreviven a F5/refresh, en vez de depender solo de flags
    in-memory del browser.

    Los campos derivados de outputs (dashboards_url, pipeline_conf,
    project_name) quedan None si `terraform output -json` falla o si el
    state es de una versión previa que no exportaba esos outputs. El
    banner degrada: muestra solo los botones cuya pieza llegó.
    """
    active: bool
    deployed_at: str | None = None
    deployed_seconds_ago: int | None = None
    dashboards_url: str | None = None
    pipeline_conf: str | None = None
    project_name: str | None = None
    opensearch_endpoint: str | None = None
    opensearch_public_endpoint: str | None = None
    logstash_endpoint: str | None = None
    index_template_snippet: str | None = None
    index_template_name: str | None = None
    # Pipelines corriendo en paralelo en el cluster (cada una con su índice +
    # prefijo OBS). Lista de {slug, index, obs_prefix, active, dashboards_imported}.
    pipelines: list[dict] = Field(default_factory=list)
    # Indica si los dashboards baseline fueron importados al desplegar.
    dashboards_imported: bool = False
    # Capabilities provisionadas por slug (agent_id, detector_id, etc.). El
    # copiloto lo usa para habilitar el modo "preguntá a tus datos".
    capabilities: dict = Field(default_factory=dict)
    # Qué plugins tiene el cluster (`resumir_capacidades`), si ya se detectó.
    cluster_features: dict | None = None
    # Lo provisionado en Security Analytics, por caso: detectores (con su tipo
    # de log), cuántas reglas y correlaciones. Sin tocar el cluster.
    security_analytics: dict = Field(default_factory=dict)
    # La vista Plugins: por caso (y `_cluster`), las tarjetas de lo que quedó en
    # el cluster con su link a Dashboards (ver plugins_vista.py).
    plugins: dict = Field(default_factory=dict)
    catalogo: list = Field(default_factory=list)
    # "Activar los plugins" corriendo (`{"desde": epoch}`): arma los casos de a
    # uno y tarda minutos. Sin esto, a mitad de camino la vista decía "3 de 3"
    # y "Sin activar" de lo que estaba en cola.
    activando: dict | None = None
    https_enabled: bool = False
    # Por qué no hay entorno que mostrar, cuando `active` es False y la respuesta
    # honesta no es "no tenés ninguno". Hoy: hay un deploy registrado pero el
    # state remoto no se pudo leer (credenciales del bucket rotadas, bucket
    # borrado). Sin esto la app decía "No tenés ningún entorno levantado"
    # mientras los clusters seguían vivos y facturando.
    state_error: str | None = None
    # Lo que le falta a ESTA cuenta para poder operar. Cada usuario tiene su
    # propia ⚙ Configuración: un SA nuevo no hereda nada del admin y hasta ahora
    # veía la misma pantalla vacía sin saber por qué.
    missing_settings: list[str] = Field(default_factory=list)


_DATASETS_DIR = Path(__file__).parent / "datasets"
_TEMPLATES_DIR = Path(__file__).parent / "templates"


def _bundled_dataset(slug: str) -> str | None:
    """Devuelve el contenido del dataset bundleado para `slug`, o None.

    Para los tipos predefinidos (firewall, app-monitoring, ecommerce-search,
    fintech-transactions) hay un log real entero en ``datasets/<slug>.log`` que
    se sube tal cual a OBS en vez de generar variaciones sintéticas. Las líneas
    que empiezan con ``#`` son comentarios (placeholder/instrucciones) y se
    ignoran. Si el archivo no existe o queda sin líneas de datos, devuelve
    None y el caller cae al comportamiento anterior (synthetic / raw único).
    El tipo ``custom`` (slug ``logs``) no tiene archivo → siempre None.

    Los casos creados desde la plataforma guardan su `.log` en el store de
    `custom_cases` (volumen de datos) en vez de en `datasets/`: se busca ahí como
    fallback, así se comportan igual que un caso built-in.
    """
    if not slug:
        return None
    path = _DATASETS_DIR / f"{slug}.log"
    if not path.is_file():
        path = custom_cases.dataset_path(slug)
    if path is None or not path.is_file():
        return None
    lines = [
        l for l in path.read_text(encoding="utf-8").splitlines()
        if l.strip() and not l.lstrip().startswith("#")
    ]
    return "\n".join(lines) if lines else None


def _bundled_index_template(slug: str) -> dict[str, Any] | None:
    """Devuelve el index template hecho a mano para `slug`, o None.

    Algunos tipos predefinidos (ej. ``fintech-transactions``) traen un template
    curado en ``templates/<slug>.json`` con mappings que el auto-generador no
    produce (``nested``, ``index.sort``, dynamic_templates propios). Se aplica
    **verbatim** — tal cual el JSON — en `_apply_index_templates`, con
    prioridad sobre el template auto-generado desde los campos. Si no hay
    archivo (o no parsea), devuelve None y el caller cae al auto-generado.
    """
    if not slug:
        return None
    path = _TEMPLATES_DIR / f"{slug}.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[index-template] no pude leer templates/{slug}.json: {exc!r}")
        return None


def _do_obs_upload(request: TerraformDeployRequest) -> None:
    """Sube el log (raw o batch sintético) al bucket OBS del operador.

    Ejecutado en un thread separado del terraform sequence — los dos
    workloads no tienen dependencia entre sí, así que corren en paralelo.

    El operador puede omitir AK/SK/bucket en el form; en ese caso skip
    silencioso (el cluster CSS se crea de todos modos pero arranca sin
    data, el operador puede subir manual después).
    """
    from obs_client import OBSClient, OBSConfigError, OBSUploadError
    from datetime import datetime

    if request.read_existing_bucket and not request.cases:
        print("[obs_upload] skip — read_existing_bucket (datos reales en el bucket)")
        return

    if not (request.obs_bucket and request.obs_access_key and request.obs_secret_key):
        print("[obs_upload] skip — operador no proveyó AK/SK/bucket")
        return

    obs_client: OBSClient | None = None
    try:
        obs_client = OBSClient(
            access_key_id=request.obs_access_key,
            secret_access_key=request.obs_secret_key,
            endpoint=request.obs_endpoint,
            bucket=request.obs_bucket,
        )
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        if request.cases:
            for case in request.cases:
                if case.input_config or custom_cases.case_type_for(case.slug) == "live":
                    print(f"[obs_upload] [{case.slug}] skip — la fuente no es OBS (caso live)")
                    continue
                if case.obs_bucket:
                    # Un caso con bucket propio trae datos que la plataforma NO
                    # subió y no le pertenecen (CTS: trazas de auditoría reales).
                    # El guard va acá y no solo en `read_existing_bucket` porque
                    # ese flag lo manda el front: si alguna vez llegara en false,
                    # más abajo hay un `delete_prefix` que no se deshace.
                    print(f"[obs_upload] [{case.slug}] skip — bucket propio ({case.obs_bucket})")
                    continue
                if case.read_existing_bucket:
                    print(f"[obs_upload] [{case.slug}] skip — read_existing_bucket (datos reales en su prefijo)")
                    continue
                if not (case.raw_log or case.log_file_content):
                    continue
                # Prefijo TOP-LEVEL por tipo (`<slug>-logs`), NO anidado bajo un padre
                # compartido: el input OBS de Huawei no aísla sub-prefijos bajo `logs/`.
                prefix = case.obs_prefix.rstrip("/") if case.obs_prefix else f"{case.slug}-logs"

                # Limpiar el prefijo antes de subir: cada deploy arranca limpio por
                # prefijo. Evita que se acumulen datasets de corridas anteriores (o
                # data cruzada de otro tipo) que el pipeline volvería a ingerir.
                removed = obs_client.delete_prefix(f"{prefix}/")
                if removed:
                    print(f"[obs_upload] [{case.slug}] limpié {removed} objeto(s) viejos en {prefix}/")

                # Precedencia: dataset bundleado (predefinidos) → archivo importado
                # (custom, se sube tal cual) → fallback a la línea raw única. El
                # camino custom ya NO genera sintéticos.
                dataset = _bundled_dataset(case.slug)
                if dataset is not None:
                    object_key = f"{prefix}/dataset_{timestamp}.log"
                    print(f"[obs_upload] [{case.slug}] usando dataset bundleado ({len(dataset)} bytes)...")
                    obs_client.put_object(key=object_key, data=dataset)
                    print(f"[obs_upload] [{case.slug}] OK → {object_key}")
                    continue

                if case.log_file_content:
                    object_key = f"{prefix}/dataset_{timestamp}.log"
                    print(f"[obs_upload] [{case.slug}] usando archivo importado ({len(case.log_file_content)} bytes)...")
                    obs_client.put_object(key=object_key, data=case.log_file_content)
                    print(f"[obs_upload] [{case.slug}] OK → {object_key}")
                    continue

                batch = case.raw_log
                object_key = f"{prefix}/sample_log_{timestamp}.log"
                print(f"[obs_upload] [{case.slug}] uploading {object_key} ({len(batch)} bytes)...")
                obs_client.put_object(key=object_key, data=batch)
                print(f"[obs_upload] [{case.slug}] OK → {object_key}")
        else:
            if not (request.raw_log or request.log_file_content):
                print("[obs_upload] skip — no raw_log ni archivo importado")
                return
            prefix = request.obs_prefix.rstrip("/") if request.obs_prefix else "logs"

            # Precedencia: dataset bundleado (predefinidos) → archivo importado
            # (custom, tal cual) → fallback a la línea raw única. Sin sintéticos.
            dataset = _bundled_dataset(request.pipeline_slug)
            if dataset is not None:
                object_key = f"{prefix}/dataset_{timestamp}.log"
                print(f"[obs_upload] usando dataset bundleado para '{request.pipeline_slug}' ({len(dataset)} bytes)...")
                obs_client.put_object(key=object_key, data=dataset)
                print(f"[obs_upload] OK → {object_key}")
                return

            if request.log_file_content:
                object_key = f"{prefix}/dataset_{timestamp}.log"
                print(f"[obs_upload] usando archivo importado ({len(request.log_file_content)} bytes)...")
                obs_client.put_object(key=object_key, data=request.log_file_content)
                print(f"[obs_upload] OK → {object_key}")
                return

            batch = request.raw_log
            object_key = f"{prefix}/sample_log_{timestamp}.log"
            print(f"[obs_upload] uploading {object_key} ({len(batch)} bytes)...")
            obs_client.put_object(key=object_key, data=batch)
            print(f"[obs_upload] OK → {object_key}")
    except (OBSConfigError, OBSUploadError) as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"stage": "obs_upload", "message": str(exc)},
        ) from exc
    finally:
        if obs_client is not None:
            obs_client.close()


def _case_source_ips(request: "TerraformDeployRequest") -> list[str]:
    """IPs de las fuentes externas de los casos (broker Kafka, host de la DB).

    El cluster de CSS sale a internet por el SNAT, pero además necesita *Cluster
    Routes* — config interna del cluster que el provider de Terraform no expone y
    que agrega el backend por la API (igual que ya se hace con las IPs de MaaS).
    Los hostnames se resuelven a IP porque la API de routes solo toma IPs.
    """
    import socket

    hosts: list[str] = []
    for case in (request.cases or []):
        cfg = case.input_config or custom_cases.input_config_for(case.slug)
        plugin = cfg.get("plugin_type", "")
        if plugin == "kafka":
            for hp in str((cfg.get("kafka") or {}).get("bootstrap_servers", "")).split(","):
                host = hp.strip().rsplit(":", 1)[0].strip()
                if host:
                    hosts.append(host)
        elif plugin == "jdbc":
            # jdbc:postgresql://HOST:5432/db  → HOST
            m = re.search(r"//([^:/?]+)", str((cfg.get("jdbc") or {}).get("jdbc_connection_string", "")))
            if m:
                hosts.append(m.group(1))

    ips: list[str] = []
    for h in hosts:
        if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", h):
            ips.append(h)
            continue
        try:
            ips.append(socket.gethostbyname(h))
        except OSError:
            print(f"[css-routes] no pude resolver '{h}' — agregá la ruta a mano si el cluster no llega")
    return sorted(set(ips))


def _beats_port(request: "TerraformDeployRequest") -> int:
    """Puerto de Beats a exponer, o 0 si ningún caso usa ese input.

    Un caso con input `beats` no sale a buscar los datos: el Logstash ESCUCHA y
    el Filebeat del cliente le envía. Terraform solo abre el puerto (regla de SG
    + DNAT) cuando hace falta — abrirlo en todos los deploys sería exponer
    superficie sin motivo.
    """
    for case in (request.cases or []):
        cfg = case.input_config or custom_cases.input_config_for(case.slug)
        if cfg.get("plugin_type") == "beats":
            try:
                return int((cfg.get("beats") or {}).get("port") or 5044)
            except (TypeError, ValueError):
                return 5044
    return 0


def _pipeline_secrets(request: "TerraformDeployRequest") -> list[str]:
    """Credenciales de las FUENTES de los casos (Kafka SASL, JDBC…) que quedan
    horneadas en los `.conf`. Van a `sensitive_words` de Terraform para que la
    consola de CSS no las muestre en claro."""
    out: list[str] = []
    for case in (request.cases or []):
        cfg = case.input_config or custom_cases.input_config_for(case.slug)
        for sub in cfg.values():
            if isinstance(sub, dict):
                for k in ("sasl_password", "ssl_truststore_password", "jdbc_password",
                          "secret_access_key"):
                    v = sub.get(k)
                    if isinstance(v, str) and v.strip():
                        out.append(v)
    return sorted(set(out))


def _inicio_de_registro_del_caso(slug: str) -> str:
    """El patrón multilínea de un caso guardado, sacado de su dataset (el mismo
    archivo que se sube al bucket). Así un caso creado antes de que existiera
    esto también se ingiere bien, sin volver a crearlo. "" si no aplica."""
    ruta = custom_cases.dataset_path(slug)
    if ruta is None:
        return ""
    try:
        with ruta.open(encoding="utf-8", errors="replace") as fh:
            cabeza = fh.read(256 * 1024)
    except OSError:
        return ""
    lineas = cabeza.splitlines()[:-1] or cabeza.splitlines()   # la última puede venir cortada
    try:
        return perfilador.perfilar(lineas[:2000]).inicio_registro
    except Exception as exc:  # noqa: BLE001 — sin patrón se ingiere como antes
        print(f"[deploy] no pude perfilar el dataset de {slug}: {exc!r}")
        return ""


def _build_pipeline_conf_for_case(case: "PipelineCase", request: "TerraformDeployRequest") -> str:
    """Genera el pipeline .conf para un caso específico.

    Combina:
    - Input: la fuente propia del caso si la tiene (Kafka/Beats/JDBC del cliente),
      si no OBS con el prefix del caso
    - Filter: el filter_code del caso
    - Output: OpenSearch con el index del caso

    El input NO está hardcodeado a s3: un caso creado desde el Builder puede
    apuntar a una fuente que el cliente ya tiene levantada. Sin `input_config`
    (todos los casos de demo) se arma el s3 de siempre sobre el bucket de demos.
    """
    # Solo los casos `live` traen fuente propia. Para todo lo demás el input se
    # arma con las credenciales y el bucket DEL REQUEST — es decir, los del
    # usuario que despliega, no los de quien creó el caso.
    stored = (custom_cases.input_config_for(case.slug)
              if custom_cases.case_type_for(case.slug) == "live" else {})
    if case.input_config:
        input_config = dict(case.input_config)
    elif stored:
        # El caso guardó su fuente pero el front no la reenvió (ej. deploy
        # reconstruido tras un refresh): se toma del store.
        input_config = stored
    else:
        input_config = {
            "plugin_type": "s3",
            "s3": {
                "access_key_id": request.obs_access_key,
                "secret_access_key": request.obs_secret_key,
                # El bucket del caso si lo declara, si no el del request. Es lo
                # que permite que en un mismo deploy convivan los casos de demo
                # (bucket del SA) con uno que lee datos preexistentes de otro
                # lado — hoy CTS, sobre mi-tracker-cts.
                "bucket": case.obs_bucket or request.obs_bucket,
                "region": request.obs_region,
                "endpoint": request.obs_endpoint,
                "prefix": case.obs_prefix,
                "codec": "plain",
                "multiline_pattern": _inicio_de_registro_del_caso(case.slug),
            }
        }
    
    output_config = {
        "plugin_type": "elasticsearch",
        "elasticsearch": {
            "hosts": [],
            "index": case.index_name,
            "user": request.opensearch_user,
            "password": request.opensearch_password,
            "ssl": request.https_enabled,
        }
    }

    # read_existing_bucket: el dataset ya está en OBS (pre-cargado por el operador).
    # Input read-only y one-shot — NO borra los objetos del bucket (delete=false) y
    # NO queda polleando indefinidamente (watch=false). Sin template/ILM manejados
    # (los tipos los pone el index template del paso 2). El dedup (document_id) es
    # POR TIPO y viene del caso: CTS usa %{trace_id}, fintech el fingerprint del
    # filtro; el resto no dedup (ids auto), y el clear de índice por corrida evita
    # duplicados. NO hardcodear trace_id acá: los tipos sin ese campo colapsarían
    # todos los docs a uno.
    # Los flags read-only son propios del input s3: un caso con fuente Kafka/Beats/
    # JDBC no tiene esa sub-config y accederla a ciegas tiraba KeyError.
    if case.read_existing_bucket:
        if "s3" in input_config:
            input_config["s3"]["delete"] = False
            input_config["s3"]["watch_for_new_files"] = False
        output_config["elasticsearch"]["manage_template"] = False
        output_config["elasticsearch"]["ilm_enabled"] = False
        if case.document_id:
            output_config["elasticsearch"]["document_id"] = case.document_id

    input_block = generate_input_block(input_config)
    filter_block = case.filter_code
    output_block = generate_output_block(output_config)
    
    parts = []
    if input_block:
        parts.append(input_block)
    parts.append(filter_block)
    if output_block:
        parts.append(output_block)
    
    return "\n\n".join(parts)


def _prepare_deploy_tfvars(request: TerraformDeployRequest, terraform_dir: Path) -> dict:
    """Deja el workspace listo para `terraform apply` y devuelve el registro.

    Escribe, en este orden: `pipeline.conf`, el registro de pipelines mergeado,
    `deploy.auto.tfvars.json` y las credenciales de teardown. No corre terraform.

    Vive suelta porque este bloque estaba **duplicado literalmente** entre el
    camino SSE y el no-SSE: 49 líneas consecutivas idénticas, incluida la
    construcción entera del tfvars. Dos copias del mapa `pipelines` es la clase de
    duplicación que no se nota hasta que alguien arregla un caso en una sola y el
    otro camino sigue mandando un tfvars distinto.

    `fields`/`label` del registro: schema detectado en el paso 2. Habilitan las
    capabilities (chatbot + forecasts) de un slug SIN spec curado — el despliegue
    productivo y los casos creados desde el Builder. Para los verticales demo se
    persisten igual, pero esos mandan sus specs (`capabilities._CAPABILITY_SPECS`).
    Sin esto los campos viven solo en el browser y se pierden en un F5.
    """
    (terraform_dir / "pipeline.conf").write_text(request.pipeline_conf, encoding="utf-8")

    registry = {} if _fresh_deploy_effective(request, terraform_dir) else _read_pipelines_registry(terraform_dir)
    previo = dict(registry)
    if request.cases:
        for case in request.cases:
            propuesta, excluir = _propuesta_de_seguridad(case)
            registry[case.slug] = {
                "pipeline_conf": _build_pipeline_conf_for_case(case, request),
                "start_ingestion": request.start_ingestion,
                "index": case.index_name,
                "obs_prefix": case.obs_prefix,
                "fields": case.fields or [],
                "excluir": excluir,
                "retencion_dias": case.retencion_dias or (custom_cases.get_case(case.slug) or {}).get("retencion_dias") or 0,
                "seguridad": _spec_de_seguridad_del_caso(case, propuesta) if propuesta else None,
                "familia": (custom_cases.get_case(case.slug) or {}).get("familia", ""),
                # Cada caso creado desde la plataforma aporta su propio label →
                # el chatbot nombra bien la fuente en vez de rotular todo igual.
                "label": _registry_label(case.slug),
            }
    else:
        slug = (request.pipeline_slug or "").strip() or _slug_from_index(request.opensearch_index)
        registry[slug] = {
            "pipeline_conf": request.pipeline_conf,
            "start_ingestion": request.start_ingestion,
            "index": request.opensearch_index,
            "obs_prefix": request.obs_prefix,
            "fields": request.fields or [],
            "excluir": list(request.excluir or []),
            "retencion_dias": request.retencion_dias or 0,
            "label": _registry_label(slug),
        }
    # Lo que dejó el paso 1 (dashboards importados, su id y las búsquedas) no
    # se pierde al reescribir el caso para iniciar la ingesta: sin esto la
    # puesta en marcha volvía a pedir el paso 1 y la vista Plugins perdía la
    # tarjeta del dashboard. Solo si el índice es el mismo.
    for slug_, entrada in registry.items():
        previa = previo.get(slug_) or {}
        if previa and previa.get("index") == entrada.get("index"):
            for clave in _CLAVES_DEL_PASO_1:
                if clave in previa and clave not in entrada:
                    entrada[clave] = previa[clave]
    _correlaciones_de_familias(registry)
    _write_pipelines_registry(terraform_dir, registry)

    # Normalizado también acá: las pipelines que ya corrían vuelven a Terraform
    # con el `.conf` guardado en el registro, que puede ser de antes de una
    # corrección (el `limpiar.call(…)` que CSS rechaza, p. ej.).
    pipelines_var = {
        k: {"pipeline_conf": conf_lint.normalizar(v.get("pipeline_conf", "") or "")[0],
            "start_ingestion": bool(v.get("start_ingestion", False))}
        for k, v in registry.items()
    }
    tfvars: dict[str, Any] = {
        "pipelines": pipelines_var,
        "project_name": _effective_project_name(request, terraform_dir),
        "https_enabled": request.https_enabled,
    }
    # Capacidad según el TOTAL de pipelines activas (flavor + workers + discos).
    _cap = _capacity_for(len(pipelines_var), pesado=_entorno_pesado(
        pipelines_var, {s for s, v in registry.items() if (v or {}).get("seguridad")}))
    # Un cluster que ya existe conserva su tamaño (cambiarlo lo podría reemplazar).
    _existente = _opensearch_del_state(terraform_dir)
    if _existente:
        _cap["opensearch_flavor"], _cap["opensearch_volume_size"] = _existente
    tfvars["pipeline_secrets"] = _pipeline_secrets(request)
    tfvars["beats_port"] = _beats_port(request)
    tfvars["logstash_flavor"] = _cap["logstash_flavor"]
    tfvars["opensearch_flavor"] = _cap["opensearch_flavor"]
    tfvars["pipeline_workers"] = _cap["pipeline_workers"]
    tfvars["opensearch_volume_size"] = _cap["opensearch_volume_size"]
    tfvars["logstash_volume_size"] = _cap["logstash_volume_size"]
    if request.obs_access_key:
        tfvars["obs_access_key"] = request.obs_access_key
        tfvars["hwc_access_key"] = request.obs_access_key
    if request.obs_secret_key:
        tfvars["obs_secret_key"] = request.obs_secret_key
        tfvars["hwc_secret_key"] = request.obs_secret_key
    if request.opensearch_password:
        tfvars["opensearch_password"] = request.opensearch_password
    if request.existing_opensearch_endpoint:
        tfvars["existing_opensearch_endpoint"] = request.existing_opensearch_endpoint
    # Project ID (⚙ Configuración): solo para armar el `dashboards_url` con shape
    # de consola Huawei. Si falta, el output cae al link interno de la VPC.
    huawei_project_id = get_huawei_project_id()
    if huawei_project_id:
        tfvars["huawei_project_id"] = huawei_project_id
    # Infra de la cuenta del SA (⚙ Configuración): si está configurada, pisa el
    # terraform.tfvars estático (que queda como fallback del setup original).
    tfvars.update(_huawei_infra_tfvars())
    (terraform_dir / "deploy.auto.tfvars.json").write_text(
        json.dumps(tfvars, ensure_ascii=False, indent=2), encoding="utf-8")

    # `deploy.auto.tfvars.json` se borra al terminar el deploy (lo hace el
    # `finally` de `_deploy_stream_gen`: lleva los .conf y los secretos), pero
    # `terraform destroy` necesita las creds del provider Y las variables
    # requeridas de infra. Van a un archivo aparte, auto-cargado por terraform,
    # que persiste hasta el destroy — sin esto el destroy se cuelga pidiendo
    # las variables por stdin.
    _write_destroy_creds(terraform_dir, request)
    return registry


_CLAVES_DEL_PASO_1 = ("dashboards_imported", "dashboard_id", "busquedas")


def _correlaciones_de_familias(registry: dict) -> None:
    """Las fuentes de un mismo dataset (los archivos que se subieron juntos:
    firewall, WAF, auth…) con Security Analytics se correlacionan de a pares:
    hallazgos de las dos dentro de una hora. Van en la spec de la última fuente
    de la familia, que se provisiona cuando los tipos de log de las demás ya
    existen."""
    import seguridad_derivada

    familias: dict[str, list[str]] = {}
    for slug, entrada in registry.items():
        if (entrada or {}).get("familia") and (entrada or {}).get("seguridad"):
            familias.setdefault(entrada["familia"], []).append(slug)
    for familia, slugs in familias.items():
        fuentes = [(s, registry[s]["seguridad"], index_pattern_from_name(registry[s].get("index") or f"{s}-*"))
                   for s in slugs]
        registry[slugs[-1]]["seguridad"]["correlaciones"] = seguridad_derivada.correlaciones(familia, fuentes)


def _backend_init_args(terraform_dir: Path) -> list[str] | None:
    """Deja el workspace apuntando al backend correcto y decide si hay que hacer
    `terraform init`.

    Devuelve los flags extra para el init, o `None` si no hace falta inicializar.
    Ojo con la condición: antes bastaba con "el cache de providers no existe",
    pero un cambio de backend OBLIGA a inicializar aunque los providers ya estén
    —si no, Terraform seguiría escribiendo el state donde estaba— y al revés, un
    init con `-migrate-state` sobre un backend que no cambió falla.
    """
    ctx = auth.current_user_var.get()
    clave = tfstate.state_key_for(ctx.user_id if ctx is not None else "")
    necesita_init, extra = tfstate.prepare(terraform_dir, clave)
    if necesita_init or not (terraform_dir / ".terraform" / "providers").exists():
        return extra
    return None


def _fill_obs_creds(request) -> None:
    """Completa las AK/SK del request con las guardadas en la cuenta.

    El front ya no tiene el SK (no baja al navegador), así que manda los campos
    vacíos. Se hace UNA vez al entrar al endpoint: de acá para abajo todo el
    camino del deploy —upload a OBS, guard de datasets, tfvars, creds del
    destroy, rutas del cluster, .conf por caso— sigue leyendo `request.obs_*`
    como siempre. Si el body trae credenciales (usar las de un tercero), ganan.
    """
    import maas_integrator as _mi
    request.obs_access_key, request.obs_secret_key = _mi.resolve_obs_creds(
        request.obs_access_key, request.obs_secret_key)
    # La password de OpenSearch tampoco baja al navegador: tras un F5 (o un
    # reinicio del server) el body de la fase 2 se rearma desde
    # `/terraform/status`, sin ella, y Terraform moría con "No value for
    # required variable opensearch_password". Si ya hay un cluster, su password
    # está en el archivo de teardown o en el state.
    if not request.opensearch_password:
        request.opensearch_password = _stored_opensearch_password(_active_terraform_dir())
    # El .conf puede venir enmascarado: lo emite así `/generate-pipeline` (preview
    # del paso 4) y `/terraform/status` (redeploy tras un refresh). Los `.conf`
    # que guardó el deploy anterior son la referencia para reponer TODO lo
    # enmascarado, no solo las credenciales de OBS.
    refs = _stored_confs()
    if getattr(request, "pipeline_conf", ""):
        request.pipeline_conf = _unmask_against(
            request.pipeline_conf, request, refs)
        request.pipeline_conf = _con_credenciales_del_cluster(
            request.pipeline_conf, request.opensearch_user or "admin", request.opensearch_password)
    for case in (getattr(request, "cases", None) or []):
        if getattr(case, "filter_code", ""):
            case.filter_code = _unmask_against(case.filter_code, request, refs)


# La salida al cluster de la plataforma: la de `hosts => []`, que completa
# Terraform. Hasta la `}` con la misma sangría que `elasticsearch {`.
_SALIDA_AL_CLUSTER = re.compile(r"(?ms)^([ \t]*)elasticsearch\s*\{[ \t]*\n[ \t]*hosts\s*=>\s*\[\s*\][^\n]*\n.*?^\1\}")


def _con_credenciales_del_cluster(conf: str, usuario: str, password: str) -> str:
    """La salida al cluster de la plataforma con el usuario y la password del
    cluster si no los trae. Al agregar una pipeline a un entorno activo, el
    paso 3 ya no los pide (una password tipeada distinta de la real iba a
    Terraform, que intentaba cambiarle la del cluster), y Terraform completa
    solo los hosts: sin esto, la pipeline no se autenticaba."""
    if not conf or not password:
        return conf or ""

    def completar(m: "re.Match[str]") -> str:
        bloque = m.group(0)
        if re.search(r"(?m)^\s*password\s*=>", bloque):
            return bloque
        lineas = [] if re.search(r"(?m)^\s*user\s*=>", bloque) else [_kv("user", usuario)]
        lineas.append(_kv("password", password))
        fin = bloque.rfind("\n")
        return bloque[:fin] + "\n" + "\n".join(lineas) + bloque[fin:]

    return _SALIDA_AL_CLUSTER.sub(completar, conf)


def _stored_confs() -> list[str]:
    """`.conf` reales de las pipelines ya desplegadas del usuario actual."""
    try:
        registry = _read_pipelines_registry(_active_terraform_dir())
    except Exception:
        return []
    return [c for c in (e.get("pipeline_conf") or "" for e in registry.values()) if c]


def _unmask_against(conf: str, request, refs: list[str]) -> str:
    """Desenmascara `conf` probando cada `.conf` guardado como referencia."""
    if _CONF_MASK not in (conf or ""):
        return conf or ""
    for ref in refs:
        out = unmask_conf(conf, request.obs_access_key, request.obs_secret_key, ref)
        if _CONF_MASK not in out:
            return out
    return unmask_conf(conf, request.obs_access_key, request.obs_secret_key)


# ── Deploy con progreso streaming (SSE) ──────────────────────────────────────
# El endpoint /terraform/deploy bloquea 5-25 min sin feedback. Esta versión
# corre el mismo terraform apply pero con Popen + lectura línea por línea,
# emitiendo eventos SSE de progreso: uno global y uno por componente (red,
# cluster de OpenSearch, de Logstash, cada pipeline). Cómo se calcula —y por
# qué ya no baja— está en `progreso_tf`.
#
# Tramos del porcentaje global. El apply ocupa casi todo: es lo que tarda.
_PCT_APPLY_DESDE, _PCT_APPLY_HASTA = 5.0, 92.0
_PCT_OUTPUTS, _PCT_FINALIZANDO = 93.0, 94.0
_PCT_INGESTA_DESDE, _PCT_INGESTA_HASTA = 96.0, 99.0


def _pct_apply(fraccion: float) -> float:
    return round(_PCT_APPLY_DESDE + (_PCT_APPLY_HASTA - _PCT_APPLY_DESDE) * fraccion, 1)


# ── "Iniciar ingesta" sin volver a verificar cada .conf ─────────────────────
# La fase 2 solo tiene que prender las pipelines. Pero un `terraform apply`
# completo "actualiza" cada configuración (el provider guarda el .conf con las
# credenciales como `***` y el nuestro las tiene en claro: diff perpetuo), y
# CSS vuelve a verificar cada .conf antes de arrancar. Si las configuraciones ya
# están creadas y no cambiaron, alcanza con aplicar solo la activación.
_TARGET_ACTIVACION = "-target=huaweicloud_css_logstash_pipeline.pipeline"
_CONF_EN_STATE = re.compile(r'^huaweicloud_css_logstash_configuration\.pipeline\["([^"]+)"\]$')


def _direcciones_en_state(terraform_dir: Path) -> set[str] | None:
    """Las direcciones de `terraform state list`, o None si no se pudo leer."""
    try:
        r = subprocess.run(["terraform", "state", "list", "-no-color"], cwd=terraform_dir,
                           env=tfstate.tf_env(), capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[deploy] terraform state list falló: {exc!r}")
        return None
    if r.returncode != 0:
        return None
    return {ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()}


def _configuraciones_en_state(terraform_dir: Path) -> set[str] | None:
    """Los slugs con su configuración de Logstash en el state, o None si no se
    pudo leer (y entonces no se arriesga un arranque directo)."""
    direcciones = _direcciones_en_state(terraform_dir)
    if direcciones is None:
        return None
    return {m.group(1) for d in direcciones if (m := _CONF_EN_STATE.match(d))}


def _pasos_del_apply(start_ingestion: bool, previo: dict, actual: dict,
                     slugs: list[str], en_state: set[str] | None) -> list[dict]:
    """Los applies a correr, en orden: `{args, desde, hasta, sin_activar}`.

    - Deploy (fase 1): un apply completo, como siempre.
    - Iniciar ingesta con las configuraciones ya creadas e iguales al último
      deploy: solo la activación (`-target`), sin re-verificar ningún .conf.
    - Iniciar ingesta con algo nuevo o distinto: dos applies. El primero deja
      las configuraciones listas SIN activar esas pipelines; el segundo activa.
      La activación ya no depende de las configuraciones en Terraform (ver
      `active_pipeline_names`), así que en un solo apply podría arrancar una
      pipeline cuyo .conf todavía se está creando o verificando.
    """
    completo = {"args": [], "desde": _PCT_APPLY_DESDE, "hasta": _PCT_APPLY_HASTA, "sin_activar": []}
    if not start_ingestion or not slugs:
        return [completo]
    listas = en_state is not None and all(
        s in en_state
        and (previo.get(s) or {}).get("pipeline_conf")
        and (previo.get(s) or {}).get("pipeline_conf") == (actual.get(s) or {}).get("pipeline_conf")
        for s in slugs)
    if listas:
        return [{"args": [_TARGET_ACTIVACION], "desde": _PCT_APPLY_DESDE,
                 "hasta": _PCT_APPLY_HASTA, "sin_activar": []}]
    medio = round((_PCT_APPLY_DESDE + _PCT_APPLY_HASTA) / 2, 1)
    return [{"args": [], "desde": _PCT_APPLY_DESDE, "hasta": medio, "sin_activar": list(slugs)},
            {"args": [_TARGET_ACTIVACION], "desde": medio, "hasta": _PCT_APPLY_HASTA,
             "sin_activar": []}]


# ── Las reglas DNAT, sí o sí ────────────────────────────────────────────────
# El cluster es privado: la plataforma llega a OpenSearch (index template,
# queries) y a Dashboards (import) SOLO por las reglas DNAT del NAT. Dependen
# del cluster, así que se crean al final, y si fallaban el deploy igual salía
# "operativo" (el cluster existía) con un aviso que culpaba a una regla de
# security group: los imports fallaban después, sin pista de por qué. Tras cada
# apply se compara lo esperado con el state y lo que falte se crea con un apply
# dirigido; si ni así, el deploy lo dice con el error de Terraform.
_OS_EN_STATE = "huaweicloud_css_cluster.opensearch_cluster[0]"
_LS_EN_STATE = "huaweicloud_css_logstash_cluster.logstash_cluster"
_DNAT_DE = {"opensearch": "OpenSearch (9200)", "kibana": "Dashboards",
            "logstash_beats": "Logstash (Beats)"}


def _dnat_faltantes(en_state: set[str], beats: bool) -> list[str]:
    """Las reglas DNAT que tendrían que existir y no están en el state. Solo
    con su cluster ya creado: un apply dirigido sin él crearía el cluster."""
    esperadas = []
    if _OS_EN_STATE in en_state:
        esperadas += ["opensearch", "kibana"]
    if beats and _LS_EN_STATE in en_state:
        esperadas.append("logstash_beats")
    return [n for n in esperadas if f"huaweicloud_nat_dnat_rule.{n}[0]" not in en_state]


def _direcciones_del_state(state: dict) -> set[str]:
    """Las direcciones de los recursos (no data sources) de un state en JSON,
    como las escribe `terraform state list`. Para lo que no corre Terraform."""
    direcciones: set[str] = set()
    for res in (state or {}).get("resources", []) or []:
        if res.get("mode") == "data" or not res.get("type") or not res.get("name"):
            continue
        for inst in res.get("instances") or []:
            k = inst.get("index_key")
            suf = "" if k is None else (f"[{k}]" if isinstance(k, int) else f'["{k}"]')
            direcciones.add(f'{res["type"]}.{res["name"]}{suf}')
    return direcciones


_ERROR_TF = re.compile(r"^[│|\s]*Error: (?P<msg>.+?)\s*$")
_CON_TF = re.compile(r"^[│|\s]*with (?P<dir>[^\s,]+),")


def _errores_de_terraform(lineas: list[str]) -> dict[str, str]:
    """{dirección del recurso: mensaje} de los bloques `Error:` de un apply."""
    errores: dict[str, str] = {}
    ultimo = ""
    for ln in lineas:
        if m := _ERROR_TF.match(ln):
            ultimo = m.group("msg")
        elif (m := _CON_TF.match(ln)) and ultimo:
            errores.setdefault(m.group("dir"), ultimo)
    return errores


_CONF_CON_ERROR = re.compile(r'^huaweicloud_css_logstash_configuration\.pipeline\["([^"]+)"\]$')
_EXTERNO = re.compile(r'"externalMessage":"(?:CSS\.\d+ : )?([^"]+)"')


def _motivo_de_rechazo(mensaje: str) -> str:
    """El error de CSS al crear una configuración, dicho para el SA."""
    if "config is forbidden" in mensaje:
        return ("CSS rechazó el configuration file por su contenido («config is forbidden»): "
                "usa algo que CSS no permite. No es un error de sintaxis: Logstash nunca "
                "llegó a verlo.")
    m = _EXTERNO.search(mensaje)
    return "CSS rechazó el configuration file: " + (m.group(1) if m else mensaje[:200])


def _configuraciones_rechazadas(errores_tf: dict[str, str]) -> dict[str, str]:
    """`{slug: motivo}` de las configuraciones que CSS no aceptó en este apply."""
    return {m.group(1): _motivo_de_rechazo(msg) for d, msg in errores_tf.items()
            if (m := _CONF_CON_ERROR.match(d))}


def _asegurar_dnat(terraform_dir: Path, beats: bool, tf_lines: list[str]):
    """Crea las reglas DNAT que falten (apply dirigido). Generador: emite los
    eventos y devuelve las que siguen faltando ([] si están todas)."""
    # Sin state legible no hay cluster a la vista, y no se inventa un faltante.
    faltan = _dnat_faltantes(_direcciones_en_state(terraform_dir) or set(), beats)
    if not faltan:
        return []
    nombres = ", ".join(_DNAT_DE.get(n, n) for n in faltan)
    yield _sse({"type": "progress", "percent": _PCT_APPLY_HASTA, "phase": "Reglas DNAT",
                "message": f"Faltan las reglas DNAT de {nombres}: creándolas…"})
    lineas: list[str] = []
    rc = yield from _correr_apply(
        terraform_dir, [f"-target=huaweicloud_nat_dnat_rule.{n}" for n in faltan],
        _PCT_APPLY_HASTA, _PCT_APPLY_HASTA, lineas, plan=False)
    tf_lines.extend(lineas)
    if rc is None:
        return faltan
    despues = _direcciones_en_state(terraform_dir)
    siguen = faltan if despues is None else _dnat_faltantes(despues, beats)
    if not siguen:
        yield _sse({"type": "step", "name": "Reglas DNAT (acceso público)", "ok": True,
                    "reason": f"Faltaban las de {nombres}: se crearon."})
        return []
    errores = _errores_de_terraform(lineas)
    motivo = "; ".join(f"{d}: {m}" for d, m in errores.items()) or "".join(lineas)[-300:]
    yield _sse({"type": "step", "name": "Reglas DNAT (acceso público)", "ok": False,
                "reason": motivo[:400]})
    return siguen


# ── El Logstash que CSS rechaza mientras crea el OpenSearch ─────────────────
# Los dos clusters se piden a la vez. En la cuenta de un SA nuevo, CSS retuvo
# el alta del Logstash los 6 minutos que tardó el OpenSearch y recién ahí la
# rechazó: "CSS.0001 : Incorrect parameters. (Transaction rolled back because it
# has been marked as rollback-only)". Los parámetros eran los de siempre, y con
# el OpenSearch ya creado no hay nada con qué chocar: se reintenta una vez.
# Solo si eso fue lo único que falló (otro error no se arregla repitiendo) y si
# el apply fue uno completo: repetir uno de "Iniciar ingesta" en dos pasos
# activaría pipelines cuya configuración se está verificando.
_LS_RECHAZADO = re.compile(r'^error creating CSS logstash cluster: .*"errCode":"CSS\.0001"')


def _logstash_rechazado_al_crear(errores_tf: dict[str, str]) -> bool:
    return list(errores_tf) == [_LS_EN_STATE] and bool(_LS_RECHAZADO.match(errores_tf[_LS_EN_STATE]))


def _reintentar_el_logstash(terraform_dir: Path, pasos: list[dict], returncode: int | None,
                            tf_lines: list[str]):
    """Generador: si corresponde, corre el apply otra vez (crea solo lo que
    falta) y devuelve su código; si no, devuelve `returncode`. `tf_lines` queda
    con la salida del último apply: sus errores son los que cuentan."""
    completo = len(pasos) == 1 and not pasos[0]["args"] and not pasos[0]["sin_activar"]
    if not returncode or not completo or not _logstash_rechazado_al_crear(_errores_de_terraform(tf_lines)):
        return returncode
    yield _sse({"type": "progress", "percent": _PCT_APPLY_HASTA, "phase": "Logstash",
                "message": "CSS rechazó el Logstash mientras creaba el OpenSearch: "
                           "se reintenta (unos 7 minutos)…"})
    lineas: list[str] = []
    rc = yield from _correr_apply(terraform_dir, [], _PCT_APPLY_HASTA, _PCT_APPLY_HASTA, lineas, plan=False)
    tf_lines[:] = lineas
    if rc is not None:
        errores = _errores_de_terraform(lineas)
        yield _sse({"type": "step", "name": "Reintento del Logstash", "ok": rc == 0, "reason": (
            "CSS rechazó el primer intento mientras creaba el OpenSearch (CSS.0001); "
            "al segundo se creó." if rc == 0 else
            ("; ".join(f"{d}: {m}" for d, m in errores.items()) or "".join(lineas)[-300:])[:400])})
    return rc


def _tfvars_sin_activar(terraform_dir: Path, slugs: list[str]) -> str:
    """Apaga `start_ingestion` de esos slugs en el tfvars del deploy y devuelve
    el texto original, para reponerlo después del apply."""
    ruta = terraform_dir / "deploy.auto.tfvars.json"
    original = ruta.read_text(encoding="utf-8")
    tfvars = json.loads(original)
    for s in slugs:
        if s in (tfvars.get("pipelines") or {}):
            tfvars["pipelines"][s]["start_ingestion"] = False
    ruta.write_text(json.dumps(tfvars, ensure_ascii=False, indent=2), encoding="utf-8")
    return original


# ── Las Cluster Routes, en la lista del progreso ────────────────────────────
# No son de Terraform (el provider no las expone): el backend las agrega por la
# API del CSS después del apply. Igual van en la lista, bajo CSS, desde el
# principio: sin la ruta a MaaS el agente conversacional no llega al modelo, y
# era el único paso del deploy que no se veía.
# Las filas de las rutas, con su nombre en un solo lugar: lo usan el anuncio
# (plan), las dos actualizaciones del deploy y la vista previa.
_RUTA_MAAS = ("rutas:maas", "Rutas del cluster · IPs de MaaS y NVIDIA")
_RUTA_FUENTES = ("rutas:fuentes", "Rutas del Logstash · IPs de las fuentes")


def _item_ruta(key: str, label: str, estado: str = "En espera", done: bool = False,
               error: bool = False) -> dict:
    item = {"key": key, "grupo": "css", "label": label, "percent": 100 if done else 0,
            "done": done, "estado": estado}
    if error:
        item["error"] = True
    return item


def _items_de_rutas(request: "TerraformDeployRequest") -> list[dict]:
    """Las rutas que va a agregar este deploy (solo la fase 1), en espera."""
    if request.start_ingestion:
        return []
    items = [_item_ruta(*_RUTA_MAAS)]
    if _case_source_ips(request):
        items.append(_item_ruta(*_RUTA_FUENTES))
    return items


def _aplicar_pasos(terraform_dir: Path, pasos: list[dict], tf_lines: list[str],
                   extras: list[dict] | None = None, vigia=None):
    """Corre los applies de `_pasos_del_apply` en orden; devuelve el código del
    último que corrió (None si se cortó la lectura). Si uno falla no sigue: no
    se activa una pipeline cuya configuración no quedó bien. `extras`: filas
    que no son de Terraform y van en la lista desde el plan. `vigia`: arma el
    vigía del arranque de las pipelines (`_vigia_de_activacion`); corre solo
    durante la activación."""
    returncode = 0
    for paso in pasos:
        original = (_tfvars_sin_activar(terraform_dir, paso["sin_activar"])
                    if paso["sin_activar"] else None)
        v = vigia() if (vigia and paso["args"] == [_TARGET_ACTIVACION]) else None
        try:
            if v:
                with v:
                    returncode = yield from _correr_apply(terraform_dir, paso["args"],
                                                          paso["desde"], paso["hasta"], tf_lines,
                                                          extras=extras, vigia=v)
            else:
                returncode = yield from _correr_apply(terraform_dir, paso["args"],
                                                      paso["desde"], paso["hasta"], tf_lines,
                                                      extras=extras)
        finally:
            # Pase lo que pase, el tfvars vuelve a decir lo que pidió el deploy.
            if original is not None:
                (terraform_dir / "deploy.auto.tfvars.json").write_text(original, encoding="utf-8")
        if returncode is None or returncode != 0:
            return returncode
    return returncode


def _eventos_de_linea(progreso: "progreso_tf.ProgresoApply", line: str, desde: float,
                      hasta: float, plan: bool = True, extras: list[dict] | None = None):
    """Los eventos SSE de una línea del apply: el global (`progress`), los
    componentes (`plan`, una vez) y el que cambió (`item`). Lo usan el deploy
    real y la vista previa, así la vista previa muestra exactamente esto."""
    for ev in progreso.linea(line):
        if ev["type"] == "apply":
            yield _sse({"type": "progress",
                        "percent": round(desde + (hasta - desde) * ev["fraccion"], 1),
                        "phase": ev["phase"], "message": ev["message"]})
        elif ev["type"] == "plan":
            # Los componentes, una vez (más lo que no es de Terraform).
            if plan:
                yield _sse({**ev, "items": ev["items"] + list(extras or [])})
        else:   # `item`: uno que cambió
            yield _sse(ev)


# CSS no acepta más de 5 configuraciones de Logstash "en verificación" a la vez
# ("CSS.5090 ... more than 5 configs in the checking state"). Terraform crea de
# a 10 en paralelo: con 10 casos la sexta en entrar se rechazaba. Cada alta
# espera a que CSS termine de verificarla, así que con 4 en paralelo nunca hay
# más de 4 verificándose (y queda margen si CSS tarda en liberar una).
_PARALELISMO_APPLY = 4
# Casos de "Activar los plugins" a la vez (pronósticos, anomalías y alertas
# de cada uno). Dos y no más: cada caso lanza sus backtests de a uno a
# propósito, porque un cluster de un nodo rechaza búsquedas de a cientos.
_CASOS_EN_PARALELO = 2


def _correr_apply(terraform_dir: Path, args: list[str], desde: float, hasta: float,
                  tf_lines: list[str], plan: bool = True, extras: list[dict] | None = None,
                  vigia=None):
    """Un `terraform apply`, streameado: eventos SSE mientras corre y, al
    final, el código de salida (None si se cortó la lectura). Con `plan=False`
    no reemplaza la lista de componentes de la pantalla (un apply dirigido que
    completa otro: sus recursos se actualizan en la lista que ya está).
    `vigia`: un `VigiaEnSegundoPlano` cuyos pasos salen entre línea y línea
    (Terraform imprime "Still creating…" cada 10 s mientras espera)."""
    progreso = progreso_tf.ProgresoApply(adicionales=len(extras or []))
    process = subprocess.Popen(
        ["terraform", "apply", "-auto-approve", "-input=false", "-no-color",
         f"-parallelism={_PARALELISMO_APPLY}", *args],
        cwd=terraform_dir,
        env=tfstate.tf_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    try:
        for line in process.stdout:
            tf_lines.append(line)
            # La línea cruda va al historial (evento `log`): antes se descartaba
            # salvo que el apply fallara, así que después no había forma de saber
            # qué hizo el apply. El stream del wizard filtra estos eventos.
            stripped = line.rstrip()
            if stripped:
                yield _sse({"type": "log", "source": "terraform apply", "message": stripped})
            yield from _eventos_de_linea(progreso, line, desde, hasta, plan, extras)
            for paso in (vigia.pendientes() if vigia else []):
                yield _sse({"type": "step", **paso})
    except Exception as exc:  # noqa: BLE001
        yield _sse({"type": "error", "message": f"Error leyendo terraform: {exc}"})
        return None
    finally:
        process.stdout.close()
        process.wait()
    for paso in (vigia.pendientes() if vigia else []):
        yield _sse({"type": "step", **paso})
    return process.returncode


# ── Credenciales en las respuestas ──────────────────────────────────────────
# El `.conf` de Logstash lleva las credenciales embebidas (las necesita para
# autenticarse contra OBS). Ese texto viajaba entero al navegador en
# `/terraform/status`, así que el SK salía del servidor aunque el resto del
# esfuerzo fuera evitarlo. Se enmascara al salir y se repone al volver: el token
# es fijo, así que la operación es reversible con las credenciales de la cuenta.
_CONF_MASK = "••••••••"
_CONF_SECRET_KEYS = ("secret_access_key", "access_key_id", "jdbc_password",
                     "ssl_truststore_password", "sasl_password", "password")
_CONF_SECRET_RE = re.compile(
    r'((?:' + "|".join(_CONF_SECRET_KEYS) + r')\s*=>\s*)(["\'])(?:(?!\2).)*\2')
# Solo las de OBS: son las únicas que el servidor puede reponer SIEMPRE (salen de
# la cuenta o del body). Se usa donde el `.conf` no tiene una versión guardada
# contra la cual restaurar — el preview de una pipeline que todavía no se
# desplegó. Enmascarar ahí la password de Kafka la perdería para siempre.
_CONF_OBS_RE = re.compile(
    r'((?:secret_access_key|access_key_id)\s*=>\s*)(["\'])(?:(?!\2).)*\2')


def mask_conf(conf: str) -> str:
    """Reemplaza TODOS los valores secretos del `.conf` por el token de enmascarado."""
    if not conf:
        return conf or ""
    return _CONF_SECRET_RE.sub(lambda m: f'{m.group(1)}"{_CONF_MASK}"', conf)


def mask_obs_creds(conf: str) -> str:
    """Enmascara solo el AK/SK de OBS, dejando el resto del `.conf` intacto."""
    if not conf:
        return conf or ""
    return _CONF_OBS_RE.sub(lambda m: f'{m.group(1)}"{_CONF_MASK}"', conf)


def mask_text(text: str, secrets: list[str] | tuple[str, ...] = ()) -> str:
    """Tapa secretos en un texto cualquiera: la salida de Terraform, un error.

    Dos capas. La del `.conf` (`_CONF_SECRET_RE`): un plan que muestra el diff
    de `conf_content` trae `access_key_id => "HPUA..."` línea por línea, y ese
    regex ya matchea eso. Y la de los literales: los valores que el request
    conoce (AK, SK, password, secretos de las fuentes), estén donde estén — un
    `Error: ... con AK HPUA...` no tiene forma de `clave => "valor"`.
    Pasó: el log de un deploy real, guardado en Actividad con botón Copiar,
    tenía las tres credenciales en claro.
    """
    if not text:
        return text or ""
    out = _CONF_SECRET_RE.sub(lambda m: f'{m.group(1)}"{_CONF_MASK}"', text)
    # De más largo a más corto: si un secreto contiene a otro, el largo primero.
    for s in sorted({s for s in secrets if s and len(s) >= 4}, key=len, reverse=True):
        out = out.replace(s, _CONF_MASK)
    return out


def _deploy_secret_literals(request: "TerraformDeployRequest") -> list[str]:
    """Los valores que un deploy conoce y que NUNCA tienen que salir por el stream."""
    out = [request.obs_access_key, request.obs_secret_key, request.opensearch_password]
    try:
        out.extend(_pipeline_secrets(request))
    except Exception:  # noqa: BLE001 — la máscara no puede tumbar el deploy
        pass
    return [s for s in out if s and len(s) >= 4]


def _mask_sse(raw: str, secrets: list[str]) -> str:
    """Enmascara `message` y `reason` de un evento SSE ya serializado. Si no
    parsea como evento, se enmascara el string entero."""
    if not raw.startswith("data: "):
        return mask_text(raw, secrets)
    try:
        ev = json.loads(raw[len("data: "):])
    except (ValueError, TypeError):
        return mask_text(raw, secrets)
    if not isinstance(ev, dict):
        return raw
    for k in ("message", "reason"):
        if isinstance(ev.get(k), str):
            ev[k] = mask_text(ev[k], secrets)
    return _sse(ev)


def unmask_conf(conf: str, ak: str = "", sk: str = "", reference: str = "") -> str:
    """Repone en el `.conf` los secretos que se enmascararon al enviarlo.

    El front reenvía como `pipeline_conf` el mismo `.conf` que recibió (un
    redeploy después de un refresh, o el preview del paso 4): sin reponer, se
    desplegaría un pipeline con bullets por credenciales.

    Dos caminos, en orden:

    1. Con `reference` (el `.conf` REAL que guardó el deploy anterior): si
       enmascararlo da exactamente lo que llegó, el front no lo editó y se
       devuelve el original. Restaura TODO —también la password de Kafka o de
       JDBC, que el servidor no puede reconstruir de otra fuente.
    2. Sin referencia (o con el `.conf` editado a mano): se reponen las
       credenciales de OBS, que son las que la cuenta sí conoce. Un secreto de
       otro plugin quedaría enmascarado; por eso el `.conf` que el front puede
       editar se enmascara solo cuando hay una referencia de dónde volver.
    """
    if not conf or _CONF_MASK not in conf:
        return conf or ""
    if reference and mask_conf(reference) == conf:
        return reference
    import maas_integrator as _mi
    ak, sk = _mi.resolve_obs_creds(ak, sk)
    out = conf.replace(f'access_key_id => "{_CONF_MASK}"', f'access_key_id => "{ak}"')
    out = out.replace(f'secret_access_key => "{_CONF_MASK}"', f'secret_access_key => "{sk}"')
    return out


def _sse(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def _propuesta_de_seguridad(caso: "PipelineCase") -> "tuple[dict | None, list[str]]":
    """(las reglas que propuso el Builder, lo apagado en el paso 2) de un caso:
    las del body o, si el body se rearmó sin ellas (un redeploy tras un F5),
    las del caso guardado. Sin reglas o con Security Analytics apagado: None."""
    guardado = custom_cases.get_case(caso.slug) or {}
    excluir = list(caso.excluir or guardado.get("excluir") or [])
    propuesta = caso.seguridad or guardado.get("seguridad") or None
    if not propuesta or "security_analytics" in excluir:
        return None, excluir
    return propuesta, excluir


def _spec_de_seguridad_del_caso(caso: "PipelineCase", propuesta: dict) -> dict:
    """La spec `security` del caso, con los meses del dataset (sus índices se
    crean antes que los detectores: ver `seguridad.indices_mensuales`)."""
    import seguridad_derivada

    texto = caso.log_file_content
    if not texto:
        ruta = custom_cases.dataset_path(caso.slug)
        texto = ruta.read_text(encoding="utf-8", errors="replace") if ruta else ""
    meses = seguridad_derivada.meses_del_dataset(texto, caso.fields or [])
    return seguridad_derivada.spec_del_caso(caso.slug, propuesta, meses)


def _specs_de_seguridad(terraform_dir: "Path | None" = None) -> dict:
    """slug → spec de Security Analytics: la de las verticales curadas y la de
    cada dataset nuevo desplegado (la que guardó el deploy en el registro)."""
    specs = dict(verticals.security_specs())
    for slug, entrada in _read_pipelines_registry(terraform_dir or _active_terraform_dir()).items():
        if slug not in specs and (entrada or {}).get("seguridad") and "security_analytics" not in _excluidos(entrada):
            specs[slug] = entrada["seguridad"]
    return specs


def _caso_solo_como_lista(request: "TerraformDeployRequest") -> None:
    """Un dataset nuevo con reglas de Security Analytics desplegado SOLO (el
    asistente con un caso elegido no manda `cases`) pasa al camino de la lista
    de casos: es el que lleva su plan de seguridad al registro y su índice al
    formato mensual. Por el de una pipeline el caso quedaba sin Security
    Analytics y nadie se enteraba (visto en la ECS con dos datasets nuevos
    agregados de a uno). Los curados y los que no tienen reglas siguen igual."""
    if request.cases:
        return
    slug = (request.pipeline_slug or "").strip() or _slug_from_index(request.opensearch_index)
    guardado = (custom_cases.get_case(slug) or {}) if slug else {}
    if not guardado.get("seguridad") or "security_analytics" in (request.excluir or guardado.get("excluir") or []):
        return
    request.cases = [PipelineCase(
        slug=slug, raw_log=request.raw_log, filter_code=guardado.get("filter_code") or "",
        fields=request.fields or guardado.get("fields") or [], index_name=request.opensearch_index,
        obs_prefix=request.obs_prefix, read_existing_bucket=request.read_existing_bucket,
        log_file_content=request.log_file_content,
        excluir=list(request.excluir or []), retencion_dias=request.retencion_dias or 0)]


def _casos_de_seguridad_al_indice_mensual(request: "TerraformDeployRequest") -> None:
    """Los casos con Security Analytics escriben `<caso>-%{+YYYY_MM}` (ver
    `seguridad.FORMATO_DEL_MES`). Se fuerza acá, y no solo en el front, porque
    el body de un entorno ya desplegado se rearma del registro del deploy, que
    puede traer el `%{+YYYY.MM}` de antes."""
    import seguridad

    _caso_solo_como_lista(request)
    specs = verticals.security_specs()
    for caso in request.cases or []:
        v = verticals.get_vertical(caso.slug) if caso.slug in specs else None
        if v and v.get("index_base"):
            caso.index_name = seguridad.indice_de_salida(v["index_base"])
        elif _propuesta_de_seguridad(caso)[0]:
            base = (caso.index_name or "").split("%{")[0].rstrip("-._") or caso.slug
            caso.index_name = seguridad.indice_de_salida(base)


def _inventario_huawei(ak: str, sk: str, state: dict) -> dict:
    """Lo que hay en Huawei para comparar con el state (solo lectura): los
    clusters CSS de la cuenta, las reglas DNAT del NAT gateway del state y las
    configuraciones del cluster Logstash del entorno (el del state o, si no
    está, el que tenga su nombre)."""
    import requests
    import recuperacion
    from huaweicloudsdkcore.auth.credentials import BasicCredentials
    from huaweicloudsdkcore.sdk_request import SdkRequest
    from huaweicloudsdkcore.signer.signer import Signer
    from huaweicloudsdkcss.v1 import ListClustersDetailsRequest

    pid, region = get_huawei_project_id(), get_region()
    cred = BasicCredentials(ak, sk, pid)
    css = _cliente_css(ak, sk)
    clusters = [{"id": c.id, "name": c.name, "status": str(c.status), "subnet_id": getattr(c, "subnet_id", "") or ""}
                for c in (css.list_clusters_details(ListClustersDetailsRequest(limit=100)).clusters or [])]
    actual = {d: a for d, _k, a, _s in recuperacion.instancias(state)}
    reglas: list[dict] = []
    gw = (actual.get("huaweicloud_nat_gateway.nat") or {}).get("id", "")
    if gw:
        host, ruta = f"nat.{region}.myhuaweicloud.com", f"/v2/{pid}/dnat_rules"
        firmado = Signer(cred).sign(SdkRequest(
            method="GET", schema="https", host=host, resource_path=ruta,
            query_params=[("nat_gateway_id", gw), ("limit", "100")],
            header_params={"Content-Type": "application/json", "X-Project-Id": pid}, body=""))
        r = requests.get(f"https://{host}{ruta}?nat_gateway_id={gw}&limit=100", headers=firmado.header_params, timeout=30)
        if r.status_code == 200:
            reglas = [{"id": d.get("id"), "external_service_port": d.get("external_service_port")}
                      for d in (r.json() or {}).get("dnat_rules", [])]
    confs: list[str] = []
    pipelines: dict[str, str] = {}
    ls_id = (actual.get("huaweicloud_css_logstash_cluster.logstash_cluster") or {}).get("id") or next(
        (c["id"] for c in clusters if c["name"].endswith("-logstash")), "")
    if ls_id:
        try:
            confs = _confs_de_logstash(css, ls_id)
        except Exception as exc:  # noqa: BLE001 — sin la lista, no se importan configuraciones
            print(f"[recuperar] no se pudieron listar las configuraciones de Logstash: {exc!r}")
        try:
            pipelines = _estados_de_pipelines(css, ls_id)
        except Exception as exc:  # noqa: BLE001 — sin estados, la activación marcada no se desmarca
            print(f"[recuperar] no se pudo leer el estado de las pipelines: {exc!r}")
    return {"clusters": clusters, "reglas_dnat": reglas, "confs_logstash": confs, "pipelines": pipelines}


def _cliente_css(ak: str, sk: str):
    from huaweicloudsdkcore.auth.credentials import BasicCredentials
    from huaweicloudsdkcore.region.region import Region
    from huaweicloudsdkcss.v1 import CssClient

    pid, region = get_huawei_project_id(), get_region()
    return CssClient.new_builder().with_credentials(BasicCredentials(ak, sk, pid)).with_region(
        Region(region, f"https://css.{region}.myhuaweicloud.com")).build()


# CSS lista las pipelines y las configuraciones de un Logstash de a 10 si no se
# le pide otra cosa, y cada lista cuenta el `offset` distinto: las pipelines
# desde 0, las configuraciones desde 1 (con 0 responde CSS.0001). Con 11 casos,
# sin paginar, una de las 11 no aparecía.
_PAGINA_CSS = 100


def _estados_de_pipelines(css, ls_id: str) -> dict[str, str]:
    """nombre → status de TODAS las pipelines del cluster Logstash (`working`, `failed`…)."""
    from huaweicloudsdkcss.v1 import ListPipelinesRequest

    estados: dict[str, str] = {}
    while True:
        antes = len(estados)
        pagina = css.list_pipelines(ListPipelinesRequest(
            cluster_id=ls_id, offset=str(antes), limit=str(_PAGINA_CSS))).pipelines or []
        estados.update({p.name: str(p.status or "") for p in pagina})
        if len(pagina) < _PAGINA_CSS or len(estados) == antes:
            return estados


def _confs_de_logstash(css, ls_id: str) -> list[str]:
    """Los nombres de TODAS las configuraciones del cluster Logstash."""
    from huaweicloudsdkcss.v1 import ListConfsRequest

    nombres: list[str] = []
    while True:
        r = css.list_confs(ListConfsRequest(cluster_id=ls_id, offset=str(len(nombres) + 1),
                                            limit=str(_PAGINA_CSS)))
        pagina = [c.name for c in (r.confs or [])]
        nombres += pagina
        if len(pagina) < _PAGINA_CSS or len(nombres) >= (r.total_size or 0):
            return nombres


def _logstash_del_entorno(request, terraform_dir: Path):
    """`(cliente CSS, id del cluster Logstash, nombres de las pipelines activas)`
    del entorno, o None si no hay con qué mirar (sin credenciales, sin cluster
    Logstash en el state o nada activo)."""
    import recuperacion
    import vigia_logstash

    ak, sk = getattr(request, "obs_access_key", ""), getattr(request, "obs_secret_key", "")
    if not (ak and sk):
        return None
    try:
        state = tfstate.read_state(terraform_dir)
        actual = {d: a for d, _k, a, _s in recuperacion.instancias(state)}
        ls_id = (actual.get("huaweicloud_css_logstash_cluster.logstash_cluster") or {}).get("id", "")
        tfvars = json.loads((terraform_dir / "deploy.auto.tfvars.json").read_text(encoding="utf-8"))
        nombres = vigia_logstash.nombres_activos(tfvars)
        if not (ls_id and nombres):
            return None
        return _cliente_css(ak, sk), ls_id, nombres
    except Exception as exc:  # noqa: BLE001 — es una ayuda: sin esto, el deploy sigue como siempre
        print(f"[logstash] no se pudo leer el entorno: {exc!r}")
        return None


def _vigia(css, ls_id: str, nombres: list[str]):
    import vigia_logstash

    def arrancar(nombres_):
        from huaweicloudsdkcss.v1 import StartPipelineReq, StartPipelineRequest
        css.start_pipeline(StartPipelineRequest(cluster_id=ls_id, body=StartPipelineReq(names=list(nombres_))))

    return vigia_logstash.Vigia(lambda: _estados_de_pipelines(css, ls_id), arrancar, nombres)


def _vigia_de_activacion(request, terraform_dir: Path):
    """El vigía del arranque de las pipelines (ver `vigia_logstash`) para la
    activación que está por correr, o None si no hay con qué mirar."""
    import vigia_logstash

    entorno = _logstash_del_entorno(request, terraform_dir)
    return vigia_logstash.VigiaEnSegundoPlano(_vigia(*entorno)) if entorno else None


def _arrancar_las_que_faltan(request, terraform_dir: Path):
    """Después de la activación: arranca las pipelines activas que CSS todavía
    no corre (ver `vigia_logstash.arrancar_las_que_faltan`) y emite sus pasos.
    Devuelve las que no quedaron corriendo (vacía si todo bien)."""
    import vigia_logstash
    from huaweicloudsdkcss.v1 import StartHotPipelineRequest, StartHotPipelineRequestBody

    entorno = _logstash_del_entorno(request, terraform_dir)
    if not entorno:
        return []
    css, ls_id, nombres = entorno

    def arrancar_una(nombre):
        css.start_hot_pipeline(StartHotPipelineRequest(
            cluster_id=ls_id, body=StartHotPipelineRequestBody(name=nombre, keep_alive=False)))

    pasos = vigia_logstash.arrancar_las_que_faltan(lambda: _estados_de_pipelines(css, ls_id), arrancar_una,
                                                   nombres, vigia=_vigia(css, ls_id, nombres))
    while True:
        try:
            paso = next(pasos)
        except StopIteration as fin:
            return fin.value
        yield _sse({"type": "step", **paso})


def _recuperar_deploy_cortado(request, terraform_dir: Path):
    """Antes de un apply: si un deploy anterior se cortó a la mitad, adopta lo
    que Huawei llegó a crear y el state no tiene (`terraform import`) y desmarca
    los clusters sanos que quedaron como mal creados (`terraform untaint`). Así
    el usuario solo vuelve a tocar el mismo botón. Emite un `step` por pieza."""
    import recuperacion

    ak, sk = getattr(request, "obs_access_key", ""), getattr(request, "obs_secret_key", "")
    if not (ak and sk):
        return
    try:
        state = tfstate.read_state(terraform_dir)
        if not recuperacion.instancias(state):
            return
        inv = _inventario_huawei(ak, sk, state)
    except Exception as exc:  # noqa: BLE001 — es una ayuda: si no se puede mirar, se sigue como siempre
        print(f"[recuperar] no se pudo comparar con Huawei: {exc!r}")
        return
    registro = _read_pipelines_registry(terraform_dir)
    importar = recuperacion.a_importar(
        state, proyecto=getattr(request, "project_name", "") or "log-analytics",
        subnet_id=_huawei_infra_tfvars().get("subnet_id", ""), reglas_dnat=inv["reglas_dnat"],
        clusters=inv["clusters"], confs_logstash=inv["confs_logstash"], pipelines=list(registry_slugs(registro, request)),
        reusa_opensearch=bool(getattr(request, "existing_opensearch_endpoint", "")))
    desmarcar = recuperacion.a_desmarcar(state, {c["id"]: c["status"] for c in inv["clusters"]},
                                         inv.get("pipelines"))
    for paso in importar + desmarcar:
        args = ["import", "-input=false", "-no-color", paso["direccion"], paso["id"]] if "id" in paso \
            else ["untaint", "-no-color", paso["direccion"]]
        r = subprocess.run(["terraform", *args], cwd=terraform_dir, env=tfstate.tf_env(),
                           capture_output=True, text=True, timeout=300)
        accion = "adoptado" if "id" in paso else "desmarcado (estaba sano)"
        yield _sse({"type": "step", "name": f"Recuperar deploy cortado · {paso['que']}", "ok": r.returncode == 0,
                    "reason": accion if r.returncode == 0 else ((r.stderr or r.stdout or "")[-300:])})


def registry_slugs(registro: dict, request) -> list[str]:
    """Los slugs de las pipelines del entorno: los del pedido y los del registro."""
    slugs = [c.slug for c in (getattr(request, "cases", None) or [])]
    return list(dict.fromkeys(slugs + list(registro)))


def _deploy_stream_gen(request: TerraformDeployRequest, terraform_dir: Path,
                       logstash_flavor: str | None, opensearch_flavor: str | None):
    """Generador que corre el deploy y emite eventos SSE con progreso real.

    Es un envoltorio: TODO evento del generador crudo pasa por `_mask_sse`
    antes de salir. Un solo punto, en vez de acordarse en cada `yield`: el log
    de un deploy real mostró AK, SK y password en claro porque el plan de
    Terraform imprime el diff del `.conf`. Además, al terminar —como sea—
    borra `deploy.auto.tfvars.json`, que lleva los `.conf` en claro más las
    credenciales, y que el comentario de `_prepare_deploy_tfvars` prometía
    borrar desde siempre sin que nadie lo hiciera. Lo que el destroy necesita
    (creds + IDs de infra) vive en `destroy.auto.tfvars.json`.
    """
    _casos_de_seguridad_al_indice_mensual(request)
    secrets = _deploy_secret_literals(request)
    # El porcentaje global nunca baja, lo emita quien lo emita. Los tramos de
    # cada paso ya están en orden (`_PCT_*`), pero esto es lo que garantiza que
    # un paso nuevo con un número a mano no vuelva a hacer bailar la barra.
    maximo = 0.0
    try:
        for raw in _deploy_stream_gen_raw(request, terraform_dir, logstash_flavor,
                                          opensearch_flavor, secrets):
            ev = _mask_sse(raw, secrets)
            if ev.startswith('data: {"type": "progress"'):
                try:
                    d = json.loads(ev[len("data: "):])
                except ValueError:
                    d = None
                if d and isinstance(d.get("percent"), (int, float)):
                    if d["percent"] < maximo:
                        d["percent"] = maximo
                        ev = _sse(d)
                    maximo = max(maximo, float(d["percent"]))
            yield ev
    finally:
        try:
            (terraform_dir / "deploy.auto.tfvars.json").unlink(missing_ok=True)
        except OSError as exc:
            print(f"[deploy] no se pudo borrar deploy.auto.tfvars.json: {exc!r}", flush=True)


def _deploy_stream_gen_raw(request: TerraformDeployRequest, terraform_dir: Path,
                           logstash_flavor: str | None, opensearch_flavor: str | None,
                           secrets: list[str]):
    """El deploy de verdad. No lo llames directo: `_deploy_stream_gen` enmascara."""
    import concurrent.futures

    # ── Pre-flight: la infra Huawei (vpc/subnet/sg/az) tiene que venir de ⚙
    # Configuración o del terraform.tfvars estático. Si falta, cortamos con un
    # mensaje claro en vez de dejar que `terraform apply` explote con
    # "No value for required variable" (críptico). El tfvars estático NO está en
    # la imagen Docker (tiene secretos) → en el contenedor hay que usar ⚙. ──
    _hw = get_huawei_settings()
    _tfvars_static = (terraform_dir / "terraform.tfvars").exists()
    _missing_infra = [f for f in ("vpc_id", "subnet_id", "security_group_id", "availability_zone")
                      if not _hw.get(f)]
    if _missing_infra and not _tfvars_static:
        yield _sse({"type": "error", "message":
            "Falta configurar la cuenta Huawei en ⚙ Configuración: VPC, subnet, security group y "
            "availability zone. Sin esos IDs el deploy no puede crear los clusters CSS. "
            "Campos faltantes: " + ", ".join(_missing_infra) + "."})
        return

    yield _sse({"type": "progress", "percent": 1, "phase": "Preparando",
                "message": "Escribiendo configuración…"})

    # Antes de escribir nada: un caso con origen propio lee de SU bucket, diga lo
    # que diga el body. Va acá —y no en el endpoint— porque también corre para el
    # deploy como job, y porque `_do_obs_upload`, más abajo, decide qué NO subir
    # mirando `case.obs_bucket`.
    for nota in _force_case_own_source(request):
        print(f"[deploy-stream] origen propio corregido: {nota}")
        yield _sse({"type": "log", "message": f"Origen del caso corregido: {nota}"})

    # Lo que el lint sospecha pero no afirma (un patrón grok que no está en
    # nuestra lista): frenar el deploy por eso sería peor que dejarlo pasar, pero
    # si después no entra un documento, esta línea es la primera que hay que
    # mirar.
    for aviso in _avisos_de_conf(request):
        yield _sse({"type": "log", "message": f"Aviso del configuration file: {aviso}"})

    # ── Setup: pipeline.conf + registry + tfvars ──────────────────────────────
    # El registro de ANTES: para "Iniciar ingesta", decir si las configuraciones
    # cambiaron desde el último deploy (y si no, arrancar sin re-verificarlas).
    previo = _read_pipelines_registry(terraform_dir) if request.start_ingestion else {}
    try:
        registry = _prepare_deploy_tfvars(request, terraform_dir)
    except Exception as exc:
        yield _sse({"type": "error", "message": f"Error en setup: {exc}"})
        return

    # ── FASE 2 (start_ingestion): limpiar índices; sin OBS upload ──────────
    obs_executor = None
    obs_future = None
    if request.start_ingestion:
        if request.clear_indices:
            yield _sse({"type": "progress", "percent": 3, "phase": "Limpiando índices",
                        "message": "Limpiando índices previos…"})
            ya_ingerian = {s for s, v in previo.items() if (v or {}).get("start_ingestion")}
            limpiados: list[str] = []
            try:
                limpiados = _clear_case_indices(request, _cluster_with_public_access(terraform_dir), ya_ingerian) or []
            except Exception as exc:
                print(f"[deploy-stream] clear-index falló (best-effort): {exc!r}")
            # Los datos cambian: las preguntas de búsqueda que se armaron con los
            # de antes ya no valen (no hay otro momento en que se rehagan).
            _olvidar_preguntas_por_significado(terraform_dir, limpiados)
        # Security Analytics: sus índices y sus detectores, ANTES de que Logstash
        # arranque (el detector solo sigue a un índice que ya existía).
        yield from _preparar_seguridad_para_ingesta(request, terraform_dir)
    else:
        yield _sse({"type": "progress", "percent": 2, "phase": "Subiendo logs",
                    "message": "Subiendo datos a OBS…"})
        obs_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        obs_future = obs_executor.submit(_do_obs_upload, request)

    # ── terraform init (si hace falta) ────────────────────────────────────
    # `-no-color` en init/apply/destroy: Terraform colorea aunque no haya
    # terminal, y el error llegaba al front con los `[31m` adentro.
    try:
        init_extra = _backend_init_args(terraform_dir)
    except tfstate.BackendIncompleto as exc:
        # Bucket de state sin credenciales. Antes esto caía a "local" en silencio
        # y migraba el state de OBS al disco; ahora se corta acá y se dice.
        yield _sse({"type": "step", "name": "Backend del state", "ok": False, "reason": str(exc)[:300]})
        yield _sse({"type": "error", "message": str(exc)})
        return
    if init_extra is not None:
        yield _sse({"type": "progress", "percent": 3, "phase": "Terraform init",
                    "message": ("Migrando el estado a OBS…" if init_extra
                                else "Descargando provider HuaweiCloud…")})
        init_result = subprocess.run(
            ["terraform", "init", "-input=false", "-no-color", *init_extra],
            cwd=terraform_dir, env=tfstate.tf_env(), capture_output=True, text=True, timeout=180,
        )
        for ln in (init_result.stdout or "").splitlines():
            yield _sse({"type": "log", "source": "terraform init", "message": ln})
        if init_result.returncode != 0:
            err = init_result.stderr or init_result.stdout or "terraform init falló"
            print("[terraform init FALLÓ]\n" + mask_text(err, secrets), flush=True)
            for ln in err.splitlines():
                yield _sse({"type": "log", "level": "error", "source": "terraform init", "message": ln})
            yield _sse({"type": "step", "name": "terraform init", "ok": False, "reason": err[-300:]})
            yield _sse({"type": "error", "message": "terraform init falló:\n" + err[-1500:]})
            return
        yield _sse({"type": "step", "name": "terraform init", "ok": True})

    # ── state que quedó sin subir ────────────────────────────────────────
    # Si el apply anterior creó recursos pero no pudo guardar el state, está en
    # errored.tfstate. Subirlo ANTES de aplicar es lo único que evita que este
    # apply cree un segundo par de clusters. Si no se puede subir, no se sigue.
    ok_push, detalle_push = tfstate.push_errored_state(terraform_dir)
    if detalle_push:
        yield _sse({"type": "log", "level": "" if ok_push else "error",
                    "source": "terraform state push", "message": detalle_push})
    if not ok_push:
        yield _sse({"type": "step", "name": "Recuperar el state anterior", "ok": False,
                    "reason": detalle_push[-300:]})
        yield _sse({"type": "error", "message": (
            "Quedó un state sin subir de un deploy anterior (errored.tfstate) y no se "
            "pudo recuperar. No se aplica nada: un apply ahora crearía los clusters de "
            "nuevo, con los anteriores facturando sin state.\n" + detalle_push[-1500:])})
        return
    if detalle_push:
        yield _sse({"type": "step", "name": "Recuperar el state anterior", "ok": True})

    # ── un deploy anterior cortado a la mitad ────────────────────────────
    # Lo que Huawei llegó a crear sin quedar en el state se adopta, y lo sano
    # que quedó marcado como mal creado se desmarca: reintentar alcanza.
    yield from _recuperar_deploy_cortado(request, terraform_dir)

    # ── terraform apply (streaming línea por línea) ──────────────────────
    yield _sse({"type": "progress", "percent": 5, "phase": "Terraform apply",
                "message": "Aplicando infraestructura…"})

    slugs = ([c.slug for c in request.cases] if request.cases else
             [(request.pipeline_slug or "").strip() or _slug_from_index(request.opensearch_index)])
    en_state = _configuraciones_en_state(terraform_dir) if request.start_ingestion else None
    pasos = _pasos_del_apply(request.start_ingestion, previo, registry, slugs, en_state)
    if request.start_ingestion:
        directo = len(pasos) == 1
        yield _sse({"type": "step", "name": "Arranque de la ingesta", "ok": True, "reason": (
            "Directo: las configuraciones ya están verificadas y no cambiaron, se activan sin "
            "volver a verificarlas." if directo else
            "En dos pasos: primero se crean o actualizan las configuraciones (CSS las verifica) "
            "y después se activan.")})

    tf_lines: list[str] = []
    returncode = yield from _aplicar_pasos(terraform_dir, pasos, tf_lines,
                                           extras=_items_de_rutas(request),
                                           vigia=lambda: _vigia_de_activacion(request, terraform_dir))
    returncode = yield from _reintentar_el_logstash(terraform_dir, pasos, returncode, tf_lines)
    if returncode is None:
        return                # la lectura se cortó: el error ya salió

    apply_failed = returncode != 0
    errores_tf = _errores_de_terraform(tf_lines) if apply_failed else {}
    yield _sse({"type": "step", "name": "terraform apply", "ok": not apply_failed,
                "reason": ("; ".join(f"{d}: {m}" for d, m in errores_tf.items())[:400]
                           or "".join(tf_lines)[-300:]) if apply_failed else ""})
    if apply_failed:
        tail = "".join(tf_lines)[-3000:]
        print("[terraform apply FALLÓ]\n" + mask_text(tail, secrets), flush=True)   # docker compose logs

    # Después de TODO apply (también "Iniciar ingesta"): así un entorno que quedó
    # sin DNAT se repara solo la próxima vez que se toca.
    sin_dnat = yield from _asegurar_dnat(terraform_dir, _beats_port(request) > 0, tf_lines)

    # Una configuración que CSS rechaza no llega a existir: se dice cuál y por
    # qué, y queda anotada en el registro para que la tarjeta no la muestre
    # "En pausa" como si solo faltara arrancarla.
    rechazadas = _configuraciones_rechazadas(errores_tf)
    for slug, motivo in rechazadas.items():
        yield _sse({"type": "step", "name": f"Configuración · {slug}", "ok": False, "reason": motivo})
    _anotar_rechazos(terraform_dir, rechazadas, list(registry))
    if apply_failed and request.start_ingestion:
        # En "Iniciar ingesta" el entorno ya existe: si el apply falló no
        # arrancó nada. Antes se seguía y se esperaban documentos dos minutos,
        # para terminar mandando a revisar el bucket y el filtro.
        yield _sse({"type": "error", "message": (
            "No se pudo iniciar la ingesta. " + " · ".join(f"{s}: {m}" for s, m in rechazadas.items())
            if rechazadas else
            "No se pudo iniciar la ingesta: terraform apply falló.\n" + "".join(tf_lines)[-1200:])})
        return
    if request.start_ingestion:
        # Terraform solo crea la activación: las que se suman a una que ya
        # existía las arranca la plataforma (ver la activación en main.tf).
        faltaron = yield from _arrancar_las_que_faltan(request, terraform_dir)
        if faltaron:
            yield _sse({"type": "error", "message": (
                f"No arrancaron {len(faltaron)} pipelines: {', '.join(faltaron)}. Las demás quedaron "
                "corriendo: volvé a tocar \"Iniciar ingesta\" y se reintentan solo esas.")})
            return

    # ── terraform output ─────────────────────────────────────────────────
    # Se lee INCLUSO si el apply falló: un apply parcial igual guarda estado, así
    # detectamos si el cluster se creó a pesar del error (típ. falló solo una regla
    # de SG que ya existía) y no descartamos un entorno que quedó levantado.
    yield _sse({"type": "progress", "percent": _PCT_OUTPUTS, "phase": "Outputs",
                "message": "Obteniendo endpoints…"})
    output_result = subprocess.run(
        ["terraform", "output", "-json"],
        cwd=terraform_dir, env=tfstate.tf_env(), capture_output=True, text=True, timeout=30,
    )
    if not apply_failed and output_result.returncode != 0:
        yield _sse({"type": "error", "message": output_result.stderr or "terraform output falló"})
        return
    try:
        tf_outputs = json.loads(output_result.stdout) if output_result.returncode == 0 else {}
    except Exception:
        tf_outputs = {}

    cluster_created = bool((tf_outputs.get("opensearch_cluster_id") or {}).get("value")
                           or (tf_outputs.get("opensearch_endpoint") or {}).get("value"))
    if apply_failed and not cluster_created:
        # Falla real (el cluster no llegó a crearse) → error.
        yield _sse({"type": "error", "message": "terraform apply falló:\n" + tail[-1500:]})
        return
    if apply_failed:
        # El cluster SÍ se creó: el apply falló en algo secundario. Registramos el
        # entorno y avisamos, en vez de tirar todo abajo y dejar recursos
        # huérfanos. El aviso nombra lo que falló: antes decía siempre "una regla
        # de security group", y cuando lo que faltaba era una DNAT mandaba a
        # buscar en el lugar equivocado.
        reparadas = {f"huaweicloud_nat_dnat_rule.{n}[0]" for n in _DNAT_DE if n not in sin_dnat}
        pendientes = [d for d in errores_tf if d not in reparadas and not _CONF_CON_ERROR.match(d)]
        if rechazadas:
            yield _sse({"type": "progress", "percent": _PCT_OUTPUTS, "phase": "Aviso",
                        "message": "Los clusters quedaron creados, pero CSS rechazó el "
                                   "configuration file de " + ", ".join(rechazadas)
                                   + ": esa pipeline no existe hasta corregirlo. Detalle en Actividad."})
        if pendientes:
            yield _sse({"type": "progress", "percent": _PCT_OUTPUTS, "phase": "Aviso",
                        "message": "El entorno se creó, pero fallaron: " + ", ".join(pendientes)
                                   + ". El detalle está en Actividad."})
    if sin_dnat:
        yield _sse({"type": "progress", "percent": _PCT_OUTPUTS, "phase": "Aviso",
                    "message": "Faltan las reglas DNAT de "
                               + ", ".join(_DNAT_DE.get(n, n) for n in sin_dnat)
                               + ": la plataforma no llega al cluster, así que el index template "
                                 "y los dashboards van a fallar. Volvé a desplegar o tocá "
                                 "«Iniciar ingesta» para reintentarlas; el error está en Actividad."})

    # ── Verificar OBS upload (best-effort) ───────────────────────────────
    if obs_future is not None:
        try:
            obs_future.result()
            yield _sse({"type": "step", "name": "Subida de logs a OBS", "ok": True})
        except Exception as exc:
            # Antes esto moría en un print: el deploy salía "ok" pero el cluster
            # quedaba sin datos y no había rastro del motivo.
            print(f"[deploy-stream] OBS upload falló (best-effort): {exc!r}")
            yield _sse({"type": "step", "name": "Subida de logs a OBS", "ok": False,
                        "reason": str(exc)[:300]})
        obs_executor.shutdown()

    # ── Post-deploy: marker + artifact ───────────────────────────────────
    yield _sse({"type": "progress", "percent": _PCT_FINALIZANDO, "phase": "Finalizando",
                "message": "Guardando estado del deploy…"})
    _write_platform_marker(terraform_dir, _effective_project_name(request, terraform_dir))
    _write_index_template_artifact(terraform_dir, request)

    cluster = _read_opensearch_cluster_from_state(terraform_dir)
    _overlay_public_endpoints(cluster, tf_outputs or {})

    # Cluster Routes del CSS → salida a MaaS (el agente) y a NVIDIA (los vectores
    # de la búsqueda híbrida), en el mismo paso: así "Activar los plugins" ya la
    # encuentra. Son IPs fijas y no abren nada hacia adentro; el paso 3 las
    # vuelve a asegurar (idempotente) por si el deploy no pudo. Solo en
    # provisión (cluster nuevo). Best-effort. (Este es el path REAL del deploy —
    # el frontend usa /deploy-stream, no /terraform/deploy.)
    if not request.start_ingestion:
        yield _sse({"type": "item", **_item_ruta(*_RUTA_MAAS, "Configurando")})
        try:
            cluster_id = (tf_outputs.get("opensearch_cluster_id") or {}).get("value", "")
            r = _add_css_cluster_routes(
                cluster_id, request.obs_access_key, request.obs_secret_key,
                get_huawei_project_id(), ips=_maas_route_ips() + list(busqueda.PROVEEDOR["ips"]),
            )
            print(f"[css-routes] resultado: {r}")
            ok_maas, motivo_maas = not r.get("error"), str(r.get("error") or "")
        except Exception as exc:  # noqa: BLE001
            print(f"[css-routes] fallo agregando cluster routes (best-effort): {exc!r}")
            ok_maas, motivo_maas = False, repr(exc)[:300]
        yield _sse({"type": "step", "name": "Rutas del cluster → MaaS y NVIDIA",
                    "ok": ok_maas, "reason": motivo_maas})
        yield _sse({"type": "item", **_item_ruta(
            *_RUTA_MAAS, "listo" if ok_maas else "Falló",
            done=ok_maas, error=not ok_maas)})

        # Rutas del cluster de LOGSTASH hacia las fuentes del cliente (broker
        # Kafka, base de datos). Sin esto el Logstash no alcanza el origen aunque
        # el SNAT esté puesto. Solo si hay algún caso con fuente externa.
        source_ips = _case_source_ips(request)
        if source_ips:
            yield _sse({"type": "item", **_item_ruta(*_RUTA_FUENTES,
                                                     "Configurando")})
            try:
                ls_id = (tf_outputs.get("logstash_cluster_id") or {}).get("value", "")
                r2 = _add_css_cluster_routes(
                    ls_id, request.obs_access_key, request.obs_secret_key,
                    get_huawei_project_id(), ips=source_ips,
                )
                print(f"[css-routes] logstash → fuentes {source_ips}: {r2}")
                ok_f, motivo_f = not r2.get("error"), str(r2.get("error") or "")
                nombre_f = f"Rutas del Logstash → {', '.join(source_ips)}"
            except Exception as exc:  # noqa: BLE001
                print(f"[css-routes] rutas del logstash fallaron (best-effort): {exc!r}")
                ok_f, motivo_f = False, repr(exc)[:300]
                nombre_f = "Rutas del Logstash → fuentes del cliente"
            yield _sse({"type": "step", "name": nombre_f, "ok": ok_f, "reason": motivo_f})
            yield _sse({"type": "item", **_item_ruta(
                *_RUTA_FUENTES, "listo" if ok_f else "Falló",
                done=ok_f, error=not ok_f)})

    # Lo primero que hay que saber de un apply: si CSS pudo COMPILAR cada
    # configuration file. Un `.conf` que no compila da "Apply complete!" igual y
    # deja la pipeline muerta sin que nada lo diga.
    yield from _verificar_configuraciones(terraform_dir)

    # Fase 2: la pipeline quedó activa. Antes de cantar victoria, mirar si entró
    # algo — es lo único que distingue una pipeline que anda de una que arrancó y
    # se quedó poleando la nada.
    if request.start_ingestion:
        yield from _verificar_ingesta(request, cluster)
        yield from _rango_de_los_dashboards(request, cluster, terraform_dir)

    yield _sse({"type": "complete", "result": {
        "opensearch_endpoint": tf_outputs.get("opensearch_endpoint", {}).get("value", ""),
        "logstash_endpoint": tf_outputs.get("logstash_endpoint", {}).get("value", ""),
        "dashboards_url": _build_dashboards_url(cluster, request.https_enabled),
        "status": "success",
        "dashboards_imported": False,
        "index_template_applied": False,
    }})


@app.post(
    "/api/v1/terraform/deploy-stream",
    tags=["terraform"],
    summary="Deploya con Terraform streameando progreso real (SSE)",
)
def terraform_deploy_stream(request: TerraformDeployRequest):
    """Versión streaming del deploy: emite eventos SSE con progreso real
    del ``terraform apply`` (porcentaje, fase, mensaje) en vez de bloquear
    5-25 min sin feedback.

    Formato de eventos (``text/event-stream``)::

        data: {"type": "progress", "percent": 25, "phase": "OpenSearch cluster", "message": "OpenSearch cluster (120s)"}
        data: {"type": "complete", "result": {…}}
        data: {"type": "error", "message": "…"}

    El frontend lee el stream con ``fetch`` + ``response.body.getReader()``.
    """
    _fill_obs_creds(request)
    _caso_solo_como_lista(request)   # antes del tamaño: un caso con Security Analytics pesa
    terraform_dir = _active_terraform_dir()
    if not terraform_dir.exists():
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Directorio terraform/ no encontrado",
        )
    num_cases = len(request.cases) if request.cases else 1
    if _MAX_PIPELINES and num_cases > _MAX_PIPELINES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"stage": "pipeline_cap",
                    "message": f"Máximo {_MAX_PIPELINES} pipelines por cluster."},
        )
    logstash_flavor, opensearch_flavor = _determine_flavor(
        num_cases, pesado=_entorno_pesado([c.slug for c in (request.cases or [])], _con_seguridad(request)))
    slug = (request.pipeline_slug or "").strip() or _slug_from_index(request.opensearch_index)
    registry = _read_pipelines_registry(terraform_dir)
    if _MAX_PIPELINES and slug not in registry and len(registry) >= _MAX_PIPELINES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"stage": "pipeline_cap",
                    "message": f"Máximo {_MAX_PIPELINES} pipelines por cluster."},
        )
    _normalizar_conf(request)
    _check_conf_compila(request)
    # Va ANTES de los dos guards: los dos miran `request.obs_bucket`, y el de
    # datasets además SUBE ahí lo que falte. Con el bucket de otro caso adentro,
    # ese upload iría al bucket ajeno.
    for nota in _aislar_bucket_compartido(request):
        print(f"[deploy] bucket compartido aislado: {nota}")
    _check_conf_reads_from_a_bucket(request)
    _check_demo_datasets_present(request)
    # Lock por-usuario: se adquiere ya (puede cortar con 409) y se libera cuando
    # el stream se agota/cierra.
    lock = _deploy_lock_for_current()
    if not lock.acquire(blocking=False):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"stage": "deploy_lock",
                    "message": "Ya hay un despliegue o destroy en curso para tu usuario. "
                               "Esperá a que termine antes de lanzar otro."})

    audit.record("deploy", f"slug={slug} start_ingestion={request.start_ingestion} cases={num_cases}")

    def _guarded_stream():
        try:
            yield from _deploy_stream_gen(request, terraform_dir, logstash_flavor, opensearch_flavor)
        finally:
            lock.release()

    return StreamingResponse(_guarded_stream(), media_type="text/event-stream")


# ── Vista previa del progreso del deploy ────────────────────────────────────
# Reproduce un `terraform apply` real (docs/muestras/terraform_apply.log, sin
# IDs) por el MISMO parser y los MISMOS eventos que el deploy, acelerado. Sirve
# para ver y ajustar la pantalla de "Provisionando" sin levantar un entorno de
# 25 minutos en Huawei Cloud. No corre Terraform ni toca la nube.
_MUESTRA_APPLY = Path(__file__).resolve().parent / "docs" / "muestras" / "terraform_apply.log"


def _vista_previa_deploy(paso: float):
    """Los eventos del deploy de muestra. `paso`: segundos entre líneas."""
    extras = [_item_ruta(*_RUTA_MAAS)]
    progreso = progreso_tf.ProgresoApply(adicionales=len(extras))
    yield _sse({"type": "progress", "percent": 1, "phase": "Preparando",
                "message": "Vista previa: reproduciendo un deploy real…"})
    for linea in _MUESTRA_APPLY.read_text(encoding="utf-8").splitlines(keepends=True):
        eventos = list(_eventos_de_linea(progreso, linea, _PCT_APPLY_DESDE, _PCT_APPLY_HASTA,
                                         extras=extras))
        yield from eventos
        if paso and any('"progress"' in e for e in eventos):
            time.sleep(paso)
    yield _sse({"type": "item", **_item_ruta(*_RUTA_MAAS, "Configurando")})
    if paso:
        time.sleep(paso * 4)
    yield _sse({"type": "item", **_item_ruta(*_RUTA_MAAS, "listo", done=True)})
    yield _sse({"type": "progress", "percent": _PCT_FINALIZANDO, "phase": "Finalizando",
                "message": "Guardando estado del deploy…"})
    yield _sse({"type": "complete", "result": {"status": "preview"}})


@app.get("/api/v1/dev/deploy-preview", tags=["dev"],
         summary="Vista previa del progreso del deploy (reproduce un apply real, sin Terraform)")
def deploy_preview(paso: float = 0.2):
    return StreamingResponse(_vista_previa_deploy(max(0.0, min(paso, 2.0))),
                             media_type="text/event-stream")


@app.get("/api/v1/dev/plugins-preview", tags=["dev"],
         summary="Vista previa de la vista Plugins (casos de demo, sin cluster)")
def plugins_preview(slugs: str = "") -> dict:
    """Las tarjetas de la vista Plugins para los casos de demo pedidos, con IDs
    de ejemplo: las arma el mismo código que /terraform/status (para
    `?preview=entorno`). Un backtest parcial, para ver cómo se muestra."""
    base = "https://example.invalid"
    specs_sa = verticals.security_specs()
    fuera: dict = {}
    for slug in [s for s in slugs.split(",") if s]:
        if verticals.get_vertical(slug) is None:
            continue
        spec = _caps_spec_de(slug)
        fcs = [f"{slug}-fc{i}" for i in range(len(spec.get("forecasts") or []))]
        ids = {"agent_id": "vista-previa", "forecaster_ids": fcs, "detector_id": f"{slug}-ad", "monitor_id": f"{slug}-alerta"}
        sa = specs_sa.get(slug) or {}
        sa_reg = {"detectores": {f"{slug}-{lt['nombre']}": {"id": f"{slug}-{lt['nombre']}", "log_type": lt["nombre"]}
                                 for lt in sa.get("log_types") or []},
                  "reglas": {r["titulo"]: "x" for lt in sa.get("log_types") or [] for r in lt.get("reglas") or []},
                  "correlaciones": {c["nombre"]: "x" for c in sa.get("correlaciones") or []}}
        estados = {"forecasting": {"ok": True, "motivo": "", "ventana": {"interval_min": 30},
                                   "forecasters": [{"id": f, "estado": "parcial: 360 de 600 pasos" if i == 0 else "TEST_COMPLETE"}
                                                   for i, f in enumerate(fcs)]},
                   "anomalias": {"ok": True, "motivo": "", "intervalo_min": 30}, "alertas": {"ok": True, "motivo": ""},
                   "perfil": {"ok": True, "motivo": ""}, "analista": {"ok": True, "motivo": ""},
                   "ciclo_de_vida": {"ok": True, "motivo": "", "retencion_dias": 90},
                   "reporte": {"ok": True, "motivo": "", "id": f"{slug}-reporte"}}
        import ciclo_de_vida as cdv
        dims, medidas = cdv.dimensiones_y_medidas((verticals.get_vertical(slug) or {}).get("fields") or [], spec)
        if medidas:
            estados["rollup"] = {"ok": True, "motivo": "", "dimensiones": dims, "medidas": medidas}
        texto = busqueda.campo_de_texto_libre(_campos_del_caso(slug, {}))
        if texto:
            estados["busqueda"] = {"ok": True, "motivo": "", "campo": texto, "textos": 412}
        entry = {"dashboards_imported": True, "dashboard_id": f"{slug}-dashboard",
                 "busquedas": [{"id": f"{slug}-todos", "titulo": f"[{slug}] todos los eventos"},
                               {"id": f"{slug}-criticos", "titulo": f"[{slug}] eventos críticos"}]}
        fuera[slug] = plugins_vista.tarjetas_del_caso(
            slug, entry=entry, ids=ids, spec=spec, perfil=_perfil_de(slug, entry), enmascarados=_enmascarados_de(slug, entry),
            seguridad_reg=sa_reg if sa else {}, seguridad_spec=sa, estados=estados, analista_creado=True, base=base,
            fields=(verticals.get_vertical(slug) or {}).get("fields") or [])
    if fuera:
        fuera["_cluster"] = plugins_vista.tarjetas_del_cluster(agente=True, text2viz={"ok": True}, base=base,
                                                               embeddings={"ok": True, "dimensiones": busqueda.DIMENSION})
    return fuera


# ── Cola de jobs de deploy (reconectable) ────────────────────────────────────
# El deploy/ingesta corre en un thread de background y sobrevive que el browser se
# cierre o refresque: el cliente reengancha por `job_id` al stream, que reproduce
# los eventos guardados y sigue. Un job por usuario (serializado por el lock).
# La persistencia y el historial los maneja `runs.py` (vista Actividad); acá solo
# queda el ciclo de vida del thread y el stream.


@app.post("/api/v1/terraform/deploy-job", tags=["terraform"],
          summary="Lanza el deploy como job en background (reconectable)")
def terraform_deploy_job(request: TerraformDeployRequest) -> dict:
    """Igual que deploy-stream pero el apply corre en background: devuelve un
    `job_id` para engancharse al stream (sobrevive refresh/cierre del browser)."""
    _fill_obs_creds(request)
    _caso_solo_como_lista(request)   # antes del tamaño: un caso con Security Analytics pesa
    import maas_integrator as _mi

    terraform_dir = _active_terraform_dir()
    if not terraform_dir.exists():
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail="Directorio terraform/ no encontrado")
    num_cases = len(request.cases) if request.cases else 1
    if _MAX_PIPELINES and num_cases > _MAX_PIPELINES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "pipeline_cap", "message": f"Máximo {_MAX_PIPELINES} pipelines por cluster."})
    logstash_flavor, opensearch_flavor = _determine_flavor(
        num_cases, pesado=_entorno_pesado([c.slug for c in (request.cases or [])], _con_seguridad(request)))
    slug = (request.pipeline_slug or "").strip() or _slug_from_index(request.opensearch_index)
    registry = _read_pipelines_registry(terraform_dir)
    if _MAX_PIPELINES and slug not in registry and len(registry) >= _MAX_PIPELINES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "pipeline_cap", "message": f"Máximo {_MAX_PIPELINES} pipelines por cluster."})
    _normalizar_conf(request)
    _check_conf_compila(request)
    for nota in _aislar_bucket_compartido(request):
        print(f"[deploy-job] bucket compartido aislado: {nota}")
    _check_conf_reads_from_a_bucket(request)
    _check_demo_datasets_present(request)

    lock = _deploy_lock_for_current()
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail={"stage": "deploy_lock",
                                    "message": "Ya hay un despliegue o destroy en curso para tu usuario."})
    audit.record("deploy", f"slug={slug} start_ingestion={request.start_ingestion} cases={num_cases} (job)")

    ctx = auth.current_user_var.get()
    settings_path = str(ctx.settings_path) if ctx is not None else None
    kind = "ingestion" if request.start_ingestion else "deploy"
    run = runs.start(kind, detail=f"{slug} · {num_cases} pipeline{'s' if num_cases > 1 else ''}")
    job_id = run["id"]
    run_dir = runs.runs_dir()   # resuelto acá: en el thread no hay contexto de request

    def _run():
        started = time.time()
        try:
            if ctx is not None:
                auth.current_user_var.set(ctx)
            _mi.set_current_settings_path(settings_path)
            for raw in _deploy_stream_gen(request, terraform_dir, logstash_flavor, opensearch_flavor):
                try:
                    evt = json.loads(raw[6:].strip()) if isinstance(raw, str) and raw.startswith("data: ") else {"type": "raw", "message": str(raw)}
                except Exception:
                    evt = {"type": "raw"}
                runs.append(run, evt, d=run_dir)
        except Exception as exc:
            runs.append(run, {"type": "error", "message": f"El job falló: {exc}"}, d=run_dir)
        finally:
            if run["status"] == "running":
                runs.append(run, {"type": "complete"}, d=run_dir)
            runs.finish(run, run["status"])
            # El audit hoy registraba solo la INTENCIÓN (al arrancar). Esta fila
            # es la que dice si terminó bien y cuánto tardó.
            audit.record(f"deploy_{run['status']}",
                         f"slug={slug} en {int(time.time() - started)}s", user=None)
            lock.release()

    _threading.Thread(target=_run, name=f"deploy-job-{job_id}", daemon=True).start()
    return {"job_id": job_id}


@app.get("/api/v1/terraform/jobs", tags=["terraform"], summary="Job de deploy en curso (para reconectar)")
def terraform_jobs() -> dict:
    return {"running": runs.running_id()}


@app.get("/api/v1/terraform/jobs/{job_id}/stream", tags=["terraform"],
         summary="Stream SSE de un job (reproduce lo emitido y sigue)")
def terraform_job_stream(job_id: str):
    def gen():
        cursor = 0
        while True:
            run = runs.get(job_id)
            if run is None:
                yield _sse({"type": "error", "message": "Job no encontrado."})
                return
            events = run.get("events", [])
            while cursor < len(events):
                evt = events[cursor]
                cursor += 1
                # Las líneas crudas del apply van al historial, no al stream del
                # wizard (que solo pinta fases): mandarlas sería ruido y miles de
                # frames. Se ven en la vista Actividad.
                if evt.get("type") != "log":
                    yield _sse(evt)
            if run.get("status") in ("complete", "error"):
                return
            time.sleep(0.5)
    return StreamingResponse(gen(), media_type="text/event-stream")


# ── Actividad: historial de ejecuciones ──────────────────────────────────────
@app.get("/api/v1/runs", tags=["infra"], summary="Historial de ejecuciones del usuario")
def list_runs_endpoint(limit: int = 50) -> dict:
    """Filas resumidas (sin eventos) para la vista Actividad."""
    return {"runs": runs.list_runs(max(1, min(200, limit)))}


@app.get("/api/v1/runs/{run_id}", tags=["infra"], summary="Detalle de una ejecución")
def get_run_endpoint(run_id: str) -> dict:
    run = runs.get(run_id)
    if run is None:
        raise HTTPException(status_code=404,
                            detail={"stage": "run", "message": "No existe esa ejecución."})
    return run


def _errores_de_conf(request: "TerraformDeployRequest") -> list[str]:
    """Los errores que impedirían que la pipeline arranque, con su caso."""
    if request.cases:
        # El `.conf` de cada caso lo arma el backend (input y output salen de
        # acá), así que lo único que puede venir roto del navegador es el filter.
        return [f"{c.slug}: {p}" for c in request.cases
                for p in conf_lint.lint_filtro(c.filter_code or "")
                if p.nivel == conf_lint.ERROR]
    slug = (request.pipeline_slug or "").strip() or _slug_from_index(request.opensearch_index)
    return [f"{slug}: {p}" for p in conf_lint.lint(request.pipeline_conf or "", marcador_hosts=True)
            if p.nivel == conf_lint.ERROR]


def _avisos_de_conf(request: "TerraformDeployRequest") -> list[str]:
    """Lo que probablemente rompa pero no estoy seguro (patrones grok raros)."""
    if request.cases:
        return [f"{c.slug}: {p}" for c in request.cases
                for p in conf_lint.lint_filtro(c.filter_code or "")
                if p.nivel == conf_lint.AVISO]
    return [str(p) for p in conf_lint.lint(request.pipeline_conf or "")
            if p.nivel == conf_lint.AVISO]


def _normalizar_conf(request: "TerraformDeployRequest") -> list[str]:
    """Arregla los tics mecánicos del `.conf` antes de revisarlo.

    Corre en el endpoint y no en el stream porque los guards son los que cortan:
    de nada sirve corregir la coma de un hash si el guard ya rechazó el deploy
    por esa misma coma. Solo toca lo inequívoco (ver `conf_lint.normalizar`).
    """
    notas: list[str] = []
    # Las coordenadas con el bloque de antes (no armaba el punto si venían de
    # un JSON): los casos ya guardados lo traen en su `.conf`.
    _GEO = "cambié el bloque de coordenadas por el que también lee los decimales de un JSON"
    if request.pipeline_conf:
        request.pipeline_conf, n = conf_lint.normalizar(request.pipeline_conf)
        notas += n
        request.pipeline_conf, g = geo_fields.actualizar(request.pipeline_conf)
        notas += [_GEO] if g else []
    for caso in (request.cases or []):
        if caso.filter_code:
            caso.filter_code, n = conf_lint.normalizar(caso.filter_code)
            caso.filter_code, g = geo_fields.actualizar(caso.filter_code)
            notas += [f"{caso.slug}: {x}" for x in n + ([_GEO] if g else [])]
    for nota in notas:
        print(f"[deploy] configuration file corregido — {nota}")
    if notas:
        audit.record("conf_normalizado", "; ".join(notas)[:300])
    return notas


def _check_conf_compila(request: "TerraformDeployRequest") -> None:
    """Corta con 400 si el configuration file no va a arrancar en Logstash.

    Reemplaza a dos guards que miraban el `.conf` con regex sueltas: el de
    plugins no instalados (que buscaba UNA palabra, `translate`, y la habría
    encontrado hasta dentro de un comentario) y el del bucket vacío. Ahora el
    archivo se lee entero y se chequea lo que de verdad impide que Logstash
    compile la pipeline: llaves sin cerrar, el cuerpo del filter sin el
    `filter { }` que lo envuelve, plugins que no existen o que CSS no trae, y el
    marcador de hosts que Terraform necesita reemplazar.

    Importa que corra ANTES del apply: una pipeline que no compila deja el
    cluster vivo, vacío y sin un solo error visible — Terraform da "success",
    Logstash ni siquiera la levanta y el SA se entera 20 minutos después.
    """
    errores = _errores_de_conf(request)
    if errores:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"stage": "pipeline_conf",
                    "message": ("El configuration file no va a arrancar en Logstash — "
                                + "; ".join(errores)
                                + ". Volvé al paso 3, corregilo y tocá «Revisar y desplegar».")})


def _origen_propio(slug: str) -> tuple[str, str]:
    """`(bucket, prefijo)` propios de un vertical, o `("", "")` si lee del del SA.

    Solo lo declara un caso cuyo dato NO sube la plataforma: hoy CTS, con las
    trazas de auditoría reales de la cuenta en `mi-tracker-cts/CloudTraces/`.
    """
    v = verticals.get_vertical((slug or "").strip()) or {}
    return str(v.get("obs_bucket") or ""), str(v.get("obs_prefix") or "")


def _force_case_own_source(request: "TerraformDeployRequest") -> list[str]:
    """Un caso con origen propio lee de SU bucket, venga como venga el body.

    El bucket propio viajaba del backend al navegador y el navegador lo perdía,
    así que CTS terminaba desplegado contra el bucket de demos —donde no hay una
    sola traza— y Logstash arrancaba a poleer la nada sin un solo error. El front
    ya está arreglado, pero esto es lo que hace que el arreglo no dependa de él:
    una pestaña vieja cacheada, o una regresión futura, se corrigen acá.

    Corrige en vez de rechazar, a propósito: lo que el operador eligió es el
    CASO, y el origen de ese caso no es una opinión suya. Devuelve una nota por
    corrección, para dejar constancia en el log del deploy.
    """
    notas: list[str] = []
    if request.cases:
        for case in request.cases:
            if case.input_config:
                continue                      # caso live: su fuente es propia y ya viene
            bucket, prefijo = _origen_propio(case.slug)
            if not bucket or (case.obs_bucket == bucket and case.obs_prefix == prefijo):
                continue
            case.obs_bucket, case.obs_prefix = bucket, prefijo
            notas.append(f"{case.slug} → obs://{bucket}/{prefijo}")
        return notas

    slug = (request.pipeline_slug or "").strip() or _slug_from_index(request.opensearch_index)
    bucket, prefijo = _origen_propio(slug)
    if not bucket:
        return notas
    conf = request.pipeline_conf or ""
    s3 = conf_lint.buscar_plugin(conf, "s3", "input")
    ya_esta = (request.obs_bucket == bucket and request.obs_prefix == prefijo
               and (s3 is None or conf_lint.leer_setting(conf, s3, "bucket") == bucket))
    if ya_esta:
        return notas
    request.obs_bucket, request.obs_prefix = bucket, prefijo
    if s3 is not None:
        # Se reescriben las dos líneas, no el `.conf`: lo que el operador haya
        # editado en el paso 3 (el filter, sobre todo) se conserva entero.
        conf = conf_lint.escribir_setting(conf, s3, "bucket", bucket)
        s3 = conf_lint.buscar_plugin(conf, "s3", "input")
        request.pipeline_conf = conf_lint.escribir_setting(conf, s3, "prefix", prefijo)
    notas.append(f"{slug} → obs://{bucket}/{prefijo}")
    return notas


def _aislar_bucket_compartido(request: "TerraformDeployRequest") -> list[str]:
    """Un caso con origen propio no le presta su bucket a los demás.

    En un deploy con varios casos, `obs_bucket` del body es el bucket
    **compartido**: de ahí leen los casos de demo y ahí se suben sus datasets si
    faltan. Un caso con origen propio (hoy CTS, `mi-tracker-cts/CloudTraces/`)
    tiene el suyo y viaja en el caso.

    Al elegir la pestaña de CTS en el paso 3, el front escribía ese bucket en el
    campo compartido y no lo devolvía al cambiar de pestaña. El deploy salía con
    los casos de demo leyendo `mi-tracker-cts` —donde no está su dataset— y el
    guard de datasets les subía los sintéticos ahí, encima de las trazas de
    auditoría reales del cliente. El front ya no lo pisa; esto es lo que hace
    que el arreglo no dependa de él (una pestaña vieja, una regresión futura).

    Se corrige al bucket de demos de la cuenta. Si no hay ninguno configurado
    queda vacío a propósito: `_check_conf_reads_from_a_bucket` corta con un 400
    que dice dónde cargarlo, que es mejor que escribir en el bucket ajeno.
    """
    if not request.cases or not request.obs_bucket:
        return []
    propios = {b for c in request.cases
               if (b := (c.obs_bucket or _origen_propio(c.slug)[0]))}
    if request.obs_bucket not in propios:
        return []
    # Si TODOS los casos traen su propio bucket, el compartido no lo usa nadie.
    comparten = [c.slug for c in request.cases
                 if not (c.obs_bucket or _origen_propio(c.slug)[0])
                 and not (c.input_config or custom_cases.case_type_for(c.slug) == "live")]
    if not comparten:
        return []
    ajeno, request.obs_bucket = request.obs_bucket, get_huawei_settings().get("demo_bucket", "")
    return [f"{', '.join(comparten)} no leen de `{ajeno}` (es de otro caso): "
            f"bucket compartido → `{request.obs_bucket or '‹sin bucket de demos›'}`"]


def _check_conf_reads_from_a_bucket(request: "TerraformDeployRequest") -> None:
    """Corta con 400 si no hay bucket del que leer.

    Logstash valida un `.conf` con `bucket => ""` sin quejarse (`Config
    Validation Result: OK`), arranca, registra `{:bucket=>""}` y se queda
    poleando para siempre —"No files found in bucket" cada 60 s— mientras el
    cluster recién provisionado no ingiere nada.

    Acá queda solo el caso multi: el `.conf` todavía no existe (lo arma el
    backend con `case.obs_bucket or request.obs_bucket`), así que se mira el
    request. El `.conf` de un solo caso lo revisa `_check_conf_compila`, que lo
    lee entero.
    """
    if not request.cases:
        return
    sin_bucket = [c.slug for c in request.cases
                  if not (c.input_config or custom_cases.case_type_for(c.slug) == "live")
                  and not (c.obs_bucket or request.obs_bucket)]
    if sin_bucket:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"stage": "pipeline_conf",
                    "message": (f"No sé de qué bucket leer los datos de {', '.join(sin_bucket)}: "
                                "falta el bucket de demos en ⚙ Configuración → Credenciales.")})


def _check_demo_datasets_present(request: "TerraformDeployRequest") -> None:
    """Guard pre-Terraform: los tipos de demo leen su dataset ya presente en
    ``<slug>-logs/`` del bucket. Si falta alguno, cortar ANTES de gastar 20 min
    de deploy, con mensaje accionable (⚙ Configuración → Preparar bucket).

    Solo aplica a slugs de demo conocidos (built-in + casos creados desde la
    plataforma); el flujo productivo (prefijo del cliente) no se toca.
    Best-effort: si el chequeo en sí falla (red, permisos), no bloquea el deploy.

    Cubre también el body de UN solo caso, que viaja sin `cases` (con una
    tarjeta el front manda `pipeline_slug` + `obs_prefix`). Antes el guard
    iteraba solo `request.cases`, así que el deploy más común —un caso— pasaba
    sin chequeo: si el upload del dataset al guardar el caso había fallado en
    silencio, Logstash arrancaba contra un prefijo vacío y nadie avisaba.

    Un dataset custom que falte se SUBE acá mismo (el `.log` vive en el store
    de casos) en vez de mandar al SA a "Preparar": el archivo está a mano y es
    chico. Los built-in que falten sí cortan con el 400 de siempre.
    """
    from obs_client import OBSClient, OBSConfigError, OBSUploadError

    known = _demo_dataset_files()
    # (slug, prefijo, lee-del-bucket, trae-fuente-propia), venga como venga.
    if request.cases:
        # Un caso con bucket propio queda fuera del chequeo: su dato no lo sube
        # la plataforma, y este guard SUBE lo que falta. Sobre el bucket de
        # trazas de un cliente eso sería escribirle sintéticos encima.
        objetivos = [(c.slug, c.obs_prefix, c.read_existing_bucket,
                      bool(c.input_config) or bool(c.obs_bucket or _origen_propio(c.slug)[0]))
                     for c in request.cases]
    else:
        slug = (request.pipeline_slug or "").strip() or _slug_from_index(request.opensearch_index)
        objetivos = [(slug, request.obs_prefix, request.read_existing_bucket, False)]
    # Un caso `live` (Kafka/Beats/JDBC del cliente) no tiene dataset en OBS: no
    # se lo puede exigir, si no el guard bloquearía un deploy perfectamente válido.
    demo_cases = [(slug, prefix) for slug, prefix, lee, fuente in objetivos
                  if lee and slug in known and not fuente
                  and custom_cases.case_type_for(slug) != "live"]
    if not demo_cases or not request.obs_access_key or not request.obs_bucket:
        return
    missing: list[str] = []
    try:
        client = OBSClient(
            access_key_id=request.obs_access_key,
            secret_access_key=request.obs_secret_key,
            endpoint=request.obs_endpoint,
            bucket=request.obs_bucket,
        )
        try:
            for slug, prefix in demo_cases:
                prefix = (prefix or f"{slug}-logs/").rstrip("/") + "/"
                src = custom_cases.dataset_path(slug)
                if src is None:
                    if not client.prefix_has_objects(prefix):
                        missing.append(slug)
                    continue
                # Un caso custom se puede rehacer con el mismo nombre y otro
                # contenido: que la carpeta tenga algo no alcanza, tiene que ser
                # ESTE archivo. Si no, la demo arranca con los datos de antes.
                key = f"{prefix}{src.name}"
                en_el_bucket = client.objetos_bajo(prefix)
                if en_el_bucket.get(key) == src.stat().st_size:
                    continue
                try:
                    client.put_file(key, str(src))
                    que = "estaba desactualizado" if key in en_el_bucket else "faltaba"
                    print(f"[deploy] el dataset de '{slug}' {que} en el bucket: subido")
                    continue
                except (OBSConfigError, OBSUploadError) as exc:
                    print(f"[deploy] no se pudo subir el dataset de '{slug}': {exc!r}")
                missing.append(slug)
        finally:
            client.close()
    except (OBSConfigError, OBSUploadError) as exc:
        print(f"[deploy] chequeo de datasets falló (best-effort, sigue): {exc!r}")
        return
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "stage": "datasets_missing",
                "message": (
                    f"Faltan los datasets de demo en el bucket "
                    f"`{request.obs_bucket}`: {', '.join(sorted(missing))}. "
                    "Andá a ⚙ Configuración → Preparar bucket de demos."
                ),
            },
        )


def _read_css_resource_from_state(terraform_dir: Path, resource_type: str) -> dict[str, str]:
    """Lee id + endpoint + name de un recurso CSS directo del tfstate.

    Parsear el state (en vez de depender de `terraform output`) nos
    desacopla del "apply-time coupling": el output `dashboards_url` que
    Terraform hornea queda fijado a las variables que había en el momento
    del apply. Si el `huawei_project_id` no estaba seteado entonces, el
    output queda mal hasta el próximo redeploy. Leyendo el cluster_id del
    state y combinándolo con el project_id del .env (siempre actual)
    construimos la URL correcta sin re-aplicar.

    `resource_type` distingue OpenSearch (`huaweicloud_css_cluster`) de
    Logstash (`huaweicloud_css_logstash_cluster`).
    """
    attrs = tfstate.resource_attributes(tfstate.read_state(terraform_dir), resource_type)
    if not attrs:
        return {}
    # Endpoint público (EIP) si el cluster tiene public_access activo.
    # El bloque `public_access` es una lista; `public_ip` es la EIP
    # (computed). Lo exponemos como "<ip>:9200" para que el import de
    # dashboards lo alcance desde fuera de la VPC.
    public_endpoint = ""
    pa = attrs.get("public_access") or []
    if isinstance(pa, list) and pa:
        public_ip = (pa[0] or {}).get("public_ip", "") or ""
        if public_ip:
            # El atributo ya viene como "IP:9200" (igual que `endpoint`).
            # Solo agregar el puerto si no lo trae (evita ":9200:9200").
            public_endpoint = public_ip if ":" in public_ip else f"{public_ip}:9200"
    # Endpoint público de Kibana/Dashboards (servicio aparte del 9200):
    # ahí vive la API de saved_objects para el import de dashboards.
    # `kibana_public_access[0].public_ip` viene como "IP:puerto".
    kibana_endpoint = ""
    kpa = attrs.get("kibana_public_access") or []
    if isinstance(kpa, list) and kpa:
        kibana_ip = (kpa[0] or {}).get("public_ip", "") or ""
        if kibana_ip:
            kibana_endpoint = kibana_ip if ":" in kibana_ip else f"{kibana_ip}:5601"
    return {
        "id": attrs.get("id", "") or "",
        "endpoint": attrs.get("endpoint", "") or "",
        "public_endpoint": public_endpoint,
        "kibana_endpoint": kibana_endpoint,
        "name": attrs.get("name", "") or "",
    }


def _read_opensearch_cluster_from_state(terraform_dir: Path) -> dict[str, str]:
    """Cluster OpenSearch (id + endpoint + name) desde el tfstate."""
    return _read_css_resource_from_state(terraform_dir, "huaweicloud_css_cluster")


def _overlay_public_endpoints(cluster: dict[str, str], tf_outputs: dict[str, Any]) -> dict[str, str]:
    """Completa `public_endpoint`/`kibana_endpoint` del cluster desde los outputs
    de Terraform cuando el state no los trae.

    Con el acceso vía NAT gateway + DNAT, las direcciones públicas (EIP del NAT)
    salen de los outputs `opensearch_public_endpoint` / `dashboards_public_endpoint`,
    no del recurso css_cluster (que ya no tiene bloques public_access). Si el
    cluster ya los trae (setup viejo con EIP de CSS en el state), se respetan.
    """
    if not cluster.get("public_endpoint"):
        v = (tf_outputs.get("opensearch_public_endpoint") or {}).get("value", "") or ""
        if v:
            cluster["public_endpoint"] = v
    if not cluster.get("kibana_endpoint"):
        v = (tf_outputs.get("dashboards_public_endpoint") or {}).get("value", "") or ""
        if v:
            cluster["kibana_endpoint"] = v
    return cluster


def _read_nat_eip_from_state(terraform_dir: Path) -> str:
    """Address de la EIP del NAT gateway desde el tfstate (huaweicloud_vpc_eip)."""
    attrs = tfstate.resource_attributes(
        tfstate.read_state(terraform_dir), "huaweicloud_vpc_eip")
    return attrs.get("address", "") or ""


def _cluster_with_public_access(terraform_dir: Path) -> dict[str, str]:
    """Cluster del state + endpoint público derivado de la EIP del NAT (todo desde
    el state). Para endpoints que NO corren terraform (no tienen tf_outputs), ej.
    /apply-schema."""
    cluster = _read_opensearch_cluster_from_state(terraform_dir)
    if not cluster.get("public_endpoint"):
        eip = _read_nat_eip_from_state(terraform_dir)
        if eip:
            cluster["public_endpoint"] = f"{eip}:9200"
    return cluster


# Marcador de "entorno desplegado por la plataforma". El wizard lo escribe al
# terminar un deploy exitoso; el destroy lo borra. "Mi Infraestructura" SOLO
# considera activo un entorno si este marcador existe — así no reclama como
# propio un tfstate que quedó de un `terraform apply` manual, de un leftover,
# o (como pasó) de un cluster que el operador borró a mano pero cuyo state
# quedó stale. La fuente de verdad de "lo levanté yo con la app" es ESTE
# archivo, no la mera presencia de recursos en el state.
_PLATFORM_MARKER_NAME = ".platform_deploy.json"


def _read_https_enabled_from_state(terraform_dir: Path) -> bool:
    """Lee https_enabled del tfstate (huaweicloud_css_cluster). Default False."""
    attrs = tfstate.resource_attributes(
        tfstate.read_state(terraform_dir), "huaweicloud_css_cluster")
    return bool(attrs.get("https_enabled", False))


def _write_platform_marker(terraform_dir: Path, project_name: str) -> None:
    """Escribe el marcador de deploy. Best-effort: si falla, no rompe el
    deploy (el entorno igual quedó levantado); solo perdemos el tracking
    en la UI hasta el próximo deploy."""
    # El apply acaba de cambiar el mundo: descartar el state cacheado, o el
    # status mostraría hasta 5 s el entorno anterior (o ninguno).
    tfstate.invalidate(terraform_dir)
    marker = terraform_dir / _PLATFORM_MARKER_NAME
    try:
        marker.write_text(
            json.dumps({
                "deployed_at": datetime.now(timezone.utc).isoformat(),
                "project_name": project_name or "log-analytics",
            }),
            encoding="utf-8",
        )
    except OSError as exc:
        print(f"[deploy] no se pudo escribir el marcador de plataforma: {exc!r}")


def _read_platform_marker(terraform_dir: Path) -> dict[str, Any] | None:
    """Lee el marcador de deploy, o None si no existe / está corrupto."""
    marker = terraform_dir / _PLATFORM_MARKER_NAME
    if not marker.exists():
        return None
    try:
        return json.loads(marker.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _fresh_deploy_effective(request, terraform_dir: Path) -> bool:
    """`fresh_deploy` vale solo SIN entorno activo.

    El front mandaba `fresh_deploy: true` en todo deploy del wizard, y con eso
    `_prepare_deploy_tfvars` descartaba el registro de pipelines: el `for_each`
    de Terraform destruía las que ya corrían. Agregar un caso a un entorno con
    tres pipelines dejaba una. El único uso legítimo de "limpiar" es un
    workspace sin entorno (un primer deploy que falló antes del apply deja un
    registro con basura); con marcador de plataforma, se mergea siempre. El
    front dejó de hardcodearlo, pero el backend no depende de eso.
    """
    return bool(getattr(request, "fresh_deploy", False)) and _read_platform_marker(terraform_dir) is None


def _effective_project_name(request, terraform_dir: Path) -> str:
    """project_name a usar en el deploy. Con entorno activo lo FIJAMOS al del
    marcador: el cluster Logstash se llama "${project_name}-logstash", así que un
    nombre distinto haría que Terraform lo RECREE (un Logstash nuevo) en vez de
    agregar la pipeline al que ya está."""
    requested = request.project_name or "log-analytics"
    if not _fresh_deploy_effective(request, terraform_dir):
        existing = (_read_platform_marker(terraform_dir) or {}).get("project_name")
        if existing:
            return existing
    return requested


def _remove_platform_marker(terraform_dir: Path) -> None:
    """Borra el marcador (best-effort). Lo llama el destroy al terminar."""
    # Igual que en el apply: el destroy vació el state, y el cache no puede
    # seguir reportando recursos que ya no existen.
    tfstate.invalidate(terraform_dir)
    marker = terraform_dir / _PLATFORM_MARKER_NAME
    try:
        if marker.exists():
            marker.unlink()
    except OSError:
        pass


# ── Guardrail de costo: reaper de TTL (auto-destroy de entornos demo viejos) ──
# Opt-in con ENV_TTL_HOURS>0. Cada ENV_TTL_CHECK_SECONDS recorre los workspaces
# por-usuario y destruye los entornos cuyo marker supera el TTL, reusando el
# destroy.auto.tfvars.json que persistió el deploy (con las creds). Off por
# default: destruir infra es una acción fuerte.
def _reap_expired_envs(ttl_hours: float) -> None:
    import subprocess as _sp
    from datetime import timedelta as _timedelta

    cutoff = datetime.now(timezone.utc) - _timedelta(hours=ttl_hours)
    users_root = auth.DATA_ROOT / "users"
    if not users_root.is_dir():
        return
    for udir in users_root.iterdir():
        try:
            tdir = udir / "terraform"
            marker = tdir / _PLATFORM_MARKER_NAME
            if not marker.is_file() or not tfstate.has_resources(tdir):
                continue
            data = json.loads(marker.read_text(encoding="utf-8"))
            ts = data.get("deployed_at")
            try:
                when = datetime.fromisoformat(ts) if ts else datetime.fromtimestamp(marker.stat().st_mtime, tz=timezone.utc)
            except ValueError:
                when = datetime.fromtimestamp(marker.stat().st_mtime, tz=timezone.utc)
            if when > cutoff:
                continue
            print(f"[ttl-reaper] destruyendo entorno vencido de {udir.name} (deployed {ts})", flush=True)
            r = _sp.run(["terraform", "destroy", "-auto-approve", "-input=false", "-no-color"],
                        cwd=tdir, env=tfstate.tf_env(), capture_output=True, text=True, timeout=1800)
            ok = r.returncode == 0
            audit.record("ttl_autodestroy", f"user_dir={udir.name} ok={ok}", user="(ttl-reaper)")
            if ok:
                try:
                    marker.unlink()
                except OSError:
                    pass
            else:
                print(f"[ttl-reaper] destroy falló para {udir.name}: {(r.stderr or r.stdout)[-400:]}", flush=True)
        except Exception as exc:
            print(f"[ttl-reaper] error con {udir.name}: {exc!r}", flush=True)


def _start_ttl_reaper() -> None:
    try:
        ttl = float(os.environ.get("ENV_TTL_HOURS", "0") or "0")
    except ValueError:
        ttl = 0.0
    if ttl <= 0:
        return
    interval = max(300, int(os.environ.get("ENV_TTL_CHECK_SECONDS", "1800") or "1800"))

    def _loop():
        import time as _t
        while True:
            try:
                _reap_expired_envs(ttl)
            except Exception:
                pass
            _t.sleep(interval)

    _threading.Thread(target=_loop, name="ttl-reaper", daemon=True).start()
    print(f"[ttl-reaper] activo: destruye entornos > {ttl}h (chequeo cada {interval}s)", flush=True)


_start_ttl_reaper()


# ── El cuidador de los plugins ───────────────────────────────────────────────
# Un pico de carga (todo arrancando a la vez al provisionar) deja cosas caídas
# que no se levantan solas: el Transform del perfil y el rollup son jobs
# continuos que, con una búsqueda rechazada, quedan en `failed` para siempre; y
# un backtest en INIT_TEST_FAILED, que Dashboards muestra como "Error". Visto
# en CSS 3.4: "rejected execution ... queued tasks = 1004" en el rollup de SIEM
# y un forecaster de ALyC en "Error". Al ver el caso en la plataforma ya se
# rearrancaban; esto lo hace sin que nadie lo abra (en una demo se muestra
# Dashboards). Solo con la cola de búsquedas casi vacía, y con tope por pieza:
# una falla que no es de carga no se rearranca para siempre.
_CUIDADOR_CADA_S = 600
_CUIDADOR_TOPE = 3
_cuidados: "dict[str, int]" = {}


def _cuidar_plugins(terraform_dir: Path) -> list[str]:
    """Rearranca lo caído de un entorno; devuelve qué (vacío si nada, si no
    hay cluster o si está cargado)."""
    import ciclo_de_vida as cdv
    import perfiles

    cluster = _cluster_with_public_access(terraform_dir)
    if not cluster.get("public_endpoint") and not cluster.get("endpoint"):
        return []
    password = _cluster_admin_password(terraform_dir)
    if not password:
        return []
    user, base = "admin", _os_base(cluster, _read_https_enabled_from_state(terraform_dir))
    cola = _cola_de_busquedas(base, user, password)
    if cola is None or cola >= _COLA_LIBRE:
        return []

    def toca(clave: str) -> bool:
        clave = f"{terraform_dir}|{clave}"
        if _cuidados.get(clave, 0) >= _CUIDADOR_TOPE:
            return False
        _cuidados[clave] = _cuidados.get(clave, 0) + 1
        return True

    hecho: list[str] = []
    estados = _read_estados(terraform_dir)
    for slug, entry in _read_pipelines_registry(terraform_dir).items():
        jobs = []
        if _perfil_de(slug, entry):
            jobs.append(("perfil", perfiles.nombre_del_transform(slug), "_plugins/_transform", "transform_metadata"))
        if "rollup" in (estados.get(slug) or {}):
            jobs.append(("rollup", cdv.nombre_del_rollup(slug), "_plugins/_rollup/jobs", "metadata"))
        if ((estados.get(slug) or {}).get("busqueda") or {}).get("ok"):
            jobs.append(("busqueda", busqueda.nombre_del_transform(slug), "_plugins/_transform", "transform_metadata"))
            idx = busqueda.indice(slug)

            def contar(consulta: dict) -> int:
                r = _os_req("POST", f"{base}/{idx}/_count", user, password, timeout=20, json_body={"query": consulta})
                try:
                    return int(r.json()["count"]) if _resp_ok(r) else 0
                except (ValueError, KeyError, TypeError):
                    return 0
            # Un campo que creció más allá del tope (ingesta en vivo con textos
            # siempre distintos): se para, para no cargar el nodo con el modelo.
            textos = contar(busqueda.CON_TEXTO)
            if textos > busqueda.MAX_TEXTOS and toca(f"{idx}|tope"):
                _os_req("POST", f"{base}/_plugins/_transform/{busqueda.nombre_del_transform(slug)}/_stop",
                        user, password, timeout=20)
                _guardar_estados(terraform_dir, slug, {"busqueda": {
                    **(estados.get(slug) or {}).get("busqueda", {}), "ok": False, "no_aplica": True,
                    "motivo": f"creció a {textos} textos distintos: se paró para no cargar el nodo"}})
                hecho.append(f"tope de textos · {slug}")
            # Un texto que quedó sin vector (el índice ya tenía textos cuando se
            # creó el pipeline): se vectoriza con el pipeline, adentro del cluster.
            elif contar(busqueda.SIN_VECTOR) and toca(f"{idx}|vectores") and _resp_ok(_os_req(
                    "POST", f"{base}/{idx}/_update_by_query?pipeline={busqueda.PIPELINE_DE_INGESTA}"
                            "&conflicts=proceed&wait_for_completion=false", user, password, timeout=30,
                    json_body={"query": busqueda.SIN_VECTOR})):
                hecho.append(f"vectores · {slug}")
        for nombre, jid, ruta, clave in jobs:
            cuerpo, _ = _leer(base, user, password, f"{ruta}/{jid}/_explain")
            info = (cuerpo or {}).get(jid)
            meta = (info.get(clave) or {}) if isinstance(info, dict) else {}
            if str(meta.get("status") or "").lower() == "failed" and toca(jid) \
                    and _rearrancar(base, user, password, f"{ruta}/{jid}"):
                hecho.append(f"{nombre} · {slug}")
    for slug, ids in _read_capabilities(terraform_dir).items():
        fc_ids = ids.get("forecaster_ids") or []
        for fc_id in fc_ids:
            _, estado = _forecast_test_state(base, user, password, fc_id, tries=1)
            if estado.startswith("INIT_TEST_FAILED") and toca(fc_id) and _lanzar_backtest(base, user, password, fc_id):
                hecho.append(f"backtest · {slug}")
        # Lo que muestra la tarjeta, al día: sin abrir el caso, un backtest que
        # terminó bien después seguía diciendo "Falló".
        try:
            if _rejuzgar_pronostico(base, user, password, terraform_dir, slug, fc_ids):
                hecho.append(f"estado del pronóstico · {slug}")
        except Exception as exc:  # noqa: BLE001 — el próximo turno
            print(f"[cuidador] no se pudo rejuzgar el pronóstico de '{slug}': {exc!r}")
        # Uno que terminó con pocos pasos (el cluster rechazó búsquedas) se relanza.
        for f in ((_read_estados(terraform_dir).get(slug) or {}).get("forecasting") or {}).get("forecasters") or []:
            if str(f.get("estado") or "").startswith("parcial") and f.get("id") in fc_ids \
                    and toca(f"{f['id']}|parcial") and _lanzar_backtest(base, user, password, f["id"]):
                hecho.append(f"backtest · {slug}")
    return hecho


def _dirs_con_entorno() -> list[Path]:
    """Las carpetas de Terraform con un entorno: la global (single-user) y la
    de cada usuario (hosteado)."""
    dirs = [Path(__file__).parent / "terraform"]
    users_root = auth.DATA_ROOT / "users"
    if users_root.is_dir():
        dirs += [u / "terraform" for u in users_root.iterdir() if (u / "terraform").is_dir()]
    return [d for d in dirs if (d / _PLATFORM_MARKER_NAME).is_file()]


@app.on_event("startup")
def _arrancar_cuidador() -> None:
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("CUIDADOR_DE_PLUGINS", "1") == "0":
        return

    def _loop():
        import time as _t
        while True:
            _t.sleep(_CUIDADOR_CADA_S)
            for td in _dirs_con_entorno():
                try:
                    hecho = _cuidar_plugins(td)
                    if hecho:
                        print(f"[cuidador] rearranqué: {', '.join(hecho)}", flush=True)
                except Exception as exc:  # noqa: BLE001 — el próximo turno
                    print(f"[cuidador] {td}: {exc!r}", flush=True)

    _threading.Thread(target=_loop, name="cuidador-de-plugins", daemon=True).start()

# Registro de pipelines activas en el cluster. Cada "Nuevo pipeline" agrega una
# entrada (slug → conf + flags + índice/prefijo) que corre EN PARALELO con las
# demás. Es la fuente de verdad para reconstruir la var `pipelines` de Terraform
# en cada deploy (sin esto, un apply con el mapa vacío destruiría las otras).
# `deploy.auto.tfvars.json` se borra tras cada deploy; este registro persiste.
_PIPELINES_REGISTRY_NAME = ".pipelines.json"
# Tope de pipelines por usuario. Default 0 = SIN límite: en vez de cortar, se
# escala el flavor y se reparten los workers de Logstash entre las pipelines (ver
# _capacity_for). Poné MAX_PIPELINES_PER_USER>0 solo si querés un tope duro.
try:
    _MAX_PIPELINES = max(0, int(os.environ.get("MAX_PIPELINES_PER_USER", "0")))
except ValueError:
    _MAX_PIPELINES = 0


# Un entorno pesado (muchos casos, o el SIEM con Security Analytics procesando
# toda la ingesta) satura un nodo de 4 vCPU: OpenSearch va a 8u16g con 80 GB.
# Logstash no cambia. Solo al CREAR el cluster: después se conserva el que
# tiene (cambiarle el flavor a uno existente lo podría reemplazar).
_FLAVOR_PESADO, _DISCO_PESADO = "ess.spec-8u16g", 80
_CASOS_PESADO = 5


def _con_seguridad(request: "TerraformDeployRequest") -> "set[str]":
    """Los casos del deploy con reglas de Security Analytics (las del body o las
    del caso guardado), salvo que se hayan apagado en el paso 2."""
    return {c.slug for c in (request.cases or [])
            if (c.seguridad or (custom_cases.get_case(c.slug) or {}).get("seguridad"))
            and "security_analytics" not in (c.excluir or (custom_cases.get_case(c.slug) or {}).get("excluir") or [])}


def _entorno_pesado(slugs, con_seguridad: "set[str] | None" = None) -> bool:
    """Muchos casos, o alguno con Security Analytics: sus monitores por
    documento procesan toda la ingesta (visto: FortiAnalyzer con 3 casos más
    llenó la cola de búsquedas de un nodo de 4 vCPU, y el chat contestaba
    "all shards failed"). `con_seguridad`: los casos con reglas de un
    dataset nuevo (los curados ya se saben)."""
    slugs = list(slugs or [])
    seguridad = set(verticals.security_specs()) | set(con_seguridad or ())
    return len(slugs) >= _CASOS_PESADO or any(s in seguridad for s in slugs)


def _opensearch_del_state(terraform_dir: Path) -> "tuple[str, int] | None":
    """(flavor, disco) del cluster OpenSearch que ya existe, o None."""
    try:
        state = tfstate.read_state(terraform_dir)
    except Exception:  # noqa: BLE001
        return None
    for res in (state or {}).get("resources") or []:
        if res.get("type") == "huaweicloud_css_cluster":
            for i in res.get("instances") or []:
                nodo = ((i.get("attributes") or {}).get("node_config") or [{}])[0]
                flavor, vol = nodo.get("flavor"), ((nodo.get("volume") or [{}])[0]).get("size")
                if flavor and vol:
                    return flavor, int(vol)
    return None


def _capacity_for(num_pipelines: int, pesado: bool = False) -> dict:
    """Capacidad del cluster: flavor FIJO en 4u8g (4 vCPU, 8 GB) para OpenSearch
    y Logstash y discos de 40 GB — no escala con la cantidad de pipelines. Los
    4 vCPU del nodo Logstash se reparten entre las pipelines (workers por
    pipeline) para no sobre-suscribir el nodo fijo.

        1-2 pipelines → 2 workers c/u
        3+            → 1 worker c/u (4 vCPU // n, mín 1)
    """
    n = max(1, int(num_pipelines))
    workers = max(1, min(2, 4 // n))
    return {
        "logstash_flavor": "ess.spec-4u8g",
        "opensearch_flavor": _FLAVOR_PESADO if pesado else "ess.spec-4u8g",
        "pipeline_workers": workers,
        "opensearch_volume_size": _DISCO_PESADO if pesado else 40, "logstash_volume_size": 40,
    }


def _determine_flavor(num_pipelines: int, pesado: bool = False) -> tuple[str, str]:
    """Compat: solo los flavors (para los callers viejos)."""
    c = _capacity_for(num_pipelines, pesado)
    return (c["logstash_flavor"], c["opensearch_flavor"])


def _read_pipelines_registry(terraform_dir: Path) -> dict[str, dict]:
    """Lee el registro de pipelines, o {} si no existe / está corrupto."""
    f = terraform_dir / _PIPELINES_REGISTRY_NAME
    if not f.exists():
        return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _huawei_infra_tfvars() -> dict[str, str]:
    """IDs de infra de ⚙ Configuración para el deploy.auto.tfvars.json.

    Solo si el SA configuró la terna vpc/subnet/security group (todo o nada:
    mezclar la VPC de una cuenta con la subnet del tfvars estático no puede
    funcionar). AZ y región acompañan si están; si no, quedan los defaults."""
    values = get_huawei_settings()
    if not all(values.get(f) for f in ("vpc_id", "subnet_id", "security_group_id")):
        return {}
    infra = {
        "vpc_id": values["vpc_id"],
        "subnet_id": values["subnet_id"],
        "security_group_id": values["security_group_id"],
    }
    if values.get("availability_zone"):
        infra["availability_zone"] = values["availability_zone"]
    if values.get("region"):
        infra["region"] = values["region"]
    return infra


def _anotar_rechazos(terraform_dir: Path, rechazadas: dict[str, str], slugs: list[str]) -> None:
    """Anota en el registro el rechazo de CSS de cada configuración de este
    deploy, o lo borra si esta vez no la rechazó."""
    registry = _read_pipelines_registry(terraform_dir)
    cambio = False
    for slug in slugs:
        entrada = registry.get(slug)
        if not isinstance(entrada, dict):
            continue
        nuevo = rechazadas.get(slug)
        if nuevo and entrada.get("config_rechazo") != nuevo:
            entrada["config_rechazo"] = nuevo
            cambio = True
        elif not nuevo and "config_rechazo" in entrada:
            del entrada["config_rechazo"]
            cambio = True
    if cambio:
        _write_pipelines_registry(terraform_dir, registry)


def _write_pipelines_registry(terraform_dir: Path, registry: dict[str, dict]) -> None:
    """Persiste el registro de pipelines (best-effort)."""
    try:
        (terraform_dir / _PIPELINES_REGISTRY_NAME).write_text(
            json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        print(f"[deploy] no se pudo persistir el registro de pipelines: {exc!r}")


def _registry_label(slug: str) -> str:
    """Nombre de la fuente que se persiste en el registro de pipelines.

    Lo lee el chatbot para rotular de dónde salen los datos. Sin esto un caso
    creado desde el Builder quedaba con label `""` y el asistente lo llamaba
    "Tus logs" en vez de por su nombre.

    Existe como función porque hay varios lugares que escriben el registro (los
    caminos SSE y no-SSE, cada uno con su rama multi-caso y de caso único) y el
    fallback estaba puesto en uno solo. Antes recibía también un `industry_label`
    del flujo "Ya está en un bucket", que ya no existe.
    """
    return custom_cases.label_for(slug) or ""


def _remove_pipelines_registry(terraform_dir: Path) -> None:
    """Borra el registro (best-effort). Lo llama el destroy al terminar."""
    try:
        (terraform_dir / _PIPELINES_REGISTRY_NAME).unlink(missing_ok=True)
    except OSError:
        pass


# ── Registro de capabilities provisionadas (ml-commons / AD / forecast / alert) ──
# Sibling de `.pipelines.json`: por slug guarda los IDs de los artefactos creados
# en el cluster (agent, models, connectors, detector, forecaster, monitor) para
# que el copiloto los use (agent_id) y el destroy los limpie.
_CAPABILITIES_REGISTRY_NAME = ".capabilities.json"


# Los casos de "Activar los plugins" corren de a varios (ver
# `_CASOS_EN_PARALELO`): leer el registro mientras otro lo escribe lo veía
# truncado (vacío: el caso se creía sin nada y lo recreaba), y escribirlo entero
# pisaba lo que otro guardó. Lecturas y escrituras, de a una; lo que lee,
# cambia y escribe, entero adentro del lock.
_REGISTRO_LOCK = _threading.RLock()


def _read_capabilities(terraform_dir: Path) -> dict[str, dict]:
    f = terraform_dir / _CAPABILITIES_REGISTRY_NAME
    with _REGISTRO_LOCK:
        if not f.exists():
            return {}
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}


def _write_capabilities(terraform_dir: Path, registry: dict[str, dict]) -> None:
    with _REGISTRO_LOCK:
        try:
            (terraform_dir / _CAPABILITIES_REGISTRY_NAME).write_text(
                json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as exc:
            print(f"[capabilities] no se pudo persistir el registro: {exc!r}")


def _guardar_ids_del_caso(terraform_dir: Path, slug: str, antes: dict, ids: dict) -> None:
    """Guarda lo que este paso cambió de los ids del caso (contra `antes`, lo
    último que guardó), sobre lo que hay AHORA en el registro. Escribir los ids
    enteros pisaba lo que otro guardó mientras tanto: el agente, que se asigna
    a todos los casos en el medio. Deja `antes` al día."""
    with _REGISTRO_LOCK:
        registro = _read_capabilities(terraform_dir)
        actual = dict(registro.get(slug) or {})
        for clave in set(antes) | set(ids):
            if clave not in ids:
                actual.pop(clave, None)
            elif antes.get(clave) != ids[clave]:
                actual[clave] = ids[clave]
        registro[slug] = actual
        _write_capabilities(terraform_dir, registro)
    antes.clear()
    antes.update(json.loads(json.dumps(ids)))


# Qué plugins tiene el cluster (lo detecta `_registrar_capacidades`). Aparte de
# `.capabilities.json`, que es slug → IDs: acá no hay slugs.
_CLUSTER_FEATURES_NAME = ".cluster_features.json"


def _read_cluster_features(terraform_dir: Path) -> dict:
    try:
        data = json.loads((terraform_dir / _CLUSTER_FEATURES_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _write_cluster_features(terraform_dir: Path, feats: dict) -> None:
    try:
        (terraform_dir / _CLUSTER_FEATURES_NAME).write_text(
            json.dumps(feats, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"[capacidades] no se pudo persistir: {exc!r}")


def _remove_capabilities(terraform_dir: Path) -> None:
    for nombre in (_CAPABILITIES_REGISTRY_NAME, _ESTADOS_NAME):
        try:
            (terraform_dir / nombre).unlink(missing_ok=True)
        except OSError:
            pass


# Cómo quedó cada plugin en la última provisión, por caso (y `_cluster` para lo
# que es de todo el cluster): lo muestra la vista Plugins. Antes solo vivía en
# la respuesta de "Provisionar plugins" y en Actividad, sin el detalle de los
# backtests.
_ESTADOS_NAME = ".estado_plugins.json"


def _read_estados(terraform_dir: Path) -> dict:
    try:
        data = json.loads((terraform_dir / _ESTADOS_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _guardar_estados(terraform_dir: Path, slug: str, nuevo: dict) -> None:
    import plugins_vista as pv

    nuevo = {k: v for k, v in (nuevo or {}).items() if v}
    if not nuevo:
        return
    todo = _read_estados(terraform_dir)
    todo[slug] = pv.mezclar(todo.get(slug) or {}, nuevo)
    try:
        (terraform_dir / _ESTADOS_NAME).write_text(json.dumps(todo, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"[plugins] no se pudo guardar el estado: {exc!r}")


def _stored_opensearch_password(terraform_dir: Path) -> str:
    """La password del cluster que YA existe, o "" si no hay cluster.

    Orden: el archivo de teardown, el tfvars del deploy si quedó, y el state
    (el recurso `huaweicloud_css_cluster` la guarda). Sin default: para armar
    un tfvars, una password inventada es peor que ninguna — Terraform
    intentaría CAMBIAR la del cluster."""
    for name in (_DESTROY_CREDS_NAME, "deploy.auto.tfvars.json"):
        f = terraform_dir / name
        if f.exists():
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                if d.get("opensearch_password"):
                    return str(d["opensearch_password"])
            except (json.JSONDecodeError, OSError):
                pass
    try:
        estado = tfstate.read_state(terraform_dir)
        return str(tfstate.resource_attributes(estado, "huaweicloud_css_cluster").get("password") or "")
    except Exception:  # noqa: BLE001
        return ""


def _cluster_admin_password(terraform_dir: Path) -> str:
    """Password admin de OpenSearch para llamadas REST fuera del wizard (ej. el
    copiloto en modo datos). Orden: la del cluster → env → default de plataforma."""
    return _stored_opensearch_password(terraform_dir) or os.getenv("OPENSEARCH_PASSWORD", "Huawei1234")


def _cluster_hwc_creds(terraform_dir: Path) -> "tuple[str, str]":
    """AK/SK de Huawei persistidos en los tfvars — para llamar a la API del CSS
    (Cluster Routes) sobre un cluster ya desplegado, sin re-pedir creds."""
    for name in ("destroy.auto.tfvars.json", "deploy.auto.tfvars.json"):
        f = terraform_dir / name
        if f.exists():
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                ak = d.get("hwc_access_key") or d.get("obs_access_key") or ""
                sk = d.get("hwc_secret_key") or d.get("obs_secret_key") or ""
                if ak and sk:
                    return str(ak), str(sk)
            except (json.JSONDecodeError, OSError):
                pass
    return os.getenv("HWC_ACCESS_KEY", ""), os.getenv("HWC_SECRET_KEY", "")


def _slug_from_index(index_name: str) -> str:
    """Deriva un slug estable del nombre de índice del output.

    El slug es la clave del pipeline en el mapa de Terraform y parte del nombre
    de la configuración (`${project}-${slug}`). Tomamos el prefijo antes del
    date-math y lo saneamos a ``[a-z0-9-]``. Como el frontend garantiza un
    índice distinto por pipeline en reuse (``logs``, ``logs-ej2``…), los slugs
    salen únicos sin trackear estado extra.

      - ``"logs-%{+YYYY.MM}"``  → ``"logs"``
      - ``"logs-ej2-%{+YYYY.MM}"`` → ``"logs-ej2"``
    """
    base = (index_name or "").split("%{", 1)[0].strip().rstrip("-._/ ")
    slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    return slug or "pipeline"


# Artifact del index template, persistido en el deploy para que "Mi
# Infraestructura" lo muestre (hidratado del disco, sobrevive F5) sin tener
# que pasar por el wizard. Se arma de los `fields` (tipos) del step 2.
_INDEX_TEMPLATE_ARTIFACT_NAME = ".index_template.json"


def _write_index_template_artifact(terraform_dir: Path, request: "TerraformDeployRequest") -> None:
    """Construye el index template de los fields del deploy y lo persiste.
    Multi-deploy: un template POR caso (cada tipo tiene su índice + sus fields),
    concatenados en el snippet. Best-effort: si no hay fields o falla, no rompe."""
    try:
        base_name = request.project_name or "log-analytics"
        if request.cases:
            cases = [c for c in request.cases if c.fields]
            if not cases:
                return
            snippets, patterns, first_tpl = [], [], None
            for case in cases:
                # Los tipos predefinidos parsean a top-level (namespace "").
                tpl = build_index_template(case.fields, "", case.index_name)
                snippets.append(put_snippet(f"{base_name}-{case.slug}", tpl))
                patterns.append(index_pattern_from_name(case.index_name))
                if first_tpl is None:
                    first_tpl = tpl
            artifact = {
                "template_name": base_name,
                "index_pattern": ", ".join(patterns),
                "template": first_tpl,
                "put_snippet": "\n\n".join(snippets),
            }
        else:
            if not request.fields:
                return
            template = build_index_template(
                request.fields, request.namespace, request.opensearch_index
            )
            artifact = {
                "template_name": base_name,
                "index_pattern": index_pattern_from_name(request.opensearch_index),
                "template": template,
                "put_snippet": put_snippet(base_name, template),
            }
        (terraform_dir / _INDEX_TEMPLATE_ARTIFACT_NAME).write_text(
            json.dumps(artifact, ensure_ascii=False), encoding="utf-8"
        )
    except Exception as exc:  # noqa: BLE001 — best-effort, no rompemos el deploy
        print(f"[deploy] no se pudo persistir el index template: {exc!r}")


def _read_index_template_artifact(terraform_dir: Path) -> dict[str, Any] | None:
    """Lee el artifact del index template, o None si no existe / corrupto."""
    f = terraform_dir / _INDEX_TEMPLATE_ARTIFACT_NAME
    if not f.exists():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


# Credenciales persistidas para el teardown. `terraform destroy` necesita los
# mismos AK/SK/password del provider que el apply; sin ellos, terraform los
# pide por stdin y el subprocess se cuelga hasta el timeout. Las guardamos en
# un `*.auto.tfvars.json` (auto-cargado por terraform) que vive hasta el
# destroy. El destroy lo borra al terminar.
_DESTROY_CREDS_NAME = "destroy.auto.tfvars.json"


def _write_destroy_creds(terraform_dir: Path, request: "TerraformDeployRequest") -> None:
    """Persiste lo que el teardown necesita y el deploy.auto.tfvars.json ya no
    tiene (se borra al terminar el deploy): las credenciales del provider y las
    variables REQUERIDAS de infra (vpc/subnet/sg/az), que en Docker no tienen
    otro origen. Sin las segundas, `terraform destroy` moría con "No value for
    required variable". Ningún secreto nuevo: es el mismo archivo de siempre."""
    # MERGE con lo que ya había, no reemplazo. La fase 2 llega sin password
    # (el body se rearma desde /terraform/status tras un F5) y, cuando esto
    # empezó a escribir también los IDs de infra, ese request pisó el archivo
    # SIN la password: el apply siguiente murió con "No value for required
    # variable opensearch_password". Lo que el request no trae, se conserva.
    creds: dict[str, Any] = {}
    archivo = terraform_dir / _DESTROY_CREDS_NAME
    if archivo.exists():
        try:
            creds = json.loads(archivo.read_text(encoding="utf-8")) or {}
        except (json.JSONDecodeError, OSError):
            creds = {}
    if request.obs_access_key:
        creds["hwc_access_key"] = request.obs_access_key
        creds["obs_access_key"] = request.obs_access_key
    if request.obs_secret_key:
        creds["hwc_secret_key"] = request.obs_secret_key
        creds["obs_secret_key"] = request.obs_secret_key
    if request.opensearch_password:
        creds["opensearch_password"] = request.opensearch_password
    creds.update(_huawei_infra_tfvars())
    huawei_project_id = get_huawei_project_id()
    if huawei_project_id:
        creds["huawei_project_id"] = huawei_project_id
    # También lo llama el destroy con un `TerraformDestroyRequest`, que no
    # tiene este campo.
    if getattr(request, "existing_opensearch_endpoint", ""):
        creds["existing_opensearch_endpoint"] = request.existing_opensearch_endpoint
    if not creds:
        return
    try:
        (terraform_dir / _DESTROY_CREDS_NAME).write_text(
            json.dumps(creds, ensure_ascii=False), encoding="utf-8"
        )
    except OSError as exc:
        print(f"[deploy] no se pudo persistir creds de teardown: {exc!r}")


def _build_dashboards_url(cluster: dict[str, str], https_enabled: bool = True) -> str:
    """Construye la URL de OpenSearch Dashboards.

    Prioriza la consola Huawei (accesible desde internet) si hay
    project_id (del .env) + cluster_id (del state). Si falta alguno, cae al
    link interno por VPC (solo accesible desde una VM de la misma VPC).
    """
    cluster_id = cluster.get("id", "")
    # Para el link directo preferimos el endpoint público (EIP) sobre el privado.
    endpoint = cluster.get("public_endpoint", "") or cluster.get("endpoint", "")
    project_id = get_huawei_project_id()
    region = get_region()
    if project_id and cluster_id:
        return (
            f"https://{region}-console.huaweicloud.com/elasticsearch/kibana/"
            f"{region}/{project_id}/{cluster_id}/app/login"
        )
    if endpoint:
        proto = "https" if https_enabled else "http"
        return f"{proto}://{endpoint}/_dashboards"
    return ""


_INDEX_TEMPLATE_APPLY_RETRIES = 3
_INDEX_TEMPLATE_APPLY_RETRY_DELAY = 5.0


def _quitar_template_viejo_del_caso(base_url: str, user: str, password: str, base_name: str,
                                    nombre: str, tpl: dict, error: str) -> bool:
    """Si el template no entra porque otro de la PLATAFORMA (su nombre es el del
    proyecto o empieza con él) cubre exactamente los mismos índices, ese es el
    de antes del mismo caso (el que se llamaba solo como el proyecto): se borra
    para que entre el nuevo. Uno ajeno o con otros patrones no se toca. True si
    borró alguno (hay que reintentar)."""
    import re as _re
    import requests

    m = _re.search(r"matching patterns from existing templates \[([^\]]*)\]", error)
    if not m:
        return False
    propios = set(tpl.get("index_patterns") or [])
    borrado = False
    for otro in (n.strip() for n in m.group(1).split(",")):
        if not otro or otro == nombre or not (otro == base_name or otro.startswith(f"{base_name}-")):
            continue
        try:
            r = requests.get(f"{base_url}/_index_template/{otro}", auth=(user, password), timeout=30, verify=False)
            sus = set((((r.json() or {}).get("index_templates") or [{}])[0].get("index_template") or {})
                      .get("index_patterns") or []) if r.status_code == 200 else set()
        except Exception:  # noqa: BLE001 — best-effort
            continue
        if sus != propios:
            continue
        d = requests.delete(f"{base_url}/_index_template/{otro}", auth=(user, password), timeout=30, verify=False)
        print(f"[index-template] '{otro}' cubría los mismos índices que '{nombre}': borrado ({d.status_code})")
        borrado = borrado or d.status_code in (200, 404)
    return borrado


def _apply_index_templates(
    request: "TerraformDeployRequest",
    cluster: dict[str, str],
) -> bool:
    """Aplica el/los index template(s) al cluster con un PUT directo a
    `_index_template/<name>`, reemplazando el paso manual de Dev Tools.

    Alcanza el cluster por el endpoint PÚBLICO (EIP) igual que el import de
    dashboards. Construye el template con `build_index_template` (mismos fields
    que `_write_index_template_artifact`). Best-effort con reintentos: si falla,
    retorna False sin romper el deploy (queda el snippet manual como fallback).
    """
    import requests

    endpoint = cluster.get("public_endpoint", "") or cluster.get("endpoint", "")
    if not endpoint:
        print("[index-template] no hay endpoint del cluster — skip")
        return False
    if not request.opensearch_password:
        print("[index-template] no hay password — skip")
        return False

    base_name = request.project_name or "log-analytics"
    templates: list[tuple[str, dict[str, Any]]] = []
    if request.cases:
        for case in request.cases:
            # Precedencia: template curado (verbatim, ej. fintech-transactions con
            # nested/geo_point/index.sort) → si no, el auto-generado de los campos.
            bundled = _bundled_index_template(case.slug)
            if bundled is not None:
                templates.append((f"{base_name}-{case.slug}", bundled))
                continue
            if not case.fields:
                continue
            # Predefinidos: parsean a top-level (namespace "").
            templates.append((
                f"{base_name}-{case.slug}",
                build_index_template(case.fields, "", case.index_name),
            ))
    else:
        # Con el nombre del caso, como en la lista: con el del proyecto solo, el
        # segundo caso agregado de a uno pisaba el template del primero (sus
        # índices de los meses siguientes quedaban sin tipar).
        slug = (request.pipeline_slug or "").strip() or _slug_from_index(request.opensearch_index)
        nombre = f"{base_name}-{slug}" if slug else base_name
        bundled = _bundled_index_template(request.pipeline_slug)
        if bundled is not None:
            templates.append((nombre, bundled))
        elif request.fields:
            templates.append((
                nombre,
                build_index_template(request.fields, request.namespace, request.opensearch_index),
            ))

    if not templates:
        print("[index-template] no hay fields — nada para aplicar")
        return False

    # Los casos con Security Analytics llevan su alias en el template: así cada
    # índice mensual (siem-2025.08, …) entra al alias del detector apenas se crea.
    import seguridad
    con_seguridad = _specs_de_seguridad(_active_terraform_dir())
    casos = request.cases or []
    for i, (name, tpl) in enumerate(templates):
        caso = next((c for c in casos if f"{base_name}-{c.slug}" == name), None)
        if caso is None or caso.slug not in con_seguridad:
            continue
        tpl = json.loads(json.dumps(tpl))   # copia: el curado no se toca
        alias = seguridad.alias_del_caso(index_pattern_from_name(caso.index_name))
        tpl.setdefault("template", {}).setdefault("aliases", {})[alias] = {}
        templates[i] = (name, tpl)

    proto = "https" if request.https_enabled else "http"
    user = request.opensearch_user or "admin"
    if cluster.get("public_endpoint"):
        print(f"[index-template] usando endpoint público {endpoint}")

    def _poner(url: str, cuerpo: dict[str, Any]):
        return requests.put(
            url,
            json=cuerpo,
            auth=(user, request.opensearch_password),
            headers={"Content-Type": "application/json"},
            timeout=30,
            verify=False,
        )

    all_ok = True
    for name, tpl in templates:
        url = f"{proto}://{endpoint}/_index_template/{name}"
        applied = False
        for attempt in range(1, _INDEX_TEMPLATE_APPLY_RETRIES + 1):
            try:
                resp = _poner(url, tpl)
                # Un cluster sin el códec rechaza el template ENTERO, y sin
                # template los campos quedarían sin tipar. Se aplica igual, con
                # el códec por defecto: un índice más pesado, pero bien tipado.
                if (resp.status_code == 400 and tiene_codec(tpl)
                        and "codec" in (resp.text or "").lower()):
                    print(f"[index-template] el cluster no admite el códec de '{name}': va sin él")
                    tpl = sin_codec(tpl)
                    resp = _poner(url, tpl)
                if resp.status_code == 400 and _quitar_template_viejo_del_caso(
                        f"{proto}://{endpoint}", user, request.opensearch_password, base_name, name, tpl,
                        resp.text or ""):
                    resp = _poner(url, tpl)
                if resp.status_code in (200, 201):
                    print(f"[index-template] aplicado '{name}' (attempt {attempt})")
                    applied = True
                    break
                print(f"[index-template] '{name}' status {resp.status_code}: {resp.text[:200]}")
            except Exception as exc:  # noqa: BLE001 — best-effort
                print(f"[index-template] error aplicando '{name}' (attempt {attempt}): {exc!r}")
            if attempt < _INDEX_TEMPLATE_APPLY_RETRIES:
                time.sleep(_INDEX_TEMPLATE_APPLY_RETRY_DELAY)
        if not applied:
            print(f"[index-template] no se pudo aplicar '{name}' tras {_INDEX_TEMPLATE_APPLY_RETRIES} intentos")
        all_ok = all_ok and applied
    return all_ok


def _delete_indices(endpoint: str, pattern: str, password: str,
                    https_enabled: bool, user: str = "admin") -> int:
    """Borra los índices concretos que matchean `pattern` (ej. `firewall-*`).

    Lista primero (`_cat/indices`) y borra por NOMBRE exacto — así no choca con
    `action.destructive_requires_name`, que bloquea el delete por wildcard.
    Best-effort: loguea y sigue.
    """
    import requests

    proto = "https" if https_enabled else "http"
    try:
        r = requests.get(
            f"{proto}://{endpoint}/_cat/indices/{pattern}?h=index&format=json",
            auth=(user, password), timeout=30, verify=False,
        )
        if r.status_code != 200:
            return 0
        names = [row.get("index") for row in r.json() if row.get("index")]
    except Exception as exc:  # noqa: BLE001 — best-effort
        print(f"[clear-index] no pude listar '{pattern}': {exc!r}")
        return 0
    deleted = 0
    for name in names:
        try:
            d = requests.delete(f"{proto}://{endpoint}/{name}", auth=(user, password),
                                timeout=30, verify=False)
            if d.status_code in (200, 404):
                deleted += 1
        except Exception as exc:  # noqa: BLE001
            print(f"[clear-index] error borrando '{name}': {exc!r}")
    if deleted:
        print(f"[clear-index] borré {deleted} índice(s) de '{pattern}'")
    return deleted


_CONF_OK = "available"


def _estado_configuraciones(terraform_dir: Path) -> dict[str, str]:
    """`slug -> status` de cada configuración de Logstash, según el state.

    CSS valida el `.conf` al crear la configuración (corre el equivalente a
    `--config.test_and_exit`) y la deja en `available` o `unavailable`. Ese
    estado viaja al state de Terraform y hasta ahora no lo miraba nadie: un
    `.conf` que no compila daba "Apply complete!" igual, y el SA se enteraba
    mirando la consola de CSS o, peor, viendo que no entraba un documento.
    """
    try:
        estado = tfstate.read_state(terraform_dir)
    except Exception:  # noqa: BLE001 — best-effort, no rompe el deploy
        return {}
    fuera: dict[str, str] = {}
    for clave, attrs in tfstate.resource_instances(
            estado, "huaweicloud_css_logstash_configuration"):
        slug = clave or str(attrs.get("name", "")).removeprefix("pipeline-")
        fuera[slug] = str(attrs.get("status", "") or "")
    return fuera


def _verificar_configuraciones(terraform_dir: Path):
    """Un `step` por configuración: `available` o el problema, dicho."""
    estados = _estado_configuraciones(terraform_dir)
    for slug, estado in sorted(estados.items()):
        if estado == _CONF_OK:
            yield _sse({"type": "step", "name": f"Configuración · {slug}", "ok": True,
                        "reason": estado})
        else:
            yield _sse({"type": "step", "name": f"Configuración · {slug}", "ok": False,
                        "reason": (f"CSS la dejó en `{estado or 'sin estado'}`: Logstash no pudo "
                                   f"compilar el configuration file, así que esa pipeline no "
                                   f"va a ingerir nada. Revisá el log de la pipeline en la "
                                   f"consola de CSS.")})
    print(f"[deploy-stream] configuraciones: {estados or 'sin datos'}")


# "Activar los plugins" con la ingesta todavía entrando (14 casos con un worker
# cada uno tardan unos 20 minutos) armaba los detectores y los backtests sobre la
# mitad de los datos, y los dashboards abrían sobre un rango corto. Se espera a
# que deje de crecer, con un tope. Solo las pipelines que leen sus archivos una
# vez: una fuente en vivo crece siempre.
_INGESTA_SONDEO_S = 30.0
_INGESTA_ESPERA_MAX_S = 1800.0


def _se_lee_una_vez(entry: dict) -> bool:
    return "watch_for_new_files => false" in (entry.get("pipeline_conf") or "")


def _patrones_que_se_leen_una_vez(pipe_reg: dict, slugs: list[str]) -> list[str]:
    return [index_pattern_from_name((pipe_reg.get(s) or {}).get("index") or f"{s}-%{{+YYYY.MM}}")
            for s in slugs if _se_lee_una_vez(pipe_reg.get(s) or {})]


def _contar_documentos(base: str, user: str, password: str, patrones: list[str]) -> "int | None":
    """Los documentos de todos los `patrones`, o None si alguno no contestó."""
    total = 0
    for patron in patrones:
        n = _index_doc_count(base, user, password, patron)
        if n is None:
            return None
        total += n
    return total


def _esperar_que_termine_la_ingesta(base: str, user: str, password: str, pipe_reg: dict,
                                    slugs: list[str], run: dict) -> None:
    """Espera a que los índices de los casos que se leen una vez dejen de
    crecer (dos cuentas seguidas iguales), con un tope. Lo dice en Actividad."""
    patrones = _patrones_que_se_leen_una_vez(pipe_reg, slugs)

    def contar() -> "int | None":
        return _contar_documentos(base, user, password, patrones)

    anterior = contar() if patrones else None
    if anterior is None:
        return
    inicio, avisado = time.monotonic(), False
    while True:
        time.sleep(_INGESTA_SONDEO_S)
        ahora = contar()
        if ahora is None or ahora == anterior:
            break
        if time.monotonic() - inicio >= _INGESTA_ESPERA_MAX_S:
            runs.step(run, "Ingesta", False, f"sigue entrando después de {int(_INGESTA_ESPERA_MAX_S // 60)} min: "
                                             "pronósticos y anomalías se arman con lo que hay")
            return
        if not avisado:
            por_minuto = (ahora - anterior) * 60 / max(_INGESTA_SONDEO_S, 1)
            runs.step(run, "Ingesta", True, f"sigue entrando (unos {por_minuto:,.0f} documentos por minuto): "
                                            "pronósticos y anomalías esperan a que termine".replace(",", "."))
            avisado = True
        anterior = ahora
    if avisado:
        runs.step(run, "Ingesta", True, f"terminó: {anterior:,} documentos".replace(",", "."))


def _index_doc_count(base: str, user: str, password: str, index_pattern: str) -> int | None:
    """Documentos que hay en el índice, o None si no se pudo preguntar."""
    r = _os_req("GET", f"{base}/{index_pattern}/_count", user, password, timeout=15)
    if r is None or r.status_code == 404:
        return 0 if r is not None else None
    if r.status_code not in (200, 201):
        return None
    try:
        return int(r.json().get("count", 0))
    except (ValueError, TypeError, AttributeError):
        return None


# Cuánto esperar a que aparezca el primer documento. El input s3 de Logstash
# poléa cada 60 s (`interval => 60`), así que antes del minuto no hay nada que
# ver; con dos vueltas y media alcanza para distinguir "todavía no" de "no va a
# pasar". Se cuenta en intentos y no en reloj: así un test que anula el sleep
# termina en el acto en vez de girar en vacío los mismos minutos.
_INGESTA_INTENTOS = 10
_INGESTA_PASO_S = 15


def _verificar_ingesta(request: "TerraformDeployRequest", cluster: dict[str, str]):
    """¿Entró algún documento? Es la única prueba de que la pipeline funciona.

    Terraform diciendo "success" no significa nada: crea la configuración y se
    va. Logstash puede no compilar la pipeline, o compilarla y quedarse poleando
    un prefijo vacío —"No files found in bucket" cada 60 s— y el resultado es el
    mismo cluster vacío sin un solo error a la vista. El 9600 de Logstash no está
    expuesto (vive en la VPC privada; el NAT publica 9200 y Kibana), así que la
    señal honesta es el contador de documentos del índice.

    Generador de eventos SSE. Nunca hace fallar el deploy: informa.
    """
    base = _os_base(cluster, request.https_enabled)
    user = request.opensearch_user or "admin"
    if not base.rsplit("//", 1)[-1] or not request.opensearch_password:
        return
    if request.cases:
        objetivos = [(c.slug, index_pattern_from_name(c.index_name)) for c in request.cases]
    else:
        slug = (request.pipeline_slug or "").strip() or _slug_from_index(request.opensearch_index)
        objetivos = [(slug, index_pattern_from_name(request.opensearch_index))]

    yield _sse({"type": "progress", "percent": _PCT_INGESTA_DESDE, "phase": "Verificando ingesta",
                "message": "Esperando los primeros documentos…"})
    pendientes = dict(objetivos)
    vistos: dict[str, int] = {}
    for intento in range(_INGESTA_INTENTOS):
        if not pendientes:
            break
        time.sleep(_INGESTA_PASO_S)
        # La espera puede durar minutos: la barra avanza con cada consulta en
        # vez de quedarse clavada en el mismo número.
        yield _sse({"type": "progress", "phase": "Verificando ingesta",
                    "percent": round(_PCT_INGESTA_DESDE + (_PCT_INGESTA_HASTA - _PCT_INGESTA_DESDE)
                                     * (intento + 1) / _INGESTA_INTENTOS, 1),
                    "message": "Esperando los primeros documentos…"})
        for slug, patron in list(pendientes.items()):
            n = _index_doc_count(base, user, request.opensearch_password, patron)
            if n:
                vistos[slug] = n
                del pendientes[slug]
                yield _sse({"type": "step", "name": f"Ingesta · {slug}", "ok": True,
                            "reason": f"{n:,} documentos en {patron}".replace(",", ".")})
    for slug, patron in pendientes.items():
        yield _sse({"type": "step", "name": f"Ingesta · {slug}", "ok": False,
                    "reason": (f"sin documentos en {patron} después de "
                               f"{_INGESTA_INTENTOS * _INGESTA_PASO_S // 60} min. Mirá, en este "
                               f"orden: que el prefijo del bucket tenga objetos, que el filtro "
                               f"matchee las líneas, y el log de la pipeline en la consola de CSS.")})
    print(f"[deploy-stream] ingesta verificada: {vistos or 'sin documentos'}")


def _rango_de_los_dashboards(request: "TerraformDeployRequest", cluster: dict[str, str], terraform_dir: Path):
    """Con los primeros documentos adentro, los dashboards abren sobre el rango
    de los datos. Antes quedaban hasta "Activar los plugins" con la ventana
    fija de la puesta en marcha (2025-07…2026-07): un caso con datos de
    octubre abría vacío. La ingesta sigue entrando, así que un hilo lo
    reajusta hasta que deja de crecer (`_seguir_el_rango_de_la_ingesta`).

    Generador de eventos SSE. Nunca hace fallar el deploy: informa."""
    base = _os_base(cluster, request.https_enabled)
    user, password = request.opensearch_user or "admin", request.opensearch_password
    if not base.rsplit("//", 1)[-1] or not password:
        return
    slugs = ([c.slug for c in request.cases] if request.cases
             else [(request.pipeline_slug or "").strip() or _slug_from_index(request.opensearch_index)])
    try:
        rango = _ajustar_tiempo_de_dashboards(base, user, password, terraform_dir, slugs)
    except Exception as exc:  # noqa: BLE001 — los dashboards igual andan, con la ventana de antes
        yield _sse({"type": "step", "name": "Rango de los dashboards", "ok": False, "reason": repr(exc)[:300]})
        rango = ""
    if rango:
        yield _sse({"type": "step", "name": "Rango de los dashboards", "ok": True,
                    "reason": f"del {rango}; se reajusta solo mientras termina de entrar la ingesta"})
    _threading.Thread(target=_seguir_el_rango_de_la_ingesta, args=(base, user, password, terraform_dir, slugs),
                      name="rango-de-los-dashboards", daemon=True).start()


def _seguir_el_rango_de_la_ingesta(base: str, user: str, password: str, terraform_dir: Path,
                                   slugs: list[str], dormir=time.sleep, reloj=time.monotonic) -> None:
    """Mientras crecen los índices de los casos que se leen una vez, reajusta
    el rango de los dashboards en cada vuelta; termina cuando dos cuentas
    seguidas dan igual (el último ajuste ya vio todo) o al tope. Una fuente en
    vivo crece siempre: con esas no se sigue nada. Si el cluster no contesta,
    se vuelve a mirar en la vuelta siguiente."""
    try:
        patrones = _patrones_que_se_leen_una_vez(_read_pipelines_registry(terraform_dir), slugs)
        if not patrones:
            return
        anterior, inicio = None, reloj()
        while reloj() - inicio < _INGESTA_ESPERA_MAX_S:
            dormir(_INGESTA_SONDEO_S)
            ahora = _contar_documentos(base, user, password, patrones)
            if ahora is None:
                continue
            if ahora == anterior:
                return
            rango = _ajustar_tiempo_de_dashboards(base, user, password, terraform_dir, slugs)
            print(f"[dashboards] la ingesta va por {ahora} documentos: rango {rango or 'sin datos'}")
            anterior = ahora
        print(f"[dashboards] la ingesta sigue entrando después de {int(_INGESTA_ESPERA_MAX_S // 60)} min: "
              "el rango lo termina de ajustar \"Activar los plugins\"")
    except Exception as exc:  # noqa: BLE001 — "Activar los plugins" lo vuelve a ajustar
        print(f"[dashboards] no se pudo seguir el rango de la ingesta: {exc!r}")


def _preparar_seguridad_para_ingesta(request: "TerraformDeployRequest", terraform_dir: Path):
    """Antes de arrancar Logstash, cada caso con Security Analytics tiene que
    tener sus índices mensuales y detectores creados DESPUÉS de ellos. Si falta
    alguno (la ingesta los acaba de borrar para arrancar limpia), se crean y los
    detectores se recrean. Emite un `step` por caso."""
    import seguridad

    specs = _specs_de_seguridad(terraform_dir)
    casos = [c for c in request.cases or [] if c.slug in specs]
    if not casos or not request.opensearch_password:
        return
    cluster = _cluster_with_public_access(terraform_dir)
    base = _os_base(cluster, request.https_enabled)
    user, pw = request.opensearch_user or "admin", request.opensearch_password
    for caso in casos:
        nombre = f"Security Analytics · {caso.slug}"
        spec = specs[caso.slug]
        try:
            pattern = index_pattern_from_name(caso.index_name)
            esperados = seguridad.indices_mensuales(pattern, spec["meses"]) if spec.get("meses") else []
            cat = _os_req("GET", f"{base}/_cat/indices/{pattern}?format=json&h=index", user, pw, timeout=15)
            hay = {row.get("index") for row in ((cat.json() or []) if _resp_ok(cat) else [])}
            if esperados and set(esperados) <= hay:
                continue
            res = _provision_security_analytics(cluster, user, pw, request.https_enabled, caso.slug,
                                                pattern, spec, terraform_dir)
            n = len(res.get("detectores") or {})
            motivo = (f"{len(esperados)} índices mensuales y {n} detector{'es' if n != 1 else ''} "
                      "listos antes de la ingesta" if res.get("available")
                      else "Security Analytics no está en este cluster")
            yield _sse({"type": "step", "name": nombre, "ok": bool(res.get("available")) and n > 0,
                        "reason": motivo[:300]})
        except Exception as exc:  # noqa: BLE001 — no frena la ingesta
            yield _sse({"type": "step", "name": nombre, "ok": False, "reason": repr(exc)[:300]})


def _clear_case_indices(request: "TerraformDeployRequest", cluster: dict[str, str],
                        ya_ingerian: "set[str] | frozenset[str]" = frozenset()) -> list[str]:
    """Borra los índices de los casos del request (ANTES de re-ingestar), para que
    cada corrida arranque con un índice limpio (sin docs acumulados de deploys
    anteriores). El index template ya se aplicó en el paso 2, así que el índice
    nuevo se recrea bien tipado. Best-effort. Devuelve los slugs limpiados.

    Salvo los de `ya_ingerian`: Logstash recuerda los archivos que leyó y no
    los vuelve a leer, así que su índice quedaba vacío. Pasaba al agregar un
    caso a un entorno andando: tras recargar la página, "Iniciar ingesta" se
    rearma con TODAS las pipelines y borraba los índices de las que corrían."""
    endpoint = cluster.get("public_endpoint", "") or cluster.get("endpoint", "")
    if not endpoint or not request.opensearch_password:
        return []
    user = request.opensearch_user or "admin"
    if request.cases:
        objetivos = [(c.slug, c.index_name) for c in request.cases]
    else:
        slug = (request.pipeline_slug or "").strip() or _slug_from_index(request.opensearch_index)
        objetivos = [(slug, request.opensearch_index)]
    limpiados = []
    for slug, indice in objetivos:
        if slug in ya_ingerian:
            continue
        _delete_indices(endpoint, index_pattern_from_name(indice), request.opensearch_password,
                        request.https_enabled, user)
        limpiados.append(slug)
    return limpiados


_DASHBOARDS_IMPORT_RETRIES = 3
_DASHBOARDS_IMPORT_RETRY_DELAY = 5.0


def _saved_objects_to_kibana_bulk(ndjson_content: str) -> str:
    """Transforma el NDJSON de saved objects al body `_bulk` del índice `.kibana`.

    Cada objeto `{attributes, id, type, references}` → documento
    `{type, <type>: attributes, references, updated_at}` con `_id = "<type>:<id>"`,
    que es el formato interno con que OpenSearch Dashboards guarda los saved objects.
    Las líneas sin `type`/`id` (ej. `{"exportedCount": N}`) se saltean.
    """
    import json as _json

    now = datetime.now(timezone.utc).isoformat()
    lines: list[str] = []
    for raw in ndjson_content.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = _json.loads(raw)
        except _json.JSONDecodeError:
            continue
        t = obj.get("type")
        _id = obj.get("id")
        if not t or not _id:
            continue
        doc = {
            "type": t,
            t: obj.get("attributes", {}),
            "references": obj.get("references", []),
            "updated_at": now,
        }
        lines.append(_json.dumps({"index": {"_id": f"{t}:{_id}"}}))
        lines.append(_json.dumps(doc))
    return ("\n".join(lines) + "\n") if lines else ""


def _import_dashboards_via_opensearch(
    ndjson_content: str, slug: str, endpoint: str, password: str,
    https_enabled: bool, user: str = "admin",
) -> bool:
    """Back-door: escribe los saved objects directo en el índice `.kibana` vía el
    motor OpenSearch (9200).

    En Huawei CSS, OpenSearch Dashboards (Kibana) NO está expuesto en la NIC del
    nodo de datos (la API `saved_objects/_import` no es alcanzable ni por NAT). Pero
    los saved objects SON documentos del índice `.kibana`, y a OpenSearch sí llegamos
    por el 9200. Así que los escribimos con un `_bulk` a `.kibana`.
    """
    import requests

    bulk = _saved_objects_to_kibana_bulk(ndjson_content)
    if not bulk:
        return False
    proto = "https" if https_enabled else "http"
    url = f"{proto}://{endpoint}/.kibana/_bulk?refresh=wait_for"
    try:
        resp = requests.post(
            url, data=bulk.encode("utf-8"), auth=(user, password),
            headers={"Content-Type": "application/x-ndjson"},
            timeout=30, verify=False,
        )
        if resp.status_code in (200, 201):
            try:
                body = resp.json()
            except Exception:  # noqa: BLE001
                body = {}
            if body.get("errors"):
                first = next(
                    (it for it in body.get("items", [])
                     if (list(it.values())[0] or {}).get("error")), None)
                print(f"[dashboards] back-door .kibana con errores para '{slug}': {str(first)[:300]}")
                return False
            print(f"[dashboards] import OK para '{slug}' vía back-door .kibana ({endpoint})")
            return True
        print(f"[dashboards] back-door .kibana status {resp.status_code} para '{slug}': {resp.text[:200]}")
    except requests.exceptions.RequestException as exc:
        print(f"[dashboards] error back-door .kibana '{slug}': {exc!r}")
    return False


def _campos_de_un_caso_curado(slug: str) -> list[dict[str, Any]]:
    """Los campos de un caso curado como los de uno del Builder: con su `role`
    (del nombre y el tipo, como el Builder cuando el modelo no lo da) y la
    fecha del evento, que el vertical no declara porque va a `@timestamp`."""
    from maas_integrator import infer_role

    campos = [{**f, "role": f.get("role") or infer_role(f.get("field_path", ""), f.get("type", ""))}
              for f in (verticals.get_vertical(slug) or {}).get("fields") or []]
    if not any(f.get("field_path") == "@timestamp" for f in campos):
        campos.insert(0, {"field_path": "@timestamp", "type": "date", "role": "timestamp", "business_label": "Fecha"})
    return campos


def _ndjson_de_la_plataforma(slug: str, terraform_dir: Path | None, fields: list[dict[str, Any]] | None,
                             index_name: str | None) -> "tuple[str | None, str]":
    """Los saved objects que la plataforma carga para un caso, como NDJSON, y el
    id de su dashboard. Sale, en orden, de docs/dashboards/<slug>.ndjson (disco)
    → spec hecho a mano (`build_ndjson`) → genérico de los campos detectados; con
    el panel del perfil y las búsquedas de Discover. Lo usan la carga y "Guardar
    cambios" (que necesita saber qué objetos son de la plataforma)."""
    from dashboards import build_ndjson, build_ndjson_from_fields, get_available_slugs

    ndjson_content: str | None = None
    if terraform_dir:
        ndjson_file = terraform_dir.parent / "docs" / "dashboards" / f"{slug}.ndjson"
        if ndjson_file.exists():
            try:
                ndjson_content = ndjson_file.read_text(encoding="utf-8")
                print(f"[dashboards] usando NDJSON de disco: {ndjson_file}")
            except OSError as exc:
                print(f"[dashboards] error leyendo {ndjson_file}: {exc!r}")
    if ndjson_content is None and slug in get_available_slugs():
        try:
            ndjson_content = build_ndjson(slug)
            print(f"[dashboards] NDJSON generado (spec) para '{slug}'")
        except Exception as exc:  # noqa: BLE001
            print(f"[dashboards] error generando NDJSON de spec: {exc!r}")
    curado = verticals.get_vertical(slug) if ndjson_content is not None else None
    if curado and curado.get("fields"):
        # Hecho a mano: Problemas y Tiempos al lado, como en un caso del Builder.
        try:
            from dashboards import con_tableros_de_al_lado
            ndjson_content = con_tableros_de_al_lado(ndjson_content, slug, _campos_de_un_caso_curado(slug),
                                                     curado.get("label", ""))
        except Exception as exc:  # noqa: BLE001 — el dashboard a mano va igual
            print(f"[dashboards] '{slug}': sin Problemas ni Tiempos al lado ({exc!r})")
    if ndjson_content is None and fields:
        try:
            nombre = (_read_pipelines_registry(terraform_dir).get(slug) or {}).get("label", "") if terraform_dir else ""
            ndjson_content = build_ndjson_from_fields(slug, index_name or f"{slug}-*", fields, nombre)
            print(f"[dashboards] NDJSON auto-generado de {len(fields)} campos para '{slug}'")
        except Exception as exc:  # noqa: BLE001
            print(f"[dashboards] error generando NDJSON de campos: {exc!r}")
    if ndjson_content is None:
        print(f"[dashboards] '{slug}' sin spec, sin disco y sin campos — skip import")
        return None, ""
    from dashboards import con_panel_de_perfil, id_del_dashboard
    dashboard_id = id_del_dashboard(ndjson_content)
    # El perfil por entidad, como una tabla más del dashboard: se mira en
    # Dashboards, no en una vista propia de la plataforma.
    if terraform_dir:
        try:
            ndjson_content = con_panel_de_perfil(
                ndjson_content, slug, _perfil_de(slug, _read_pipelines_registry(terraform_dir).get(slug) or {}))
        except Exception as exc:  # noqa: BLE001 — el dashboard va igual, sin la tabla
            print(f"[dashboards] '{slug}': sin el panel del perfil ({exc!r})")
        # Las búsquedas de Discover del caso (todos los eventos y los críticos).
        try:
            from dashboards import con_busquedas_guardadas
            entrada = _read_pipelines_registry(terraform_dir).get(slug) or {}
            ndjson_content = con_busquedas_guardadas(
                ndjson_content, slug, _resolve_capability_spec(slug, terraform_dir=terraform_dir),
                fields or entrada.get("fields") or (verticals.get_vertical(slug) or {}).get("fields") or [],
                entrada.get("label") or (verticals.get_vertical(slug) or {}).get("label", ""))
        except Exception as exc:  # noqa: BLE001
            print(f"[dashboards] '{slug}': sin las búsquedas guardadas ({exc!r})")
    return ndjson_content, dashboard_id


def _import_dashboards(
    slug: str,
    cluster: dict[str, str],
    password: str,
    https_enabled: bool = True,
    terraform_dir: Path | None = None,
    fields: list[dict[str, Any]] | None = None,
    index_name: str | None = None,
    time_bounds: "tuple[float, float, int] | None" = None,
) -> bool:
    """Importa dashboards baseline al cluster OpenSearch Dashboards.

    El NDJSON sale, en orden: docs/dashboards/<slug>.ndjson (disco) → spec hecho a
    mano (`build_ndjson(slug)`) → **genérico de los campos detectados**
    (`build_ndjson_from_fields`) cuando el slug no tiene spec pero vienen `fields`
    (caso custom / "Tu log específico"). Best-effort con reintentos.

    Args:
        slug: Identificador del caso (firewall, fintech-transactions, logs custom, …)
        cluster: Dict con endpoint del cluster OpenSearch
        password: Password del usuario admin
        https_enabled / terraform_dir: como antes.
        fields / index_name: campos detectados + nombre de índice, para auto-generar
            el dashboard cuando no hay spec (custom).

    Returns:
        True si la importación fue exitosa, False si falló.
    """
    import requests

    if not password:
        print("[dashboards] no hay password de OpenSearch — skip import")
        return False

    ndjson_content, dashboard_id = _ndjson_de_la_plataforma(slug, terraform_dir, fields, index_name)
    if ndjson_content is None:
        return False
    import dashboards_guardados as dg
    if dashboard_id and dg.reemplaza_al_principal(slug, ndjson_content, dashboard_id):
        from dashboards import sin_tableros_de_al_lado
        ndjson_content = sin_tableros_de_al_lado(ndjson_content, dashboard_id)
    from dashboards import busquedas_del_ndjson
    busquedas = busquedas_del_ndjson(ndjson_content)


    def importado() -> bool:
        # El id del dashboard (y de las búsquedas), para que la vista Plugins
        # lleve directo a ellos.
        if terraform_dir and dashboard_id:
            registry = _read_pipelines_registry(terraform_dir)
            if slug in registry:
                registry[slug]["dashboard_id"] = dashboard_id
                registry[slug]["busquedas"] = busquedas
                _write_pipelines_registry(terraform_dir, registry)
        return True

    user = "admin"
    proto = "https" if https_enabled else "http"
    os_endpoint = cluster.get("public_endpoint", "") or cluster.get("endpoint", "")
    kibana = cluster.get("kibana_endpoint", "")
    if not os_endpoint and not kibana:
        print("[dashboards] no hay endpoint del cluster — skip import")
        return False

    # Ajustar el rango temporal del dashboard al de los datos REALES del índice
    # (`time_bounds` = min/max de @timestamp, que calcula el caller): abre mostrando
    # su serie sin tocar el time picker — fraud (2017-2018) abre en 2017, no en la
    # ventana fija 2025-2026. Si no vienen bounds, queda el default del NDJSON.
    if time_bounds:
        try:
            bmin, bmax, _ = time_bounds
            pad = max(3600000.0, (bmax - bmin) * 0.01)
            ndjson_content = _patch_dashboard_time_range(
                ndjson_content, _epoch_ms_to_iso(bmin - pad), _epoch_ms_to_iso(bmax + pad))
            print(f"[dashboards] '{slug}' timeRange ajustado a los datos: "
                  f"{_epoch_ms_to_iso(bmin)} .. {_epoch_ms_to_iso(bmax)}")
        except Exception as exc:  # noqa: BLE001
            print(f"[dashboards] no se pudo ajustar el timeRange de '{slug}' (best-effort): {exc!r}")

    for attempt in range(1, _DASHBOARDS_IMPORT_RETRIES + 1):
        # 1) Back-door por OpenSearch: escribir los saved objects en `.kibana` por
        #    el 9200. Es lo que funciona en Huawei CSS (Kibana no es alcanzable
        #    directo en la NIC del nodo, ni por NAT).
        if os_endpoint and _import_dashboards_via_opensearch(
            ndjson_content, slug, os_endpoint, password, https_enabled, user
        ):
            return importado()
        # 2) Fallback: API saved_objects de Kibana (si hay un endpoint Kibana
        #    alcanzable, ej. kibana_public_access). Raíz y basePath /_dashboards.
        if kibana:
            for url in (
                f"{proto}://{kibana}/api/saved_objects/_import?overwrite=true",
                f"{proto}://{kibana}/_dashboards/api/saved_objects/_import?overwrite=true",
            ):
                try:
                    resp = requests.post(
                        url, headers={"osd-xsrf": "true"}, auth=(user, password),
                        files={"file": ("import.ndjson", ndjson_content, "application/json")},
                        timeout=30, verify=False,
                    )
                    if resp.status_code == 200:
                        print(f"[dashboards] import exitoso para '{slug}' via {url}")
                        return importado()
                    print(f"[dashboards] '{slug}' status {resp.status_code} via {url}: {resp.text[:200]}")
                except requests.exceptions.RequestException as exc:
                    print(f"[dashboards] error import '{slug}' via {url}: {exc!r}")
        if attempt < _DASHBOARDS_IMPORT_RETRIES:
            time.sleep(_DASHBOARDS_IMPORT_RETRY_DELAY)

    print(f"[dashboards] import falló tras {_DASHBOARDS_IMPORT_RETRIES} intentos para '{slug}'")
    return False


# ── Capability provisioner (ml-commons / anomaly detection / forecast / alerting) ──
# Provisiona por REST, sobre el mismo endpoint público + auth admin que usa
# apply-schema. Best-effort: cada capability se envuelve; un fallo no rompe el
# resto ni el deploy. El conversacional (ml-commons) es el que puede no estar
# disponible en un cluster fresco → un preflight lo detecta y lo saltea con
# mensaje claro.
_ML_TASK_POLL_RETRIES = 20
_ML_TASK_POLL_DELAY = 3.0


def _os_base(cluster: dict[str, str], https_enabled: bool) -> str:
    endpoint = cluster.get("public_endpoint", "") or cluster.get("endpoint", "")
    proto = "https" if https_enabled else "http"
    return f"{proto}://{endpoint}"


# ── Cluster Routes del CSS (salida a MaaS) ───────────────────────────────────
# El cluster CSS necesita alcanzar el endpoint MaaS (connector del agente). Eso NO
# se resuelve con rutas de VPC/NAT sino con las "Cluster Routes" del CSS, que el
# provider terraform no expone → se agregan por la API del CSS con el SDK oficial
# (firma AK/SK). Default: las 2 IPs a las que resuelve api-*.modelarts-maas.com;
# override por env MAAS_ROUTE_IPS ("ip1,ip2") si cambian.
_MAAS_ROUTE_IPS_DEFAULT = ["119.8.35.218", "183.87.47.249"]


def _maas_route_ips() -> list[str]:
    raw = os.getenv("MAAS_ROUTE_IPS", "").strip()
    if raw:
        return [ip.strip() for ip in raw.split(",") if ip.strip()]
    return list(_MAAS_ROUTE_IPS_DEFAULT)


def _css_client(ak: str, sk: str, project_id: str):
    """Wrapper del SDK CSS (firma AK/SK) con `list_route_ips`/`add_route`. Import
    lazy: si el SDK no está instalado, devuelve None (best-effort). Encapsular el SDK
    acá deja `_add_css_cluster_routes` testeable sin el SDK (mockeando `_css_client`)."""
    try:
        from huaweicloudsdkcore.auth.credentials import BasicCredentials
        from huaweicloudsdkcore.region.region import Region
        from huaweicloudsdkcss.v1 import (
            CssClient, ListRoutesRequest, UpdateRouteRequest, UpdateRouteRequestBody,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[css-routes] SDK huaweicloudsdkcss no disponible: {exc!r}")
        return None
    region_id = get_region()
    region = Region(region_id, f"https://css.{region_id}.myhuaweicloud.com")
    client = CssClient.new_builder().with_credentials(BasicCredentials(ak, sk, project_id)).with_region(region).build()

    class _Wrapper:
        def list_route_ips(self, cluster_id: str) -> set:
            req = ListRoutesRequest()
            req.cluster_id = cluster_id
            resp = client.list_routes(req)
            return {getattr(r, "ip_address", None)
                    for r in (getattr(resp, "route_resps", None) or [])
                    if getattr(r, "ip_address", None)}

        def add_route(self, cluster_id: str, ip: str) -> None:
            req = UpdateRouteRequest()
            req.cluster_id = cluster_id
            req.body = UpdateRouteRequestBody(configtype="add_ip", configkey=ip, configvalue="255.255.255.255")
            client.update_route(req)

        # ── Snapshots (datos de demo) ──
        def configurar_snapshots(self, cluster_id: str, bucket: str, agencia: str, ruta: str) -> None:
            from huaweicloudsdkcss.v1 import UpdateSnapshotSettingReq, UpdateSnapshotSettingRequest
            req = UpdateSnapshotSettingRequest()
            req.cluster_id = cluster_id
            req.body = UpdateSnapshotSettingReq(bucket=bucket, agency=agencia, base_path=ruta)
            client.update_snapshot_setting(req)

        def crear_snapshot(self, cluster_id: str, nombre: str, indices: str, descripcion: str) -> str:
            from huaweicloudsdkcss.v1 import CreateSnapshotReq, CreateSnapshotRequest
            req = CreateSnapshotRequest()
            req.cluster_id = cluster_id
            req.body = CreateSnapshotReq(name=nombre, indices=indices, description=descripcion)
            resp = client.create_snapshot(req)
            return str(getattr(getattr(resp, "backup", None), "id", "") or "")

        def listar_snapshots(self, cluster_id: str) -> list:
            from huaweicloudsdkcss.v1 import ListSnapshotsRequest
            req = ListSnapshotsRequest()
            req.cluster_id = cluster_id
            return [{"id": b.id, "nombre": b.name, "estado": b.status, "creado": b.created, "indices": b.indices,
                     "descripcion": b.description, "cluster": b.cluster_name, "restaurado": b.restore_status}
                    for b in (getattr(client.list_snapshots(req), "backups", None) or [])]

        def restaurar_snapshot(self, cluster_id: str, snapshot_id: str, destino: str, indices: str) -> None:
            from huaweicloudsdkcss.v1 import RestoreSnapshotReq, RestoreSnapshotRequest
            req = RestoreSnapshotRequest()
            req.cluster_id = cluster_id
            req.snapshot_id = snapshot_id
            req.body = RestoreSnapshotReq(target_cluster=destino, indices=indices)
            client.restore_snapshot(req)

    return _Wrapper()


def _add_css_cluster_routes(cluster_id: str, ak: str, sk: str, project_id: str,
                            ips: "list[str] | None" = None) -> dict:
    """Agrega (idempotente) las Cluster Routes del CSS para que el cluster salga a
    MaaS. Best-effort: cualquier fallo se loguea y NO rompe el deploy. Devuelve
    ``{"added": [...], "skipped": [...], "error": str|None}``."""
    ips = ips or _maas_route_ips()
    result: dict = {"added": [], "skipped": [], "error": None}
    if not (cluster_id and ak and sk and project_id):
        result["error"] = "faltan cluster_id/AK/SK/project_id"
        print(f"[css-routes] skip: {result['error']}")
        return result
    client = _css_client(ak, sk, project_id)
    if client is None:
        result["error"] = "SDK CSS no disponible"
        return result

    existing: set = set()
    try:
        existing = client.list_route_ips(cluster_id)
    except Exception as exc:  # noqa: BLE001 — si el GET falla, add_ip es idempotente igual
        print(f"[css-routes] no pude listar rutas existentes (sigo igual): {exc!r}")

    for ip in ips:
        if ip in existing:
            result["skipped"].append(ip)
            continue
        try:
            client.add_route(cluster_id, ip)
            result["added"].append(ip)
            print(f"[css-routes] add_ip {ip} OK")
        except Exception as exc:  # noqa: BLE001 — 409/'already exists' → OK
            msg = str(exc)
            if "409" in msg or "exist" in msg.lower():
                result["skipped"].append(ip)
                print(f"[css-routes] {ip} ya existía")
            else:
                result["error"] = msg[:200]
                print(f"[css-routes] add_ip {ip} falló: {msg[:200]}")
    return result


def _os_req(method: str, url: str, user: str, password: str,
            json_body: "dict | None" = None, timeout: int = 30, headers: "dict | None" = None) -> "Any":
    """Request REST al cluster con el idiom de la plataforma (auth admin,
    verify=False). Devuelve el `requests.Response` o None si hubo excepción.
    `headers`: los que se suman (p. ej. el tenant de Reporting)."""
    import requests
    try:
        return requests.request(
            method, url, auth=(user, password), json=json_body,
            headers={"Content-Type": "application/json", **(headers or {})}, timeout=timeout, verify=False,
        )
    except Exception as exc:  # noqa: BLE001 — best-effort
        print(f"[capabilities] {method} {url} error: {exc!r}")
        return None


def _ml_commons_available(base: str, user: str, password: str) -> bool:
    """Preflight: ¿está ml-commons en este cluster? (sin ticket).

    Sondea `GET /_plugins/_ml/stats` — una ruta GET REGISTRADA de ml-commons que
    devuelve 200 con el plugin presente. NO usar `GET /_plugins/_ml/models` (no es
    ruta válida — la colección se consulta con `_search` — y da "no handler found"
    exista o no el plugin → falso negativo)."""
    r = _os_req("GET", f"{base}/_plugins/_ml/stats", user, password, timeout=15)
    if r is not None and r.status_code == 200:
        return True
    print(f"[capabilities] preflight ml-commons no disponible "
          f"(status {getattr(r, 'status_code', None)}): {(getattr(r, 'text', '') or '')[:160]}")
    return False


def _detectar_capacidades(base: str, user: str, password: str) -> "dict | None":
    """Qué plugins tiene el cluster y si PPL corre sobre Calcite. Lee SOLO
    metadatos (`_cat/plugins` y un setting), nunca datos del cliente. None si el
    cluster no contestó: no se sabe, que no es lo mismo que "no hay nada"."""
    import capabilities as caps
    r = _os_req("GET", f"{base}/_cat/plugins?format=json&h=component", user, password, timeout=15)
    if r is None or r.status_code != 200:
        print(f"[capacidades] _cat/plugins status {getattr(r, 'status_code', None)}")
        return None
    try:
        plugins = r.json()
    except ValueError:
        return None
    # Un cluster real siempre lista plugins: una lista vacía o algo que no es
    # una lista no dice "no hay nada", dice que no se sabe.
    if not isinstance(plugins, list) or not plugins:
        return None
    settings: dict = {}
    s = _os_req("GET", f"{base}/_cluster/settings?include_defaults=true"
                       "&filter_path=**.plugins.calcite.enabled", user, password, timeout=15)
    if s is not None and s.status_code == 200:
        try:
            settings = s.json() or {}
        except ValueError:
            settings = {}
    return caps.resumir_capacidades(plugins, settings)


def _registrar_capacidades(cluster: dict, user: str, password: str, https_enabled: bool,
                           terraform_dir: Path, run: "dict | None" = None) -> "dict | None":
    """Detecta, guarda (lo lee /terraform/status) y lo anota en Actividad."""
    feats = _detectar_capacidades(_os_base(cluster, https_enabled), user, password)
    if feats is None:
        if run is not None:
            runs.step(run, "Plugins del cluster", False, "el cluster no respondió a _cat/plugins")
        return None
    _write_cluster_features(terraform_dir, feats)
    if run is not None:
        faltan = [f["nombre"] for f in feats["funciones"] if not f["ok"]]
        runs.step(run, "Plugins del cluster", True, ("sin " + ", ".join(faltan)) if faltan else "")
    return feats


def _asegurar_ppl_v3(cluster: dict, user: str, password: str, https_enabled: bool,
                     terraform_dir: Path, run: "dict | None", feats: "dict | None") -> "dict | None":
    """PPL 3 viene prendido desde 3.3; si alguien apagó Calcite, se prende (el
    setting es dinámico). Solo si el cluster DICE que está apagado: sin dato, no
    se toca nada."""
    if not feats or not feats.get("ppl") or feats.get("calcite") is not False:
        return feats
    r = _os_req("PUT", f"{_os_base(cluster, https_enabled)}/_cluster/settings", user, password,
                json_body={"persistent": {"plugins.calcite.enabled": True}}, timeout=30)
    ok = r is not None and r.status_code == 200
    if run is not None:
        runs.step(run, "PPL 3 (Calcite)", ok,
                  "" if ok else f"no se pudo prender: status {getattr(r, 'status_code', None)}")
    if not ok:
        return feats
    return _registrar_capacidades(cluster, user, password, https_enabled, terraform_dir) or feats


def _index_ready_for_capabilities(base: str, user: str, password: str,
                                  index_pattern: str, category_field: str,
                                  need_docs: bool = False) -> "tuple[bool, str]":
    """Preflight: ¿el índice existe y (opcionalmente) tiene documentos?

    AD necesita que el `category_field` exista en el mapping del índice concreto
    (el template solo materializa al crearse el índice → sin ingesta no hay field).
    Forecast además necesita documentos históricos. Devuelve ``(ready, reason)``.
    """
    r = _os_req("GET", f"{base}/{index_pattern}/_field_caps?fields={category_field}",
                user, password, timeout=15)
    if r is None:
        return False, "índice no alcanzable"
    if r.status_code == 404 or category_field not in (r.text or ""):
        return False, "índice sin documentos aún (corre la ingesta y reejecuta)"
    if r.status_code not in (200, 201):
        return False, f"field_caps status {r.status_code}"
    if not need_docs:
        return True, ""
    r2 = _os_req("GET", f"{base}/{index_pattern}/_count", user, password, timeout=15)
    if r2 is None or r2.status_code not in (200, 201):
        return False, f"_count status {getattr(r2, 'status_code', None)}"
    try:
        count = int(r2.json().get("count", 0))
    except (ValueError, TypeError):
        count = 0
    if count == 0:
        return False, "índice vacío (sin historia para forecast)"
    return True, ""


def _discover_enums(base: str, user: str, password: str, index_pattern: str,
                    fields: "list[dict]", max_terms: int = 12,
                    max_cardinality: int = 15) -> "dict[str, list[str]]":
    """Descubre los VALORES reales de los campos dimensionales del índice.

    El chatbot (PPLTool) necesita saber que `status` vale COMPLETED/CANCELLED para
    generar PPL correcto — en los verticales de demo eso está curado a mano
    (`_CAPABILITY_SPECS[...]["operations"]`); para un log productivo se descubre acá.
    Se corre al provisionar capabilities, cuando los datos YA están ingestados, con
    una agregación `terms` nativa (sin LLM).

    Solo devuelve los campos con cardinalidad BAJA (<= `max_cardinality`): esos son
    enums reales. Un campo con un valor por documento (ids) no aporta al prompt y lo
    ensuciaría. Devuelve ``{field_path: [valores]}`` ordenado de menor a mayor
    cardinalidad (el primero es la dimensión principal → `operations`).
    """
    # Para terms agg, los campos text necesitan su subcampo .keyword (sin
    # doc_values → terms falla sobre el campo text). Los string caen al dynamic
    # template (keyword) → terms directo.
    def _agg_field(f: dict) -> str:
        path = (f.get("field_path") or "").strip()
        if (f.get("type") or "").strip() == "text":
            return f"{path}.keyword"
        return path

    # El nivel del log (log.level) también, aunque no sea dimensión: con sus
    # valores reales se cuentan los errores que hay y no una lista adivinada.
    import capabilities as _caps
    dims = [(f, _agg_field(f)) for f in (fields or [])
            if (f.get("dimension") or _caps._NIVEL_DE_LOG.search((f.get("field_path") or "").strip()))
            and (f.get("field_path") or "").strip()]
    if not dims:
        return {}
    # Un solo request: un `terms` por dimensión, pidiendo uno más que el tope para
    # detectar (y descartar) los de alta cardinalidad.
    aggs = {f"f{i}": {"terms": {"field": agg_p, "size": max_cardinality + 1}}
            for i, (_f, agg_p) in enumerate(dims)}
    r = _os_req("POST", f"{base}/{index_pattern}/_search", user, password,
                json_body={"size": 0, "aggs": aggs}, timeout=30)
    if r is None or r.status_code not in (200, 201):
        print(f"[capabilities] _discover_enums: search status {getattr(r, 'status_code', None)} — sigo sin enums")
        return {}
    try:
        buckets_by_agg = (r.json().get("aggregations") or {})
    except (ValueError, TypeError):
        return {}
    found: list[tuple[int, str, list[str]]] = []
    for i, (f, agg_p) in enumerate(dims):
        buckets = (buckets_by_agg.get(f"f{i}") or {}).get("buckets") or []
        if not buckets or len(buckets) > max_cardinality:
            continue   # sin datos, o alta cardinalidad → no es un enum
        values = [str(b.get("key")) for b in buckets[:max_terms] if b.get("key") is not None]
        if values:
            # Devolver el field_path original (sin .keyword) para que matchee
            # con lo que el PPLTool usa en sus queries.
            found.append((len(values), f.get("field_path", ""), values))
    found.sort(key=lambda t: t[0])   # menor cardinalidad primero
    return {path: values for _n, path, values in found}


# Hasta cuántos valores distintos una dimensión le pasa los suyos al chat.
_MAX_VALORES_CHAT = 30


def _valores_para_el_chat(base: str, user: str, password: str, index_pattern: str,
                          fields: "list[dict]", enums: "dict[str, list[str]]") -> "dict[str, list[str]]":
    """Los valores de las dimensiones que tienen más que un enum (más de 15) y
    hasta `_MAX_VALORES_CHAT`: los tipos de evento, las plazas, las rutas. Van
    solo al prompt del PPL; la dimensión principal, el código de éxito y los
    pronósticos siguen saliendo de los enums. Con 19 tipos de evento el modelo
    no sabía que "las alarmas de vía" son `evento.tipo = 'Alarma de vía'` y se
    perdía buscando (visto en la ECS con un dataset de peajes)."""
    todos = _discover_enums(base, user, password, index_pattern, fields,
                            max_terms=_MAX_VALORES_CHAT, max_cardinality=_MAX_VALORES_CHAT)
    return {p: v for p, v in todos.items() if p not in enums}


_RANGO_INTENTOS = 3
_RANGO_ESPERA_S = 3.0


def _index_time_bounds(base: str, user: str, password: str, index_pattern: str,
                       time_field: str = "@timestamp") -> "tuple[float, float, int] | None":
    """Rango real de la serie: ``(min_epoch_ms, max_epoch_ms, doc_count)`` de
    ``@timestamp`` del índice, o ``None`` si está vacío / no responde.

    Lo usa el forecaster para caer su ventana de análisis SOBRE los datos
    (ver `_forecaster_window`) — el fallo de "INIT vacío" es no encontrar serie.

    Si el cluster no contesta se reintenta: justo al provisionar suele estar
    ocupado (ingesta en curso, backtests de forecast recién lanzados). En el
    primer deploy real, SIEM se quedó sin anomalías por un único 'no respondió'
    que se leía igual que "el índice no tiene fechas".
    """
    r = None
    for intento in range(_RANGO_INTENTOS):
        r = _os_req("POST", f"{base}/{index_pattern}/_search", user, password,
                    json_body={"size": 0, "track_total_hits": True, "aggs": {
                        "tmin": {"min": {"field": time_field}},
                        "tmax": {"max": {"field": time_field}},
                    }}, timeout=30)
        if r is not None and r.status_code in (200, 201):
            break
        print(f"[capabilities] rango de @timestamp de '{index_pattern}' (intento {intento + 1}): "
              f"{_resp_motivo(r)}")
        if intento < _RANGO_INTENTOS - 1:
            time.sleep(_RANGO_ESPERA_S * (intento + 1))
    if r is None or r.status_code not in (200, 201):
        return None
    try:
        body = r.json()
        aggs = body.get("aggregations") or {}
        min_ms = (aggs.get("tmin") or {}).get("value")
        max_ms = (aggs.get("tmax") or {}).get("value")
        total = (body.get("hits") or {}).get("total") or {}
        count = total.get("value") if isinstance(total, dict) else total
    except (ValueError, TypeError, AttributeError):
        return None
    if min_ms is None or max_ms is None or max_ms <= min_ms:
        return None
    return (float(min_ms), float(max_ms), int(count or 0))


# Pasos del backtest. Con 2000, cada backtest lanzaba miles de búsquedas y en un
# cluster de un nodo (13 hilos, cola de 1000) se rechazaban de a cientos de
# miles: los backtests quedaban truncados o sin arrancar. 600 alcanza para
# entrenar (OpenSearch pide 40) y para comparar el pronóstico con lo que pasó.
_FORECAST_PASOS = 600


def _forecaster_window(min_ms: float, max_ms: float, now_ms: float,
                       doc_count: int) -> "tuple[int, int, int]":
    """Deriva ``(interval_minutes, window_delay_minutes, history)`` del rango real
    de datos, para que la ventana de análisis del RCF
    ``[now − window_delay − history×interval, now − window_delay]`` caiga sobre la
    serie (≥40 puntos poblados; requisito de OpenSearch Forecasting).

    - ``window_delay``: minutos desde el FIN de los datos hasta ahora → la ventana
      termina donde terminan los datos. Estuvo fijo en 1: con datos que terminan
      meses antes, el backtest consultaba esos meses vacíos (ceros que entrenaban
      el modelo) y dejaba afuera el comienzo del dataset (medido: 6 de 8 casos).
    - ``interval``: apunta a un nº de pasos ligado al volumen (~1 cada 10
      eventos), acotado [40, `_FORECAST_PASOS`] y sin superar el span → pasos
      poblados, no vacíos.
    - ``history``: intervalos que cubren el span, tope 10000.
    """
    span_min = max(1, int((max_ms - min_ms) // 60000))
    window_delay = max(1, int((now_ms - max_ms) // 60000))
    buckets = min(_FORECAST_PASOS, max(40, int(doc_count) // 10))
    buckets = max(1, min(buckets, span_min))
    interval = _alineado_al_dia(max(1, span_min // buckets), span_min)
    history = min(10000, max(1, span_min // interval + 1))
    return interval, window_delay, history


# Intervalos que dividen el día: con uno así, el ciclo diario cae siempre en
# los mismos pasos y el pronóstico lo aprende. Con 467 o 875 minutos caía cada
# vez en otra hora (medido en 8 pronósticos de 5 casos, sobre 150 puntos de
# partida cada uno: el error bajó en todos, de 32,6 a 24,6 % en el volumen de
# una prepaga con 467 → 480 minutos, y de 53,5 a 24,8 % en las órdenes de una
# ALyC con 874 → 1440).
_INTERVALOS_DEL_DIA = (1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60, 120, 180, 240, 360, 480, 720, 1440)
_PASOS_MINIMOS = 40   # lo que pide OpenSearch Forecasting para entrenar


def _alineado_al_dia(intervalo: int, span_min: int) -> int:
    """El intervalo redondeado hacia arriba a una fracción del día (o a días
    enteros), salvo que así queden menos de `_PASOS_MINIMOS` pasos: ahí, hacia
    abajo."""
    arriba = next((x for x in _INTERVALOS_DEL_DIA if x >= intervalo), -(-intervalo // 1440) * 1440)
    if span_min // arriba >= _PASOS_MINIMOS:
        return arriba
    if intervalo > 1440:
        return max(1440, intervalo // 1440 * 1440)
    return max(x for x in _INTERVALOS_DEL_DIA if x <= intervalo)


def _intervalo_de_anomalias(min_ms: float, max_ms: float) -> int:
    """Minutos por intervalo para ~1000 intervalos sobre el rango de los datos:
    el detector necesita varios cientos para entrenar y dar resultados."""
    span_min = max(1, int((max_ms - min_ms) // 60000))
    return max(1, span_min // 1000)


# Estados del análisis histórico de un detector: en curso, terminado o fallido.
_AD_TERMINADOS = {"FINISHED", "FAILED", "STOPPED", "INIT_FAILURE"}
_AD_FALLIDOS = {"FAILED", "INIT_FAILURE"}
_AD_ESPERA_S = 3.0


def _estado_historico(base: str, user: str, password: str, detector_id: str,
                      intentos: int = 4) -> str:
    """El estado del análisis histórico (`?task=true`). Se espera poco: si
    arrancó bien sigue solo; lo que importa acá es no decir ok si falló."""
    estado = "DESCONOCIDO"
    for i in range(intentos):
        r = _os_req("GET", f"{base}/_plugins/_anomaly_detection/detectors/{detector_id}?task=true",
                    user, password, timeout=20)
        if _resp_ok(r):
            try:
                tarea = (r.json() or {}).get("historical_analysis_task") or {}
            except ValueError:
                tarea = {}
            estado = str(tarea.get("state") or estado)
            if estado in _AD_TERMINADOS:
                break
        if i < intentos - 1:
            time.sleep(_AD_ESPERA_S)
    return estado


# El cluster saturado: apenas termina la ingesta, Security Analytics procesa
# todo de golpe y la cola de búsquedas se llena (visto en un deploy de 10 casos:
# cola en 1.000, 260.000 búsquedas rechazadas). Lo que busca en ese momento
# (backtests de forecast, el alta de un detector de anomalías) se rechaza. El
# paso 3 espera a que haya lugar y reintenta lo rechazado una vez.
_ESPERA_REINTENTO_CHAT_S = 20.0   # en el chat se espera poco: hay alguien mirando
_COLA_LIBRE = 200            # búsquedas en cola por debajo de las que se sigue
_ESPERA_CLUSTER_S = 15.0     # entre una mirada y otra
_ESPERA_CLUSTER_MAX_S = 300.0
# Para lanzar un backtest: con la cola casi vacía. Cada backtest llena la cola
# él solo; lanzados juntos se rechazaban sus búsquedas (y el `_run_once` mismo).
_COLA_BACKTEST = 20
_ESPERA_BACKTEST_MAX_S = 90.0   # por backtest: con 24, 300 s cada uno sería media hora


def _cola_de_busquedas(base: str, user: str, password: str) -> "int | None":
    r = _os_req("GET", f"{base}/_cat/thread_pool/search?format=json&h=queue", user, password, timeout=15)
    try:
        return sum(int(x.get("queue") or 0) for x in (r.json() or [])) if _resp_ok(r) else None
    except (ValueError, TypeError):
        return None


def _esperar_cluster_libre(base: str, user: str, password: str, umbral: "int | None" = None,
                           max_s: "float | None" = None) -> bool:
    """Espera (hasta `max_s`, por defecto `_ESPERA_CLUSTER_MAX_S`) a que la cola
    de búsquedas baje de `umbral` (por defecto `_COLA_LIBRE`). True si hay lugar
    (o no se pudo medir: no se frena por eso)."""
    umbral = _COLA_LIBRE if umbral is None else umbral
    max_s = _ESPERA_CLUSTER_MAX_S if max_s is None else max_s
    esperado = 0.0
    while True:
        cola = _cola_de_busquedas(base, user, password)
        if cola is None or cola < umbral:
            return True
        if esperado >= max_s:
            print(f"[capabilities] el cluster sigue saturado (cola de búsquedas: {cola}); se sigue igual")
            return False
        print(f"[capabilities] cluster saturado (cola de búsquedas: {cola}): espero {_ESPERA_CLUSTER_S:.0f}s")
        time.sleep(_ESPERA_CLUSTER_S)
        esperado += _ESPERA_CLUSTER_S or 1


def _es_saturacion(texto: str) -> bool:
    """Un rechazo por cluster saturado (se reintenta), no un error del pedido."""
    t = (texto or "").lower()
    return any(x in t for x in ("rejected execution", "rejected_execution", "all shards failed",
                                "status 429", "fail to create detector"))


# Varios casos arrancando su análisis histórico seguidos (de a dos en paralelo):
# el plugin contesta 403 "Too many historical analysis requests in short time.
# Please retry later" y fortianalyzer quedaba con el detector sin resultados.
_AD_DEMASIADOS = "too many historical analysis requests"
_AD_REINTENTOS_S = (10.0, 20.0, 30.0, 45.0)


def _arrancar_el_historico(base: str, user: str, password: str, detector_id: str, rango: dict) -> Any:
    def arrancar():
        return _os_req("POST", f"{base}/_plugins/_anomaly_detection/detectors/{detector_id}/_start", user, password,
                       json_body=rango, timeout=30)

    rs = arrancar()
    for espera in _AD_REINTENTOS_S:
        if _resp_ok(rs) or _AD_DEMASIADOS not in _resp_motivo(rs).lower():
            break
        time.sleep(espera)
        rs = arrancar()
    return rs


def _provisionar_anomalias(base: str, user: str, password: str, slug: str, index_pattern: str,
                           spec: dict, ids: dict) -> dict:
    """El detector del caso, dimensionado con el rango real del índice, y el
    análisis histórico sobre ese rango (los datos de las demos son del pasado:
    en tiempo real no habría nada que mirar). Deja el id en `ids`."""
    import capabilities as caps
    features = caps.features_de_anomalias(spec)
    if not features:
        return {"ok": False, "reason": "el caso no tiene qué medir (sin forecasts ni campo de volumen)"}
    listo, motivo = _index_ready_for_capabilities(base, user, password, index_pattern,
                                                  spec.get("volume_field", ""), need_docs=True)
    if not listo:
        return {"ok": False, "reason": motivo}
    rango = _index_time_bounds(base, user, password, index_pattern)
    if not rango:
        return {"ok": False, "reason": "no se pudo leer el rango de @timestamp del índice (el cluster no "
                                       "respondió o el índice no tiene fechas) — anomalías omitidas; "
                                       "reintentá con «Volver a provisionar plugins»"}
    min_ms, max_ms, _docs = rango
    intervalo = _intervalo_de_anomalias(min_ms, max_ms)
    rd = _os_req("POST", f"{base}/_plugins/_anomaly_detection/detectors", user, password, timeout=30,
                 json_body=caps.build_ad_detector(slug, index_pattern, features, intervalo,
                                                    shingle_size=spec.get("ventana_ad", 8)))
    if not _resp_ok(rd) and _es_saturacion(_resp_motivo(rd)):
        _esperar_cluster_libre(base, user, password)
        rd = _os_req("POST", f"{base}/_plugins/_anomaly_detection/detectors", user, password, timeout=30,
                     json_body=caps.build_ad_detector(slug, index_pattern, features, intervalo,
                                                    shingle_size=spec.get("ventana_ad", 8)))
    detector_id = _resp_id(rd) if _resp_ok(rd) else ""
    if not detector_id:
        return {"ok": False, "reason": f"no se pudo crear el detector: {_resp_motivo(rd)}"}
    ids["detector_id"] = detector_id
    rs = _arrancar_el_historico(base, user, password, detector_id,
                                {"start_time": int(min_ms), "end_time": int(max_ms) + intervalo * 60000})
    if not _resp_ok(rs):
        return {"ok": False, "detector_id": detector_id,
                "reason": f"el detector quedó creado pero el análisis histórico no arrancó: {_resp_motivo(rs)}"}
    estado = _estado_historico(base, user, password, detector_id)
    if estado in _AD_FALLIDOS:
        return {"ok": False, "detector_id": detector_id, "estado": estado,
                "reason": f"el análisis histórico terminó en {estado}"}
    return {"ok": True, "detector_id": detector_id, "estado": estado, "intervalo_min": intervalo,
            "note": f"análisis histórico {'terminado' if estado == 'FINISHED' else 'en curso'}, "
                    f"de a {intervalo} min, con {len(features)} medida{'s' if len(features) != 1 else ''}"}


# El backtest de `_run_once` es una TAREA del forecaster: su estado está en
# `?task=true` → `run_once_task`. El `state` del `_profile` es el del forecast en
# tiempo real, que la plataforma no arranca: da DISABLED aunque el backtest haya
# terminado bien. Visto en CSS 3.4: run_once_task en TEST_COMPLETE, ~17.800
# resultados, y el perfil en DISABLED; se leía el perfil y se daba por fallido.
_FORECAST_STATE_OK = {"TEST_COMPLETE"}
# INIT_TEST_FAILED es terminal aunque no traiga `error`: visto en CSS 3.4 con
# 600 de 601 pasos escritos. Sin esto se esperaba para siempre ("EN_CURSO
# (INIT_TEST_FAILED)") y no se juzgaba por los pasos.
_FORECAST_STATE_FALLIDO = {"FAILED", "STOPPED", "INIT_FAILURE", "INIT_TEST_FAILED"}
FORECAST_EN_CURSO = "EN_CURSO"
_FORECAST_ESPERA_S = 5.0


def _hay_resultados_forecast(base: str, user: str, password: str, task_id: str) -> bool:
    """¿El backtest ya escribió resultados? Respaldo por si la tarea no aparece."""
    r = _os_req("POST", f"{base}/opensearch-forecast-results*/_count", user, password,
                json_body={"query": {"term": {"task_id": task_id}}}, timeout=20)
    try:
        return _resp_ok(r) and int((r.json() or {}).get("count", 0)) > 0
    except (ValueError, TypeError, AttributeError):
        return False


def _forecast_test_state(base: str, user: str, password: str, fc_id: str, task_id: str = "",
                         tries: int = 8, delay: "float | None" = None) -> "tuple[bool, str]":
    """``(ok, estado)`` del backtest que lanzó `_run_once` (su `task_id`).
    TEST_COMPLETE es ok; FAILED/STOPPED o un `error` de la tarea, falla con ese
    texto; lo demás está en curso y se espera. Si al agotar los intentos sigue
    corriendo: ``(False, "EN_CURSO (<último estado>)")``, que no es un error."""
    ultimo = ""
    delay = _FORECAST_ESPERA_S if delay is None else delay
    for i in range(tries):
        r = _os_req("GET", f"{base}/_plugins/_forecast/forecasters/{fc_id}?task=true",
                    user, password, timeout=20)
        tarea: dict = {}
        if _resp_ok(r):
            try:
                tarea = (r.json() or {}).get("run_once_task") or {}
            except (ValueError, AttributeError):
                tarea = {}
        if task_id and tarea.get("task_id") not in (None, "", task_id):
            tarea = {}   # es de otra corrida
        estado = str(tarea.get("state") or "").upper()
        if estado:
            ultimo = estado
            if estado in _FORECAST_STATE_OK:
                return True, estado
            if tarea.get("error"):
                return False, f"{estado}: {str(tarea['error'])[:200]}"
            if estado in _FORECAST_STATE_FALLIDO:
                return False, estado
        elif task_id and _hay_resultados_forecast(base, user, password, task_id):
            return True, "TEST_COMPLETE"
        if i < tries - 1:
            time.sleep(delay)
    return False, f"{FORECAST_EN_CURSO} ({ultimo or 'sin tarea todavía'})"


_LECTURAS_DE_LA_TAREA = 4
_ESPERA_LECTURA_TAREA_S = 5.0


def _lanzar_backtest(base: str, user: str, password: str, fc_id: str) -> str:
    """`_run_once` del forecaster: el id de la tarea de su backtest ("" si no se
    pudo, con el motivo en el log). CSS 3.4 responde `{"task_id": …}`; se lee
    también `taskId` (la forma de la documentación). Leer solo `taskId` daba
    "no arrancó" a backtests que sí arrancaron, y el reintento lanzaba otro.
    Si ya hay uno corriendo (409 "hasn't finished"), es ese."""
    r1 = _os_req("POST", f"{base}/_plugins/_forecast/forecasters/{fc_id}/_run_once", user, password, timeout=30)
    try:
        cuerpo = (r1.json() or {}) if _resp_ok(r1) else {}
        tarea = str(cuerpo.get("task_id") or cuerpo.get("taskId") or "")
    except (ValueError, AttributeError):
        tarea = ""
    if not tarea and r1 is not None and r1.status_code == 409 and "hasn't finished" in (getattr(r1, "text", "") or ""):
        # La tarea puede tardar unos segundos en figurar en `?task=true` (visto
        # en CSS 3.4: con la primera lectura vacía, un backtest que terminó bien
        # quedaba como "no arrancó" y se relanzaba).
        for lectura in range(_LECTURAS_DE_LA_TAREA):
            if lectura:
                time.sleep(_ESPERA_LECTURA_TAREA_S)
            rf = _os_req("GET", f"{base}/_plugins/_forecast/forecasters/{fc_id}?task=true", user, password, timeout=20)
            try:
                tarea = str(((rf.json() or {}).get("run_once_task") or {}).get("task_id") or "") if _resp_ok(rf) else ""
            except (ValueError, AttributeError):
                tarea = ""
            if tarea:
                break
    if not tarea:
        print(f"[capabilities] el backtest de {fc_id} no arrancó: {_resp_motivo(r1)}")
    return tarea


def _lanzar_backtest_de_a_uno(base: str, user: str, password: str, fc_id: str) -> str:
    """Lanza el backtest con la cola de búsquedas casi vacía (cada backtest la
    llena solo) y, si no arranca, espera y lo reintenta una vez."""
    for intento in range(2):
        _esperar_cluster_libre(base, user, password, umbral=_COLA_BACKTEST, max_s=_ESPERA_BACKTEST_MAX_S)
        tarea = _lanzar_backtest(base, user, password, fc_id)
        if tarea:
            return tarea
    return ""


# Un backtest con menos de esta parte de sus pasos con resultado está truncado
# (el cluster rechazó búsquedas): se relanza una vez.
_COBERTURA_MINIMA = 0.8


def _pasos_del_backtest(base: str, user: str, password: str, task_id: str) -> "int | None":
    """Cuántos pasos REALES escribió el backtest (los resultados sin
    `horizon_index`). El estado de la tarea no alcanza: vimos TEST_COMPLETE con
    el 18 % de los pasos e INIT_TEST_FAILED con todos. None si no se pudo medir."""
    if not task_id:
        return 0
    r = _os_req("POST", f"{base}/opensearch-forecast-results*/_count", user, password, timeout=20,
                json_body={"query": {"bool": {"filter": [{"term": {"task_id": task_id}}],
                                              "must_not": [{"exists": {"field": "horizon_index"}}]}}})
    try:
        return int((r.json() or {}).get("count", 0)) if _resp_ok(r) else None
    except (ValueError, TypeError, AttributeError):
        return None


def _rejuzgar_backtests(base: str, user: str, password: str, forecaster_ids: list[str]) -> dict:
    """El resultado de "forecast" para forecasters que ya existen: la tarea de
    backtest de cada uno (de `?task=true`) juzgada por los pasos que escribió.
    Si no se puede leer nada, el "ya provisionado" de siempre."""
    lanzados, history = [], 0
    for fc_id in forecaster_ids:
        r = _os_req("GET", f"{base}/_plugins/_forecast/forecasters/{fc_id}?task=true", user, password, timeout=20)
        try:
            cuerpo = (r.json() or {}) if _resp_ok(r) else {}
        except ValueError:
            cuerpo = {}
        fc = cuerpo.get("forecaster") or {}
        history = history or int(fc.get("history") or 0)
        lanzados.append({"nombre": fc.get("name") or fc_id, "fc_id": fc_id,
                         "task_id": str((cuerpo.get("run_once_task") or {}).get("task_id") or "")})
    if not any(x["task_id"] for x in lanzados):
        return {"ok": True, "forecaster_ids": forecaster_ids, "reason": "ya provisionado"}
    juzgados = _juzgar_backtests(base, user, password, lanzados,
                                 _esperar_backtests(base, user, password, lanzados, rondas=1), history)
    states = [f"{x['nombre']}={juzgados[x['fc_id']][1]}" for x in lanzados]
    n_ok = sum(1 for x in lanzados if juzgados[x["fc_id"]][0])
    en_curso = [e for e in states if f"={FORECAST_EN_CURSO}" in e]
    fallidos = [e for e in states if not e.endswith("=TEST_COMPLETE") and e not in en_curso]
    partes = ([f"backtest OK ({n_ok}/{len(states)})"] if n_ok else [])         + ([f"{len(en_curso)} en curso"] if en_curso else []) + (["fallaron: " + ", ".join(fallidos)] if fallidos else [])
    ok = n_ok > 0 or (bool(en_curso) and not fallidos)
    return {"ok": ok, "forecaster_ids": forecaster_ids, "states": states,
            ("note" if ok else "reason"): " · ".join(partes) or "ya provisionado"}


def _rejuzgar_pronostico(base: str, user: str, password: str, terraform_dir: Path, slug: str,
                         fc_ids: list[str]) -> bool:
    """Pone al día lo que muestra la tarjeta del pronóstico: si algún backtest
    guardado no está completo (en curso, sin arrancar, parcial o fallido), se
    vuelve a juzgar con lo que hay en el cluster y se guarda si cambió. True si
    cambió. Visto: al activar 9 casos a la vez, los primeros backtests quedaron
    vacíos ("parcial: 0 de 601 pasos"); el cuidador los rehízo bien (600 de 601)
    y la tarjeta seguía diciendo "Falló"."""
    est_fc = (_read_estados(terraform_dir).get(slug) or {}).get("forecasting") or {}
    guardados = est_fc.get("forecasters") or []
    if not fc_ids or not guardados or all(str(f.get("estado") or "") == "TEST_COMPLETE" for f in guardados):
        return False
    res = _rejuzgar_backtests(base, user, password, fc_ids)
    nuevo = plugins_vista.estados_desde_resultado({"forecast": res}).get("forecasting")
    if not nuevo or [f.get("estado") for f in nuevo.get("forecasters") or []] == [f.get("estado") for f in guardados]:
        return False
    if est_fc.get("ventana"):
        nuevo.setdefault("ventana", est_fc["ventana"])
    _guardar_estados(terraform_dir, slug, {"forecasting": nuevo})
    return True


def _juzgar_backtests(base: str, user: str, password: str, lanzados: list[dict],
                      estados: "dict[str, tuple[bool, str]]", history: int) -> "dict[str, tuple[bool, str]]":
    """`{fc_id: (ok, estado)}` por los pasos que de verdad escribió cada
    backtest. El que sigue corriendo queda en curso; sin tarea es que no arrancó."""
    fuera: dict[str, tuple[bool, str]] = {}
    for x in lanzados:
        ok, estado = estados.get(x["fc_id"], (False, ""))
        if not x.get("task_id"):
            fuera[x["fc_id"]] = (False, "no arrancó (el cluster rechazó el pedido)")
            continue
        if estado.startswith(FORECAST_EN_CURSO):
            fuera[x["fc_id"]] = (False, estado)
            continue
        pasos = _pasos_del_backtest(base, user, password, x["task_id"])
        if pasos is None:
            fuera[x["fc_id"]] = (ok, estado)          # no se pudo medir: lo que diga la tarea
        elif pasos >= _COBERTURA_MINIMA * max(1, history):
            fuera[x["fc_id"]] = (True, "TEST_COMPLETE")
        else:
            fuera[x["fc_id"]] = (False, f"parcial: {pasos} de {history} pasos")
    return fuera


def _esperar_backtests(base: str, user: str, password: str, lanzados: list[dict],
                       rondas: int = 8) -> "dict[str, tuple[bool, str]]":
    """Espera JUNTOS los backtests ya lanzados: `{fc_id: (ok, estado)}`. En cada
    ronda mira una vez cada uno que sigue corriendo; entre rondas espera
    `_FORECAST_ESPERA_S`. Lo que sigue corriendo al final queda EN_CURSO (no es
    un error: el backtest termina solo)."""
    estados: dict[str, tuple[bool, str]] = {}
    pendientes = {x["fc_id"]: x.get("task_id", "") for x in lanzados}
    for ronda in range(rondas):
        for fc_id, task_id in list(pendientes.items()):
            ok, estado = _forecast_test_state(base, user, password, fc_id, task_id, tries=1)
            if ok or not estado.startswith(FORECAST_EN_CURSO) or ronda == rondas - 1:
                estados[fc_id] = (ok, estado)
                del pendientes[fc_id]
        if not pendientes:
            break
        time.sleep(_FORECAST_ESPERA_S)
    return estados


def _epoch_ms_to_iso(ms: float) -> str:
    """Epoch millis → ISO8601 UTC con milisegundos (formato del time picker de OS Dashboards)."""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _timepicker_global(base: str, user: str, password: str, t_from: str, t_to: str) -> bool:
    """El rango por defecto de Dashboards (Discover y los tableros sin rango
    propio). True si quedó escrito."""
    cfg = _os_req("GET", f"{base}/.kibana/_search?q=type:config+AND+config.buildNum:*&size=1", user, password, timeout=15)
    cfg_id = ""
    if cfg is not None and cfg.status_code == 200:
        hits = ((cfg.json() or {}).get("hits", {}) or {}).get("hits", [])
        cfg_id = hits[0].get("_id", "") if hits else ""
    if not cfg_id:
        return False
    r = _os_req("POST", f"{base}/.kibana/_update/{cfg_id}", user, password, timeout=15,
                json_body={"doc": {"config": {"timepicker:timeDefaults": f'{{"from":"{t_from}","to":"{t_to}","mode":"absolute"}}',
                                              # La tabla del perfil (índice `perfil-<slug>`) comparte el
                                              # dashboard con los controles: un filtro sobre un campo que
                                              # ese índice no tiene la dejaba vacía.
                                              "courier:ignoreFilterIfFieldNotInIndex": True}}})
    return _resp_ok(r)


def _ajustar_tiempo_de_dashboards(base: str, user: str, password: str, terraform_dir: Path,
                                  slugs: list[str]) -> str:
    """Con los datos ya ingestados, el dashboard de cada caso y el time picker
    global abren sobre el rango REAL de los datos. En la puesta en marcha
    todavía no hay datos y queda una ventana por defecto (2025-07…2026-07): un
    dataset con fechas posteriores se veía cortado. "" si no había nada que
    ajustar; si no, qué se ajustó."""
    import requests

    registro = _read_pipelines_registry(terraform_dir)
    gmin = gmax = None
    cambios: list[tuple[str, int, int]] = []
    for slug in slugs:
        entrada = registro.get(slug) or {}
        bounds = _index_time_bounds(base, user, password,
                                    index_pattern_from_name(entrada.get("index") or f"{slug}-%{{+YYYY.MM}}"))
        if not bounds:
            continue
        gmin = bounds[0] if gmin is None else min(gmin, bounds[0])
        gmax = bounds[1] if gmax is None else max(gmax, bounds[1])
        if entrada.get("dashboard_id"):
            cambios.append((entrada["dashboard_id"], bounds[0], bounds[1]))
    if gmin is None:
        return ""
    # Todos en un `_bulk`: de a uno, con el cluster ocupado (Security Analytics
    # procesando la ingesta, la cola de escritura en 221), cada `_update`
    # esperaba su turno y se cortaba a los 15 s, y eran 14 (visto: minutos).
    ajustados = 0
    if cambios:
        lineas = []
        for did, desde, hasta in cambios:
            lineas.append(json.dumps({"update": {"_index": ".kibana", "_id": f"dashboard:{did}"}}))
            lineas.append(json.dumps({"doc": {"dashboard": {"timeRestore": True, "timeFrom": _epoch_ms_to_iso(desde),
                                                            "timeTo": _epoch_ms_to_iso(hasta)}}}))
        try:
            r = requests.post(f"{base}/_bulk", data=("\n".join(lineas) + "\n").encode("utf-8"), auth=(user, password),
                              headers={"Content-Type": "application/x-ndjson"}, timeout=60, verify=False)
            items = (r.json() or {}).get("items") or [] if _resp_ok(r) else []
            ajustados = sum(1 for it in items if 200 <= int((it.get("update") or {}).get("status") or 0) < 300)
        except Exception as exc:  # noqa: BLE001 — los dashboards igual andan, con el rango de antes
            print(f"[dashboards] no se pudo ajustar el rango: {exc!r}")
    t_from, t_to = _epoch_ms_to_iso(gmin), _epoch_ms_to_iso(gmax)
    _timepicker_global(base, user, password, t_from, t_to)
    return f"{t_from[:10]} a {t_to[:10]}" + (f" ({ajustados} dashboard{'s' if ajustados != 1 else ''})" if ajustados else "")


def _patch_dashboard_time_range(ndjson: str, from_iso: str, to_iso: str) -> str:
    """Reescribe el `timeFrom`/`timeTo` (+ `timeRestore`) del objeto dashboard del
    NDJSON, para que abra en el rango real de sus datos. Deja el resto intacto."""
    out: list[str] = []
    for line in ndjson.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            out.append(line)
            continue
        if obj.get("type") == "dashboard":
            attrs = obj.setdefault("attributes", {})
            attrs["timeRestore"] = True
            attrs["timeFrom"] = from_iso
            attrs["timeTo"] = to_iso
            out.append(json.dumps(obj))
        else:
            out.append(line)
    return "\n".join(out)


def _ml_wait_model(base: str, user: str, password: str, task_id: str) -> "str | None":
    """Pollea `_plugins/_ml/tasks/<id>` hasta COMPLETED y devuelve el model_id."""
    for _ in range(_ML_TASK_POLL_RETRIES):
        r = _os_req("GET", f"{base}/_plugins/_ml/tasks/{task_id}", user, password, timeout=15)
        if r is not None and r.status_code == 200:
            body = r.json()
            state = body.get("state")
            if state == "COMPLETED":
                return body.get("model_id")
            if state in ("FAILED", "COMPLETED_WITH_ERROR"):
                print(f"[capabilities] task {task_id} state {state}: {body.get('error')}")
                return None
        time.sleep(_ML_TASK_POLL_DELAY)
    print(f"[capabilities] task {task_id} no completó a tiempo")
    return None


def _ml_wait_deployed(base: str, user: str, password: str, model_id: str) -> "tuple[bool, str]":
    """Pollea `GET /_plugins/_ml/models/<id>` hasta `model_state=DEPLOYED`.

    El `_deploy` es asíncrono: crea un task y devuelve al toque, con el modelo en
    DEPLOYING. Si el agente se arma antes de que el modelo termine de desplegar (o
    si el deploy FALLA), el `_execute` rompe (el modelo remoto no está listo → la
    llamada a MaaS puede propagar 401/500). Verificamos el estado real antes de
    entregar el agente. Devuelve ``(ok, state)``.
    """
    for _ in range(_ML_TASK_POLL_RETRIES):
        r = _os_req("GET", f"{base}/_plugins/_ml/models/{model_id}", user, password, timeout=15)
        if r is not None and r.status_code == 200:
            state = (r.json() or {}).get("model_state")
            if state == "DEPLOYED":
                return True, state
            if state in ("DEPLOY_FAILED", "UNDEPLOYED"):
                print(f"[capabilities] model {model_id} state {state}")
                return False, state
        time.sleep(_ML_TASK_POLL_DELAY)
    print(f"[capabilities] model {model_id} no llegó a DEPLOYED a tiempo")
    return False, "TIMEOUT"


def _ml_create(base: str, user: str, password: str, path: str, body: dict, id_key: str) -> "str | None":
    """POST genérico a ml-commons; devuelve el id (`id_key`) de la respuesta."""
    r = _os_req("POST", f"{base}{path}", user, password, json_body=body, timeout=60)
    if r is None or r.status_code not in (200, 201):
        print(f"[capabilities] POST {path} status {getattr(r,'status_code',None)}: {(getattr(r,'text','') or '')[:200]}")
        return None
    data = r.json()
    return data.get(id_key)


def _set_os_chat_root_agent(base: str, user: str, password: str, agent_id: str) -> bool:
    """Apunta el OpenSearch Assistant (chat de Dashboards) al agente root vía el
    config `os_chat` de ml-commons — así el chat lo usa sin el PUT manual.

    Best-effort: `.plugins-ml-config` es un system index; si el Assistant no está
    habilitado o faltan permisos, se loguea y se sigue (el config queda seteado y
    toma efecto cuando lo habiliten + reinicien Dashboards)."""
    r = _os_req("PUT", f"{base}/.plugins-ml-config/_doc/os_chat", user, password,
                json_body={"type": "os_chat_root_agent",
                           "configuration": {"agent_id": agent_id}}, timeout=20)
    ok = r is not None and getattr(r, "status_code", 0) in (200, 201)
    print(f"[capabilities] os_chat root agent {'seteado' if ok else 'no se pudo setear (best-effort)'}: {agent_id}")
    return ok


def _ml_register_model_group(base: str, user: str, password: str, body: dict) -> "str | None":
    """Registra el model_group; su nombre es ÚNICO en el cluster. Si ya existe (p. ej.
    un intento previo lo creó pero falló después, sin persistir su ID → el force
    teardown no lo pudo borrar), OpenSearch responde 400 con el ID existente en el
    mensaje → lo reusamos en vez de fallar."""
    r = _os_req("POST", f"{base}/_plugins/_ml/model_groups/_register", user, password, json_body=body, timeout=60)
    if r is not None and r.status_code in (200, 201):
        return r.json().get("model_group_id")
    txt = getattr(r, "text", "") or ""
    m = re.search(r"model group with ID:\s*([A-Za-z0-9_\-]+)", txt)
    if m:
        print(f"[capabilities] model_group ya existía — reuso {m.group(1)}")
        return m.group(1)
    print(f"[capabilities] model_groups/_register status {getattr(r,'status_code',None)}: {txt[:200]}")
    return None


def _ml_predict(base: str, user: str, password: str, model_id: str,
                params: dict, timeout: int = 60) -> "str | None":
    """`POST /_plugins/_ml/models/<id>/_predict` con `{"parameters": params}` y extrae
    el texto de la respuesta OpenAI-compat (`choices[0].message.content`). Devuelve el
    string o None si falló. Lo usa el chatbot PPL orquestado en el backend."""
    r = _os_req("POST", f"{base}/_plugins/_ml/models/{model_id}/_predict", user, password,
                json_body={"parameters": params}, timeout=timeout)
    if r is None or r.status_code not in (200, 201):
        print(f"[ppl-chat] _predict {model_id} status {getattr(r,'status_code',None)}: {(getattr(r,'text','') or '')[:200]}")
        return None
    try:
        out = r.json()["inference_results"][0]["output"][0]
        data = out.get("dataAsMap")
        # Con response_filter el connector deja el texto plano en dataAsMap.
        if isinstance(data, str):
            return data.strip() or None
        data = data or {}
        # Sin response_filter: estructura OpenAI completa.
        content = data.get("choices", [{}])[0].get("message", {}).get("content")
        # Con response_filter ($.choices[0].message.content): ya viene extraído.
        if not isinstance(content, str):
            for k in ("response", "content", "output", "result", "text"):
                v = data.get(k)
                if isinstance(v, str) and v.strip():
                    content = v
                    break
                # Si el modelo contestó JSON válido (el plan de una investigación:
                # un array de consultas), ml-commons lo entrega ya parseado. Se
                # descartaba, y "¿por qué?" caía a una sola consulta con un descargo.
                if isinstance(v, (list, dict)) and v:
                    content = json.dumps(v, ensure_ascii=False)
                    break
        if not isinstance(content, str):
            print(f"[ppl-chat] _predict {model_id} sin content; dataAsMap={str(data)[:400]}")
            return None
        return content.strip() or None
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        print(f"[ppl-chat] _predict {model_id} respuesta inesperada: {exc!r}")
        return None


def _borrar_detector_ad(base: str, user: str, password: str, detector_id: str) -> None:
    """Parar el análisis histórico y el de tiempo real antes de borrar: con
    una tarea corriendo, el DELETE se rechaza."""
    ruta = f"{base}/_plugins/_anomaly_detection/detectors/{detector_id}"
    _os_req("POST", f"{ruta}/_stop?historical=true", user, password, timeout=20)
    _os_req("POST", f"{ruta}/_stop", user, password, timeout=20)
    _os_req("DELETE", ruta, user, password, timeout=20)


def _teardown_slug_caps(base: str, user: str, password: str, ids: dict) -> None:
    """Borra los artefactos de capabilities de un slug (best-effort). Orden inverso."""
    if ids.get("monitor_id"):
        _os_req("DELETE", f"{base}/_plugins/_alerting/monitors/{ids['monitor_id']}", user, password, timeout=20)
    if ids.get("forecaster_ids"):
        for fid in ids["forecaster_ids"]:
            if fid:
                _os_req("POST", f"{base}/_plugins/_forecast/forecasters/{fid}/_stop", user, password, timeout=20)
                _os_req("DELETE", f"{base}/_plugins/_forecast/forecasters/{fid}", user, password, timeout=20)
    elif ids.get("forecaster_id"):
        _os_req("POST", f"{base}/_plugins/_forecast/forecasters/{ids['forecaster_id']}/_stop", user, password, timeout=20)
        _os_req("DELETE", f"{base}/_plugins/_forecast/forecasters/{ids['forecaster_id']}", user, password, timeout=20)
    if ids.get("detector_id"):
        _borrar_detector_ad(base, user, password, ids["detector_id"])
    if ids.get("agent_id"):
        _os_req("DELETE", f"{base}/_plugins/_ml/agents/{ids['agent_id']}", user, password, timeout=20)
    for mid in ids.get("model_ids", []) or []:
        if mid:
            _os_req("POST", f"{base}/_plugins/_ml/models/{mid}/_undeploy", user, password, timeout=20)
            _os_req("DELETE", f"{base}/_plugins/_ml/models/{mid}", user, password, timeout=20)
    if ids.get("model_group_id"):
        _os_req("DELETE", f"{base}/_plugins/_ml/model_groups/{ids['model_group_id']}", user, password, timeout=20)
    for cid in ids.get("connector_ids", []) or []:
        if cid:
            _os_req("DELETE", f"{base}/_plugins/_ml/connectors/{cid}", user, password, timeout=20)


def _bajar_lo_pedido(base: str, user: str, password: str, ids: dict, plugins: "set[str]") -> dict:
    """Para rehacer pronósticos, anomalías o alertas de un caso: los borra del
    cluster y devuelve sus ids sin ellos (el paso por caso los vuelve a crear).
    El asistente y los modelos no se tocan."""
    ids = dict(ids or {})
    if "alertas" in plugins and ids.get("monitor_id"):
        _os_req("DELETE", f"{base}/_plugins/_alerting/monitors/{ids.pop('monitor_id')}", user, password, timeout=20)
    if "anomalias" in plugins and ids.get("detector_id"):
        _borrar_detector_ad(base, user, password, ids.pop("detector_id"))
    if "forecasting" in plugins:
        viejos = ids.pop("forecaster_ids", None) or [ids.get("forecaster_id")]
        ids.pop("forecaster_id", None)
        for fid in viejos:
            if fid:
                _os_req("POST", f"{base}/_plugins/_forecast/forecasters/{fid}/_stop", user, password, timeout=20)
                _os_req("DELETE", f"{base}/_plugins/_forecast/forecasters/{fid}", user, password, timeout=20)
    return ids


def _search_ids(base: str, user: str, password: str, search_path: str,
                name: str, name_field: str = "name.keyword") -> "list[str]":
    """Devuelve los `_id` de los docs cuyo `name_field` == `name` (para limpiar
    huérfanos por nombre en el force teardown)."""
    body = {"query": {"term": {name_field: name}}, "size": 20, "_source": False}
    r = _os_req("POST", f"{base}{search_path}", user, password, json_body=body, timeout=20)
    if r is None or r.status_code != 200:
        return []
    try:
        return [h["_id"] for h in r.json().get("hits", {}).get("hits", [])]
    except (KeyError, TypeError, ValueError):
        return []


def _teardown_orphans_by_name(base: str, user: str, password: str) -> None:
    """Borra por NOMBRE los artefactos de nombre fijo que puedan haber quedado
    huérfanos (creados en runs previos que fallaron antes de persistir su ID → el
    teardown por ID no los alcanza). Idempotente, best-effort. Los nombres son los
    de los builders/spec de `capabilities.py`."""
    import capabilities as caps

    # Forecasters: hay que _stop antes de _delete. Los nombres salen de los specs
    # de TODOS los verticales (cada uno define sus 3 forecasts).
    fc_names = [fc["name"] for s in caps.get_capability_slugs()
                for fc in (caps.get_capability_spec(s) or {}).get("forecasts", [])]
    for fc_name in fc_names:
        for fid in _search_ids(base, user, password, "/_plugins/_forecast/forecasters/_search", fc_name):
            _os_req("POST", f"{base}/_plugins/_forecast/forecasters/{fid}/_stop", user, password, timeout=20)
            _os_req("DELETE", f"{base}/_plugins/_forecast/forecasters/{fid}", user, password, timeout=20)
    # Monitores de anomalías ANTES que sus detectores, de todos los casos.
    for s in caps.get_capability_slugs():
        for mid in _search_ids(base, user, password, "/_plugins/_alerting/monitors/_search",
                               caps.nombre_de_monitor_ad(s), name_field="monitor.name.keyword"):
            _os_req("DELETE", f"{base}/_plugins/_alerting/monitors/{mid}", user, password, timeout=20)
        for did in _search_ids(base, user, password, "/_plugins/_anomaly_detection/detectors/_search",
                               caps.nombre_de_detector_ad(s)):
            _borrar_detector_ad(base, user, password, did)
    # Agente ANTES de los modelos (referencia al llm/ppl model).
    for aid in _search_ids(base, user, password, "/_plugins/_ml/agents/_search", "Platform Conversational Root"):
        _os_req("DELETE", f"{base}/_plugins/_ml/agents/{aid}", user, password, timeout=20)
    # Modelos ANTES del model_group (no se puede borrar un group con modelos).
    for name in ("platform-ppl", "platform-llm"):
        for mid in _search_ids(base, user, password, "/_plugins/_ml/models/_search", name):
            _os_req("POST", f"{base}/_plugins/_ml/models/{mid}/_undeploy", user, password, timeout=20)
            _os_req("DELETE", f"{base}/_plugins/_ml/models/{mid}", user, password, timeout=20)
    for gid in _search_ids(base, user, password, "/_plugins/_ml/model_groups/_search", "platform-maas-deepseek"):
        _os_req("DELETE", f"{base}/_plugins/_ml/model_groups/{gid}", user, password, timeout=20)
    for name in ("MaaS DeepSeek PPLTool (platform)", "MaaS LLM (platform)"):
        for cid in _search_ids(base, user, password, "/_plugins/_ml/connectors/_search", name):
            _os_req("DELETE", f"{base}/_plugins/_ml/connectors/{cid}", user, password, timeout=20)
    print("[capabilities] teardown de huérfanos por nombre OK")


def _resolve_capability_spec(slug: str, base: str = "", user: str = "",
                             password: str = "", terraform_dir: Path | None = None) -> dict:
    """Spec de capabilities del slug: el curado del vertical, o uno derivado de
    los `fields` que el deploy persistió en el registro de pipelines.

    **Es la única fuente**, y por eso vive suelta. El provisioning ya derivaba el
    spec así, pero el chat (`/capabilities/ppl-chat`) lo resolvía por su cuenta
    mirando solo `_CAPABILITY_SPECS`, que trae ÚNICAMENTE los verticals del repo.
    Resultado: para un caso creado desde el Builder el chat no encontraba spec, no
    mandaba `system_prompt`, y el modelo caía al default del connector —que quedó
    armado con otro vertical— y respondía sobre el índice equivocado. Dos lugares
    resolviendo lo mismo con distinto criterio es exactamente el bug.

    Devuelve {} si el slug no tiene spec curado ni fields persistidos.
    """
    import capabilities as caps

    spec = caps.get_capability_spec(slug)
    if spec:
        return spec
    if terraform_dir is None:
        terraform_dir = _active_terraform_dir()
    entry = _read_pipelines_registry(terraform_dir).get(slug, {})
    fields = entry.get("fields") or []
    if not fields:
        return {}
    from index_template import index_pattern_from_name
    index = entry.get("index", "")
    ip = index_pattern_from_name(index) if index else f"{slug}*"
    label = entry.get("label") or custom_cases.label_for(slug) or "Tus logs"
    # Enums del índice ya ingestado (sin LLM, terms agg nativa). Solo si hay
    # cluster: el chat siempre lo tiene, un provisioning sin endpoint no.
    enums = _discover_enums(base, user, password, ip, fields) if base else {}
    valores = _valores_para_el_chat(base, user, password, ip, fields, enums) if base else {}
    spec = caps.build_spec_from_fields(slug, ip, fields, label, enums, valores)
    print(f"[capabilities] spec derivado de fields para '{slug}': "
          f"{len(spec.get('fields', {}))} fields, {len(spec.get('forecasts', []))} forecasts, "
          f"index={ip}, enums={list(enums.keys())}")
    return spec


def _ventana_para_el_ppl(base: str, user: str, password: str, index_pattern: str) -> str:
    """De cuándo a cuándo hay datos, para el prompt de PPL de un caso: con "julio"
    sin año el PPLTool del agente elegía 2025 y no había nada (emergencias, en la
    ECS); el chat directo ya lo tenía. Sin ventana, nada. Por día y no por
    segundo: la firma del agente no cambia con cada evento que entra."""
    tw = _index_time_window(base, user, password, index_pattern) if base else None
    if not tw:
        return ""
    return (f"\n\nDATA TIME WINDOW: @timestamp ranges from {str(tw[0])[:10]} to {str(tw[1])[:10]}. "
            "If the user names a month or period without a year, choose the year that falls within this window.")


def _fuentes_del_agente(base: str, user: str, password: str, terraform_dir: Path,
                        slug_actual: str = "") -> list[dict]:
    """Un PPLTool por caso del entorno con datos: el spec curado si lo tiene,
    si no el que sale de sus campos. `slug_actual` entra siempre (recién
    ingerido). Solo los del entorno: recorrer todos los curados sumaba las
    variantes de FortiAnalyzer (soc, traffic, utm, event) sobre los mismos
    índices, 8 herramientas para 4 casos (visto en CSS 3.4): un prompt más
    largo, un LLM que duda entre herramientas iguales y más consultas al
    provisionar."""
    import capabilities as caps
    from index_template import index_pattern_from_name

    agent_verticals = []
    pipe_reg = _read_pipelines_registry(terraform_dir)
    # Sin registro (un entorno de antes), los curados como antes.
    del_entorno = (set(pipe_reg) | {slug_actual}) if pipe_reg else None
    seen_slugs: set[str] = set()
    for slug2 in caps.get_capability_slugs():
        if del_entorno is not None and slug2 not in del_entorno:
            continue
        seen_slugs.add(slug2)
        spec2 = caps.get_capability_spec(slug2) or {}
        if not spec2.get("fields"):
            continue   # spec placeholder sin schema aún
        ip2 = spec2["index_pattern"]
        if slug2 != slug_actual:
            ok2, _ = _index_ready_for_capabilities(base, user, password, ip2,
                                                   spec2.get("volume_field", ""), need_docs=True)
            if not ok2:
                continue
        agent_verticals.append({
            "tool_name": f"PPLTool-{slug2}", "label": spec2.get("label", slug2), "index_pattern": ip2,
            "operations": spec2["operations"], "fields": spec2["fields"],
            "success_code": spec2.get("success_code", ""),
            "ppl_system_prompt": caps.build_ppl_system_prompt(
                ip2, spec2["operations"], spec2["fields"], spec2.get("success_code", ""), spec2.get("label", slug2))
            + _ventana_para_el_ppl(base, user, password, ip2),
        })
    for slug2, entry2 in pipe_reg.items():
        if slug2 in seen_slugs:
            continue
        prod_fields2 = entry2.get("fields") or []
        if not prod_fields2:
            continue
        prod_index2 = entry2.get("index", "")
        ip2 = index_pattern_from_name(prod_index2) if prod_index2 else f"{slug2}*"
        if slug2 != slug_actual:
            ok2, _ = _index_ready_for_capabilities(base, user, password, ip2,
                                                   prod_fields2[0].get("field_path", ""), need_docs=True)
            if not ok2:
                continue
        prod_enums2 = _discover_enums(base, user, password, ip2, prod_fields2)
        spec2 = caps.build_spec_from_fields(slug2, ip2, prod_fields2, entry2.get("label") or "Tus logs", prod_enums2,
                                            _valores_para_el_chat(base, user, password, ip2, prod_fields2, prod_enums2))
        if not spec2.get("fields"):
            continue
        agent_verticals.append({
            "tool_name": f"PPLTool-{slug2}", "label": spec2.get("label", slug2), "index_pattern": ip2,
            "operations": spec2["operations"], "fields": spec2["fields"],
            "success_code": spec2.get("success_code", ""),
            "ppl_system_prompt": caps.build_ppl_system_prompt(
                ip2, spec2["operations"], spec2["fields"], spec2.get("success_code", ""), spec2.get("label", slug2))
            + _ventana_para_el_ppl(base, user, password, ip2),
        })
    return agent_verticals


def _buscadores_del_agente(terraform_dir: Path, agent_verticals: list[dict]) -> list[dict]:
    """Los casos del agente con la búsqueda híbrida armada: el agente busca por
    significado en su índice de textos (con el modelo de consultas)."""
    estados = _read_estados(terraform_dir)
    emb = (estados.get("_cluster") or {}).get("embeddings") or {}
    model_id = emb.get("model_id_consulta") or emb.get("model_id") or ""
    if not model_id:
        return []
    out = []
    for v in agent_verticals:
        slug = str(v.get("tool_name") or "").removeprefix("PPLTool-")
        b = (estados.get(slug) or {}).get("busqueda") or {}
        if slug and b.get("ok") and not b.get("no_aplica") and b.get("campo"):
            out.append({"slug": slug, "label": v.get("label") or slug, "index": busqueda.indice(slug),
                        "campo": b["campo"], "model_id": model_id})
    return out


def _conector_al_dia(base: str, user: str, password: str, model_id: str, que: str,
                     cambios: dict) -> "str | None":
    """Pone `cambios` en los parámetros del conector del modelo `model_id` (`que`
    lo nombra en los motivos: "de PPL"). ml-commons solo deja cambiar el conector
    de un modelo replegado: se repliega, se cambia y se vuelve a desplegar (medio
    minuto sin ese modelo, durante la activación). None si ya estaba; "" si
    quedó; si no, el motivo."""
    rm = _os_req("GET", f"{base}/_plugins/_ml/models/{model_id}", user, password, timeout=20)
    rc = None
    try:
        cid = (rm.json() or {}).get("connector_id") if _resp_ok(rm) else None
        rc = _os_req("GET", f"{base}/_plugins/_ml/connectors/{cid}", user, password, timeout=20) if cid else None
        params = ((rc.json() or {}).get("parameters") or {}) if _resp_ok(rc) else None
    except ValueError:
        params = None
    if params is None:
        return f"no se pudo leer el conector del modelo {que}: {_resp_motivo(rc if rc is not None else rm)}"[:300]
    if all(params.get(k) == v for k, v in cambios.items()):
        return None
    # La credencial va SIEMPRE: un PUT sin ella deja el conector sin la clave
    # de MaaS ("ModelArts.81002: Failed to get the authorization header", visto
    # en la ECS) y el modelo deja de andar.
    from maas_integrator import get_maas_api_key
    clave = get_maas_api_key()
    if not clave:
        return f"sin la API key de MaaS no se toca el conector del modelo {que}"
    _os_req("POST", f"{base}/_plugins/_ml/models/{model_id}/_undeploy", user, password, timeout=60)
    ru = _os_req("PUT", f"{base}/_plugins/_ml/connectors/{cid}", user, password, timeout=30,
                 json_body={"parameters": {**params, **cambios}, "credential": {"maas_key": clave}})
    _os_req("POST", f"{base}/_plugins/_ml/models/{model_id}/_deploy", user, password, timeout=60)
    estado = ""
    for _ in range(_ML_TASK_POLL_RETRIES):   # recién pedido puede seguir UNDEPLOYED un momento
        r = _os_req("GET", f"{base}/_plugins/_ml/models/{model_id}", user, password, timeout=15)
        try:
            estado = (r.json() or {}).get("model_state", "") if _resp_ok(r) else ""
        except ValueError:
            estado = ""
        if estado == "DEPLOYED":
            break
        time.sleep(_ML_TASK_POLL_DELAY)
    if not _resp_ok(ru):
        return f"no se pudo cambiar el conector del modelo {que}: {_resp_motivo(ru)}"[:300]
    return "" if estado == "DEPLOYED" else f"el modelo {que} quedó {estado or 'sin estado'} después de cambiar su conector"


def _conector_de_ppl_al_dia(base: str, user: str, password: str, ppl_model: str) -> str:
    """El conector del modelo de PPL con el mensaje de sistema genérico. Los de
    antes tenían el prompt de un caso (el que se activó primero) y el PPLTool de
    los demás generaba sobre ese. "" si quedó o ya estaba; si no, el motivo."""
    import capabilities as caps

    return _conector_al_dia(base, user, password, ppl_model, "de PPL", {"system_prompt": caps.PPL_SISTEMA}) or ""


def _modelos_de_maas_al_dia(base: str, user: str, password: str, registry: dict) -> list[tuple[str, str, str]]:
    """El modelo de MaaS de cada conector del entorno (el de PPL, el del
    asistente y el de text to visualization) con el que usa hoy la plataforma
    (`modelos.DEEPSEEK`, o el de las variables de entorno). Se graba al activar
    los plugins: cuando MaaS retiró `deepseek-v4.1-flash` (404) el chat de los
    entornos ya desplegados dejó de andar, y "Volver a activar" no lo tocaba.
    `[(qué, modelo, motivo)]` de los que se cambiaron (motivo "" = quedó)."""
    import capabilities as caps
    import text2viz

    pares: list[tuple[str, str, str]] = []
    modelos_ = _modelos_del_entorno(registry)
    if modelos_:
        pares += [(modelos_[0], "de PPL", caps.maas_ppl_model()), (modelos_[1], "del asistente", caps.maas_llm_model())]
    t2v = (_search_ids(base, user, password, "/_plugins/_ml/models/_search", text2viz.NOMBRE_DEL_MODELO) or [None])[0]
    if t2v:
        pares.append((t2v, "de text to visualization", caps.maas_llm_model()))
    hechos = []
    for model_id, que, nombre in pares:
        motivo = _conector_al_dia(base, user, password, model_id, que, {"model": nombre})
        if motivo is not None:
            hechos.append((que, nombre, motivo))
    return hechos


def _firma_del_agente(cuerpo: dict) -> str:
    """Lo que identifica la configuración de un agente: si cambia (un caso, un
    prompt de PPL, una búsqueda, un modelo), hay que volver a registrarlo."""
    import hashlib

    return hashlib.sha256(json.dumps(cuerpo, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _modelos_del_entorno(registry: dict, slug: str = "") -> "tuple[str, str] | None":
    """(platform-ppl, platform-llm): son los mismos para todos los casos del
    entorno, pero quedan anotados en el caso que los creó. Primero los del caso,
    si los tiene; si no, los de cualquier otro. Sin esto el chat de los demás
    casos decía «no está provisionado» (visto en la ECS: de cinco casos, solo
    el primero los tenía)."""
    propios = registry.get(slug) or {}
    con_modelos = [propios] + [ids for ids in registry.values() if isinstance(ids, dict)]
    return next(((ids["ppl_model_id"], ids["llm_model_id"]) for ids in con_modelos
                 if ids.get("ppl_model_id") and ids.get("llm_model_id")), None)


def _registrar_agente(base: str, user: str, password: str, api_key: str, terraform_dir: Path,
                      registry: dict, ppl_model: str, llm_model: str,
                      slug_actual: str = "") -> "tuple[str | None, dict]":
    """El agente conversacional de TODAS las fuentes (uno solo, multi-PPLTool),
    apuntado al Assistant, más text to visualization. `(agent_id, text2viz)`.
    Deja el id en cada caso que consulta y en los que tienen los modelos."""
    import capabilities as caps

    agent_verticals = _fuentes_del_agente(base, user, password, terraform_dir, slug_actual)
    buscadores = _buscadores_del_agente(terraform_dir, agent_verticals)
    # ml-commons NO exige nombres únicos de agente: sin borrar el anterior
    # quedarían duplicados.
    for aid in _search_ids(base, user, password, "/_plugins/_ml/agents/_search", "Platform Conversational Root"):
        _os_req("DELETE", f"{base}/_plugins/_ml/agents/{aid}", user, password, timeout=20)
    motivo = _conector_de_ppl_al_dia(base, user, password, ppl_model)
    if motivo:
        print(f"[capabilities] {motivo}")
    cuerpo = caps.build_conversational_agent(
        llm_model, ppl_model, caps.build_agent_system_instruction(agent_verticals, buscadores), agent_verticals,
        buscadores=buscadores)
    firma = _firma_del_agente(cuerpo)     # la de lo que se quiso registrar (ver _rearmar_el_agente_si_cambio)
    agent_id = _ml_create(base, user, password, "/_plugins/_ml/agents/_register", cuerpo, "agent_id")
    if not agent_id and buscadores:
        # Un cluster sin VectorDBTool rechaza el agente entero: sin la búsqueda
        # por significado, pero con el chat.
        print("[capabilities] el agente con la búsqueda por significado no se registró: va sin ella")
        buscadores = []
        agent_id = _ml_create(base, user, password, "/_plugins/_ml/agents/_register", caps.build_conversational_agent(
            llm_model, ppl_model, caps.build_agent_system_instruction(agent_verticals), agent_verticals), "agent_id")
    if not agent_id:
        return None, {}
    _guardar_estados(terraform_dir, "_cluster", {"agente": {"firma": firma}})
    # El Assistant de Dashboards apuntado a este agente (best-effort).
    _set_os_chat_root_agent(base, user, password, agent_id)
    t2v = _provisionar_text2viz(base, user, password, api_key)
    for otros in registry.values():
        if otros.get("llm_model_id") or otros.get("agent_id"):
            otros["agent_id"] = agent_id
    # Y en cada caso que el agente consulta (tiene su herramienta), no solo en
    # los que ya tienen modelos: el chat ofrece los casos con agente, y con solo
    # el primero anotado los demás aparecían de a uno, a medida que se
    # provisionaban (en un entorno de 9 casos, once minutos).
    for v in agent_verticals:
        caso = str(v.get("tool_name") or "").removeprefix("PPLTool-")
        if caso:
            registry.setdefault(caso, {})["agent_id"] = agent_id
    # En qué casos busca por significado y con qué (campo, modelo, cuántos textos trae).
    firmas = {b["slug"]: caps.firma_del_buscador(b) for b in buscadores}
    busca = set(firmas)
    for caso, ids in registry.items():
        if ids.get("agent_id") == agent_id:
            ids["busca_por_significado"] = firmas.get(caso, "")
    _write_capabilities(terraform_dir, registry)
    print(f"[capabilities] agente registrado con {len(agent_verticals)} fuentes"
          + (f" y búsqueda por significado en {', '.join(sorted(busca))}" if busca else ""))
    return agent_id, t2v


def _rearmar_el_agente_si_cambio(cluster: dict, user: str, password: str, https_enabled: bool,
                                 terraform_dir: Path, run: dict) -> None:
    """El agente se arma una vez y su configuración queda adentro (los prompts
    de PPL de cada caso, sus búsquedas): si lo que tendría que tener ahora es
    otra cosa (la búsqueda híbrida, que va al final de "Provisionar plugins";
    un prompt de PPL mejorado; otro campo de texto libre u otro modelo), se lo
    vuelve a registrar. Antes solo se rearmaba si le faltaba un caso, y un
    entorno ya desplegado seguía con los prompts viejos (visto en la ECS)."""
    import capabilities as caps

    registry = _read_capabilities(terraform_dir)
    if not any(ids.get("agent_id") for ids in registry.values()):
        return
    modelos = _modelos_del_entorno(registry)
    if not modelos:
        return
    base = _os_base(cluster, https_enabled)
    fuentes = _fuentes_del_agente(base, user, password, terraform_dir)
    buscadores = _buscadores_del_agente(terraform_dir, fuentes)
    deseada = _firma_del_agente(caps.build_conversational_agent(
        modelos[1], modelos[0], caps.build_agent_system_instruction(fuentes, buscadores), fuentes,
        buscadores=buscadores))
    if deseada == ((_read_estados(terraform_dir).get("_cluster") or {}).get("agente") or {}).get("firma"):
        return
    from maas_integrator import get_maas_api_key
    agent_id, _ = _registrar_agente(base, user, password, get_maas_api_key(), terraform_dir, registry,
                                    modelos[0], modelos[1])
    busca = sorted(s for s, ids in _read_capabilities(terraform_dir).items() if ids.get("busca_por_significado"))
    runs.step(run, "Asistente · al día", bool(agent_id and (busca or not buscadores)),
              ((f"rearmado con la configuración nueva; busca por significado en {', '.join(busca)}" if busca
                else "rearmado con la configuración nueva") if agent_id and (busca or not buscadores)
               else "el asistente quedó sin la búsqueda por significado (el cluster no la aceptó)" if agent_id
               else "no se pudo volver a registrar el asistente"))


def _registrar_agente_del_run(cluster: dict, user: str, password: str, https_enabled: bool,
                              terraform_dir: Path, caps_result: dict, run: dict,
                              agente_ya: str = "") -> str:
    """Ver `_registrar_agente_del_run_en_lock`. Lee el registro, arma el agente
    y lo escribe entero: con los casos guardando en paralelo, todo en el lock."""
    with _REGISTRO_LOCK:
        return _registrar_agente_del_run_en_lock(cluster, user, password, https_enabled, terraform_dir,
                                                 caps_result, run, agente_ya)


def _registrar_agente_del_run_en_lock(cluster: dict, user: str, password: str, https_enabled: bool,
                                      terraform_dir: Path, caps_result: dict, run: dict,
                                      agente_ya: str = "") -> str:
    """El agente de "Provisionar plugins", una sola vez por run y apenas un
    caso deja los modelos listos: los datos ya están ingestados, así que entran
    todos los casos del entorno y el chat queda andando mientras se provisiona
    el resto (antes se armaba al final y el chat era lo último en aparecer).
    Con `agente_ya`, a los casos que lo esperan se les asigna ese, sin
    rearmarlo. Devuelve el id del agente ("" si no se pudo)."""
    pendientes = [s for s, r in caps_result.items()
                  if ((r or {}).get("conversational") or {}).get("agente_pendiente")]
    if not pendientes:
        return agente_ya
    if agente_ya:
        registry = _read_capabilities(terraform_dir)
        for s in pendientes:
            registry.setdefault(s, {})["agent_id"] = agente_ya
            conv = caps_result[s]["conversational"]
            conv.pop("agente_pendiente", None)
            conv.update({"agent_id": agente_ya, "note": ""})
        _write_capabilities(terraform_dir, registry)
        return agente_ya
    from maas_integrator import get_maas_api_key
    registry = _read_capabilities(terraform_dir)
    modelos = _modelos_del_entorno(registry)
    if not modelos:
        runs.step(run, "Asistente", False, "no hay modelos listos para armar el agente")
        return ""
    base = _os_base(cluster, https_enabled)
    try:
        agent_id, t2v = _registrar_agente(base, user, password, get_maas_api_key(), terraform_dir,
                                          registry, modelos[0], modelos[1])
    except Exception as exc:  # noqa: BLE001
        runs.step(run, "Asistente", False, repr(exc)[:300])
        return ""
    if not agent_id:
        runs.step(run, "Asistente", False, "los modelos quedaron listos pero no se pudo registrar el agente")
        return ""
    fuentes = len(_read_pipelines_registry(terraform_dir)) or sum(
        1 for ids in registry.values() if ids.get("agent_id") == agent_id)
    runs.step(run, "Asistente", True, f"un agente para {fuentes} caso{'s' if fuentes != 1 else ''}")
    if t2v:
        runs.step(run, "text2viz", bool(t2v.get("ok")), str(t2v.get("reason") or t2v.get("note") or "")[:300])
        _guardar_estados(terraform_dir, "_cluster", {"text2viz": plugins_vista.estado_simple(t2v)})
    for s in pendientes:
        conv = caps_result[s]["conversational"]
        conv.pop("agente_pendiente", None)
        conv.update({"agent_id": agent_id, "note": ""})
    return agent_id


def _provision_capabilities(cluster: dict[str, str], slug: str, user: str,
                            password: str, https_enabled: bool,
                            force: bool = False, registrar_agente: bool = True,
                            solo_conversacional: bool = False, apagados: "set[str] | None" = None) -> dict:
    """Provisiona el bundle de capabilities del `slug` (si tiene spec) y persiste
    los IDs en `.capabilities.json`. Devuelve un dict de estado por capability.

    Si ``force=True``, tear down de artifacts existentes y recrea (para
    re-provisionar con modelo nuevo). Con ``solo_conversacional``, solo los
    modelos del asistente (ver `provision_capabilities`: van antes que el resto)."""
    import capabilities as caps

    base = _os_base(cluster, https_enabled)
    if not base.rsplit("//", 1)[-1]:
        return {"error": "no endpoint"}

    terraform_dir = _active_terraform_dir()

    spec = _resolve_capability_spec(slug, base, user, password, terraform_dir)
    if not spec:
        return {}

    registry = _read_capabilities(terraform_dir)
    ids: dict = dict(registry.get(slug, {}))
    antes = json.loads(json.dumps(ids))   # lo último guardado (ver `_guardar_ids_del_caso`)
    result: dict = {}
    ip = spec["index_pattern"]
    # Lo que se apagó en el paso 2 ("Lo que va a tener tu cluster") no se crea;
    # tampoco lo que este pedido no incluye (`apagados`: se aplica de a uno).
    paso2 = _excluidos(_read_pipelines_registry(terraform_dir).get(slug) or {})
    excluidos = paso2 | set(apagados or ())

    # ── Cluster Routes del CSS → salida a MaaS (prerequisito del agente) ──────
    # El agente/chatbot llama a MaaS por el connector; sin las Cluster Routes del
    # CSS el cluster no lo alcanza ("Connection timed out ...:443"). Las agrega el
    # deploy, pero si el cluster se creó sin ellas (deploy viejo), las aseguramos
    # acá sobre el cluster existente — sin re-deploy. Best-effort.
    try:
        ak, sk = _cluster_hwc_creds(terraform_dir)
        cluster_id = cluster.get("id", "")
        pid = get_huawei_project_id()
        if cluster_id and ak and sk and pid:
            print(f"[css-routes] (provision) {_add_css_cluster_routes(cluster_id, ak, sk, pid)}")
        else:
            print(f"[css-routes] (provision) skip — cluster_id={bool(cluster_id)} creds={bool(ak and sk)} project_id={bool(pid)}")
    except Exception as exc:  # noqa: BLE001
        print(f"[css-routes] (provision) fallo: {exc!r}")

    # ── Force: tear down y recrear desde cero ──────
    # Limpia por ID persistido Y por NOMBRE (los huérfanos de runs que fallaron sin
    # persistir su ID quedaban colgados y hacían fallar el re-create por nombre —
    # detector/model_group/etc). Corre aunque `ids` esté vacío.
    if force:
        print(f"[capabilities] force=True — tear down para '{slug}'")
        if ids:
            _teardown_slug_caps(base, user, password, ids)
        ids = {}

    # ── Conversacional (ml-commons) ──────────────────────────────────────────
    # Key de MaaS: la configurada en ⚙ Configuración (prioridad) o la del env.
    # Queda embebida en los connectors del cluster → el agente consume la key
    # del cliente, no los recursos del operador.
    from maas_integrator import get_maas_api_key
    api_key = get_maas_api_key()
    if "agente" in excluidos:
        pass                                   # no se pidió el asistente
    elif not api_key:
        result["conversational"] = {"ok": False, "reason": "API Key de MaaS no configurada (⚙ Configuración o MAAS_API_KEY)"}
    elif not _ml_commons_available(base, user, password):
        result["conversational"] = {"ok": False, "reason": "ml-commons no disponible en el cluster"}
    elif ids.get("agent_id"):
        result["conversational"] = {"ok": True, "agent_id": ids["agent_id"],
                                    "ppl_model_id": ids.get("ppl_model_id"),
                                    "llm_model_id": ids.get("llm_model_id"), "reason": "ya provisionado"}
    else:
        try:
            _os_req("PUT", f"{base}/_cluster/settings", user, password,
                    json_body=caps.build_cluster_settings(), timeout=30)
            # Modelos/connectors GLOBALES (un solo platform-ppl/platform-llm para
            # todos los verticales): si otro slug ya los dejó DEPLOYED, se reusan
            # en vez de duplicarlos — solo se re-registra el agente con la fuente
            # nueva incluida.
            ppl_model = llm_model = None
            group_id = ppl_conn = llm_conn = None
            for o_slug, o_ids in registry.items():
                if not (o_ids.get("ppl_model_id") and o_ids.get("llm_model_id")):
                    continue
                deployed = []
                for mid in (o_ids["ppl_model_id"], o_ids["llm_model_id"]):
                    r = _os_req("GET", f"{base}/_plugins/_ml/models/{mid}", user, password, timeout=20)
                    deployed.append(r is not None and r.status_code == 200
                                    and (r.json() or {}).get("model_state") == "DEPLOYED")
                if all(deployed):
                    ppl_model, llm_model = o_ids["ppl_model_id"], o_ids["llm_model_id"]
                    group_id = o_ids.get("model_group_id")
                    conn_ids = o_ids.get("connector_ids") or [None, None]
                    ppl_conn, llm_conn = (conn_ids + [None, None])[:2]
                    print(f"[capabilities] reuso modelos globales de '{o_slug}' (platform-ppl/llm DEPLOYED)")
                    break
            if not (ppl_model and llm_model):
                group_id = _ml_register_model_group(base, user, password, caps.build_model_group())
                # Agente conversacional ml-commons con PPLTool, en OpenSearch (se consulta
                # por Dev Tools con `_execute`). `platform-ppl` (usado por los PPLTools)
                # traduce NL→PPL y la ejecuta; `platform-llm` es el LLM que razona en el
                # agente. El conector lleva un mensaje de sistema genérico; lo de
                # cada caso va en la plantilla de su PPLTool (ver caps.PPL_SISTEMA).
                ppl_conn = _ml_create(base, user, password, "/_plugins/_ml/connectors/_create",
                                      caps.build_ppl_connector(api_key), "connector_id")
                llm_conn = _ml_create(base, user, password, "/_plugins/_ml/connectors/_create",
                                      caps.build_llm_connector(api_key), "connector_id")
            # Persistir group + connectors YA (antes del register de modelos, que puede
            # fallar): así un force teardown posterior los limpia y no quedan huérfanos
            # (fue lo que dejó el model_group colgado y rompía el re-register por nombre).
            ids["model_group_id"] = group_id
            ids["connector_ids"] = [c for c in (ppl_conn, llm_conn) if c]
            _guardar_ids_del_caso(terraform_dir, slug, antes, ids)
            if not (ppl_model and llm_model) and group_id and ppl_conn and llm_conn:
                ppl_task = _ml_create(base, user, password, "/_plugins/_ml/models/_register",
                                     caps.build_remote_model("platform-ppl", ppl_conn, group_id, "NL to PPL"), "task_id")
                llm_task = _ml_create(base, user, password, "/_plugins/_ml/models/_register",
                                     caps.build_remote_model("platform-llm", llm_conn, group_id, "LLM frasea resultados"), "task_id")
                ppl_model = _ml_wait_model(base, user, password, ppl_task) if ppl_task else None
                llm_model = _ml_wait_model(base, user, password, llm_task) if llm_task else None
                for mid in (ppl_model, llm_model):
                    if mid:
                        _os_req("POST", f"{base}/_plugins/_ml/models/{mid}/_deploy", user, password, timeout=60)
            # Verificar que AMBOS queden DEPLOYED (un modelo caído haría fallar el chatbot).
            deploy_err = None
            for label, mid in (("PPL", ppl_model), ("LLM", llm_model)):
                if not mid:
                    deploy_err = f"el modelo {label} no se registró"
                    break
                ok_dep, state = _ml_wait_deployed(base, user, password, mid)
                if not ok_dep:
                    deploy_err = f"el modelo {label} no quedó DEPLOYED (state={state})"
                    break
            if ppl_model and llm_model and not deploy_err:
                ids.update({"model_group_id": group_id, "connector_ids": [ppl_conn, llm_conn],
                            "model_ids": [ppl_model, llm_model],
                            "ppl_model_id": ppl_model, "llm_model_id": llm_model})
                _guardar_ids_del_caso(terraform_dir, slug, antes, ids)
                if not registrar_agente:
                    # El agente se arma una vez, al final del run, con todas las
                    # fuentes (`_registrar_agente`). Rearmarlo en cada caso
                    # recorría todos los índices del entorno cada vez.
                    result["conversational"] = {"ok": True, "ppl_model_id": ppl_model, "llm_model_id": llm_model,
                                                "agente_pendiente": True,
                                                "note": "modelos listos; el agente se arma al final, con todas las fuentes"}
                else:
                    # `_registrar_agente` escribe el registro entero: con el de
                    # ahora, adentro del lock (otros casos guardan en paralelo).
                    with _REGISTRO_LOCK:
                        registry = _read_capabilities(terraform_dir)
                        registry[slug] = {**(registry.get(slug) or {}), **ids}
                        agent_id, t2v = _registrar_agente(base, user, password, api_key, terraform_dir, registry,
                                                          ppl_model, llm_model, slug_actual=slug)
                    if agent_id:
                        ids["agent_id"] = agent_id
                        result["text2viz"] = t2v
                        result["conversational"] = {"ok": True, "agent_id": agent_id,
                                                    "ppl_model_id": ppl_model, "llm_model_id": llm_model}
                    else:
                        result["conversational"] = {"ok": False,
                                                    "reason": "los modelos quedaron listos pero no se pudo registrar el agente"}
            else:
                result["conversational"] = {"ok": False,
                                            "reason": deploy_err or "no se pudieron provisionar los modelos (ver logs)"}
        except Exception as exc:  # noqa: BLE001
            result["conversational"] = {"ok": False, "reason": repr(exc)}

    if solo_conversacional:
        # Con un force, lo que se bajó tampoco queda en el registro (la pasada
        # siguiente de este caso no lo vuelve a bajar: ya no está).
        if force:
            _guardar_ids_del_caso(terraform_dir, slug, antes, ids)
        return result

    # ── Forecasting ──────────────────────────────────────────────────────────
    forecast_specs = spec.get("forecasts")
    if "forecasting" in excluidos:
        print(f"[capabilities] '{slug}': forecasting excluido en el paso 2")
    elif not forecast_specs:
        result["forecast"] = {"ok": False, "reason": "no hay forecasts definidos para este vertical (placeholder)"}
    else:
        forecaster_ids = ids.get("forecaster_ids") or []
        if forecaster_ids and len(forecaster_ids) >= len(forecast_specs):
            # Ya están: sus backtests se vuelven a juzgar con lo que hay en el
            # cluster (sin relanzarlos), así la vista no se queda con un estado
            # viejo (visto: "no arrancó" de backtests que sí habían corrido).
            result["forecast"] = _rejuzgar_backtests(base, user, password, forecaster_ids)
        else:
            ready, reason = _index_ready_for_capabilities(base, user, password, ip, spec.get("volume_field", ""), need_docs=True)
            bounds = _index_time_bounds(base, user, password, ip) if ready else None
            if not ready:
                result["forecast"] = {"ok": False, "reason": reason}
            elif not bounds:
                # Sin rango de @timestamp utilizable (log sin fecha de evento real):
                # el forecaster quedaría en INIT vacío. Se omite con motivo claro.
                result["forecast"] = {"ok": False,
                                      "reason": "el índice no tiene un rango de @timestamp utilizable (sin fecha de evento real) — forecast omitido"}
            else:
                min_ms, max_ms, doc_count = bounds
                now_ms = datetime.now(timezone.utc).timestamp() * 1000
                interval_m, window_delay_m, hist = _forecaster_window(min_ms, max_ms, now_ms, doc_count)
                print(f"[capabilities] forecaster window para '{slug}': interval={interval_m}min "
                      f"window_delay={window_delay_m}min history={hist} (span={int((max_ms-min_ms)//86400000)}d, docs={doc_count})")
                forecaster_ids = []
                states: list[str] = []
                lanzados: list[dict] = []
                for fc_spec in forecast_specs:
                    # history: el derivado de los datos, respetando el tope del spec
                    # (cardinality usa 2000 por el circuit breaker).
                    fc_history = min(hist, int(fc_spec.get("history", 10000)))
                    fc_id = _ml_create(base, user, password, "/_plugins/_forecast/forecasters",
                                      caps.build_forecaster(ip, spec["volume_field"],
                                                            interval_minutes=interval_m,
                                                            horizon=spec.get("forecast_horizon", 8),
                                                            name=fc_spec["name"],
                                                            feature_name=fc_spec["feature_name"],
                                                            aggregation_query=fc_spec.get("aggregation_query"),
                                                            description=fc_spec.get("description", "Forecast autogenerado"),
                                                            history=fc_history,
                                                            window_delay_minutes=window_delay_m), "_id")
                    if fc_id:
                        # De a uno, con la cola casi vacía: lanzados juntos, el
                        # cluster rechazaba sus búsquedas y los backtests quedaban
                        # truncados, o el `_run_once` del tercero ni arrancaba.
                        lanzados.append({"nombre": fc_spec["name"], "fc_id": fc_id,
                                         "task_id": _lanzar_backtest_de_a_uno(base, user, password, fc_id)})
                        forecaster_ids.append(fc_id)
                # Se juzgan por los pasos que escribieron, no por el estado de la
                # tarea; los truncados (o que no arrancaron) se relanzan una vez.
                estados = _juzgar_backtests(base, user, password, lanzados,
                                            _esperar_backtests(base, user, password, lanzados), hist)
                relanzar = [x for x in lanzados if not estados[x["fc_id"]][0]
                            and not estados[x["fc_id"]][1].startswith(FORECAST_EN_CURSO)]
                for x in relanzar:
                    x["task_id"] = _lanzar_backtest_de_a_uno(base, user, password, x["fc_id"])
                if relanzar:
                    estados.update(_juzgar_backtests(base, user, password, relanzar,
                                                     _esperar_backtests(base, user, password, relanzar), hist))
                states = [f"{x['nombre']}={estados[x['fc_id']][1]}" for x in lanzados]
                ids["forecaster_ids"] = forecaster_ids
                ids["forecaster_id"] = forecaster_ids[0] if forecaster_ids else None
                # El registro, ya: así el caso aparece en la vista sin esperar
                # a que terminen anomalías y alertas.
                _guardar_ids_del_caso(terraform_dir, slug, antes, ids)
                n_ok = sum(1 for x in lanzados if estados[x["fc_id"]][0])
                en_curso = [s for s in states if f"={FORECAST_EN_CURSO}" in s]
                fallidos = [s for s in states if not s.endswith("=TEST_COMPLETE") and s not in en_curso]
                if not forecaster_ids:
                    result["forecast"] = {"ok": False, "reason": "no se pudo crear ningún forecaster"}
                else:
                    # En curso no es falla: el backtest sigue solo y los
                    # resultados aparecen en Dashboards → Forecasting.
                    partes = []
                    if n_ok:
                        partes.append(f"backtest OK ({n_ok}/{len(states)})")
                    if en_curso:
                        partes.append(f"{len(en_curso)} en curso: en unos minutos se ven en Dashboards → Forecasting")
                    if fallidos:
                        partes.append("fallaron: " + ", ".join(fallidos))
                    fc_ok = n_ok > 0 or (bool(en_curso) and not fallidos)
                    fc_result = {
                        "ok": fc_ok,
                        "forecaster_ids": forecaster_ids,
                        "states": states,
                        "window": {"interval_min": interval_m, "window_delay_min": window_delay_m, "history": hist},
                        ("note" if fc_ok else "reason"): " · ".join(partes),
                    }
                    result["forecast"] = fc_result

    # ── Anomaly Detection + Alerting ─────────────────────────────────────────
    # Estaban sacados: con ventanas fijas no veían los datos de las demos (del
    # pasado). Ahora el intervalo sale del rango real y se corre un análisis
    # histórico sobre ese rango; el monitor alerta con las anomalías altas.
    feats = _read_cluster_features(terraform_dir)
    if "anomalias" in excluidos:
        print(f"[capabilities] '{slug}': anomalías (y su alerta) excluidas en el paso 2")
    elif feats and not feats.get("ad"):
        result["anomalias"] = {"ok": False, "reason": "Anomaly Detection no está en este cluster"}
    elif ids.get("detector_id"):
        result["anomalias"] = {"ok": True, "detector_id": ids["detector_id"], "reason": "ya provisionado"}
    else:
        result["anomalias"] = _provisionar_anomalias(base, user, password, slug, ip, spec, ids)
    # La alerta va sobre el detector: apagada si se apagó ella o, en el paso 2,
    # las anomalías. Pedir solo la alerta la arma sobre el detector que ya está.
    if "alertas" in excluidos or "anomalias" in paso2:
        pass
    elif not ids.get("detector_id"):
        result["alertas"] = {"ok": False, "reason": "sin detector de anomalías"}
    elif feats and not feats.get("alerting"):
        result["alertas"] = {"ok": False, "reason": "Alerting no está en este cluster"}
    elif ids.get("monitor_id"):
        canal = _canal_listo(terraform_dir)
        if canal and _asegurar_aviso(base, user, password, slug, ids["monitor_id"], ids["detector_id"], canal):
            result["alertas"] = {"ok": True, "monitor_id": ids["monitor_id"],
                                 "note": "alerta cuando hay anomalías de grado alto (≥ 0,7) y avisa por el canal"}
        else:
            result["alertas"] = {"ok": True, "monitor_id": ids["monitor_id"], "reason": "ya provisionado"}
    else:
        canal = _canal_listo(terraform_dir)
        rm = _os_req("POST", f"{base}/_plugins/_alerting/monitors", user, password, timeout=30,
                     json_body=caps.build_monitor_de_anomalias(slug, ids["detector_id"], canal_id=canal))
        if _resp_id(rm) and _resp_ok(rm):
            ids["monitor_id"] = _resp_id(rm)
            result["alertas"] = {"ok": True, "monitor_id": ids["monitor_id"],
                                 "note": "alerta cuando hay anomalías de grado alto (≥ 0,7)"
                                         + (" y avisa por el canal" if canal else "")}
        else:
            result["alertas"] = {"ok": False, "reason": f"no se pudo crear el monitor: {_resp_motivo(rm)}"}

    # Persistir IDs acumulados.
    _guardar_ids_del_caso(terraform_dir, slug, antes, ids)
    return result


def _teardown_capabilities(cluster: dict[str, str], user: str, password: str,
                           https_enabled: bool) -> None:
    """Borra los artefactos de capabilities de TODOS los slugs (best-effort),
    antes del terraform destroy (el cluster aún vive). Orden inverso al create."""
    terraform_dir = _active_terraform_dir()
    registry = _read_capabilities(terraform_dir)
    if not registry:
        return
    base = _os_base(cluster, https_enabled)
    # Preflight rápido de alcanzabilidad: si el cluster NO responde (p. ej. ya lo
    # destruyeron a mano), no tiene sentido intentar borrar cada artefacto — cada
    # DELETE colgaría su timeout completo (~20s × N artefactos). El terraform destroy
    # que corre después se lleva el cluster y TODO lo suyo igual. Un solo GET con
    # timeout corto decide: sin respuesta → skip del teardown REST.
    health = _os_req("GET", f"{base}/", user, password, timeout=5)
    if health is None:
        print(f"[capabilities] cluster no alcanzable ({base}) — se saltea el teardown REST "
              f"(el terraform destroy limpia el cluster y sus artefactos)")
        return
    for slug, ids in registry.items():
        if ids.get("monitor_id"):
            _os_req("DELETE", f"{base}/_plugins/_alerting/monitors/{ids['monitor_id']}", user, password, timeout=20)
        if ids.get("forecaster_id"):
            _os_req("POST", f"{base}/_plugins/_forecast/forecasters/{ids['forecaster_id']}/_stop", user, password, timeout=20)
            _os_req("DELETE", f"{base}/_plugins/_forecast/forecasters/{ids['forecaster_id']}", user, password, timeout=20)
        if ids.get("detector_id"):
            _borrar_detector_ad(base, user, password, ids["detector_id"])
        if ids.get("agent_id"):
            _os_req("DELETE", f"{base}/_plugins/_ml/agents/{ids['agent_id']}", user, password, timeout=20)
        for mid in ids.get("model_ids", []) or []:
            if mid:
                _os_req("POST", f"{base}/_plugins/_ml/models/{mid}/_undeploy", user, password, timeout=20)
                _os_req("DELETE", f"{base}/_plugins/_ml/models/{mid}", user, password, timeout=20)
        if ids.get("model_group_id"):
            _os_req("DELETE", f"{base}/_plugins/_ml/model_groups/{ids['model_group_id']}", user, password, timeout=20)
        for cid in ids.get("connector_ids", []) or []:
            if cid:
                _os_req("DELETE", f"{base}/_plugins/_ml/connectors/{cid}", user, password, timeout=20)
        print(f"[capabilities] teardown de '{slug}' OK")


# ── Security Analytics (SIEM, FortiAnalyzer) ─────────────────────────────────
# Lo que se crea sale de la clave `security` de cada vertical (tipos de log,
# reglas Sigma, correlaciones); los bodies los arma `seguridad.py`. Antes eran 8
# reglas fijas `network` sobre un índice `siem-all` que no existía, con
# "correlaciones" de dos consultas iguales, y el paso decía ok si el plugin
# estaba aunque no se hubiera creado nada.

_SA_BASE = "/_plugins/_security_analytics"
_SECURITY_REGISTRY_NAME = ".security_analytics.json"
# El analista de demo de cada caso, con su contraseña: queda en el disco de la
# plataforma (gitignoreado) para mostrarla en "Accesos de demo".
_ANALISTAS_NAME = ".analistas.json"


def _read_analistas(terraform_dir: Path) -> dict:
    f = terraform_dir / _ANALISTAS_NAME
    try:
        data = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _write_analistas(terraform_dir: Path, registro: dict) -> None:
    (terraform_dir / _ANALISTAS_NAME).write_text(json.dumps(registro, indent=2, ensure_ascii=False), encoding="utf-8")


def _excluidos(entry: dict) -> set[str]:
    """Los plugins del plan del cluster que se apagaron en el paso 2."""
    return {str(x) for x in (entry or {}).get("excluir") or []}


def _perfil_de(slug: str, entry: dict) -> "dict | None":
    """El perfil por entidad del caso: el que declara su vertical o, en un
    dataset nuevo, el que sale de sus campos (la entidad marcada en el paso 2 o
    la que se propone). None si se apagó en el paso 2."""
    import perfiles

    if "perfil" in _excluidos(entry):
        return None
    v = verticals.get_vertical(slug)
    if v is not None:
        # El que declara la vertical o, si no declara, el de sus campos, como un
        # dataset nuevo: cinco verticales se quedaban sin perfil.
        return v.get("perfil") or perfiles.perfil_desde_campos(v.get("fields") or [])
    return perfiles.perfil_desde_campos((entry or {}).get("fields") or [])


def _enmascarados_de(slug: str, entry: dict) -> list[str]:
    """Los campos sensibles del caso: los del vertical o, en un dataset nuevo,
    los que se marcaron como sensibles en el paso 2. Ninguno si se apagó."""
    import accesos

    if "analista" in _excluidos(entry):
        return []
    v = verticals.get_vertical(slug)
    if v is not None:
        # Los que declara la vertical o, si no declara, los de sus campos.
        return list((v.get("analista") or {}).get("enmascarados") or []) \
            or accesos.enmascarados_desde_campos(v.get("fields") or [])
    return accesos.enmascarados_desde_campos((entry or {}).get("fields") or [])


def _provisionar_perfil(base: str, user: str, password: str, slug: str, index_pattern: str,
                        perfil: dict, force: bool) -> dict:
    """El Transform del perfil por entidad: lo crea y lo arranca. Si ya estaba,
    lo deja (o, con `force`, lo borra con su índice y lo vuelve a crear)."""
    import perfiles

    tid = perfiles.nombre_del_transform(slug)
    ruta = f"{base}/_plugins/_transform/{tid}"
    ya = _os_req("GET", ruta, user, password, timeout=20)
    fallo = None
    if _resp_ok(ya):
        # Uno que falló se rehace igual que con `force`: visto con el cluster
        # saturado por Security Analytics, el de SIEM indexó 581 de 34.259 IPs
        # y quedó en `failed` ("Failed to index the documents"); "Volver a
        # provisionar" lo salteaba como "ya estaba".
        fallo = _motivo_si_fallo(ruta, user, password)
        fallo = f"había fallado ({fallo})" if fallo is not None else None
        # Uno de una sola pasada (los de antes) quedó con lo que había entrado al
        # provisionar: se rehace continuo.
        try:
            continuo = bool(((ya.json() or {}).get("transform") or {}).get("continuous"))
        except (ValueError, AttributeError):
            continuo = True
        if fallo is None and not continuo:
            fallo = "el anterior era de una sola pasada y quedó con los datos de ese momento"
        # Si agrupa por otra entidad (cambió cuál es), se rehace: si no, seguía
        # el de antes (visto: regalos de experiencias, armado por dispositivo).
        if fallo is None:
            try:
                grupos = (((ya.json() or {}).get("transform") or {}).get("groups") or [{}])
                antes = ((grupos[0] or {}).get("terms") or {}).get("source_field")
            except (ValueError, AttributeError, IndexError):
                antes = None
            if antes and antes != perfil.get("campo"):
                fallo = f"agrupaba por {antes}"
        if not force and fallo is None:
            return {"ok": True, "reason": "ya estaba"}
        _borrar_transform(ruta, user, password)
        _os_req("DELETE", f"{base}/{perfiles.indice_destino(slug)}", user, password, timeout=20)
    rc = _os_req("PUT", ruta, user, password, json_body=perfiles.build_transform(slug, index_pattern, perfil), timeout=30)
    if not _resp_ok(rc):
        return {"ok": False, "reason": _resp_motivo(rc)}
    rs = _os_req("POST", f"{ruta}/_start", user, password, timeout=20)
    if not _resp_ok(rs):
        return {"ok": False, "reason": f"creado pero no arrancó: {_resp_motivo(rs)}"}
    rehecho = f" (se rehízo: {fallo})" if fallo is not None else ""
    return {"ok": True, "reason": f"{tid} → {perfiles.indice_destino(slug)}, una fila por "
                                  f"{perfil.get('etiqueta') or perfil['campo']}{rehecho}"}


# ── El paso del tiempo: ciclo de vida (ISM) y rollup ─────────────────────────
# ── Adónde avisan las alertas ───────────────────────────────────────────────
def _canal_listo(terraform_dir: Path) -> str:
    """El id del canal de Notifications si quedó andando, o ""."""
    import capabilities as caps

    canal = (_read_estados(terraform_dir).get("_cluster") or {}).get("canal") or {}
    return caps.CANAL_DE_ALERTAS if canal.get("ok") else ""


def _provisionar_canal(cluster: dict, user: str, password: str, https_enabled: bool,
                       terraform_dir: Path, run: dict) -> None:
    """El canal de Notifications, si hay uno configurado en ⚙: las rutas del
    cluster hacia el host del webhook (sin ellas el CSS no sale, como con
    MaaS), el canal, y un mensaje de prueba que dice si de verdad llega."""
    import socket
    from urllib.parse import urlparse

    import capabilities as caps
    import maas_integrator as _mi

    c = _mi.get_canal_de_alertas()
    if not c:
        return
    base = _os_base(cluster, https_enabled)
    host = urlparse(c["url"]).hostname or ""
    try:
        ak, sk = _cluster_hwc_creds(terraform_dir)
        ips = sorted({socket.gethostbyname(host)}) if host else []
        if ips and cluster.get("id"):
            print(f"[css-routes] (canal) {_add_css_cluster_routes(cluster['id'], ak, sk, get_huawei_project_id(), ips)}")
    except Exception as exc:  # noqa: BLE001 — la prueba dice si llega igual
        print(f"[css-routes] (canal) {host}: {exc!r}")
    cuerpo = caps.build_canal_de_alertas(c["tipo"], c["url"])
    ruta = f"{base}/_plugins/_notifications/configs/{caps.CANAL_DE_ALERTAS}"
    if _resp_ok(_os_req("GET", ruta, user, password, timeout=20)):
        r = _os_req("PUT", ruta, user, password, json_body={"config": cuerpo["config"]}, timeout=30)
    else:
        r = _os_req("POST", f"{base}/_plugins/_notifications/configs", user, password, json_body=cuerpo, timeout=30)
    nombre = caps.nombre_del_tipo_de_canal(c["tipo"])
    if not _resp_ok(r):
        res = {"ok": False, "reason": f"no se pudo crear el canal: {_resp_motivo(r)}"}
    else:
        res = _probar_canal(base, user, password, nombre)
    runs.step(run, "Canal de alertas", res["ok"], res["reason"][:300])
    e = plugins_vista.estado_simple(res)
    _guardar_estados(terraform_dir, "_cluster", {"canal": e and {**e, "tipo": c["tipo"], "host": host}})


def _probar_canal(base: str, user: str, password: str, nombre: str) -> dict:
    """El mensaje de prueba de Notifications: si llega, el canal anda."""
    import capabilities as caps

    ruta = f"{base}/_plugins/_notifications/feature/test/{caps.CANAL_DE_ALERTAS}"
    r = _os_req("POST", ruta, user, password, timeout=60)
    if r is not None and r.status_code == 405:      # versiones que lo exponen por GET
        r = _os_req("GET", ruta, user, password, timeout=60)
    try:
        estados = ((r.json() or {}).get("status_list") or []) if _resp_ok(r) else []
    except ValueError:
        estados = []
    entrega = ((estados[0] if estados else {}) or {}).get("delivery_status") or {}
    if _resp_ok(r) and str(entrega.get("status_code", "")) == "200":
        return {"ok": True, "reason": f"se mandó un mensaje de prueba por {nombre}"}
    motivo = entrega.get("status_text") or _resp_motivo(r)
    return {"ok": False, "reason": f"el canal se creó pero la prueba no llegó: {str(motivo)[:200]}"}


def _asegurar_aviso(base: str, user: str, password: str, slug: str, monitor_id: str, detector_id: str,
                    canal_id: str) -> bool:
    """Un monitor de antes (sin canal) pasa a avisar: se reescribe con la
    acción. True si ya avisaba o se pudo agregar."""
    import capabilities as caps

    r = _os_req("GET", f"{base}/_plugins/_alerting/monitors/{monitor_id}", user, password, timeout=20)
    try:
        cuerpo = r.json() or {} if _resp_ok(r) else {}
    except ValueError:
        cuerpo = {}
    acciones = [a for t in ((cuerpo.get("monitor") or {}).get("triggers") or [])
                for a in ((t.get("query_level_trigger") or t).get("actions") or [])]
    if any(a.get("destination_id") == canal_id for a in acciones):
        return True
    ru = _os_req("PUT", f"{base}/_plugins/_alerting/monitors/{monitor_id}"
                        f"?if_seq_no={cuerpo.get('_seq_no', 0)}&if_primary_term={cuerpo.get('_primary_term', 1)}",
                 user, password, json_body=caps.build_monitor_de_anomalias(slug, detector_id, canal_id=canal_id),
                 timeout=30)
    return _resp_ok(ru)


# El tenant en el que Reporting guarda (y lista) las definiciones: el Global,
# el mismo donde la plataforma deja los dashboards (`.kibana`). Dashboards lo
# pide con `securitytenant: ""` (el símbolo del Global en el plugin de
# seguridad) y Reporting guarda ese texto tal cual: creadas sin el header
# quedaban con tenant "null", y con "global" con "global"; en los dos casos la
# API las devolvía y Dashboards → Reporting no mostraba ninguna.
_TENANT_DE_REPORTING = {"securitytenant": ""}
# Donde quedaron las de antes (sin header, y con "global"): se borran.
_TENANTS_VIEJOS_DE_REPORTING = (None, {"securitytenant": "global"})


def _provisionar_reporte(base: str, user: str, password: str, slug: str, dashboard_id: str,
                         origen: str, force: bool) -> dict:
    """Una definición de Reporting sobre el dashboard del caso, a demanda: en
    Dashboards → Reporting, "Generar" da el PDF. Sin el plugin, se dice."""
    import plugins_vista as pv

    nombre = pv.nombre_del_reporte(slug)
    # Las que quedaron en otro tenant (antes de mandar el del Global) no se ven
    # en Dashboards: se borran, y se crea la del Global.
    for viejo in _TENANTS_VIEJOS_DE_REPORTING:
        rv = _os_req("GET", f"{base}/_plugins/_reports/definitions?maxItems=1000", user, password, timeout=20,
                     headers=viejo)
        try:
            otras = ((rv.json() or {}).get("reportDefinitionDetailsList") or []) if _resp_ok(rv) else []
        except ValueError:
            otras = []
        for d in otras:
            if (d.get("reportDefinition") or {}).get("name") == nombre:
                _os_req("DELETE", f"{base}/_plugins/_reports/definition/{d.get('id', '')}", user, password,
                        timeout=20, headers=viejo)
    r = _os_req("GET", f"{base}/_plugins/_reports/definitions?maxItems=1000", user, password, timeout=20,
                headers=_TENANT_DE_REPORTING)
    if r is not None and r.status_code in (400, 404) and "no handler" in (getattr(r, "text", "") or "").lower():
        return {"ok": False, "reason": "Reporting no está en este cluster"}
    try:
        previas = ((r.json() or {}).get("reportDefinitionDetailsList") or []) if _resp_ok(r) else []
    except ValueError:
        previas = []
    ya = next((d for d in previas if ((d.get("reportDefinition") or {}).get("name") == nombre)), None)
    if ya and not force:
        return {"ok": True, "reason": "ya estaba", "id": ya.get("id", "")}
    if ya:
        _os_req("DELETE", f"{base}/_plugins/_reports/definition/{ya.get('id', '')}", user, password, timeout=20,
                headers=_TENANT_DE_REPORTING)
    rc = _os_req("POST", f"{base}/_plugins/_reports/definition", user, password, timeout=30,
                 json_body=pv.definicion_de_reporte(slug, dashboard_id, origen), headers=_TENANT_DE_REPORTING)
    if not _resp_ok(rc):
        motivo = _resp_motivo(rc)
        return {"ok": False, "reason": "Reporting no está en este cluster" if "no handler" in motivo.lower()
                else f"no se pudo crear el reporte: {motivo}"}
    try:
        rid = str((rc.json() or {}).get("reportDefinitionId") or "")
    except ValueError:
        rid = ""
    return {"ok": True, "reason": f"reporte en PDF del dashboard, a demanda en Dashboards → Reporting", "id": rid}


def _provisionar_el_paso_del_tiempo(base: str, user: str, password: str, slug: str, index_pattern: str,
                                    entry: dict, force: bool, terraform_dir: Path, run: dict) -> None:
    """La política de ciclo de vida y el rollup de un caso (lo que no esté
    apagado en el paso 2), con su paso en Actividad y su estado guardado."""
    import ciclo_de_vida as cdv

    excluidos = _excluidos(entry)
    if "ciclo_de_vida" not in excluidos:
        dias = cdv.retencion(entry.get("retencion_dias") or (custom_cases.get_case(slug) or {}).get("retencion_dias"))
        try:
            res = _provisionar_ciclo_de_vida(base, user, password, slug, index_pattern, dias, force)
        except Exception as exc:  # noqa: BLE001 — no frena el paso
            res = {"ok": False, "reason": repr(exc)}
        runs.step(run, f"Ciclo de vida · {slug}", res["ok"], res["reason"][:300])
        e = plugins_vista.estado_simple(res)
        _guardar_estados(terraform_dir, slug, {"ciclo_de_vida": e and {**e, "retencion_dias": dias}})
    if "rollup" not in excluidos:
        fields = entry.get("fields") or (verticals.get_vertical(slug) or {}).get("fields") or []
        spec = _resolve_capability_spec(slug, terraform_dir=terraform_dir)
        dims, medidas = cdv.dimensiones_y_medidas(
            fields, spec, _discover_enums(base, user, password, index_pattern, cdv.candidatos_a_dimension(fields)))
        if not medidas:
            return
        # Con la cola libre: los 9 rollups arrancando juntos, encima de los
        # backtests y los análisis de anomalías, llenaron la cola (1004 de
        # 1000) y el de SIEM quedó "rejected execution".
        _esperar_cluster_libre(base, user, password)
        try:
            res = _provisionar_rollup(base, user, password, slug, index_pattern, dims, medidas, force)
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "reason": repr(exc)}
        runs.step(run, f"Rollup · {slug}", res["ok"], res["reason"][:300])
        e = plugins_vista.estado_simple(res)
        _guardar_estados(terraform_dir, slug, {"rollup": e and {**e, "dimensiones": dims, "medidas": medidas}})


def _provisionar_ciclo_de_vida(base: str, user: str, password: str, slug: str, index_pattern: str,
                               dias: int, force: bool) -> dict:
    """La política ISM: se crea (o, con `force`, se actualiza) y se aplica a los
    índices que ya existen; los nuevos la toman por su `ism_template`."""
    import ciclo_de_vida as cdv

    pid = cdv.nombre_de_politica(slug)
    ruta = f"{base}/_plugins/_ism/policies/{pid}"
    cuerpo = cdv.politica(slug, index_pattern, dias)
    ya = _os_req("GET", ruta, user, password, timeout=20)
    if _resp_ok(ya):
        if not force:
            return {"ok": True, "reason": "ya estaba"}
        try:
            previa = ya.json() or {}
        except ValueError:
            previa = {}
        rc = _os_req("PUT", f"{ruta}?if_seq_no={previa.get('_seq_no', 0)}&if_primary_term={previa.get('_primary_term', 1)}",
                     user, password, json_body=cuerpo, timeout=30)
        if not _resp_ok(rc):
            return {"ok": False, "reason": f"no se pudo actualizar la política: {_resp_motivo(rc)}"}
        _os_req("POST", f"{base}/_plugins/_ism/change_policy/{index_pattern}", user, password, timeout=30,
                json_body={"policy_id": pid})
        return {"ok": True, "reason": f"{pid} actualizada: retención de {dias} días"}
    rc = _os_req("PUT", ruta, user, password, json_body=cuerpo, timeout=30)
    if not _resp_ok(rc):
        return {"ok": False, "reason": f"no se pudo crear la política: {_resp_motivo(rc)}"}
    ra = _os_req("POST", f"{base}/_plugins/_ism/add/{index_pattern}", user, password, timeout=30,
                 json_body={"policy_id": pid})
    try:
        n = int((ra.json() or {}).get("updated_indices") or 0) if _resp_ok(ra) else 0
    except (ValueError, TypeError):
        n = 0
    return {"ok": True, "reason": f"{pid}: retención de {dias} días, aplicada a {n} índice{'s' if n != 1 else ''}"}


def _provisionar_rollup(base: str, user: str, password: str, slug: str, index_pattern: str,
                        dims: list[str], medidas: list[str], force: bool) -> dict:
    """El rollup por hora: se crea y arranca solo (`enabled`). Si ya estaba, se
    deja; con `force`, o si había fallado, se rehace con su índice."""
    import ciclo_de_vida as cdv

    rid = cdv.nombre_del_rollup(slug)
    ruta = f"{base}/_plugins/_rollup/jobs/{rid}"
    ya = _os_req("GET", ruta, user, password, timeout=20)
    rehecho = ""
    if _resp_ok(ya):
        fallo = _motivo_si_fallo_el_rollup(base, user, password, rid)
        if not force and fallo is None:
            return {"ok": True, "reason": "ya estaba"}
        rehecho = f" (se rehízo: había fallado, {fallo})" if fallo else ""
        _os_req("POST", f"{ruta}/_stop", user, password, timeout=20)
        _os_req("DELETE", ruta, user, password, timeout=20)
        _os_req("DELETE", f"{base}/{cdv.indice_del_rollup(slug)}", user, password, timeout=20)
    cuerpo = cdv.rollup(slug, index_pattern, dims, medidas, int(time.time() * 1000))
    rc = _os_req("PUT", ruta, user, password, json_body=cuerpo, timeout=30)
    if not _resp_ok(rc):
        return {"ok": False, "reason": f"no se pudo crear el rollup: {_resp_motivo(rc)}"}
    return {"ok": True, "reason": f"{rid} → {cdv.indice_del_rollup(slug)}: {', '.join(medidas)} por hora"
                                  + (f" y por {', '.join(dims)}" if dims else "") + rehecho}


_BORRADO_INTENTOS, _BORRADO_ESPERA_S = 10, 1.0


def _borrar_transform(ruta: str, user: str, password: str) -> None:
    """Para y borra un Transform, y espera a que ya no esté. Crear el nuevo
    enseguida daba 409 (version conflict): visto al rehacer la búsqueda de
    Streaming OTT, el borrado del anterior todavía no había terminado."""
    _os_req("POST", f"{ruta}/_stop", user, password, timeout=20)
    _os_req("DELETE", f"{ruta}?force=true", user, password, timeout=20)
    for i in range(_BORRADO_INTENTOS):
        r = _os_req("GET", ruta, user, password, timeout=20)
        if r is not None and r.status_code == 404:
            return
        if i < _BORRADO_INTENTOS - 1:
            time.sleep(_BORRADO_ESPERA_S)


def _motivo_si_fallo_el_rollup(base: str, user: str, password: str, rid: str) -> "str | None":
    """El motivo si el rollup quedó en `failed`, o None."""
    r = _os_req("GET", f"{base}/_plugins/_rollup/jobs/{rid}/_explain", user, password, timeout=20)
    try:
        meta = (((r.json() or {}).get(rid) or {}).get("metadata") or {}) if _resp_ok(r) else {}
    except (ValueError, AttributeError):
        meta = {}
    if str(meta.get("status") or "").lower() == "failed":
        return str(meta.get("failure_reason") or "sin motivo")[:200]
    return None


def _motivo_si_fallo(ruta: str, user: str, password: str) -> "str | None":
    """El motivo si el Transform quedó en `failed`, o None (corriendo, terminado
    o sin poder saberlo: ante la duda no se rehace)."""
    r = _os_req("GET", f"{ruta}/_explain", user, password, timeout=20)
    try:
        md = next(iter((r.json() or {}).values()), {}).get("transform_metadata") or {} if _resp_ok(r) else {}
    except (ValueError, AttributeError, TypeError):
        return None
    if md.get("status") != "failed":
        return None
    return str(md.get("failure_reason") or "sin motivo")[:150]


def _provisionar_analista(base: str, user: str, password: str, slug: str, index_pattern: str,
                          enmascarados: list[str], terraform_dir: Path) -> dict:
    """El analista de demo del caso: rol de solo lectura con `masked_fields` y
    un usuario interno. Idempotente (PUT); conserva la contraseña de antes."""
    import accesos

    rr = _os_req("PUT", f"{base}/_plugins/_security/api/roles/{accesos.nombre_del_rol(slug)}", user, password,
                 json_body=accesos.rol_analista(index_pattern, enmascarados), timeout=20)
    if not _resp_ok(rr):
        return {"ok": False, "reason": f"rol: {_resp_motivo(rr)}"}
    registro = _read_analistas(terraform_dir)
    clave = (registro.get(slug) or {}).get("password") or accesos.contrasena()
    usuario = accesos.nombre_del_usuario(slug)
    ru = _os_req("PUT", f"{base}/_plugins/_security/api/internalusers/{usuario}", user, password,
                 json_body=accesos.usuario_analista(slug, clave), timeout=20)
    if not _resp_ok(ru):
        return {"ok": False, "reason": f"usuario: {_resp_motivo(ru)}"}
    registro[slug] = {"usuario": usuario, "password": clave, "enmascarados": list(enmascarados)}
    _write_analistas(terraform_dir, registro)
    return {"ok": True, "reason": f"{usuario}: ve {index_pattern} con {', '.join(enmascarados)} enmascarado"}


def _read_security(terraform_dir: Path) -> dict:
    try:
        data = json.loads((terraform_dir / _SECURITY_REGISTRY_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _write_security(terraform_dir: Path, registro: dict) -> None:
    try:
        (terraform_dir / _SECURITY_REGISTRY_NAME).write_text(
            json.dumps(registro, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"[security-analytics] no se pudo persistir: {exc!r}")


def _resp_motivo(r) -> str:
    if r is None:
        return "sin respuesta del cluster"
    return f"status {r.status_code}: {(getattr(r, 'text', '') or '')[:200]}"


def _resp_ok(r) -> bool:
    return r is not None and r.status_code in (200, 201)


def _resp_id(r) -> str:
    try:
        return str((r.json() or {}).get("_id", ""))
    except (ValueError, AttributeError):
        return ""


def _sa_buscar(base: str, user: str, password: str, ruta: str) -> list[dict]:
    """Los hits de un `_search` del plugin (log types, reglas, detectores)."""
    r = _os_req("POST", f"{base}{_SA_BASE}/{ruta}", user, password,
                json_body={"size": 500, "query": {"match_all": {}}}, timeout=20)
    if not _resp_ok(r):
        return []
    try:
        return ((r.json() or {}).get("hits") or {}).get("hits") or []
    except (ValueError, AttributeError):
        return []


def _sa_post_texto(url: str, user: str, password: str, texto: str):
    """Las reglas van como YAML crudo, no JSON: en UTF-8 explícito (los títulos
    tienen acentos)."""
    import requests as _requests
    try:
        return _requests.post(url, auth=(user, password), data=texto.encode("utf-8"),
                              headers={"Content-Type": "application/json; charset=utf-8"},
                              timeout=30, verify=False)
    except Exception as exc:  # noqa: BLE001
        print(f"[security-analytics] POST {url} error: {exc!r}")
        return None


def _descripcion_log_type(specs: dict, slug: str, log_type: str) -> str:
    """Cómo se muestra un tipo de log ("FortiGate: IPS y threat intel (SIEM)")."""
    return next((lt.get("descripcion", "") for lt in (specs.get(slug) or {}).get("log_types", [])
                 if lt["nombre"] == log_type), "") or log_type


def _resumen_de_seguridad(terraform_dir: Path) -> dict:
    """Lo provisionado por caso, para /terraform/status (solo el registro, sin
    tocar el cluster). Cada detector con la descripción de su tipo de log."""
    specs = _specs_de_seguridad(terraform_dir)
    return {slug: {"detectores": [{"nombre": n, "log_type": d.get("log_type", ""),
                                   "descripcion": _descripcion_log_type(specs, slug, d.get("log_type", ""))}
                                  for n, d in (reg.get("detectores") or {}).items()],
                   "reglas": len(reg.get("reglas") or {}),
                   "correlaciones": len(reg.get("correlaciones") or {})}
            for slug, reg in _read_security(terraform_dir).items()
            if reg.get("detectores")}


def _fecha_ppl(ms) -> str:
    """Epoch ms → 'YYYY-MM-DD HH:mm:ss' (UTC): se lee y se puede pegar en un
    filtro PPL sobre @timestamp tal cual."""
    try:
        return datetime.fromtimestamp(float(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _anomalia(fuente: dict) -> dict:
    """Un resultado del detector para la vista: cuándo, qué tan anómalo y los
    valores de cada medida en ese intervalo."""
    return {
        "inicio": _fecha_ppl(fuente.get("data_start_time")),
        "fin": _fecha_ppl(fuente.get("data_end_time")),
        "grado": round(float(fuente.get("anomaly_grade") or 0), 2),
        "confianza": round(float(fuente.get("confidence") or 0), 2),
        "valores": [{"nombre": f.get("feature_name", ""), "valor": f.get("data")}
                    for f in fuente.get("feature_data") or []],
    }


def _pronostico_de(base: str, user: str, password: str, forecaster_id: str) -> dict:
    """Lo que calculó un forecaster, listo para dibujar (ver `pronosticos`)."""
    import pronosticos as pr

    r = _os_req("GET", f"{base}/_plugins/_forecast/forecasters/{forecaster_id}?task=true", user, password, timeout=20)
    if not _resp_ok(r):
        return {"id": forecaster_id, "error": _resp_motivo(r)}
    cuerpo = r.json() or {}
    fc = cuerpo.get("forecaster") or {}
    medida = ((fc.get("feature_attributes") or [{}])[0]).get("feature_name", "")
    run_once = cuerpo.get("run_once_task") or {}
    tarea = run_once.get("task_id", "")
    fuera = {"id": forecaster_id, "nombre": fc.get("name", ""), "medida": medida,
             "intervalo_min": pr.intervalo_ms(fc) // 60_000, "horizonte": fc.get("horizon"), "error": ""}
    if not tarea:
        return {**fuera, "error": "no se lanzó el backtest (el cluster lo rechazó): «Volver a provisionar "
                                  "plugins» lo relanza"}
    limites = _index_time_bounds(base, user, password, (fc.get("indices") or [""])[0])
    if not limites:
        return {**fuera, "error": "no se pudo leer el rango de fechas del índice"}
    filtro = [{"term": {"forecaster_id": forecaster_id}}, {"term": {"task_id": tarea}}]

    def buscar(extra: list, orden: str, n: int) -> list[dict]:
        rr = _os_req("POST", f"{base}/opensearch-forecast-results*/_search", user, password, timeout=20,
                     json_body={"size": n, "query": {"bool": {"filter": filtro + extra}},
                                "sort": [{"data_end_time": {"order": orden}}]})
        try:
            return [h.get("_source") or {} for h in ((rr.json() or {}).get("hits") or {}).get("hits", [])] \
                if _resp_ok(rr) else []
        except ValueError:
            return []

    # El valor real de cada paso es el resultado SIN horizon_index (feature_data no
    # está indexado: un exists sobre él no encuentra nada).
    real = [{"bool": {"must_not": [{"exists": {"field": "horizon_index"}}]}}]
    paso, n = pr.intervalo_ms(fc), int(fc.get("horizon") or 0)
    fin = int(limites[1])
    recientes = buscar(real + [{"range": {"data_end_time": {"gte": fin - paso * pr.PASOS_DE_BUSQUEDA, "lte": fin}}}],
                       "asc", pr.PASOS_DE_BUSQUEDA + n + 5)
    ancla = pr.elegir_ancla(recientes, n)
    if ancla is None:
        # Un backtest parcial puede tener sus pasos lejos del fin de los datos:
        # se busca un tramo comparable entre los últimos que sí escribió.
        anteriores = buscar(real + [{"range": {"data_end_time": {"lte": fin}}}], "desc", pr.PASOS_DE_RESPALDO)
        recientes = list(reversed(anteriores))
        ancla = pr.elegir_ancla(recientes, n)
    if ancla is None:
        return {**fuera, "error": pr.motivo_sin_grafico(str(run_once.get("state") or ""),
                                                         _pasos_del_backtest(base, user, password, tarea),
                                                         int(fc.get("history") or 0))}
    reales = [r for r in recientes
              if ancla - paso * pr.PASOS_DE_CONTEXTO <= int(r.get("data_end_time") or 0) <= ancla + paso * n]
    horizonte = buscar([{"term": {"data_end_time": ancla}}, {"exists": {"field": "horizon_index"}}], "asc", 50)
    grafico = pr.serie(reales, horizonte, ancla, paso)
    # El número de la tarjeta: el error de muchos pronósticos, no el del que se dibuja.
    ultimos = buscar([{"exists": {"field": "horizon_index"}}], "desc", pr.ANCLAS_DEL_ERROR * max(1, n))
    ponderado = pr.error_ponderado(recientes, ultimos, paso)
    if ponderado is not None:
        grafico["error_pct"] = ponderado
    return {**fuera, **grafico}


# ── La búsqueda híbrida (ver busqueda.py) ───────────────────────────────────
# Los vectores los pide el cluster a NVIDIA NIM por un conector de ml-commons
# (como el asistente a MaaS): el CSS no deja desplegar modelos locales.
_EMBEDDINGS_ESPERA_S = 5.0
_EMBEDDINGS_INTENTOS = 72


def _esperar_tarea(base: str, user: str, password: str, task_id: str) -> "tuple[str, str]":
    """(model_id, "") cuando la tarea de ml-commons termina; ("", motivo) si falla."""
    for i in range(_EMBEDDINGS_INTENTOS):
        r = _os_req("GET", f"{base}/_plugins/_ml/tasks/{task_id}", user, password, timeout=15)
        try:
            cuerpo = r.json() or {} if _resp_ok(r) else {}
        except ValueError:
            cuerpo = {}
        estado = cuerpo.get("state")
        if estado == "COMPLETED":
            return str(cuerpo.get("model_id") or ""), ""
        if estado in ("FAILED", "COMPLETED_WITH_ERROR"):
            return "", str(cuerpo.get("error") or estado)[:300]
        if i < _EMBEDDINGS_INTENTOS - 1:
            time.sleep(_EMBEDDINGS_ESPERA_S)
    return "", "no terminó a tiempo"


def _estado_del_modelo(base: str, user: str, password: str, model_id: str) -> "str | None":
    """El `model_state`; "" si no existe (404) y None si no se pudo leer (el
    cluster no contestó): no es lo mismo, y con None no se registra otra copia."""
    r = _os_req("GET", f"{base}/_plugins/_ml/models/{model_id}", user, password, timeout=20)
    if r is not None and r.status_code == 404:
        return ""
    try:
        return str((r.json() or {}).get("model_state") or "") if _resp_ok(r) else None
    except ValueError:
        return None


def _modelos_por_nombre(base: str, user: str, password: str, nombre: str) -> list[str]:
    """Los modelos con ese nombre (sin los pedazos de uno local, si quedara)."""
    r = _os_req("POST", f"{base}/_plugins/_ml/models/_search", user, password, timeout=20, json_body={
        "size": 20, "_source": False,
        "query": {"bool": {"must": [{"term": {"name.keyword": nombre}}],
                           "must_not": [{"exists": {"field": "chunk_number"}}]}}})
    try:
        return [h["_id"] for h in ((r.json() or {}).get("hits") or {}).get("hits") or []] if _resp_ok(r) else []
    except (ValueError, KeyError, TypeError):
        return []


_EN_CURSO_DEL_MODELO = ("REGISTERING", "DEPLOYING")
_preparando_el_modelo = _threading.Lock()
MODELO_OCUPADO = "el modelo ya se está preparando (otro pedido): en unos minutos queda"
# La provisión espera a otro pedido que lo esté preparando (va al final: no
# demora al resto).
_ESPERA_DEL_MODELO_S = 1800
SIN_CLAVE_DE_NVIDIA = ("falta la API key de NVIDIA en ⚙ Configuración: la búsqueda por significado "
                       "le pide los vectores a NVIDIA")


def _huella(clave: str) -> str:
    """Para saber si cambió la clave sin guardarla."""
    import hashlib

    return hashlib.sha256((clave or "").encode("utf-8")).hexdigest()[:12] if clave else ""


def _asegurar_modelo_de_embeddings(base: str, user: str, password: str, terraform_dir: Path,
                                   espera_s: float = 0) -> "tuple[dict, str]":
    """({"passage": id, "query": id}, "") con los modelos de NVIDIA desplegados;
    ({}, motivo) si no. Uno a la vez: dos pedidos creaban dos copias. Con
    `espera_s`, si otro pedido los está preparando, lo espera; sin, devuelve
    MODELO_OCUPADO."""
    tomado = (_preparando_el_modelo.acquire(timeout=espera_s) if espera_s > 0
              else _preparando_el_modelo.acquire(blocking=False))
    if not tomado:
        return {}, MODELO_OCUPADO
    try:
        previo = (_read_estados(terraform_dir).get("_cluster") or {}).get("embeddings") or {}
        _guardar_estados(terraform_dir, "_cluster", {"embeddings": {**previo, "en_curso": int(time.time())}})
        return _preparar_los_modelos(base, user, password, previo.get("clave", ""))
    finally:
        _preparando_el_modelo.release()


def _desplegar(base: str, user: str, password: str, model_id: str) -> bool:
    rd = _os_req("POST", f"{base}/_plugins/_ml/models/{model_id}/_deploy", user, password, timeout=60)
    try:
        tarea = str((rd.json() or {}).get("task_id") or "") if _resp_ok(rd) else ""
    except ValueError:
        tarea = ""
    if tarea:
        _esperar_tarea(base, user, password, tarea)
    # Hasta que quede: si ya había un despliegue en curso, la tarea de este
    # pedido falla al instante ("Duplicate deploy model task") y el otro termina después.
    return _ml_wait_deployed(base, user, password, model_id)[0]


def _desplegado_tras_registrar(base: str, user: str, password: str, model_id: str) -> bool:
    """Un modelo recién registrado con `?deploy=true` queda desplegado. Ese
    despliegue es otra tarea, que puede seguir corriendo cuando termina la del
    registro: primero se espera a que termine y solo si no queda se pide otro.
    Pedirlo antes fallaba como duplicado y el modelo se daba por fallido un
    segundo antes de quedar (visto en la ECS con los modelos de NVIDIA y con
    el juez de Search Relevance)."""
    return _ml_wait_deployed(base, user, password, model_id)[0] or _desplegar(base, user, password, model_id)


def _borrar_modelo_remoto(base: str, user: str, password: str, model_id: str) -> None:
    """El modelo y su conector (llevan la clave vieja)."""
    r = _os_req("GET", f"{base}/_plugins/_ml/models/{model_id}", user, password, timeout=20)
    try:
        conector = str((r.json() or {}).get("connector_id") or "") if _resp_ok(r) else ""
    except ValueError:
        conector = ""
    _os_req("POST", f"{base}/_plugins/_ml/models/{model_id}/_undeploy", user, password, timeout=30)
    _os_req("DELETE", f"{base}/_plugins/_ml/models/{model_id}", user, password, timeout=30)
    if conector:
        _os_req("DELETE", f"{base}/_plugins/_ml/connectors/{conector}", user, password, timeout=30)


def _modelo_de_nvidia(base: str, user: str, password: str, model_id: str) -> str:
    """A qué modelo de NVIDIA le pide los vectores un modelo remoto del cluster
    ('' si no se puede leer). NVIDIA da de baja modelos (nemotron-3-embed-1b, el
    2026-11-23): uno registrado antes le seguiría pidiendo al que ya no está."""
    r = _os_req("GET", f"{base}/_plugins/_ml/models/{model_id}", user, password, timeout=20)
    try:
        conector = str((r.json() or {}).get("connector_id") or "") if _resp_ok(r) else ""
    except (ValueError, AttributeError):
        conector = ""
    if not conector:
        return ""
    rc = _os_req("GET", f"{base}/_plugins/_ml/connectors/{conector}", user, password, timeout=20)
    try:
        return str(((rc.json() or {}).get("parameters") or {}).get("model") or "") if _resp_ok(rc) else ""
    except (ValueError, AttributeError):
        return ""


def _preparar_los_modelos(base: str, user: str, password: str, huella_previa: str) -> "tuple[dict, str]":
    """Reusa los que ya están (por nombre); si no, crea el conector y el modelo
    remoto de cada uno. Con otra clave o si piden otro modelo de NVIDIA, los
    rehace (el conector lleva la clave y el modelo). Al final, un vector de
    prueba: dice si el cluster llega a NVIDIA."""
    import maas_integrator as _mi

    clave = _mi.get_nvidia_api_key()
    if not clave:
        return {}, SIN_CLAVE_DE_NVIDIA
    otra_clave = bool(huella_previa) and huella_previa != _huella(clave)
    ids: dict = {}
    for tipo, nombre in busqueda.NOMBRES_DE_MODELO.items():
        existentes = _modelos_por_nombre(base, user, password, nombre)
        # Uno que no se puede leer no se toca: se reusa como siempre.
        otro_modelo = any(_modelo_de_nvidia(base, user, password, mid) not in ("", busqueda.PROVEEDOR["modelo"])
                          for mid in existentes)
        if otra_clave or otro_modelo:
            for mid in existentes:
                _borrar_modelo_remoto(base, user, password, mid)
            existentes = []
        for mid in existentes:
            estado = _estado_del_modelo(base, user, password, mid)
            if estado is None:
                return {}, "no se pudo leer el estado del modelo (¿cluster cargado?): no se crea otra copia"
            # Registrado sin desplegar (un reinicio del nodo): se despliega.
            if estado == "DEPLOYED" or _desplegar(base, user, password, mid):
                ids[tipo] = mid
                break
        if tipo in ids:
            continue
        cid = _ml_create(base, user, password, "/_plugins/_ml/connectors/_create",
                         busqueda.conector(tipo, clave), "connector_id")
        if not cid:
            return {}, "no se pudo crear el conector a NVIDIA"
        r = _os_req("POST", f"{base}/_plugins/_ml/models/_register?deploy=true", user, password, timeout=60,
                    json_body=busqueda.registro_del_modelo(tipo, cid))
        try:
            cuerpo = (r.json() or {}) if _resp_ok(r) else {}
        except ValueError:
            cuerpo = {}
        mid, motivo = (_esperar_tarea(base, user, password, str(cuerpo["task_id"])) if cuerpo.get("task_id")
                       else (str(cuerpo.get("model_id") or ""), _resp_motivo(r)))
        mid = mid or str(cuerpo.get("model_id") or "")
        if not mid:
            return {}, f"no se pudo registrar el modelo de NVIDIA: {motivo}"
        if not _desplegado_tras_registrar(base, user, password, mid):
            return {}, "el modelo de NVIDIA no quedó desplegado"
        ids[tipo] = mid
    rp = _os_req("POST", f"{base}/_plugins/_ml/models/{ids['passage']}/_predict", user, password, timeout=60,
                 json_body={"parameters": {"input": ["prueba"]}})
    try:
        n = len(rp.json()["inference_results"][0]["output"][0]["data"])
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        n = 0
    if not n:
        return {}, (f"el cluster no obtuvo un vector de NVIDIA: {_resp_motivo(rp)[:200]} "
                    "(¿la ruta del CSS a NVIDIA o la API key?)")
    return ids, ""


def _salida_a_nvidia(cluster: dict, base: str, user: str, password: str, terraform_dir: Path) -> None:
    """Que el cluster llegue a NVIDIA: rutas del CSS a sus dos IPs fijas (solo
    esas) y el host entre los destinos de los conectores. Best-effort, como MaaS."""
    import capabilities as _caps

    try:
        ak, sk = _cluster_hwc_creds(terraform_dir)
        cid, pid = cluster.get("id", ""), get_huawei_project_id()
        if cid and ak and sk and pid:
            print(f"[css-routes] (nvidia) {_add_css_cluster_routes(cid, ak, sk, pid, ips=list(busqueda.PROVEEDOR['ips']))}")
    except Exception as exc:  # noqa: BLE001
        print(f"[css-routes] (nvidia) fallo: {exc!r}")
    _os_req("PUT", f"{base}/_cluster/settings", user, password, timeout=30, json_body={"persistent": {
        "plugins.ml_commons.trusted_connector_endpoints_regex": _caps.destinos_permitidos(),
        "plugins.ml_commons.only_run_on_ml_node": False}})


def _campos_del_caso(slug: str, entry: dict) -> list[dict]:
    """Los campos de un caso: los del registro (un dataset nuevo) o los de su vertical."""
    fields = (entry or {}).get("fields") or (verticals.get_vertical(slug) or {}).get("fields") or []
    return [f for f in fields if isinstance(f, dict)]


def _provisionar_busqueda(base: str, user: str, password: str, slug: str, index_pattern: str,
                          fields: list[dict], model_id: str, force: bool) -> dict:
    """La búsqueda híbrida de un caso: sus textos distintos, vectorizados, en
    `busqueda-<caso>`. Mide todos los candidatos y, de los que tienen frases, se
    queda con el de más textos distintos (a igual cantidad, el primero): una
    categoría (pocos valores), demasiados textos o códigos cortos no aplican (y
    se dice por qué). Quedarse con el primero que calificaba elegía, en la
    prepaga, la observación del auditor (13 textos) antes que el diagnóstico (375).

    Sin texto libre que sirva, los códigos de lo que pasó escritos con palabras
    (`deletePort`, `verify_funds`): billetera y CTS se quedaban sin búsqueda."""
    libres, codigos = busqueda.campos_de_texto_libre(fields), busqueda.campos_de_codigo(fields)
    candidatos = libres + codigos
    if not candidatos:
        return {"ok": False, "no_aplica": True,
                "reason": "no hay un campo de texto libre ni un código de acción, operación o paso"}
    descartes = []
    elegido = None
    for nivel, sirve, que in ((libres, busqueda.son_frases, "no frases"),
                              (codigos, busqueda.son_codigos_con_palabras, "sin palabras")):
        for campo in nivel:
            tipo = busqueda.tipo_del_campo(fields, campo)
            agrupable = busqueda.campo_agrupable(campo, tipo)
            rc = _os_req("POST", f"{base}/{index_pattern}/_search", user, password, timeout=60, json_body={
                "size": 0, "aggs": {"n": {"cardinality": {"field": agrupable}},
                                    "muestra": {"terms": {"field": agrupable, "size": 50}}}})
            try:
                aggs = ((rc.json() or {}).get("aggregations") or {}) if _resp_ok(rc) else {}
                n = int(aggs.get("n", {}).get("value")) if aggs else None
            except (ValueError, TypeError):
                n = None
            if n is None:
                return {"ok": False, "campo": campo, "reason": f"no se pudieron contar los textos de {campo}: {_resp_motivo(rc)}"}
            muestra = [b.get("key") for b in (aggs.get("muestra") or {}).get("buckets") or []]
            if n < busqueda.MIN_TEXTOS:
                descartes.append(f"{campo} tiene {n} valores distintos: es una categoría, no texto libre")
            elif n > busqueda.MAX_TEXTOS:
                descartes.append(f"{campo} tiene {n} textos distintos: vectorizarlos tardaría demasiado")
            elif not sirve(muestra):
                descartes.append(f"{campo} son códigos cortos ({', '.join(map(str, muestra[:3]))}…), {que}")
            elif elegido is None or n > elegido[3]:
                elegido = (campo, tipo, agrupable, n)
        if elegido:
            break   # un texto libre que sirve gana siempre a un código, aunque tenga menos valores
    if not elegido:
        # Si antes aplicaba (otro campo, otros datos), lo que quedó armado se
        # va: el Transform seguía corriendo cada hora para nada.
        ruta = f"{base}/_plugins/_transform/{busqueda.nombre_del_transform(slug)}"
        if _resp_ok(_os_req("GET", ruta, user, password, timeout=20)):
            _borrar_transform(ruta, user, password)
            _os_req("DELETE", f"{base}/{busqueda.indice(slug)}", user, password, timeout=30)
        return {"ok": False, "no_aplica": True, "campo": candidatos[0], "reason": "; ".join(descartes)}
    campo, tipo, agrupable, n = elegido
    _os_req("PUT", f"{base}/_ingest/pipeline/{busqueda.PIPELINE_DE_INGESTA}", user, password, timeout=30,
            json_body=busqueda.pipeline_de_ingesta(model_id))
    _os_req("PUT", f"{base}/_search/pipeline/{busqueda.PIPELINE_DE_BUSQUEDA}", user, password, timeout=30,
            json_body=busqueda.pipeline_de_busqueda())
    tid, idx = busqueda.nombre_del_transform(slug), busqueda.indice(slug)
    ruta = f"{base}/_plugins/_transform/{tid}"
    ya = _os_req("GET", ruta, user, password, timeout=20)
    if _resp_ok(ya):
        # Si agrupa otro campo (cambió cuál es el texto libre), se rehace: si
        # no, el estado diría el campo nuevo y el índice seguiría con el viejo.
        try:
            mismo_campo = busqueda.campo_del_transform(ya.json()) == agrupable
        except ValueError:
            mismo_campo = False
        if not force and mismo_campo and _motivo_si_fallo(ruta, user, password) is None:
            return {"ok": True, "reason": "ya estaba", "campo": campo, "textos": n}
        _borrar_transform(ruta, user, password)
    _os_req("DELETE", f"{base}/{idx}", user, password, timeout=30)
    ri = _os_req("PUT", f"{base}/{idx}", user, password, json_body=busqueda.mapping_del_indice(), timeout=30)
    if not _resp_ok(ri):
        return {"ok": False, "campo": campo, "reason": f"no se pudo crear {idx}: {_resp_motivo(ri)}"}
    rt = _os_req("PUT", ruta, user, password, json_body=busqueda.transform(slug, index_pattern, campo, tipo), timeout=30)
    if not _resp_ok(rt):
        return {"ok": False, "campo": campo, "reason": f"no se pudo crear el Transform: {_resp_motivo(rt)}"}
    rs = _os_req("POST", f"{ruta}/_start", user, password, timeout=20)
    if not _resp_ok(rs):
        return {"ok": False, "campo": campo, "reason": f"el Transform no arrancó: {_resp_motivo(rs)}"}
    return {"ok": True, "campo": campo, "textos": n,
            "reason": f"{campo}: {n} textos distintos en {idx}, por palabras y por significado"}


def _provisionar_la_busqueda(cluster: dict, user: str, password: str, https_enabled: bool, terraform_dir: Path,
                             slugs: list[str], pipe_reg: dict, force: bool, run: dict) -> None:
    """El modelo (una vez, desde OBS) y la búsqueda de cada caso con texto
    libre. Va al final de "Provisionar plugins": subir el modelo la primera vez
    tarda, y no tiene que demorar al resto."""
    base = _os_base(cluster, https_enabled)
    casos = {}
    for slug in slugs:
        entry = pipe_reg.get(slug) or {}
        fields = _campos_del_caso(slug, entry)
        if "busqueda" not in _excluidos(entry) and busqueda.campo_de_texto_libre(fields):
            casos[slug] = fields
    if not casos:
        return
    import maas_integrator as _mi

    _salida_a_nvidia(cluster, base, user, password, terraform_dir)
    ids, motivo = _asegurar_modelo_de_embeddings(base, user, password, terraform_dir, _ESPERA_DEL_MODELO_S)
    model_id = ids.get("passage", "")
    if motivo == MODELO_OCUPADO:
        # Lo sigue preparando otro pedido: ni el modelo ni la búsqueda fallaron.
        runs.step(run, "Búsqueda híbrida", False,
                  "el modelo de embeddings se sigue preparando: cuando quede, aplicá la búsqueda híbrida")
        return
    runs.step(run, "Modelo de embeddings", bool(model_id),
              (motivo or f"{busqueda.PROVEEDOR['modelo']}, de {busqueda.PROVEEDOR['nombre']}")[:300])
    guardados = _read_estados(terraform_dir)
    # Si falló (el cluster cargado, un timeout), los ids que andaban se
    # conservan: los modelos y los índices siguen ahí, y la búsqueda sigue andando.
    conocido = (guardados.get("_cluster") or {}).get("embeddings") or {}
    _guardar_estados(terraform_dir, "_cluster", {"embeddings": {
        "ok": bool(model_id), "motivo": motivo, "model_id": model_id or conocido.get("model_id", ""),
        "model_id_consulta": ids.get("query") or conocido.get("model_id_consulta", ""),
        "clave": _huella(_mi.get_nvidia_api_key()) if model_id else conocido.get("clave", ""),
        "dimensiones": busqueda.DIMENSION if model_id else 0}})
    juez = None   # el juez de la evaluación: uno para todos los casos, recién cuando hace falta
    # Primero el índice de búsqueda de todos los casos y después las
    # evaluaciones. Cada evaluación espera a que su índice tenga textos
    # vectorizados (el Transform los carga al minuto y NVIDIA los vectoriza de
    # a poco): caso por caso, esas esperas se sumaban (unos 14 de 26 minutos
    # con 11 casos); así corren a la vez.
    armados: dict[str, dict] = {}
    for slug, fields in casos.items():
        indice = (pipe_reg.get(slug) or {}).get("index") or f"{slug}-%{{+YYYY.MM}}"
        if not model_id and ((guardados.get(slug) or {}).get("busqueda") or {}).get("ok"):
            runs.step(run, f"Búsqueda híbrida · {slug}", True, f"sigue la de antes (el modelo: {motivo})"[:300])
            continue
        if model_id:
            _esperar_cluster_libre(base, user, password)
            # Los vectores de otro modelo no se comparan con los del nuevo: se rehace.
            antes = (guardados.get(slug) or {}).get("busqueda") or {}
            otro_modelo = bool(antes) and not antes.get("no_aplica") \
                and antes.get("modelo", busqueda.MODELO_SIN_REGISTRO) != busqueda.PROVEEDOR["modelo"]
            try:
                res = _provisionar_busqueda(base, user, password, slug, index_pattern_from_name(indice),
                                            fields, model_id, force or otro_modelo)
            except Exception as exc:  # noqa: BLE001 — pieza de demo
                res = {"ok": False, "reason": repr(exc)}
        else:
            res = {"ok": False, "reason": f"sin el modelo de embeddings: {motivo}"}
        runs.step(run, f"Búsqueda híbrida · {slug}", bool(res["ok"] or res.get("no_aplica")), res["reason"][:300])
        armados[slug] = res
    for slug, res in armados.items():
        fields = casos[slug]
        # Para compararla en Dashboards (Search Relevance), sin pegar consultas,
        # y con números: la evaluación (query set, juicios del LLM, experimentos).
        # Con el mismo modelo y ya armada, no se rehace: cada vez son llamados al
        # LLM y a NVIDIA.
        label = _label_del_caso(slug, pipe_reg.get(slug) or {})
        anterior = (guardados.get(slug) or {}).get("busqueda") or {}
        modelo_de_consultas = ids.get("query") or model_id
        # Los juicios guardados van por el NOMBRE del modelo, no por su id: cada
        # entorno lo registra con otro id, y con el id no se reusaban nunca (en
        # un entorno nuevo, las 11 evaluaciones volvieron a llamar al LLM).
        evaluacion = None
        try:
            if res["ok"] and not force and (anterior.get("evaluacion") or {}).get("ok") \
                    and anterior["evaluacion"].get("modelo") == modelo_de_consultas \
                    and anterior.get("campo") == res.get("campo"):
                evaluacion = anterior["evaluacion"]
                runs.step(run, f"Search Relevance · {slug}", True, "ya estaba (configuraciones y evaluación)")
                # Hecha antes de que se guardaran: queda para los próximos deploys.
                _recordar_evaluacion(base, user, password, slug, label,
                                     res.get("campo") or busqueda.campo_de_texto_libre(fields), busqueda.PROVEEDOR["modelo"])
            elif res["ok"]:
                fallo = _configurar_search_relevance(base, user, password, slug, label, modelo_de_consultas)
                runs.step(run, f"Search Relevance · {slug}", not fallo,
                          fallo or f"«{label} · por palabras» y «{label} · híbrida», para Single Query Comparison")
                if not fallo:
                    def _juez():
                        # Uno para todos los casos, y solo si alguno no tiene juicios guardados.
                        nonlocal juez
                        if juez is None:
                            juez = _asegurar_juez(base, user, password)
                        return juez
                    evaluacion = {**_evaluar_busqueda(base, user, password, slug, label,
                                                      res.get("campo") or busqueda.campo_de_texto_libre(fields),
                                                      _juez, modelo=busqueda.PROVEEDOR["modelo"]),
                                  "modelo": modelo_de_consultas}
                    runs.step(run, f"Evaluación con LLM · {slug}", evaluacion["ok"], evaluacion["motivo"][:300])
            elif res.get("no_aplica"):
                _sacar_de_search_relevance(base, user, password, label)
                _sacar_la_evaluacion(base, user, password, label)
        except Exception as exc:  # noqa: BLE001 — la búsqueda igual anda
            runs.step(run, f"Search Relevance · {slug}", False, repr(exc)[:300])
        e = plugins_vista.estado_simple(res)
        nuevo = e and {**e, "campo": res.get("campo") or busqueda.campo_de_texto_libre(fields),
                       "textos": res.get("textos"), "no_aplica": bool(res.get("no_aplica")),
                       # Con qué modelo están los vectores (solo si se armó): si
                       # cambia, la próxima provisión lo rehace.
                       **({"modelo": busqueda.PROVEEDOR["modelo"]} if res.get("ok") and not res.get("no_aplica") else {})}
        if nuevo and evaluacion is not None:
            # Un "ya estaba" no pisa lo guardado, pero la evaluación puede ser nueva.
            nuevo = ({**{k: v for k, v in anterior.items() if k != "ya"}, "evaluacion": evaluacion}
                     if nuevo.get("ya") and anterior.get("ok") else {**nuevo, "evaluacion": evaluacion})
        _guardar_estados(terraform_dir, slug, {"busqueda": nuevo})


_RUTA_DE_CONFIGURACIONES = "_plugins/_search_relevance/search_configurations"


def _label_del_caso(slug: str, entry: dict) -> str:
    return (entry or {}).get("label") or (verticals.get_vertical(slug) or {}).get("label") or slug


_RUTA_DE_SR = "_plugins/_search_relevance"


def _listar_sr(base: str, user: str, password: str, que: str) -> list[dict]:
    """Los objetos de Search Relevance de ese tipo (`search_configurations`,
    `query_sets`, `judgments`, `experiments`), como `[{_id, ...}]`. El tamaño
    va en el body: por URL el plugin lo rechaza (y sin él trae una página)."""
    r = _os_req("GET", f"{base}/{_RUTA_DE_SR}/{que}", user, password, json_body={"size": 1000}, timeout=20)
    try:
        hits = ((r.json() or {}).get("hits") or {}).get("hits") or [] if _resp_ok(r) else []
    except ValueError:
        hits = []
    return [{**(h.get("_source") or {}), "_id": h["_id"]} for h in hits if h.get("_id")]


def _configuraciones_por_nombre(base: str, user: str, password: str, nombres: "set[str]") -> list[str]:
    """Los ids de las Search Configurations con esos nombres."""
    return [x["_id"] for x in _listar_sr(base, user, password, "search_configurations") if x.get("name") in nombres]


def _configurar_search_relevance(base: str, user: str, password: str, slug: str, label: str,
                                 model_id: str) -> str:
    """Deja en Search Relevance (Dashboards) las dos búsquedas del caso, para
    compararlas en Single Query Comparison: se rehacen (el modelo de consultas
    puede haber cambiado). "" si quedaron; si no, el motivo."""
    cuerpos = busqueda.configuraciones_de_busqueda(slug, label, model_id)
    for cid in _configuraciones_por_nombre(base, user, password, {c["name"] for c in cuerpos}):
        _os_req("DELETE", f"{base}/{_RUTA_DE_CONFIGURACIONES}/{cid}", user, password, timeout=20)
    for cuerpo in cuerpos:
        r = _os_req("PUT", f"{base}/{_RUTA_DE_CONFIGURACIONES}", user, password, json_body=cuerpo, timeout=30)
        if not _resp_ok(r):
            return f"no se pudo crear «{cuerpo['name']}» en Search Relevance: {_resp_motivo(r)}"[:300]
    return ""


def _sacar_de_search_relevance(base: str, user: str, password: str, label: str) -> None:
    for cid in _configuraciones_por_nombre(base, user, password, set(busqueda.nombres_de_configuracion(label).values())):
        _os_req("DELETE", f"{base}/{_RUTA_DE_CONFIGURACIONES}/{cid}", user, password, timeout=20)


def _busqueda_lista(terraform_dir: Path, slug: str) -> "tuple[str, dict]":
    """(model_id de las consultas, estado de la búsqueda del caso), o 409 si
    la búsqueda del caso no está armada."""
    estados = _read_estados(terraform_dir)
    embeddings = (estados.get("_cluster") or {}).get("embeddings") or {}
    model_id = embeddings.get("model_id_consulta") or embeddings.get("model_id") or ""
    caso = (estados.get(slug) or {}).get("busqueda") or {}
    if not (model_id and caso.get("ok")):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={
            "stage": "busqueda", "message": "La búsqueda de este caso no está armada: activala con «Completar» en Búsqueda híbrida."})
    return model_id, caso


# ── La evaluación con números (Search Relevance) ─────────────────────────────
_ESPERA_DE_LOS_JUICIOS_S = 300
_ESPERA_DEL_EXPERIMENTO_S = 180
_SONDEO_SR_S = 5.0


def _id_de(r: Any, clave: str) -> str:
    try:
        return str((r.json() or {}).get(clave) or "") if _resp_ok(r) else ""
    except ValueError:
        return ""


def _esperar_sr(base: str, user: str, password: str, ruta: str, tope_s: float) -> str:
    """El `status` de un judgment o un experimento cuando termina (COMPLETED,
    ERROR), o "" si en `tope_s` sigue corriendo."""
    fin = time.time() + tope_s
    while True:
        r = _os_req("GET", f"{base}/{_RUTA_DE_SR}/{ruta}", user, password, timeout=20)
        try:
            hits = ((r.json() or {}).get("hits") or {}).get("hits") or [] if _resp_ok(r) else []
        except ValueError:
            hits = []
        estado = str(((hits[0].get("_source") or {}) if hits else {}).get("status") or "")
        if estado in ("COMPLETED", "ERROR", "FAILED") or time.time() >= fin:
            return estado if estado in ("COMPLETED", "ERROR", "FAILED") else ""
        time.sleep(_SONDEO_SR_S)


def _el_juez_contesta(base: str, user: str, password: str, model_id: str) -> bool:
    r = _os_req("POST", f"{base}/_plugins/_ml/models/{model_id}/_predict", user, password, timeout=60,
                json_body={"parameters": {"messages": [{"role": "user", "content": "Respondé solo: ok"}]}})
    try:
        salida = (r.json() or {})["inference_results"][0]["output"][0]["dataAsMap"]
        return bool(salida["choices"][0]["message"]["content"])
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return False


def _asegurar_juez(base: str, user: str, password: str) -> "tuple[str, str]":
    """(model_id, "") del juez de los juicios de Search Relevance: un LLM de
    MaaS en ml-commons, con el formato que usa el plugin (`messages`). Se reusa
    por nombre si contesta; si no (p. ej. otra key de MaaS), se rehace."""
    import capabilities as _caps
    import maas_integrator as _mi

    clave = _mi.get_maas_api_key()
    if not clave:
        return "", "sin API key de MaaS"
    for mid in _modelos_por_nombre(base, user, password, busqueda.NOMBRE_DEL_JUEZ):
        if _el_juez_contesta(base, user, password, mid):
            return mid, ""
        _borrar_modelo_remoto(base, user, password, mid)
    cid = _ml_create(base, user, password, "/_plugins/_ml/connectors/_create",
                     _caps.build_judge_connector(clave), "connector_id")
    if not cid:
        return "", "no se pudo crear el conector del juez"
    r = _os_req("POST", f"{base}/_plugins/_ml/models/_register?deploy=true", user, password, timeout=60,
                json_body={"name": busqueda.NOMBRE_DEL_JUEZ, "function_name": "remote", "connector_id": cid,
                           "description": "LLM de MaaS que califica resultados para Search Relevance (plataforma)"})
    try:
        cuerpo = (r.json() or {}) if _resp_ok(r) else {}
    except ValueError:
        cuerpo = {}
    mid, motivo = (_esperar_tarea(base, user, password, str(cuerpo["task_id"])) if cuerpo.get("task_id")
                   else (str(cuerpo.get("model_id") or ""), _resp_motivo(r)))
    mid = mid or str(cuerpo.get("model_id") or "")
    if not mid:
        return "", f"no se pudo registrar el juez: {motivo}"[:300]
    if not _desplegado_tras_registrar(base, user, password, mid):
        return "", "el juez no quedó desplegado"
    if not _el_juez_contesta(base, user, password, mid):
        return "", "el juez no contesta (¿la API key de MaaS?)"
    return mid, ""


def _sacar_la_evaluacion(base: str, user: str, password: str, label: str) -> None:
    """La evaluación del caso (por nombre): los experimentos de su query set,
    los juicios y el query set."""
    nombres = busqueda.nombres_de_evaluacion(label)
    sets = [x["_id"] for x in _listar_sr(base, user, password, "query_sets") if x.get("name") == nombres["query_set"]]
    if sets:
        for x in _listar_sr(base, user, password, "experiments"):
            if x.get("querySetId") in sets:
                _os_req("DELETE", f"{base}/{_RUTA_DE_SR}/experiments/{x['_id']}", user, password, timeout=20)
    for x in _listar_sr(base, user, password, "judgments"):
        if x.get("name") == nombres["juicios"]:
            _os_req("DELETE", f"{base}/{_RUTA_DE_SR}/judgments/{x['_id']}", user, password, timeout=20)
    for qid in sets:
        _os_req("DELETE", f"{base}/{_RUTA_DE_SR}/query_sets/{qid}", user, password, timeout=20)


def _textos_del_caso(base: str, user: str, password: str, slug: str) -> list[str]:
    """Los textos más frecuentes del índice de búsqueda del caso."""
    r = _os_req("POST", f"{base}/{busqueda.indice(slug)}/_search", user, password,
                json_body=busqueda.muestra_para_sugerir(), timeout=30)
    try:
        return [x["texto"] for x in busqueda.resultados(r.json()) if x["texto"]] if _resp_ok(r) else []
    except ValueError:
        return []


# La evaluación necesita textos ya vectorizados, y el Transform recién creado
# los carga al minuto y NVIDIA los vectoriza de a poco: evaluaba segundos
# después de crearlo y fallaba en todos los casos ("el índice todavía no tiene
# textos", visto en la ECS). Se espera a unos cuantos, con un tope.
_TEXTOS_PARA_EVALUAR = 20
_ESPERA_DE_TEXTOS_S = 480.0
_SONDEO_DE_TEXTOS_S = 15.0


def _esperar_textos_vectorizados(base: str, user: str, password: str, slug: str) -> "int | None":
    """Espera a que `busqueda-<caso>` tenga `_TEXTOS_PARA_EVALUAR` textos con su
    vector (o los que haya si el Transform dejó de sumar). Devuelve cuántos
    hay; None si el cluster no lo dice (y no se espera)."""
    consulta = {"query": {"bool": {"must": [busqueda.CON_TEXTO, {"exists": {"field": "embedding"}}]}}}
    limite = time.monotonic() + _ESPERA_DE_TEXTOS_S
    anterior, quietos = -1, 0
    while True:
        r = _os_req("POST", f"{base}/{busqueda.indice(slug)}/_count", user, password, json_body=consulta, timeout=20)
        try:
            n = int((r.json() or {})["count"]) if _resp_ok(r) else None
        except (ValueError, KeyError, TypeError):
            n = None
        if n is None:
            return None
        # Ya alcanza, o hay textos y hace un minuto que no suben (eran pocos).
        quietos = quietos + 1 if n == anterior else 0
        if n >= _TEXTOS_PARA_EVALUAR or (n > 0 and quietos >= 4) or time.monotonic() >= limite:
            return n
        anterior = n
        time.sleep(_SONDEO_DE_TEXTOS_S)


def _evaluar_busqueda(base: str, user: str, password: str, slug: str, label: str, campo: str,
                      juez: Any, modelo: str = "") -> dict:
    """La evaluación del caso en Search Relevance: búsquedas realistas (las
    propone el LLM desde los textos), los juicios del juez sobre lo que traen
    las dos configuraciones y los experimentos ya corridos. Se rehace entera:
    las configuraciones se acaban de rehacer, con otros ids. `{ok, motivo, consultas}`.

    Si el caso ya se juzgó (en cualquier entorno, con el mismo campo y modelo),
    se importan esos juicios y no se llama al LLM: eran dos minutos por caso
    (ver `evaluaciones_guardadas`). `juez` puede ser una función: el juez se
    arma recién si hace falta."""
    import evaluaciones_guardadas

    _sacar_la_evaluacion(base, user, password, label)
    nombres = busqueda.nombres_de_configuracion(label)
    por_nombre = {x.get("name"): x["_id"] for x in _listar_sr(base, user, password, "search_configurations")}
    configs = [por_nombre.get(nombres["palabras"]), por_nombre.get(nombres["hibrida"])]
    if not all(configs):
        return {"ok": False, "motivo": "faltan las configuraciones de búsqueda del caso"}
    _esperar_textos_vectorizados(base, user, password, slug)
    textos = _textos_del_caso(base, user, password, slug)
    if not textos:
        return {"ok": False, "motivo": "el índice todavía no tiene textos"}
    importar = None
    guardada = evaluaciones_guardadas.leer(slug, campo, modelo)
    if guardada:
        cuerpo, cobertura = evaluaciones_guardadas.para_importar(
            busqueda.nombres_de_evaluacion(label)["juicios"], guardada,
            _ids_de_los_textos(base, user, password, slug, evaluaciones_guardadas.textos(guardada)))
        if cobertura >= evaluaciones_guardadas.COBERTURA_MINIMA:
            importar, consultas = cuerpo, busqueda.consultas_a_evaluar({"consultas": guardada["consultas"]})
    if importar is None:
        juez = juez() if callable(juez) else juez
        if not juez[0]:
            return {"ok": False, "motivo": f"sin el juez: {juez[1]}"}
        try:
            consultas = busqueda.consultas_a_evaluar(semantica._json_de(
                semantica._llamar_al_llm(busqueda.prompt_de_consultas(textos, campo, label))))
        except Exception as exc:  # noqa: BLE001 — la búsqueda igual anda
            return {"ok": False, "motivo": f"el LLM no propuso búsquedas ({type(exc).__name__})"}
        if len(consultas) < 3:
            return {"ok": False, "motivo": "el LLM propuso muy pocas búsquedas"}
    r = _os_req("PUT", f"{base}/{_RUTA_DE_SR}/query_sets", user, password,
                json_body=busqueda.query_set(label, consultas), timeout=30)
    qs = _id_de(r, "query_set_id")
    if not qs:
        return {"ok": False, "motivo": f"no se pudo crear el query set: {_resp_motivo(r)}"[:300]}
    r = _os_req("PUT", f"{base}/{_RUTA_DE_SR}/judgments", user, password, timeout=30,
                json_body=importar or busqueda.juicios(label, qs, configs, juez[0]))
    jid = _id_de(r, "judgment_id")
    if not jid:
        return {"ok": False, "motivo": f"no se pudieron pedir los juicios: {_resp_motivo(r)}"[:300]}
    estado = _esperar_sr(base, user, password, f"judgments/{jid}", _ESPERA_DE_LOS_JUICIOS_S)
    if estado != "COMPLETED":
        return {"ok": False, "motivo": f"los juicios del LLM no terminaron ({estado or 'tardaron demasiado'})"}
    if importar is None:
        _recordar_evaluacion(base, user, password, slug, label, campo, modelo, consultas, jid)
    corriendo = 0
    for cuerpo in busqueda.experimentos(qs, configs, jid):
        r = _os_req("PUT", f"{base}/{_RUTA_DE_SR}/experiments", user, password, json_body=cuerpo, timeout=30)
        eid = _id_de(r, "experiment_id")
        estado = _esperar_sr(base, user, password, f"experiments/{eid}", _ESPERA_DEL_EXPERIMENTO_S) if eid else "ERROR"
        if estado != "COMPLETED" and estado:
            return {"ok": False, "motivo": f"el experimento {cuerpo['type']} falló: {_resp_motivo(r) if not eid else estado}"[:300]}
        corriendo += not estado
    return {"ok": True, "consultas": len(consultas),
            "motivo": (f"{len(consultas)} búsquedas con los juicios del LLM guardados (sin volver a llamarlo)"
                       if importar else f"{len(consultas)} búsquedas juzgadas por el LLM")
                      + (f"; {corriendo} experimento(s) siguen corriendo" if corriendo else "")}


def _ids_de_los_textos(base: str, user: str, password: str, slug: str, textos: list[str]) -> dict[str, str]:
    """`{texto: id}` de esos textos en `busqueda-<caso>`."""
    fuera: dict[str, str] = {}
    for i in range(0, len(textos), 500):
        tanda = textos[i:i + 500]
        r = _os_req("POST", f"{base}/{busqueda.indice(slug)}/_search", user, password, timeout=30, json_body={
            "size": len(tanda), "_source": ["texto"], "query": {"terms": {"texto.keyword": tanda}}})
        try:
            hits = ((r.json() or {}).get("hits") or {}).get("hits") or [] if _resp_ok(r) else []
        except ValueError:
            hits = []
        fuera.update({(h.get("_source") or {}).get("texto"): h["_id"] for h in hits
                      if h.get("_id") and (h.get("_source") or {}).get("texto")})
    return fuera


def _recordar_evaluacion(base: str, user: str, password: str, slug: str, label: str, campo: str,
                         modelo: str, consultas: "list[str] | None" = None, jid: str = "") -> bool:
    """Guarda para los próximos deploys los juicios del LLM del caso (los
    recién hechos, o los que ya estaban en el cluster). Best-effort: si no
    sale, la próxima vez se vuelve a juzgar. True si quedaron guardados."""
    import evaluaciones_guardadas

    if not campo or evaluaciones_guardadas.leer(slug, campo, modelo):
        return bool(campo)
    try:
        nombres = busqueda.nombres_de_evaluacion(label)
        if jid:
            r = _os_req("GET", f"{base}/{_RUTA_DE_SR}/judgments/{jid}", user, password, timeout=20)
            hits = ((r.json() or {}).get("hits") or {}).get("hits") or [] if _resp_ok(r) else []
            juicio = (hits[0].get("_source") or {}) if hits else {}
        else:
            juicio = next((x for x in _listar_sr(base, user, password, "judgments")
                           if x.get("name") == nombres["juicios"] and x.get("status") == "COMPLETED"), {})
        if consultas is None:
            qset = next((x for x in _listar_sr(base, user, password, "query_sets")
                         if x.get("name") == nombres["query_set"]), {})
            consultas = [q.get("queryText") for q in qset.get("querySetQueries") or [] if q.get("queryText")]
        ratings = juicio.get("judgmentRatings") or []
        ids = sorted({x.get("docId") for j in ratings for x in j.get("ratings") or [] if x.get("docId")})
        if not (consultas and ids):
            return False
        # `_source` va en la URL: en el body, `_mget` lo rechaza (400).
        r = _os_req("POST", f"{base}/{busqueda.indice(slug)}/_mget?_source_includes=texto", user, password,
                    timeout=30, json_body={"ids": ids})
        docs = (r.json() or {}).get("docs") or [] if _resp_ok(r) else []
        texto_de_id = {d["_id"]: (d.get("_source") or {}).get("texto") for d in docs
                       if d.get("found") and (d.get("_source") or {}).get("texto")}
        juicios = evaluaciones_guardadas.por_texto(ratings, texto_de_id)
        if not any(juicios.values()):
            return False
        evaluaciones_guardadas.guardar(slug, campo, modelo, consultas, juicios)
        return True
    except Exception as exc:  # noqa: BLE001 — la evaluación ya está en el cluster
        print(f"[evaluacion] no se pudo guardar la de {slug}: {exc!r}")
        return False


def _experimentos_del_caso(base: str, user: str, password: str, label: str) -> dict:
    """Los experimentos terminados de la evaluación del caso, por lo que miden:
    `{"hibrida", "palabras", "comparacion"}` → id (el último de cada uno: el
    SA puede haber corrido otros desde Dashboards)."""
    eval_ = busqueda.nombres_de_evaluacion(label)
    cfg_ = busqueda.nombres_de_configuracion(label)
    sets = {x["_id"] for x in _listar_sr(base, user, password, "query_sets") if x.get("name") == eval_["query_set"]}
    if not sets:
        return {}
    configs = {x["_id"]: x.get("name") for x in _listar_sr(base, user, password, "search_configurations")}
    fuera = {}
    for x in sorted(_listar_sr(base, user, password, "experiments"), key=lambda x: str(x.get("timestamp") or "")):
        if x.get("querySetId") not in sets or x.get("status") != "COMPLETED":
            continue
        if x.get("type") == "PAIRWISE_COMPARISON":
            fuera["comparacion"] = x["_id"]
        elif x.get("type") == "POINTWISE_EVALUATION":
            nombre = configs.get(next(iter(x.get("searchConfigurationList") or []), ""))
            for clave in ("hibrida", "palabras"):
                if nombre == cfg_[clave]:
                    fuera[clave] = x["_id"]
    return fuera


@app.get("/api/v1/plugins/busqueda/comparar", tags=["capabilities"],
         summary="Lo que hace falta para comparar la búsqueda de un caso en Search Relevance (Dashboards)")
def comparar_busqueda(slug: str) -> dict:
    """El índice, el pipeline, las dos consultas (por palabras e híbrida) y el
    link a Search Relevance. La comparación se hace en Dashboards: la
    plataforma no replica esa pantalla."""
    import json as _json

    terraform_dir = _active_terraform_dir()
    model_id, caso = _busqueda_lista(terraform_dir, slug)
    cluster = _cluster_with_public_access(terraform_dir)
    base = plugins_vista.base_de_dashboards(_build_dashboards_url(cluster, _read_https_enabled_from_state(terraform_dir)))
    consultas = busqueda.consultas_para_comparar(model_id)
    label = _label_del_caso(slug, _read_pipelines_registry(terraform_dir).get(slug) or {})
    nombres = busqueda.nombres_de_configuracion(label)
    # Un link a cada experimento de la evaluación (la lista de Experiments
    # tiene los de todos los casos; los ítems de abajo son formularios).
    evaluacion = caso.get("evaluacion") or None
    experimentos = {}
    if (evaluacion or {}).get("ok"):
        try:
            ids = _experimentos_del_caso(_os_base(cluster, _read_https_enabled_from_state(terraform_dir)), "admin",
                                         _cluster_admin_password(terraform_dir), label)
            experimentos = {k: plugins_vista.link(base, plugins_vista.APP_SEARCH_RELEVANCE, f"/experiment/view/{v}")
                            for k, v in ids.items()}
        except Exception as exc:  # noqa: BLE001 — queda el link a la lista
            print(f"[busqueda] no se pudieron leer los experimentos de {slug}: {exc!r}")
    return {"indice": busqueda.indice(slug), "pipeline": busqueda.PIPELINE_DE_BUSQUEDA, "campo": caso.get("campo", ""),
            "configuraciones": [nombres["palabras"], nombres["hibrida"]],
            "evaluacion": evaluacion, "query_set": busqueda.nombres_de_evaluacion(label)["query_set"],
            "experimentos": {k: v for k, v in experimentos.items() if v},
            "url_experimentos": plugins_vista.link(base, plugins_vista.APP_SEARCH_RELEVANCE, "/experiment"),
            # En una línea: se copian y se pegan, no se leen (con sangría, la
            # híbrida ocupaba media pantalla y quedaba con scroll).
            "palabras": _json.dumps(consultas["palabras"], ensure_ascii=False),
            "hibrida": _json.dumps(consultas["hibrida"], ensure_ascii=False),
            "url": plugins_vista.link(base, plugins_vista.APP_SEARCH_RELEVANCE, "/")}


# Las búsquedas sugeridas, por caso y modelo: armarlas lleva al LLM y una
# docena de consultas, no se rehacen cada vez que se abre el panel.
_SUGERIDAS_NAME = ".busquedas_sugeridas.json"


@app.get("/api/v1/plugins/busqueda/sugerencias", tags=["capabilities"],
         summary="Qué escribir en Search para ver la diferencia, probado contra el índice")
def sugerencias_de_busqueda(slug: str, nuevas: bool = False) -> dict:
    """Búsquedas para la barra de Search Relevance que muestran lo que agrega
    la híbrida: el LLM las propone desde los textos del caso y quedan solo las
    que, corridas en el cluster, traen su texto en la híbrida y no por
    palabras. Sin LLM o sin ninguna que lo pruebe, `ejemplos` son textos que
    hay, para buscarlos con otras palabras. `nuevas` las rehace."""
    terraform_dir = _active_terraform_dir()
    model_id, caso = _busqueda_lista(terraform_dir, slug)
    archivo = terraform_dir / _SUGERIDAS_NAME
    try:
        guardadas = json.loads(archivo.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        guardadas = {}
    guardadas = guardadas if isinstance(guardadas, dict) else {}
    previa = guardadas.get(slug) or {}
    if not nuevas and previa.get("model_id") == model_id and previa.get("campo") == caso.get("campo") \
            and previa.get("sugerencias"):
        return {"sugerencias": previa["sugerencias"], "ejemplos": previa.get("ejemplos") or [], "motivo": ""}
    base, user, password = _cluster_del_entorno("busqueda")
    ruta = f"{base}/{busqueda.indice(slug)}/_search"
    textos = _textos_del_caso(base, user, password, slug)
    if not textos:
        return {"sugerencias": [], "ejemplos": [], "motivo": "El índice todavía no tiene textos"}
    ejemplos = textos[:busqueda.SUGERENCIAS]
    try:
        label = _label_del_caso(slug, _read_pipelines_registry(terraform_dir).get(slug) or {})
        datos = semantica._json_de(semantica._llamar_al_llm(busqueda.prompt_de_busquedas(textos, caso.get("campo", ""), label)))
    except Exception as exc:  # noqa: BLE001 — sin el LLM quedan los ejemplos
        return {"sugerencias": [], "ejemplos": ejemplos, "motivo": f"El LLM no propuso búsquedas ({type(exc).__name__})"}
    probadas = []
    for c in busqueda.candidatas(datos, textos):
        lexica = _os_req("POST", ruta, user, password, json_body=busqueda.consulta_lexica(c["busqueda"], 10), timeout=30)
        hibrida = _os_req("POST", f"{ruta}?search_pipeline={busqueda.PIPELINE_DE_BUSQUEDA}", user, password,
                          json_body=busqueda.consulta_hibrida(c["busqueda"], model_id, 10), timeout=60)
        if not (_resp_ok(lexica) and _resp_ok(hibrida)):
            continue
        p = busqueda.probar(c, busqueda.resultados(lexica.json()), busqueda.resultados(hibrida.json()))
        if p:
            probadas.append(p)
            if len(probadas) >= busqueda.SUGERENCIAS:   # cada híbrida es un llamado a NVIDIA
                break
    sugerencias = busqueda.elegir(probadas)
    if sugerencias:
        guardadas[slug] = {"model_id": model_id, "campo": caso.get("campo"), "sugerencias": sugerencias,
                           "ejemplos": ejemplos}
        try:
            archivo.write_text(json.dumps(guardadas, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            print(f"[busqueda] no se pudieron guardar las sugerencias: {exc!r}")
    return {"sugerencias": sugerencias, "ejemplos": ejemplos,
            "motivo": "" if sugerencias else "Ninguna de las búsquedas propuestas mostró la diferencia"}


# Las preguntas del asistente por significado, por caso: como las sugeridas,
# llevan al LLM y una búsqueda por tema, no se rehacen cada vez que se abre el chat.
_PREGUNTAS_NAME = ".preguntas_por_significado.json"


def _olvidar_preguntas_por_significado(terraform_dir: Path, slugs: list[str]) -> None:
    """Las preguntas guardadas de esos casos se descartan: la próxima vez que se
    abra el chat se arman con los datos que hay ahora."""
    archivo = terraform_dir / _PREGUNTAS_NAME
    try:
        guardadas = json.loads(archivo.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return
    if isinstance(guardadas, dict) and any(s in guardadas for s in slugs):
        for s in slugs:
            guardadas.pop(s, None)
        archivo.write_text(json.dumps(guardadas, ensure_ascii=False, indent=2), encoding="utf-8")


def _cobertura_de_cortes(base: str, user: str, password: str, entry: dict, slug: str, campo: str,
                         rutas: list[str]) -> "dict[str, float] | None":
    """Ruta → qué parte de los registros del caso con texto en `campo` la trae.
    None si no se pudo medir (se ofrecen todas, como antes)."""
    if not campo or not rutas:
        return None
    indice = index_pattern_from_name(entry.get("index") or f"{slug}-%{{+YYYY.MM}}")

    def contar(*campos: str) -> "int | None":
        r = _os_req("POST", f"{base}/{indice}/_count", user, password, timeout=20, json_body={
            "query": {"bool": {"filter": [{"exists": {"field": c}} for c in campos]}}})
        try:
            return int(r.json().get("count")) if _resp_ok(r) else None
        except (ValueError, TypeError, AttributeError):
            return None

    total = contar(campo)
    if not total:
        return None
    cobertura: dict[str, float] = {}
    for ruta in rutas[:12]:
        n = contar(campo, ruta)
        if n is None:
            return None
        cobertura[ruta] = n / total
    return cobertura


@app.get("/api/v1/plugins/busqueda/preguntas", tags=["capabilities"],
         summary="Preguntas para el asistente que muestran la búsqueda por significado, probadas contra el índice")
def preguntas_por_significado(slug: str, nuevas: bool = False) -> dict:
    """Preguntas por un TEMA que en los datos está escrito de muchas formas: el
    LLM propone temas con sus formas (textos del caso) y cada uno se busca como
    lo hace el agente (por vector, sus mismos resultados) y por palabras. Quedan
    los que el significado encuentra y las palabras no, con cuántas formas trae
    cada una (el chat lo muestra). `nuevas` las rehace."""
    terraform_dir = _active_terraform_dir()
    model_id, caso = _busqueda_lista(terraform_dir, slug)
    archivo = terraform_dir / _PREGUNTAS_NAME
    try:
        guardadas = json.loads(archivo.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        guardadas = {}
    guardadas = guardadas if isinstance(guardadas, dict) else {}
    previa = guardadas.get(slug) or {}
    if not nuevas and previa.get("model_id") == model_id and previa.get("campo") == caso.get("campo") \
            and previa.get("preguntas"):
        return {"preguntas": previa["preguntas"], "motivo": ""}
    base, user, password = _cluster_del_entorno("busqueda")
    ruta = f"{base}/{busqueda.indice(slug)}/_search"
    r = _os_req("POST", ruta, user, password, json_body=busqueda.muestra_para_temas(), timeout=30)
    try:
        filas = [x for x in busqueda.resultados(r.json()) if x.get("texto")] if _resp_ok(r) else []
    except ValueError:
        filas = []
    if not filas:
        return {"preguntas": [], "motivo": "El índice todavía no tiene textos"}
    entry = _read_pipelines_registry(terraform_dir).get(slug) or {}
    label = _label_del_caso(slug, entry)
    campos_del_caso = _campos_del_caso(slug, entry)
    cortes = busqueda.cortes_de(campos_del_caso, caso.get("campo", ""),
                                _cobertura_de_cortes(base, user, password, entry, slug, caso.get("campo", ""),
                                                     busqueda.candidatos_a_corte(campos_del_caso, caso.get("campo", ""))))
    medidas: list[dict] = []
    vistos: list[dict] = []
    for tanda in range(busqueda.TANDAS_DE_TEMAS):
        if len(medidas) >= busqueda.PREGUNTAS_POR_SIGNIFICADO:
            break
        try:
            datos = semantica._json_de(semantica._llamar_al_llm(busqueda.prompt_de_temas(
                filas, caso.get("campo", ""), label, cortes, ya=[t["busqueda"] for t in vistos])))
        except Exception as exc:  # noqa: BLE001 — sin el LLM, las de la tanda anterior (o ninguna)
            if not tanda:
                return {"preguntas": [], "motivo": f"El LLM no propuso temas ({type(exc).__name__})"}
            break
        for t in busqueda.temas(datos, filas, ya=vistos):
            vistos.append(t)
            por_significado = _os_req("POST", ruta, user, password, timeout=60,
                                      json_body=busqueda.consulta_por_significado(t["busqueda"], model_id))
            por_palabras = _os_req("POST", ruta, user, password, timeout=30,
                                   json_body=busqueda.consulta_lexica(t["busqueda"], busqueda.RESULTADOS_DEL_AGENTE))
            if not (_resp_ok(por_significado) and _resp_ok(por_palabras)):
                continue
            m = busqueda.medir(t, busqueda.resultados(por_significado.json()),
                               busqueda.resultados(por_palabras.json()))
            if m:
                medidas.append(m)
    preguntas = busqueda.elegir_preguntas(medidas)
    if preguntas:
        guardadas[slug] = {"model_id": model_id, "campo": caso.get("campo"), "preguntas": preguntas}
        try:
            archivo.write_text(json.dumps(guardadas, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            print(f"[busqueda] no se pudieron guardar las preguntas: {exc!r}")
    return {"preguntas": preguntas,
            "motivo": "" if preguntas else "Ningún tema propuesto mostró la diferencia"}


# ── Los datos de la demo, en un snapshot ────────────────────────────────────
# Armar una demo es deploy + ingesta + plugins. Con los datos ya ingestados en
# un snapshot (en el bucket de demos), el próximo cluster los restaura en vez
# de ingerirlos. Usa la API de snapshots del CSS: el cluster escribe en OBS con
# una agencia de IAM (`css_obs_agency`; ya no se configura en la pantalla).
RUTA_DE_SNAPSHOTS = "css-demos/snapshots"


# Lo que CSS contesta cuando el cluster está en otra operación (un cambio de
# configuración, una ruta, otro snapshot): no es un error de lo pedido.
_CSS_OCUPADO = "CSS.0011"


def _motivo_de_css(exc: Exception) -> str:
    """El motivo de un error del SDK de CSS, en palabras. El crudo trae el
    request_id y el JSON de Huawei; para CSS.0011 alcanza con decir qué pasa."""
    crudo = str(exc)
    if _CSS_OCUPADO in crudo:
        return "el cluster tiene otra operación en curso en CSS (CSS.0011): probá de nuevo en unos minutos"
    return crudo[:300]


def _snapshots_del_entorno() -> "tuple[Any, str, str]":
    """(cliente, cluster_id, indices) del entorno activo, con los snapshots ya
    apuntados al bucket de demos. 4xx con el motivo si falta algo."""
    import maas_integrator as _mi

    terraform_dir = _active_terraform_dir()
    cluster = _cluster_with_public_access(terraform_dir)
    hw = _mi.get_huawei_settings()
    bucket, agencia = hw.get("demo_bucket", ""), hw.get("css_agency", "") or "css_obs_agency"
    ak, sk = _cluster_hwc_creds(terraform_dir)
    faltan = [n for n, v in (("el cluster", cluster.get("id")), ("el bucket de demos", bucket),
                              ("las credenciales del deploy", ak and sk), ("el Project ID", get_huawei_project_id())) if not v]
    if faltan:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "snapshots", "message": "Falta " + ", ".join(faltan) + "."})
    cliente = _css_client(ak, sk, get_huawei_project_id())
    if cliente is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={"stage": "snapshots", "message": "El SDK de CSS no está disponible."})
    try:
        cliente.configurar_snapshots(cluster["id"], bucket, agencia, RUTA_DE_SNAPSHOTS)
    except Exception as exc:  # noqa: BLE001 — el motivo de Huawei, a la vista
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail={"stage": "snapshots", "message": (
            f"No se pudo apuntar los snapshots a {bucket}/{RUTA_DE_SNAPSHOTS} con la agencia {agencia}: "
            f"{_motivo_de_css(exc)}")}) from exc
    slugs = list(_read_pipelines_registry(terraform_dir))
    indices = ",".join(f"{s}-*" for s in slugs)
    return cliente, cluster["id"], indices


@app.get("/api/v1/demo-snapshots", tags=["infra"], summary="Los snapshots de datos de demo del bucket")
def listar_snapshots_de_demo() -> dict:
    """Los que hay en `css-demos/snapshots/` del bucket de demos: los de este
    cluster y los de clusters anteriores (CSS los lista al apuntar a la ruta)."""
    cliente, cluster_id, indices = _snapshots_del_entorno()
    try:
        lista = cliente.listar_snapshots(cluster_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail={"stage": "snapshots", "message": _motivo_de_css(exc)}) from exc
    return {"snapshots": sorted(lista, key=lambda s: str(s.get("creado") or ""), reverse=True), "indices": indices}


@app.post("/api/v1/demo-snapshots", tags=["infra"], summary="Guarda los datos de los casos en un snapshot")
def guardar_snapshot_de_demo() -> dict:
    cliente, cluster_id, indices = _snapshots_del_entorno()
    if not indices:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "snapshots", "message": "El entorno no tiene casos."})
    nombre = "demo-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    try:
        sid = cliente.crear_snapshot(cluster_id, nombre, indices, f"Datos de demo: {indices}"[:250])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail={"stage": "snapshots", "message": f"No se pudo crear: {_motivo_de_css(exc)}"}) from exc
    audit.record("snapshot_demo", f"{nombre}: {indices}")
    return {"id": sid, "nombre": nombre, "indices": indices}


@app.post("/api/v1/demo-snapshots/{snapshot_id}/restaurar", tags=["infra"],
          summary="Restaura los datos de un snapshot de demo en este cluster")
def restaurar_snapshot_de_demo(snapshot_id: str) -> dict:
    """En un entorno recién desplegado (sin ingerir): los índices de los casos
    vuelven del snapshot. Los que ya existen no se pisan."""
    cliente, cluster_id, indices = _snapshots_del_entorno()
    try:
        cliente.restaurar_snapshot(cluster_id, snapshot_id, cluster_id, indices)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail={"stage": "snapshots", "message": f"No se pudo restaurar: {_motivo_de_css(exc)}"}) from exc
    audit.record("snapshot_demo_restaurar", f"{snapshot_id}: {indices}")
    return {"restaurando": snapshot_id, "indices": indices}


# ── Los dashboards que los SAs mejoran, guardados por caso ──────────────────
# Ver dashboards_guardados.py: qué cuenta como cambio y dónde queda. La carga
# va en apply-schema, después de los dashboards de la plataforma.
@app.post("/api/v1/dashboards/guardar", tags=["infra"],
          summary="Guarda, por caso, los dashboards que se crearon o cambiaron en este entorno")
def guardar_dashboards_del_entorno() -> dict:
    """`{casos: [{slug, nombre, guardados: [{titulo, estado, tipo}], total}], sueltos: [titulos],
    guardados: n}`. `sueltos`: lo que alguien armó y no es de ningún caso del
    entorno (no se guarda: no hay a qué caso llevarlo)."""
    import dashboards_guardados as dg

    terraform_dir = _active_terraform_dir()
    cluster = _cluster_with_public_access(terraform_dir)
    if not cluster.get("public_endpoint") and not cluster.get("endpoint"):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={"stage": "dashboards", "message": "No hay un cluster alcanzable."})
    base = _os_base(cluster, _read_https_enabled_from_state(terraform_dir))
    user, password = "admin", _cluster_admin_password(terraform_dir)
    r = _os_req("POST", f"{base}/.kibana/_search", user, password, timeout=30,
                json_body={"size": 5000, "query": {"terms": {"type": list(dg.TIPOS)}}})
    if not _resp_ok(r):
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail={
            "stage": "dashboards", "message": f"No se pudieron leer los dashboards del cluster: {_resp_motivo(r)}"})
    en_kibana = dg.de_kibana(((r.json() or {}).get("hits") or {}).get("hits") or [])
    ctx = auth.current_user_var.get()
    quien = ctx.email if ctx is not None else "local"
    casos, de_la_plataforma, de_algun_caso = [], set(), set()
    for slug, entrada in _read_pipelines_registry(terraform_dir).items():
        contenido, _ = _ndjson_de_la_plataforma(slug, terraform_dir, entrada.get("fields"), entrada.get("index"))
        plataforma = dg.objetos_del_ndjson(contenido or "")
        if not plataforma:
            continue          # sin dashboards de la plataforma no hay cómo saber qué es del caso
        de_la_plataforma |= set(plataforma)
        elegidos = dg.del_caso(en_kibana, plataforma)
        de_algun_caso |= set(elegidos)
        nuevos = dg.pendientes(elegidos, dg.leer(slug))
        if nuevos:
            dg.guardar(slug, nuevos, quien)
        casos.append({"slug": slug, "nombre": entrada.get("label") or _nombre_del_caso(slug),
                      "guardados": [{"titulo": o["titulo"], "estado": o["estado"], "tipo": o["type"]}
                                    for o in nuevos if o["type"] != "index-pattern"],
                      "total": len(dg.leer(slug))})
    total = sum(len(c["guardados"]) for c in casos)
    if total:
        audit.record("dashboards_guardados", ", ".join(f"{c['slug']}: {len(c['guardados'])}" for c in casos if c["guardados"]))
    return {"casos": casos, "sueltos": dg.sueltos(en_kibana, de_la_plataforma, de_algun_caso), "guardados": total}


def _cargar_dashboards_guardados(slug: str, cluster: dict[str, str], password: str, https_enabled: bool,
                                 user: str = "admin") -> "bool | None":
    """Lo que los SAs guardaron para el caso, encima de lo de la plataforma.
    None si no hay nada guardado."""
    import dashboards_guardados as dg

    contenido = dg.ndjson(slug)
    if not contenido:
        return None
    endpoint = cluster.get("public_endpoint", "") or cluster.get("endpoint", "")
    return bool(endpoint) and _import_dashboards_via_opensearch(contenido, slug, endpoint, password, https_enabled, user)


@app.get("/api/v1/plugins/numeros", tags=["capabilities"])
def numeros_de_plugins(slug: str = "") -> dict:
    """El número clave de cada plugin de un caso, en vivo (o de todo el cluster,
    sin `slug`): el error de cada pronóstico, cuántas anomalías y la más fuerte
    (para "Explicar"), los eventos de cada detector de seguridad, cuántas
    entidades tiene el perfil y la consulta más lenta. Lo pide la vista Plugins
    al elegir un caso; si una pieza falla, las demás igual llegan."""
    import insights
    import perfiles

    terraform_dir = _active_terraform_dir()
    cluster = _cluster_with_public_access(terraform_dir)
    if not cluster.get("public_endpoint") and not cluster.get("endpoint"):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={"stage": "plugins", "message": "No hay un cluster alcanzable."})
    base = _os_base(cluster, _read_https_enabled_from_state(terraform_dir))
    user, password = "admin", _cluster_admin_password(terraform_dir)
    fuera: dict = {}
    if not slug:
        desde, hasta = insights.ventana(datetime.now(timezone.utc))
        r = _os_req("GET", f"{base}/_insights/top_queries?type=latency&from={desde}&to={hasta}", user, password,
                    timeout=60)
        try:
            top = insights.consultas((r.json() or {}).get("top_queries") or [], "latency") if _resp_ok(r) else []
        except ValueError:
            top = []
        fuera["insights"] = {"latencia_ms": top[0].get("latencia_ms") if top else None,
                             "n": len(top), "error": "" if _resp_ok(r) else _resp_motivo(r)}
        return fuera
    ids = _read_capabilities(terraform_dir).get(slug) or {}
    for fc_id in ids.get("forecaster_ids") or ([ids["forecaster_id"]] if ids.get("forecaster_id") else []):
        try:
            p = _pronostico_de(base, user, password, fc_id)
            fuera[f"forecast:{fc_id}"] = {"error_pct": p.get("error_pct"), "error": p.get("error", "")}
        except Exception as exc:  # noqa: BLE001
            fuera[f"forecast:{fc_id}"] = {"error_pct": None, "error": repr(exc)[:200]}
    # Un backtest que no quedó completo se vuelve a juzgar al mirar el caso:
    # si terminó, la tarjeta deja de decir "en curso" o "falló". Solo si
    # cambió, se guarda y la vista se repinta (`actualizado`).
    fc_ids = ids.get("forecaster_ids") or ([ids["forecaster_id"]] if ids.get("forecaster_id") else [])
    try:
        if _rejuzgar_pronostico(base, user, password, terraform_dir, slug, fc_ids):
            fuera["actualizado"] = True
    except Exception as exc:  # noqa: BLE001 — sin rejuzgar, los números igual llegan
        print(f"[plugins] no se pudieron rejuzgar los backtests de '{slug}': {exc!r}")
    if ids.get("detector_id"):
        # Las más fuertes, cada una con su "Explicarla con IA" (con una sola, no
        # se sabía de cuál de las anomalías hablaba la explicación).
        total, top, error = _top_anomalias(base, user, password, ids["detector_id"], _ANOMALIAS_EN_EL_PANEL)
        fuera["anomalias"] = {"total": total, "top": top[0] if top else None, "todas": top, "error": error,
                              "estado": _estado_historico(base, user, password, ids["detector_id"], intentos=1)}
    reg = _read_security(terraform_dir).get(slug) or {}
    if reg.get("detectores"):
        spec_sa = _specs_de_seguridad(terraform_dir).get(slug) or {}
        patron = (_caps_spec_de(slug) or {}).get("index_pattern") or f"{slug}-*"
        for nombre, d in reg["detectores"].items():
            fuera[f"seguridad:{nombre}"] = {"eventos": _eventos_detectados(base, user, password, patron, spec_sa,
                                                                           d.get("log_type", ""))}
    entry = _read_pipelines_registry(terraform_dir).get(slug) or {}
    if _perfil_de(slug, entry):
        r = _os_req("GET", f"{base}/{perfiles.indice_destino(slug)}/_count", user, password, timeout=20)
        try:
            fuera["perfil"] = {"entidades": int(r.json()["count"]) if _resp_ok(r) else None}
        except (ValueError, KeyError, TypeError):
            fuera["perfil"] = {"entidades": None}
    estados = _read_estados(terraform_dir).get(slug) or {}
    if "ciclo_de_vida" in estados or "rollup" in estados:
        import ciclo_de_vida as cdv
        from index_template import index_pattern_from_name as _ip
        patron_del_caso = _ip(entry.get("index") or f"{slug}-%{{+YYYY.MM}}")
        if "ciclo_de_vida" in estados:
            r = _os_req("GET", f"{base}/_plugins/_ism/explain/{patron_del_caso}", user, password, timeout=20)
            try:
                fuera["ciclo_de_vida"] = {"indices": int((r.json() or {}).get("total_managed_indices") or 0)
                                          if _resp_ok(r) else None}
            except (ValueError, TypeError):
                fuera["ciclo_de_vida"] = {"indices": None}
        if "rollup" in estados:
            r = _os_req("GET", f"{base}/{cdv.indice_del_rollup(slug)}/_count", user, password, timeout=20)
            try:
                fuera["rollup"] = {"docs": int(r.json()["count"]) if _resp_ok(r) else None}
            except (ValueError, KeyError, TypeError):
                fuera["rollup"] = {"docs": None}
    if (estados.get("busqueda") or {}).get("ok"):
        idx = busqueda.indice(slug)

        def contar(cuerpo: "dict | None") -> "int | None":
            r = _os_req("POST", f"{base}/{idx}/_count", user, password, json_body=cuerpo, timeout=20)
            try:
                return int(r.json()["count"]) if _resp_ok(r) else None
            except (ValueError, KeyError, TypeError):
                return None
        fuera["busqueda"] = {"textos": contar({"query": busqueda.CON_TEXTO}),
                             "con_vector": contar({"query": {"exists": {"field": "embedding"}}})}
    try:
        fuera["verificado"] = _verificar_en_el_cluster(base, user, password, slug, ids, reg, entry, estados)
    except Exception as exc:  # noqa: BLE001 — sin verificación, los números igual llegan
        print(f"[plugins] verificación de '{slug}' falló: {exc!r}")
    return fuera


def _leer(base: str, user: str, password: str, ruta: str,
          headers: "dict | None" = None) -> "tuple[dict | None, str]":
    """(cuerpo, "") si el objeto existe; (None, motivo) si no."""
    r = _os_req("GET", f"{base}/{ruta}", user, password, timeout=20, headers=headers)
    if r is not None and r.status_code == 404:
        return None, "no está en el cluster"
    if not _resp_ok(r):
        return None, f"no se pudo leer ({_resp_motivo(r)[:120]})"
    try:
        return (r.json() or {}), ""
    except ValueError:
        return {}, ""


def _rearrancar(base: str, user: str, password: str, ruta: str) -> bool:
    """Un job continuo (el Transform del perfil, el rollup) que falló queda
    parado para siempre. Lo visto en CSS 3.4: con el nodo saturado al
    provisionar (100.000 búsquedas rechazadas), la pasada incremental del
    minuto siguiente no pudo buscar ("Failed to get the modified buckets in
    source indices") y los tres perfiles quedaron en `failed` con los datos de
    la primera pasada. Se rearranca desde su último checkpoint."""
    _os_req("POST", f"{base}/{ruta}/_stop", user, password, timeout=20)
    return _resp_ok(_os_req("POST", f"{base}/{ruta}/_start", user, password, timeout=20))


def _verificar_en_el_cluster(base: str, user: str, password: str, slug: str, ids: dict,
                             seguridad_reg: dict, entry: dict, estados: "dict | None" = None) -> dict:
    """Lo que la provisión dijo que creó, comprobado en el cluster: que cada
    objeto exista y esté andando. `{plugin: {ok, detalle}}`; solo los que el
    caso tiene. La tarjeta de Plugins lo muestra al lado de su estado."""
    import accesos
    import perfiles

    fuera: dict = {}

    def marcar(plugin: str, ok: bool, detalle: str) -> None:
        fuera[plugin] = {"ok": ok, "detalle": detalle}

    fcs = ids.get("forecaster_ids") or ([ids["forecaster_id"]] if ids.get("forecaster_id") else [])
    if fcs:
        faltan = [f for f in fcs if _leer(base, user, password, f"_plugins/_forecast/forecasters/{f}")[0] is None]
        marcar("forecasting", not faltan, f"faltan {len(faltan)} de {len(fcs)} forecasters" if faltan
               else f"{len(fcs)} forecaster{'s' if len(fcs) != 1 else ''} en el cluster")
    if ids.get("detector_id"):
        cuerpo, motivo = _leer(base, user, password, f"_plugins/_anomaly_detection/detectors/{ids['detector_id']}?task=true")
        estado = str(((cuerpo or {}).get("historical_analysis_task") or {}).get("state") or "")
        if cuerpo is None:
            marcar("anomalias", False, f"el detector {motivo}")
        elif estado in ("FAILED", "INIT_FAILURE"):
            marcar("anomalias", False, "el análisis histórico falló")
        else:
            marcar("anomalias", True, "detector en el cluster" + (f", análisis {estado.lower()}" if estado else ""))
    if ids.get("monitor_id"):
        cuerpo, motivo = _leer(base, user, password, f"_plugins/_alerting/monitors/{ids['monitor_id']}")
        prendido = ((cuerpo or {}).get("monitor") or {}).get("enabled")
        marcar("alertas", bool(cuerpo is not None and prendido),
               f"el monitor {motivo}" if cuerpo is None else ("monitor prendido" if prendido else "el monitor está apagado"))
    if seguridad_reg.get("detectores"):
        mal = []
        for nombre, d in seguridad_reg["detectores"].items():
            cuerpo, motivo = _leer(base, user, password, f"_plugins/_security_analytics/detectors/{d.get('id', '')}")
            if cuerpo is None:
                mal.append(f"{nombre}: {motivo}")
            elif not ((cuerpo.get("detector") or {}).get("enabled", True)):
                mal.append(f"{nombre}: apagado")
        n = len(seguridad_reg["detectores"])
        marcar("security_analytics", not mal, "; ".join(mal)[:300] if mal
               else f"{n} detector{'es' if n != 1 else ''} prendido{'s' if n != 1 else ''}")
    if _perfil_de(slug, entry) and (ids or fuera):
        tid = perfiles.nombre_del_transform(slug)
        cuerpo, motivo = _leer(base, user, password, f"_plugins/_transform/{tid}/_explain")
        # Si no existe, `_explain` trae un texto en vez del objeto.
        info = (cuerpo or {}).get(tid)
        meta = (info.get("transform_metadata") or {}) if isinstance(info, dict) else {}
        if not isinstance(info, dict):
            marcar("perfil", False, "el transform no está en el cluster")
        elif str(meta.get("status") or "").lower() == "failed":
            motivo_f = str(meta.get("failure_reason") or "")[:200]
            if _rearrancar(base, user, password, f"_plugins/_transform/{tid}"):
                marcar("perfil", True, f"se rearrancó: había fallado ({motivo_f})")
            else:
                marcar("perfil", False, f"el transform falló: {motivo_f}")
        else:
            marcar("perfil", True, f"transform {str(meta.get('status') or 'creado').lower()}")
    if _enmascarados_de(slug, entry) and (ids or fuera):
        cuerpo, motivo = _leer(base, user, password, f"_plugins/_security/api/internalusers/{accesos.nombre_del_usuario(slug)}")
        marcar("analista", cuerpo is not None, "usuario en el cluster" if cuerpo is not None else f"el usuario {motivo}")
    estados = estados or {}
    if "ciclo_de_vida" in estados:
        import ciclo_de_vida as cdv
        cuerpo, motivo = _leer(base, user, password, f"_plugins/_ism/policies/{cdv.nombre_de_politica(slug)}")
        marcar("ciclo_de_vida", cuerpo is not None, "política en el cluster" if cuerpo is not None else f"la política {motivo}")
    if "rollup" in estados:
        import ciclo_de_vida as cdv
        rid = cdv.nombre_del_rollup(slug)
        cuerpo, motivo = _leer(base, user, password, f"_plugins/_rollup/jobs/{rid}/_explain")
        info = (cuerpo or {}).get(rid)
        meta = (info.get("metadata") or {}) if isinstance(info, dict) else {}
        if not isinstance(info, dict):
            marcar("rollup", False, "el rollup no está en el cluster")
        elif str(meta.get("status") or "").lower() == "failed":
            motivo_r = str(meta.get("failure_reason") or "")[:200]
            if _rearrancar(base, user, password, f"_plugins/_rollup/jobs/{rid}"):
                marcar("rollup", True, f"se rearrancó: había fallado ({motivo_r})")
            else:
                marcar("rollup", False, f"el rollup falló: {motivo_r}")
        else:
            marcar("rollup", True, f"rollup {str(meta.get('status') or 'creado').lower()}")
    if (estados.get("busqueda") or {}).get("ok"):
        tid = busqueda.nombre_del_transform(slug)
        cuerpo, motivo = _leer(base, user, password, f"_plugins/_transform/{tid}/_explain")
        info = (cuerpo or {}).get(tid)
        meta = (info.get("transform_metadata") or {}) if isinstance(info, dict) else {}
        if not isinstance(info, dict):
            marcar("busqueda", False, "el Transform de la búsqueda no está en el cluster")
        elif str(meta.get("status") or "").lower() == "failed":
            motivo_b = str(meta.get("failure_reason") or "")[:200]
            if _rearrancar(base, user, password, f"_plugins/_transform/{tid}"):
                marcar("busqueda", True, f"se rearrancó: había fallado ({motivo_b})")
            else:
                marcar("busqueda", False, f"el Transform falló: {motivo_b}")
        else:
            marcar("busqueda", True, f"índice {busqueda.indice(slug)}, Transform {str(meta.get('status') or 'creado').lower()}")
    if entry.get("dashboard_id"):
        cuerpo, motivo = _leer(base, user, password, f".kibana/_doc/dashboard:{entry['dashboard_id']}")
        encontrado = cuerpo is not None and (cuerpo or {}).get("found", True)
        detalle = "dashboard en Dashboards" if encontrado else f"el dashboard {motivo or 'no está'}"
        # El reporte en PDF va en la misma tarjeta.
        reporte_ok = True
        if encontrado and (estados.get("reporte") or {}).get("id"):
            rep, motivo_rep = _leer(base, user, password, f"_plugins/_reports/definition/{estados['reporte']['id']}",
                                    headers=_TENANT_DE_REPORTING)
            reporte_ok = rep is not None
            detalle += ", con su reporte en Reporting" if reporte_ok else f"; el reporte {motivo_rep}"
        marcar("dashboard", bool(encontrado) and reporte_ok, detalle)
    return fuera


_ANOMALIAS_EN_EL_PANEL = 5


def _top_anomalias(base: str, user: str, password: str, detector_id: str, n: int) -> tuple[int, list[dict], str]:
    """(total, las `n` de mayor grado, error) de los resultados de un detector."""
    r = _os_req("POST", f"{base}/_plugins/_anomaly_detection/detectors/results/_search", user, password,
                json_body={"size": n, "track_total_hits": True,
                           "query": {"bool": {"filter": [{"term": {"detector_id": detector_id}},
                                                         {"range": {"anomaly_grade": {"gt": 0}}}]}},
                           "sort": [{"anomaly_grade": {"order": "desc"}}]}, timeout=20)
    hits: dict = {}
    if _resp_ok(r):
        try:
            hits = (r.json() or {}).get("hits") or {}
        except ValueError:
            hits = {}
    total = hits.get("total") or {}
    return (int(total.get("value", 0) if isinstance(total, dict) else total or 0),
            [_anomalia(h.get("_source") or {}) for h in (hits.get("hits") or [])[:n]],
            "" if _resp_ok(r) else _resp_motivo(r))


def _cluster_del_entorno(stage: str) -> "tuple[str, str, str]":
    """(base, user, password) del cluster del entorno, o 503 si no hay."""
    terraform_dir = _active_terraform_dir()
    cluster = _cluster_with_public_access(terraform_dir)
    if not cluster.get("public_endpoint") and not cluster.get("endpoint"):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={"stage": stage, "message": "No hay un cluster alcanzable."})
    return (_os_base(cluster, _read_https_enabled_from_state(terraform_dir)),
            "admin", _cluster_admin_password(terraform_dir))


class AnalistasResponse(BaseModel):
    analistas: list[dict] = Field(default_factory=list)


@app.get("/api/v1/analistas", response_model=AnalistasResponse, tags=["capabilities"])
def analistas() -> AnalistasResponse:
    """Los usuarios de demo con datos enmascarados, con su contraseña: para que
    el SA entre a Dashboards como ese analista. Solo lo que creó la plataforma y
    de los casos del entorno desplegado: el registro guarda los de entornos
    anteriores (aparecían analistas de casos que ya no estaban)."""
    terraform_dir = _active_terraform_dir()
    registro = _read_analistas(terraform_dir)
    desplegados = set(_read_pipelines_registry(terraform_dir))
    return AnalistasResponse(analistas=[{"slug": s, **v} for s, v in sorted(registro.items()) if s in desplegados])


_TOPES_DE_LOS_DETECTORES = {
    "plugins.alerting.monitor.doc_level_monitor_execution_max_duration": "15m",   # default 4m
    "plugins.alerting.monitor.doc_level_monitor_fanout_max_duration": "12m",     # default 3m
}


def _caps_spec_de(slug: str) -> dict:
    import capabilities as _caps
    return _caps.get_capability_spec(slug) or {}


def _eventos_detectados(base: str, user: str, password: str, patron: str, spec: dict,
                        log_type: str) -> "int | None":
    """Cuántos eventos del caso matchean las reglas del tipo de log: el total
    honesto del detector. `total_findings` de Security Analytics cuenta el mismo
    evento varias veces cuando el cluster se satura (2 a 13 veces en un deploy
    de 9 casos; con el cluster tranquilo, 1). None si no se pudo contar."""
    import seguridad

    reglas = next((lt.get("reglas") or [] for lt in spec.get("log_types", []) if lt["nombre"] == log_type), [])
    if not reglas:
        return None
    r = _os_req("POST", f"{base}/{patron}/_count", user, password, timeout=20,
                json_body={"query": seguridad.consulta_de_reglas(reglas)})
    try:
        return int(r.json()["count"]) if _resp_ok(r) else None
    except (ValueError, KeyError, TypeError):
        return None


def _provision_security_analytics(cluster: dict, user: str, password: str, https_enabled: bool,
                                  slug: str, index_pattern: str, spec: dict,
                                  terraform_dir: Path, run: "dict | None" = None) -> dict:
    """Los índices mensuales del dataset, tipos de log, reglas, un detector por
    tipo de log y las correlaciones. Idempotente por nombre; cada pieza queda en
    Actividad con su motivo real.

    El orden importa: el monitor de un detector procesa todo lo que entra a un
    índice que YA existía cuando se creó, y de uno que se suma después solo ve
    sus primeros minutos (ver `seguridad.indices_mensuales`). Por eso primero los
    índices y después los detectores; y si algún índice se acaba de crear
    (primera vez, o la ingesta los borró para arrancar limpia), los detectores
    que ya estaban se recrean: no lo siguen."""
    import seguridad

    base = _os_base(cluster, https_enabled)

    def paso(nombre: str, ok: bool, motivo: str = "") -> None:
        if run is not None:
            runs.step(run, f"Security Analytics · {slug} · {nombre}", ok, motivo[:300])

    r = _os_req("POST", f"{base}{_SA_BASE}/rules/_search?pre_packaged=false", user, password,
                json_body={"size": 1, "query": {"match_all": {}}}, timeout=15)
    if r is None or r.status_code not in (200, 404):   # 404: todavía sin reglas propias
        paso("plugin", False, "Security Analytics no está en este cluster")
        return {"available": False}

    registro = _read_security(terraform_dir)
    reg = registro.get(slug) or {}
    reg = {k: dict(reg.get(k) or {}) for k in ("log_types", "reglas", "detectores", "correlaciones")}

    # Los índices por mes del dataset (toman el mapping y el alias del template).
    meses = spec.get("meses")
    indices = seguridad.indices_mensuales(index_pattern, meses) if meses else []
    nuevos, fallos = [], []
    for indice in indices:
        rix = _os_req("PUT", f"{base}/{indice}", user, password, timeout=20)
        if _resp_ok(rix):
            nuevos.append(indice)
        elif "already_exists" not in (getattr(rix, "text", "") or ""):
            fallos.append(f"{indice}: {_resp_motivo(rix)}")
    indice_nuevo = bool(nuevos)
    if not indices:
        paso("índices", False, "el caso no declara los meses de su dataset (security.meses)")
    elif fallos or nuevos:
        paso(f"{len(nuevos)} índices mensuales", not fallos,
             "; ".join(fallos) if fallos else "creados antes que los detectores")

    # El detector no acepta un pattern: va al alias del caso. El template se lo
    # pone a cada índice al crearlo; esto cubre los creados antes del template.
    alias = seguridad.alias_del_caso(index_pattern)
    ra = _os_req("POST", f"{base}/_aliases", user, password, timeout=20,
                 json_body={"actions": [{"add": {"index": index_pattern, "alias": alias}}]})
    paso(f"alias {alias}", _resp_ok(ra), "" if _resp_ok(ra) else _resp_motivo(ra))

    # Tipos de log propios.
    existentes = {(h.get("_source") or {}).get("name"): h.get("_id")
                  for h in _sa_buscar(base, user, password, "logtype/_search")}
    fallos = []
    for lt in spec.get("log_types", []):
        if existentes.get(lt["nombre"]):
            reg["log_types"][lt["nombre"]] = existentes[lt["nombre"]]
            continue
        rl = _os_req("POST", f"{base}{_SA_BASE}/logtype", user, password,
                     json_body=seguridad.build_log_type(lt), timeout=20)
        if _resp_ok(rl):
            reg["log_types"][lt["nombre"]] = _resp_id(rl)
        else:
            fallos.append(f"{lt['nombre']}: {_resp_motivo(rl)}")
    paso("tipos de log", not fallos, "; ".join(fallos))

    # Reglas Sigma, por título.
    existentes = {(h.get("_source") or {}).get("title"): h.get("_id")
                  for h in _sa_buscar(base, user, password, "rules/_search?pre_packaged=false")}
    fallos, por_tipo, total = [], {}, 0
    for lt in spec.get("log_types", []):
        por_tipo[lt["nombre"]] = []
        for regla in lt.get("reglas", []):
            total += 1
            rid = existentes.get(regla["titulo"])
            if not rid:
                rr = _sa_post_texto(f"{base}{_SA_BASE}/rules?category={lt['nombre']}", user, password,
                                    seguridad.sigma_yaml(regla, lt["nombre"]))
                rid = _resp_id(rr) if _resp_ok(rr) else ""
                if not rid:
                    fallos.append(f"{regla['titulo']}: {_resp_motivo(rr)}")
            if rid:
                reg["reglas"][regla["titulo"]] = rid
                por_tipo[lt["nombre"]].append((rid, regla["nivel"]))
    creadas = sum(len(v) for v in por_tipo.values())
    paso(f"{creadas} de {total} reglas", not fallos, "; ".join(fallos))

    # Más tiempo para cada corrida del detector antes de crearlo. Con el cluster
    # saturado (9 casos ingestando a la vez) el mismo evento salía 2 veces en una
    # corrida y la corrida siguiente lo repetía: compatible con corridas que se
    # pasan del tope (4 min, 3 para repartir entre shards) y se reintentan. Con
    # el cluster tranquilo, 1 hallazgo por evento (medido: 2.000 de 2.000).
    rt = _os_req("PUT", f"{base}/_cluster/settings", user, password, timeout=20,
                 json_body={"persistent": _TOPES_DE_LOS_DETECTORES})
    paso("tiempo por corrida de los detectores", _resp_ok(rt), "" if _resp_ok(rt) else _resp_motivo(rt))

    # Un detector por tipo de log, sobre los índices mensuales POR NOMBRE: con
    # el alias el monitor no guarda hasta dónde leyó (ver indices_mensuales).
    # Sin meses declarados no hay índices que nombrar: queda el alias.
    entrada = indices or [alias]
    existentes, entrada_de = {}, {}
    for h in _sa_buscar(base, user, password, "detectors/_search"):
        fuente = h.get("_source") or {}
        det = fuente.get("detector") or fuente
        existentes[det.get("name")] = h.get("_id")
        inp = (det.get("inputs") or [{}])[0].get("detector_input") or {}
        entrada_de[det.get("name")] = (sorted(inp.get("indices") or []),
                                       sorted(r.get("id") for r in inp.get("custom_rules") or []))
    for lt in spec.get("log_types", []):
        nombre_d = seguridad.nombre_de_detector(slug, lt["nombre"])
        recreado = False
        # Se recrea si hay índices nuevos (no los sigue) o si apunta a otra
        # cosa (p. ej. el alias de antes).
        esperado = (sorted(entrada), sorted(rid for rid, _ in por_tipo.get(lt["nombre"], [])))
        if existentes.get(nombre_d) and (indice_nuevo or entrada_de.get(nombre_d) != esperado):
            _os_req("DELETE", f"{base}{_SA_BASE}/detectors/{existentes[nombre_d]}", user, password, timeout=30)
            reg["detectores"].pop(nombre_d, None)
            recreado = True
        elif existentes.get(nombre_d):
            reg["detectores"][nombre_d] = {"id": existentes[nombre_d], "log_type": lt["nombre"]}
            paso(f"detector {lt['nombre']}", True, "ya estaba")
            continue
        if not por_tipo.get(lt["nombre"]):
            paso(f"detector {lt['nombre']}", False, "sin reglas creadas")
            continue
        rd = _os_req("POST", f"{base}{_SA_BASE}/detectors", user, password, timeout=30,
                     json_body=seguridad.build_detector(slug, lt["nombre"], entrada,
                                                        por_tipo[lt["nombre"]]))
        if _resp_ok(rd):
            reg["detectores"][nombre_d] = {"id": _resp_id(rd), "log_type": lt["nombre"]}
        paso(f"detector {lt['nombre']}", _resp_ok(rd),
             _resp_motivo(rd) if not _resp_ok(rd) else ("recreado con sus índices y reglas actuales" if recreado else ""))

    # Correlaciones entre tipos de log.
    correlaciones = spec.get("correlaciones", [])
    if correlaciones:
        ya = {(h.get("_source") or {}).get("name"): h.get("_id")
              for h in _sa_buscar(base, user, password, "correlation/rules/_search")}
        fallos = []
        for c in correlaciones:
            if reg["correlaciones"].get(c["nombre"]) or ya.get(c["nombre"]):
                reg["correlaciones"][c["nombre"]] = reg["correlaciones"].get(c["nombre"]) or ya[c["nombre"]]
                continue
            rc = _os_req("POST", f"{base}{_SA_BASE}/correlation/rules", user, password, timeout=30,
                         json_body=seguridad.build_correlacion(c, alias))
            if _resp_ok(rc):
                reg["correlaciones"][c["nombre"]] = _resp_id(rc)
            else:
                fallos.append(f"{c['nombre']}: {_resp_motivo(rc)}")
        paso(f"{len(reg['correlaciones'])} de {len(correlaciones)} correlaciones", not fallos, "; ".join(fallos))

    registro[slug] = reg
    _write_security(terraform_dir, registro)
    return {"available": True, **reg}


@app.post(
    "/api/v1/onboarding/apply-schema",
    response_model=ApplySchemaResponse,
    tags=["onboarding"],
    summary="Paso 2: aplica el index template e importa los dashboards al cluster existente",
)
def apply_schema(request: TerraformDeployRequest) -> ApplySchemaResponse:
    """Aplica el/los index template(s) + importa los dashboards al cluster YA
    provisionado, SIN correr terraform. Es el paso 2 del wizard (lo dispara el
    operador entre provisionar y arrancar la ingesta), y es **idempotente**: se
    puede reintentar sin re-provisionar.

    Lee el cluster + la EIP del NAT desde el tfstate. Best-effort: si el index
    template falla, `index_template_applied=False` y el operador puede reintentar.
    """
    _casos_de_seguridad_al_indice_mensual(request)
    terraform_dir = _active_terraform_dir()
    cluster = _cluster_with_public_access(terraform_dir)
    if not cluster.get("public_endpoint") and not cluster.get("endpoint"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "stage": "apply_schema",
                "message": "No hay un cluster alcanzable. ¿Provisionaste el entorno (paso 1)?",
            },
        )
    # Sin las DNAT, la plataforma no llega al cluster privado: el template y el
    # import terminaban en un timeout de conexión que no decía por qué.
    faltan = _dnat_faltantes(_direcciones_del_state(tfstate.read_state(terraform_dir)), beats=False)
    if faltan:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "stage": "dnat_faltante",
                "message": "El entorno no tiene las reglas DNAT de "
                           + ", ".join(_DNAT_DE.get(n, n) for n in faltan)
                           + ": sin ellas la plataforma no llega al cluster (que es privado). "
                             "Crealas con «Crear reglas DNAT» y volvé a aplicar.",
            },
        )
    # Tras un F5 el body se rearma desde /terraform/status, sin la password.
    # Este endpoint no pasa por `_fill_obs_creds`; la del cluster está en el
    # teardown o en el state. Sin esto, el template y los dashboards fallaban
    # con mensajes que culpaban al cluster ("rechazó el template").
    if not request.opensearch_password:
        request.opensearch_password = _stored_opensearch_password(terraform_dir)
    if not request.opensearch_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"stage": "apply_schema",
                    "message": "No tengo la password de OpenSearch del cluster: reingresá por "
                               "Pipeline → Desplegar, o cargala en el paso 3."})

    # Run de Actividad: cada sub-paso queda registrado con su resultado. Antes
    # todo esto era best-effort con un print() y no había forma de saber después
    # si el template se aplicó o si los dashboards se importaron.
    run = runs.start("schema", detail=", ".join(
        sorted({c.slug for c in request.cases} if request.cases
               else {request.pipeline_slug or _slug_from_index(request.opensearch_index)})))

    index_template_applied = False
    try:
        index_template_applied = _apply_index_templates(request, cluster)
        runs.step(run, "Index template", index_template_applied,
                  "" if index_template_applied else "el cluster rechazó el template")
    except Exception as exc:  # noqa: BLE001
        print(f"[apply-schema] index template falló (best-effort): {exc!r}")
        runs.step(run, "Index template", False, repr(exc)[:300])

    # (slug, fields, index_name) por caso. Predefinidos usan su spec; custom (sin
    # spec) auto-genera el dashboard de sus campos detectados.
    if request.cases:
        targets = [(c.slug, c.fields, c.index_name) for c in request.cases]
    else:
        slug = request.pipeline_slug or _slug_from_index(request.opensearch_index)
        targets = [(slug, request.fields, request.opensearch_index)]

    os_base = _os_base(cluster, request.https_enabled)
    os_user = request.opensearch_user or "admin"
    # Qué plugins hay: lo usan el chat (PPL 3) y la vista del entorno.
    _registrar_capacidades(cluster, os_user, request.opensearch_password,
                           request.https_enabled, terraform_dir, run)

    dashboards_imported = False
    gmin = gmax = None
    for s, flds, idx in targets:
        # Rango real de @timestamp del índice: adapta el timeRange del dashboard
        # (fraud 2017 abre en 2017) y alimenta la unión del time picker global.
        bounds = None
        try:
            bounds = _index_time_bounds(os_base, os_user, request.opensearch_password,
                                        index_pattern_from_name(idx) if idx else f"{s}-*")
        except Exception as exc:  # noqa: BLE001
            print(f"[apply-schema] bounds de '{s}' no disponibles (best-effort): {exc!r}")
        if bounds:
            gmin = bounds[0] if gmin is None else min(gmin, bounds[0])
            gmax = bounds[1] if gmax is None else max(gmax, bounds[1])
        try:
            if _import_dashboards(
                slug=s, cluster=cluster, password=request.opensearch_password,
                https_enabled=request.https_enabled, terraform_dir=terraform_dir,
                fields=flds, index_name=idx, time_bounds=bounds,
            ):
                dashboards_imported = True
                runs.step(run, f"Dashboards · {s}", True)
                # Lo que los SAs mejoraron y guardaron para este caso va encima.
                guardados = _cargar_dashboards_guardados(s, cluster, request.opensearch_password,
                                                         request.https_enabled, os_user)
                if guardados is not None:
                    runs.step(run, f"Dashboards guardados · {s}", guardados,
                              "" if guardados else "no se pudieron cargar")
                registry = _read_pipelines_registry(terraform_dir)
                if s in registry:
                    registry[s]["dashboards_imported"] = True
                    _write_pipelines_registry(terraform_dir, registry)
            else:
                runs.step(run, f"Dashboards · {s}", False, "el import no devolvió objetos")
        except Exception as exc:  # noqa: BLE001
            print(f"[apply-schema] import de dashboards '{s}' falló (best-effort): {exc!r}")
            runs.step(run, f"Dashboards · {s}", False, repr(exc)[:300])

    # Time picker global de Dashboards = UNIÓN de los rangos reales (min de mins, max
    # de maxes), para que Discover y dashboards nuevos arranquen sobre la serie aunque
    # los verticales tengan fechas distintas (fraud 2017 + otros 2025-2026). Fallback
    # a la ventana histórica.
    if dashboards_imported:
        try:
            if gmin is not None and gmax is not None:
                t_from, t_to = _epoch_ms_to_iso(gmin), _epoch_ms_to_iso(gmax)
            else:
                # Todavía sin datos (la ingesta es el paso siguiente): una ventana
                # por defecto. "Activar los plugins" la reajusta con los datos reales.
                t_from, t_to = "2025-07-01T00:00:00.000Z", "2026-07-02T00:00:00.000Z"
            if _timepicker_global(os_base, os_user, request.opensearch_password, t_from, t_to):
                print(f"[apply-schema] timepicker global → {t_from} .. {t_to}")
        except Exception as exc:  # noqa: BLE001
            print(f"[apply-schema] timepicker global no se pudo setear (best-effort): {exc!r}")

    # Capabilities (ml-commons / anomalías / forecast / alerting) se provisionan
    # en un paso separado (POST /api/v1/onboarding/provision-capabilities) DESPUÉS
    # de que Logstash ingiere datos: AD/forecast necesitan documentos en el índice.

    # Security Analytics para los casos que lo declaran (SIEM, FortiAnalyzer):
    # acá, antes de la ingesta, para que el detector vea todos los documentos.
    specs_seguridad = _specs_de_seguridad(terraform_dir)
    detectores_sa = 0
    for slug_t, _campos_t, index_name_t in targets:
        spec_sa = specs_seguridad.get(slug_t)
        if not spec_sa:
            continue
        try:
            res_sa = _provision_security_analytics(cluster, os_user, request.opensearch_password,
                                                   request.https_enabled, slug_t,
                                                   index_pattern_from_name(index_name_t), spec_sa,
                                                   terraform_dir, run)
            detectores_sa += len(res_sa.get("detectores") or {})
        except Exception as exc:  # noqa: BLE001
            print(f"[apply-schema] security-analytics '{slug_t}' falló: {exc!r}")
            runs.step(run, f"Security Analytics · {slug_t}", False, repr(exc)[:300])

    msg = "Index template aplicado" if index_template_applied else "El index template no se pudo aplicar"
    if dashboards_imported:
        msg += " · dashboards importados"
    if detectores_sa:
        msg += f" · Security Analytics ({detectores_sa} detector{'es' if detectores_sa != 1 else ''})"
    runs.finish(run, "complete" if index_template_applied else "error", detail=msg)
    audit.record("apply_schema", msg[:200])
    return ApplySchemaResponse(
        status="success" if index_template_applied else "partial",
        index_template_applied=index_template_applied,
        dashboards_imported=dashboards_imported,
        capabilities={},
        message=msg,
    )


class ProvisionCapabilitiesRequest(BaseModel):
    """Request del paso 3: provisionar capabilities (ml-commons / AD / forecast /
    alerting) sobre el cluster YA con datos ingeridos."""
    opensearch_password: str = Field(default="")
    opensearch_user: str = Field(default="admin")
    # None → el del deploy (como en el chat). Con True por defecto, un pedido
    # sin el dato iba por HTTPS a un cluster HTTP: todo fallaba por SSL y se
    # guardaba como fallado. Y el front, tras recargar, mandaba false aunque el
    # cluster fuera HTTPS.
    https_enabled: bool | None = Field(default=None, description="HTTPS para OpenSearch; sin el dato, el del deploy")
    slugs: list[str] = Field(default_factory=list, description="Slugs a provisionar (vacío = todos los que tienen bundle).")
    project_name: str = Field(default="log-analytics")
    force: bool = Field(default=False, description="Si True, tear down de artifacts existentes y recrea (para re-provisionar con modelo nuevo).")
    # Los plugins a aplicar, elegidos en la vista (de a uno). Vacío = todos
    # los que aplican, como antes.
    plugins: list[str] = Field(default_factory=list)
    # "Activar los plugins" (el paso 3): los de PLUGINS_RECOMENDADOS, sin
    # prender lo que se apagó en el paso 2 (eso lo hace elegir uno a mano).
    recomendados: bool = False


class ProvisionCapabilitiesResponse(BaseModel):
    """Response del paso 3."""
    status: str
    capabilities: dict = Field(default_factory=dict, description="Capabilities provisionadas por slug.")
    message: str = ""


def _indices_sin_deteccion(base: str, user: str, password: str, pattern: str,
                           spec: dict) -> "list[str] | None":
    """Los índices del caso que NO estaban entre los meses declarados del dataset
    (`security.meses`): los creó Logstash durante la ingesta, después de los
    detectores, y de esos Security Analytics solo evaluó los primeros minutos.
    None si no se pudo listar."""
    import seguridad

    esperados = set(seguridad.indices_mensuales(pattern, spec["meses"])) if spec.get("meses") else set()
    r = _os_req("GET", f"{base}/_cat/indices/{pattern}?format=json&h=index", user, password, timeout=15)
    if not _resp_ok(r):
        return None
    try:
        hay = {row.get("index") for row in (r.json() or []) if row.get("index")}
    except ValueError:
        return None
    return sorted(i for i in hay - esperados if not i.startswith("."))


def _revisar_meses_de_seguridad(cluster: dict, user: str, password: str, https_enabled: bool,
                                slugs: list[str], terraform_dir: Path, run: dict) -> None:
    """Después de la ingesta: ¿algún mes quedó sin detección? Un evento fuera de
    los meses declarados hace que Logstash cree ese índice sobre la marcha, y
    sin esto el hueco no se veía en ningún lado."""
    specs = _specs_de_seguridad(terraform_dir)
    registro = _read_security(terraform_dir)
    pipe_reg = _read_pipelines_registry(terraform_dir)
    base = _os_base(cluster, https_enabled)
    for slug in slugs:
        if slug not in specs or not registro.get(slug):
            continue
        indice = (pipe_reg.get(slug) or {}).get("index") or f"{slug}-%{{+YYYY.MM}}"
        extras = _indices_sin_deteccion(base, user, password, index_pattern_from_name(indice), specs[slug])
        if extras is None:
            runs.step(run, f"Security Analytics · {slug} · meses", False,
                      "no se pudieron listar los índices del caso para revisar la cobertura")
        elif extras:
            runs.step(run, f"Security Analytics · {slug} · meses", False, (
                f"{', '.join(extras)}: lo creó Logstash durante la ingesta, después de los detectores, "
                "así que Security Analytics no evaluó sus eventos. Sumá ese mes a security.meses del caso "
                "y volvé a iniciar la ingesta.")[:300])
        else:
            runs.step(run, f"Security Analytics · {slug} · meses", True,
                      "todos los meses del dataset tenían su índice antes que los detectores")


def _casos_a_activar(pedidos: "list[str] | None", pipe_reg: dict) -> list[str]:
    """Los casos de una activación: los pedidos o, sin pedido, los del entorno.
    Antes, sin pedido, eran TODOS los casos curados: en la ECS una activación
    así armó ciclo de vida, rollups y analistas de casos que no estaban
    desplegados. Los curados quedan solo para un entorno de antes del registro."""
    import capabilities as _caps

    return list(pedidos or []) or list(pipe_reg) or _caps.get_capability_slugs()


def _registro_con_apagados(pipe_reg: dict, slugs: list[str], apagados: set) -> dict:
    """El registro de la activación con lo apagado marcado en CADA caso que se
    activa, esté o no en el registro: cada paso mira `excluir` del caso, y uno
    que no estaba (un curado) se quedaba sin la marca y corría todo, aunque se
    hubiera pedido un solo plugin."""
    return {s: {**(pipe_reg.get(s) or {}),
                "excluir": sorted(set((pipe_reg.get(s) or {}).get("excluir") or []) | set(apagados))}
            for s in dict.fromkeys(list(pipe_reg) + list(slugs))}


@app.post(
    "/api/v1/onboarding/provision-capabilities",
    response_model=ProvisionCapabilitiesResponse,
    tags=["onboarding"],
    summary="Paso 3: provisiona capabilities (ml-commons / anomalías / forecast / alerting) tras la ingesta",
)
def provision_capabilities(request: ProvisionCapabilitiesRequest) -> ProvisionCapabilitiesResponse:
    """Provisiona el bundle de capabilities de los `slugs` indicados sobre el
    cluster YA provisionado y con datos ingeridos. Es el paso 3 del wizard (lo
    dispara el operador después de que Logstash corre), y es **idempotente**:
    detecta los IDs ya provisionados y los saltea.

    AD/forecast tienen un preflight de readiness del índice (campo presente +
    documentos); si el índice aún no tiene datos, se saltean con un `reason`
    claro en vez de fallar.
    """
    import capabilities as _caps

    audit.record("provision_capabilities", f"slugs={','.join(request.slugs or [])}")
    terraform_dir = _active_terraform_dir()
    cluster = _cluster_with_public_access(terraform_dir)
    if not cluster.get("public_endpoint") and not cluster.get("endpoint"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "stage": "provision_capabilities",
                "message": "No hay un cluster alcanzable. ¿Provisionaste el entorno (paso 1)?",
            },
        )
    if request.https_enabled is None:
        request.https_enabled = _read_https_enabled_from_state(terraform_dir)

    # Si el operador no envió password (ej. recargó la página y perdió el state
    # in-memory), leerla de las creds persistidas por el deploy.
    password = request.opensearch_password or _cluster_admin_password(terraform_dir)
    user = request.opensearch_user or "admin"

    pipe_reg = _read_pipelines_registry(terraform_dir)
    slugs = _casos_a_activar(request.slugs, pipe_reg)
    caps_result: dict = {}
    any_ok = False
    con_plugins = [s for s in slugs if _caps.get_capability_spec(s) is not None
                   or (pipe_reg.get(s, {}) or {}).get("fields")]
    # Solo los plugins pedidos: el resto queda apagado para este pedido. Lo que
    # se pide explícitamente deja de estar apagado (si se apagó en el paso 2).
    solo = set(PLUGINS_RECOMENDADOS) if request.recomendados else set(request.plugins or [])
    pedidos = set(solo)
    # El monitor de alertas vigila al detector: rehacer las anomalías se lleva
    # sus alertas (sin prenderlas donde se apagaron en el paso 2).
    if request.force and "anomalias" in solo and not request.recomendados:
        solo.add("alertas")
    apagados = (PLUGINS_APLICABLES - solo) if solo else set()
    if solo and not request.recomendados:
        cambio = False
        for s in slugs:
            e = pipe_reg.get(s)
            if e and set(e.get("excluir") or []) & pedidos:
                e["excluir"] = [x for x in e["excluir"] if x not in pedidos]
                cambio = True
        if cambio:
            _write_pipelines_registry(terraform_dir, pipe_reg)
    pide = lambda p: p not in apagados  # noqa: E731
    pipe_reg = _registro_con_apagados(pipe_reg, slugs, apagados)
    # Con una lista, `force` rehace solo lo pedido (cada plugin con el suyo):
    # bajar el caso entero se llevaba también lo que no se pidió.
    if request.force and not solo:
        _base = _os_base(cluster, request.https_enabled)
        if _base.rsplit("//", 1)[-1]:
            _teardown_orphans_by_name(_base, user, password)
            # Cada caso se baja una vez, acá, antes de crear nada. El agente y
            # los modelos son de todo el cluster y quedan anotados en cada caso:
            # bajándolos caso por caso, el segundo se llevaba el agente que
            # acababa de armar el primero.
            registro = _read_capabilities(terraform_dir)
            for s in con_plugins:
                if registro.get(s):
                    _teardown_slug_caps(_base, user, password, registro[s])
                    registro[s] = {}
            _write_capabilities(terraform_dir, registro)
    # Con una lista, el perfil, el reporte y la búsqueda reciben el `force`;
    # pronósticos, anomalías y alertas se bajan acá, porque el paso por caso
    # los saltea si sus ids están ("Rehacer" no los rehacía).
    if request.force and solo and not request.recomendados:
        _base = _os_base(cluster, request.https_enabled)
        if _base.rsplit("//", 1)[-1]:
            registro = _read_capabilities(terraform_dir)
            bajados = {s: _bajar_lo_pedido(_base, user, password, registro[s], solo)
                       for s in con_plugins if registro.get(s)}
            if any(bajados[s] != registro[s] for s in bajados):
                registro.update(bajados)
                _write_capabilities(terraform_dir, registro)
    # Run de Actividad: una fila por capability (chatbot, forecast, …) con su
    # motivo si no salió. El endpoint devuelve esto igual, pero se perdía en
    # cuanto el browser cerraba la pestaña.
    run = runs.start("capabilities", detail=", ".join(slugs))
    # Qué se está activando: los elegidos de a uno, o todos (la vista lo usa).
    run["plugins"] = sorted(solo) if request.plugins and not request.recomendados else None
    _asegurar_ppl_v3(cluster, user, password, request.https_enabled, terraform_dir, run,
                     _registrar_capacidades(cluster, user, password, request.https_enabled,
                                            terraform_dir, run))
    try:
        if pide("alertas"):
            _provisionar_canal(cluster, user, password, request.https_enabled, terraform_dir, run)
    except Exception as exc:  # noqa: BLE001 — sin canal, las alertas igual quedan en Alerting
        runs.step(run, "Canal de alertas", False, repr(exc)[:300])
    # El asistente, antes que los casos: los datos ya están ingestados, así que
    # con los modelos alcanza para armarlo con todas las fuentes. Antes esperaba
    # al primer caso entero (cola libre, backtests, anomalías, Security
    # Analytics): con un SIEM primero, eran minutos sin chat.
    agente_del_run = ""
    if con_plugins and pide("agente"):
        try:
            caps_result[con_plugins[0]] = _provision_capabilities(
                cluster, con_plugins[0], user, password, request.https_enabled,
                registrar_agente=False, solo_conversacional=True,
            )
            agente_del_run = _registrar_agente_del_run(cluster, user, password, request.https_enabled,
                                                       terraform_dir, caps_result, run, agente_del_run)
        except Exception as exc:  # noqa: BLE001 — el bucle lo vuelve a intentar
            print(f"[provision-capabilities] el asistente antes que los casos falló: {exc!r}")
    # Pronósticos y anomalías se arman sobre el rango de datos que hay, y los
    # dashboards abren sobre él: primero, que termine la ingesta.
    if pide("forecasting") or pide("anomalias"):
        _esperar_que_termine_la_ingesta(_os_base(cluster, request.https_enabled), user, password,
                                        pipe_reg, slugs, run)
    # Los datos ya están: los dashboards abren sobre su rango real (en la
    # puesta en marcha todavía no había datos y quedaba una ventana fija).
    try:
        rango = _ajustar_tiempo_de_dashboards(_os_base(cluster, request.https_enabled), user, password, terraform_dir, slugs)
        if rango:
            runs.step(run, "Rango de los dashboards", True, f"del {rango}")
    except Exception as exc:  # noqa: BLE001 — los dashboards igual andan, con la ventana de antes
        runs.step(run, "Rango de los dashboards", False, repr(exc)[:300])
    por_caso = {"agente", "forecasting", "anomalias", "alertas"}
    casos = [s for s in slugs if s in con_plugins and not por_caso <= apagados]

    def _un_caso(slug: str) -> dict:
        # Con el cluster saturado (Security Analytics procesando la ingesta) lo
        # que se lanza ahora se rechaza: primero, que haya lugar.
        _esperar_cluster_libre(_os_base(cluster, request.https_enabled), user, password)
        return _provision_capabilities(cluster, slug, user, password, request.https_enabled,
                                       registrar_agente=False,   # el force ya bajó todo, arriba
                                       apagados=apagados)

    # De a varios casos (eran 30 s cada uno, de a uno). Sin el asistente armado
    # arriba, de a uno: cada caso crearía sus modelos a la vez que el otro. Cada
    # tarea con el contexto del pedido (el usuario, su API key): un hilo nuevo
    # no lo hereda.
    import concurrent.futures
    import contextvars

    de_a = _CASOS_EN_PARALELO if (agente_del_run or not pide("agente")) else 1
    with concurrent.futures.ThreadPoolExecutor(max_workers=de_a) as pool:
        futuros = {pool.submit(contextvars.copy_context().run, _un_caso, s): s for s in casos}
        # Cada caso, apenas termina (la vista lo muestra mientras siguen los otros).
        for futuro in concurrent.futures.as_completed(futuros):
            slug = futuros[futuro]
            try:
                caps_result[slug] = futuro.result()
                if caps_result[slug]:
                    any_ok = True
                _guardar_estados(terraform_dir, slug, plugins_vista.estados_desde_resultado(caps_result[slug] or {}))
                for cap_name, cap in (caps_result[slug] or {}).items():
                    if isinstance(cap, dict) and "ok" in cap:
                        runs.step(run, f"{cap_name} · {slug}", cap.get("ok"),
                                  str(cap.get("reason", ""))[:300])
                # El asistente, apenas el primer caso deja los modelos (ver
                # `_registrar_agente_del_run`); a los siguientes, el mismo.
                if pide("agente"):
                    agente_del_run = _registrar_agente_del_run(cluster, user, password, request.https_enabled,
                                                               terraform_dir, caps_result, run, agente_del_run)
            except Exception as exc:  # noqa: BLE001
                print(f"[provision-capabilities] '{slug}' falló (best-effort): {exc!r}")
                caps_result[slug] = {"error": repr(exc)}
                runs.step(run, slug, False, repr(exc)[:300])
    # Por si el primero no pudo (sin modelos todavía): un último intento.
    if pide("agente"):
        _registrar_agente_del_run(cluster, user, password, request.https_enabled, terraform_dir,
                                  caps_result, run, agente_del_run)
    _base_analistas = _os_base(cluster, request.https_enabled)
    for slug in slugs:
        perfil = _perfil_de(slug, pipe_reg.get(slug) or {})
        if not perfil:
            continue
        indice = (pipe_reg.get(slug) or {}).get("index") or f"{slug}-%{{+YYYY.MM}}"
        _esperar_cluster_libre(_base_analistas, user, password)   # como los rollups
        try:
            res = _provisionar_perfil(_base_analistas, user, password, slug, index_pattern_from_name(indice),
                                      perfil, request.force)
        except Exception as exc:  # noqa: BLE001 — pieza de demo, no frena el paso
            res = {"ok": False, "reason": repr(exc)}
        runs.step(run, f"Perfil por entidad · {slug}", res["ok"], res["reason"][:300])
        _guardar_estados(terraform_dir, slug, {"perfil": plugins_vista.estado_simple(res)})
    for slug in slugs:
        enmascarados = _enmascarados_de(slug, pipe_reg.get(slug) or {})
        if not enmascarados:
            continue
        indice = (pipe_reg.get(slug) or {}).get("index") or f"{slug}-%{{+YYYY.MM}}"
        try:
            res = _provisionar_analista(_base_analistas, user, password, slug, index_pattern_from_name(indice),
                                        enmascarados, terraform_dir)
        except Exception as exc:  # noqa: BLE001 — es una pieza de demo, no frena el paso
            res = {"ok": False, "reason": repr(exc)}
        runs.step(run, f"Analista con datos enmascarados · {slug}", res["ok"], res["reason"][:300])
        _guardar_estados(terraform_dir, slug, {"analista": plugins_vista.estado_simple(res)})
    origen = plugins_vista.base_de_dashboards(_build_dashboards_url(cluster, request.https_enabled))
    for slug in slugs:
        did = (pipe_reg.get(slug) or {}).get("dashboard_id")
        if not did or not pide("reporte"):
            continue
        try:
            res = _provisionar_reporte(_base_analistas, user, password, slug, did, origen, request.force)
        except Exception as exc:  # noqa: BLE001 — pieza de demo
            res = {"ok": False, "reason": repr(exc)}
        runs.step(run, f"Reporte en PDF · {slug}", res["ok"], res["reason"][:300])
        e = plugins_vista.estado_simple(res)
        _guardar_estados(terraform_dir, slug, {"reporte": e and {**e, "id": res.get("id", "")}})
    for slug in slugs:
        entry = pipe_reg.get(slug) or {}
        indice = entry.get("index") or f"{slug}-%{{+YYYY.MM}}"
        _provisionar_el_paso_del_tiempo(_base_analistas, user, password, slug, index_pattern_from_name(indice),
                                        entry, request.force, terraform_dir, run)
    try:
        _provisionar_la_busqueda(cluster, user, password, request.https_enabled, terraform_dir,
                                 slugs, pipe_reg, request.force, run)
    except Exception as exc:  # noqa: BLE001 — la búsqueda no frena el resto
        runs.step(run, "Búsqueda híbrida", False, repr(exc)[:300])
    try:
        if pide("agente"):
            for que, nombre, motivo in _modelos_de_maas_al_dia(_os_base(cluster, request.https_enabled), user,
                                                               password, _read_capabilities(terraform_dir)):
                runs.step(run, f"Modelo {que} · {nombre}", not motivo,
                          motivo or "el conector pedía otro modelo de MaaS: quedó con el de la plataforma")
    except Exception as exc:  # noqa: BLE001 — el chat sigue como estaba
        runs.step(run, "Modelos de MaaS · al día", False, repr(exc)[:300])
    try:
        if pide("agente"):
            _rearmar_el_agente_si_cambio(cluster, user, password, request.https_enabled, terraform_dir, run)
    except Exception as exc:  # noqa: BLE001 — el chat sigue andando como estaba
        runs.step(run, "Asistente · al día", False, repr(exc)[:300])
    try:
        if pide("security_analytics"):
            _revisar_meses_de_seguridad(cluster, user, password, request.https_enabled,
                                        list(slugs), terraform_dir, run)
    except Exception as exc:  # noqa: BLE001 — es una revisión, no frena el paso
        print(f"[provision-capabilities] revisión de meses falló: {exc!r}")

    # Aplicando de a uno puede no haber pasado por los casos (un perfil, un
    # rollup): cuenta cualquier paso que salió bien.
    any_ok = any_ok or any(ev.get("type") == "step" and ev.get("ok") for ev in (run or {}).get("events") or [])
    msg = "Plugins provisionados" if any_ok else "No se provisionó ningún plugin"
    runs.finish(run, "complete" if any_ok else "error", detail=msg)
    return ProvisionCapabilitiesResponse(
        status="success" if any_ok else "partial",
        capabilities=caps_result,
        message=msg,
    )


class ChatTurno(BaseModel):
    """Un turno anterior de la conversación: lo que se preguntó, con qué consulta
    se contestó y qué se respondió. Es la memoria del chat."""
    pregunta: str = ""
    ppl: str = ""
    respuesta: str = ""


class PplChatRequest(BaseModel):
    """Request del chatbot PPL: pregunta en lenguaje natural sobre un tipo (slug)."""
    question: str = Field(..., min_length=1)
    slug: str = Field(default="transacciones-billetera")
    opensearch_password: str = Field(default="")
    opensearch_user: str = Field(default="admin")
    # None → se deriva del state (robusto tras un reload que perdió el flag en el front).
    https_enabled: bool | None = Field(default=None)
    # Los turnos anteriores de ESTE caso. Sin memoria, "¿cómo sabés que es por
    # la tardanza?" se procesaba como una pregunta nueva: se repetía la consulta
    # y el modelo inventaba una justificación.
    history: list[ChatTurno] = Field(default_factory=list, max_length=40)
    # Modo Investigar: varias consultas cruzadas en vez de una. Los "¿por qué?"
    # lo usan solos; esto lo pide para cualquier pregunta.
    investigar: bool = False
    # Lo que ya se sabe de lo que se pregunta (p. ej. "Explicar" un hallazgo:
    # la ventana de tiempo y la IP).
    contexto: str = Field(default="", max_length=500)
    # "Explicar" una anomalía (desde/hasta) o un hallazgo (solo desde: el
    # instante del evento), en UTC 'YYYY-MM-DD HH:MM:SS'. Con esto la respuesta
    # sale de las herramientas que comparan el intervalo contra el anterior.
    explicar_desde: str = Field(default="", max_length=30)
    explicar_hasta: str = Field(default="", max_length=30)
    # La conversación con el agente de OpenSearch (la guarda ml-commons).
    memory_id: str = Field(default="", max_length=100)
    # La hora del usuario (la del navegador): los datos están en UTC y el
    # dashboard muestra la hora local; las respuestas tienen que coincidir.
    # Minutos por delante de UTC (-180 en Argentina) y el nombre de la zona.
    utc_offset_min: int | None = Field(default=None, ge=-840, le=840)
    zona_horaria: str = Field(default="", max_length=60)


class PplChatResponse(BaseModel):
    answer: str
    ppl: str = ""
    result: dict = Field(default_factory=dict)
    # En una investigación, cada consulta con su resultado o su error.
    consultas: list[dict] = Field(default_factory=list)
    # Con el agente de OpenSearch: el gráfico que armó text to visualization y
    # la memoria de la conversación.
    vega: dict = Field(default_factory=dict)
    memory_id: str = ""
    # Lo que el agente buscó por significado antes de contar: [{tema, frases}].
    busquedas: list[dict] = Field(default_factory=list)


def _index_time_window(base: str, user: str, password: str, index_pattern: str):
    """(min, max) de @timestamp del índice como strings, o None. Best-effort: se usa
    para que el generador de PPL sepa de qué AÑO consultar cuando el usuario menciona
    un mes/período sin año (evita rangos vacíos fuera de la ventana del dataset)."""
    try:
        r = _os_req("POST", f"{base}/_plugins/_ppl", user, password,
                    json_body={"query": f"source={index_pattern} | stats min(@timestamp) as mn, max(@timestamp) as mx"},
                    timeout=15)
        if r is None or r.status_code != 200:
            return None
        rows = (r.json() or {}).get("datarows") or []
        if not rows or len(rows[0]) < 2 or rows[0][0] is None or rows[0][1] is None:
            return None

        def _fmt(v):
            s = str(v)
            if s.isdigit() and len(s) >= 12:   # epoch millis → fecha legible (UTC)
                try:
                    import datetime as _dt
                    return _dt.datetime.utcfromtimestamp(int(s) / 1000).strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    return s
            return s

        return (_fmt(rows[0][0]), _fmt(rows[0][1]))
    except Exception:
        return None


# ── El chat: memoria, honestidad y autocorrección ───────────────────────────
# Tres fallas vistas en una conversación real sobre reseñas: inventó un campo
# (`review_language`) en vez de decir que ese dato no está; tradujo "tardanza" a
# `review_score = 1` y quien redactaba —que no veía la consulta— afirmó que esas
# reseñas eran por la tardanza; y a "¿cómo sabés?" repitió la consulta e inventó
# una justificación, porque no tenía memoria.
_TURNOS_DE_MEMORIA = 4
_SIN_CONSULTA = "NO_QUERY"
_SIN_DATO = "NO_DATA"
# Ante un "¿por qué?" con texto libre: con el motor viejo, leer muestras; con
# PPL 3, primero agrupar los textos parecidos para CONTAR qué dicen (si no
# agrupan, `_conversar` cae a las muestras igual).
_D1_MUESTRA = (
    "(1) if there is a FREE-TEXT field, do NOT aggregate: return "
    "sample rows of it so they can be read, e.g. source=<index> | where <filters> and "
    "isnotnull(<text_field>) | fields <text_field> | head 30; ")
_D1_PATRONES = (
    "(1) if there is a FREE-TEXT field, group similar texts to COUNT what they say, e.g. "
    "source=<index> | where <filters> and isnotnull(<text_field>) | patterns <text_field> "
    "method=brain mode=aggregation | sort -pattern_count | head 10; ")


def _reglas_con(d1: str) -> str:
    return (
        "\n\nCONVERSATION RULES:\n"
        f"A. If the user asks HOW or WHY a previous answer was obtained, or asks about that "
        f"previous result itself instead of new data, output exactly {_SIN_CONSULTA}\n"
        f"B. If answering needs information that is NOT in FIELDS and NO field is related, output "
        f"exactly {_SIN_DATO}: <the missing information>. NEVER invent a field name. If a related "
        "field exists, answer with it instead.\n"
        "C. Use the CONVERSATION (if any) to resolve references like 'esas', 'ese puntaje', "
        "'and by month?'.\n"
        "D. WHY questions (reasons, causes, what went wrong, complaints, topics, what people say, "
        "or the language of a text): " + d1 + "(2) otherwise, if there are fields "
        "that explain the outcome (response, error or status codes, the failed step), aggregate the "
        "bad outcomes by them, e.g. source=<index> | where <failure condition> | stats count() as "
        "total by <code_field> | sort -total | head 10. Output NO_DATA only if no field relates."
    )


_REGLAS_DEL_CHAT = _reglas_con(_D1_MUESTRA)
_REGLAS_DEL_CHAT_V3 = _reglas_con(_D1_PATRONES)


def _reglas_del_chat(ppl_v3: bool) -> str:
    return _REGLAS_DEL_CHAT_V3 if ppl_v3 else _REGLAS_DEL_CHAT
# Una consulta de filas (sin `stats`, con `head`) trae texto para LEER, no un
# número: con el tope, la respuesta no manda miles de comentarios al modelo.
_MAX_FILAS_DE_MUESTRA = 50
_TEXTO_DE_MUESTRA = 300


def _memoria(historial: list[ChatTurno]) -> str:
    """Los últimos turnos, para el modelo: pregunta, consulta y respuesta."""
    turnos = [t for t in historial if (t.pregunta or "").strip()][-_TURNOS_DE_MEMORIA:]
    if not turnos:
        return ""
    return "CONVERSATION (oldest first):\n" + "\n---\n".join(
        f"Pregunta: {t.pregunta[:300]}\nConsulta PPL: {(t.ppl or '(ninguna)')[:500]}\n"
        f"Respuesta: {t.respuesta[:400]}" for t in turnos)


def _limpiar_ppl(texto: str | None) -> str:
    return (texto or "").replace("```ppl", "").replace("```", "").strip()


def _es_muestra(ppl: str) -> bool:
    """Trae filas para leer (sin agregar), no un número."""
    return (re.search(r"\|\s*stats\b", ppl, re.I) is None
            and re.search(r"\|\s*head\s+\d+", ppl, re.I) is not None)


def _con_tope(ppl: str) -> str:
    return re.sub(r"(\|\s*head\s+)(\d+)",
                  lambda m: m.group(1) + str(min(int(m.group(2)), _MAX_FILAS_DE_MUESTRA)),
                  ppl, flags=re.I)


# ── `patterns` (PPL 3): textos parecidos, agrupados y contados ───────────────
def _es_patrones(ppl: str) -> bool:
    return re.search(r"\|\s*patterns\b", ppl, re.I) is not None


_VARIABLE = re.compile(r"<\*>|<token\d+>")


def _grupos_utiles(result: dict) -> bool:
    """¿Agrupó de verdad? `patterns` está hecho para mensajes de máquina; sobre
    texto escrito por personas (reseñas) los grupos quedan de a uno o son puro
    `<*>`. Útil = algún grupo con más de un texto y al menos dos palabras fijas."""
    columnas = [c.get("name") for c in result.get("schema", [])]
    if "patterns_field" not in columnas or "pattern_count" not in columnas:
        return False
    i_grupo, i_cant = columnas.index("patterns_field"), columnas.index("pattern_count")
    for fila in result.get("datarows", []):
        try:
            cantidad = int(fila[i_cant])
        except (TypeError, ValueError, IndexError):
            continue
        fijas = [p for p in _VARIABLE.sub(" ", str(fila[i_grupo])).split() if len(p) > 1]
        if cantidad > 1 and len(fijas) >= 2:
            return True
    return False


def _muestra_en_vez_de_patrones(ppl: str) -> "str | None":
    """La misma consulta, leyendo filas del campo en vez de agruparlo."""
    m = re.match(r"(.*?)\|\s*patterns\s+([\w.@]+)", ppl, re.I | re.S)
    return f"{m.group(1).rstrip()} | fields {m.group(2)} | head 30" if m else None


def _prompt_de_patrones(pregunta: str, ppl: str, result: dict, memoria: str) -> str:
    """Contar qué dicen los grupos, en palabras, sin copiar los `<*>`."""
    import json as _json
    columnas = [c.get("name", "") for c in result.get("schema", [])]
    col = {n: columnas.index(n) for n in ("patterns_field", "pattern_count", "sample_logs") if n in columnas}
    grupos = []
    for fila in result.get("datarows", []):
        ejemplos = fila[col["sample_logs"]] if "sample_logs" in col else []
        ejemplos = ejemplos if isinstance(ejemplos, list) else [ejemplos]
        grupos.append({
            "grupo": str(fila[col["patterns_field"]])[:_TEXTO_DE_MUESTRA] if "patterns_field" in col else "",
            "cantidad": fila[col["pattern_count"]] if "pattern_count" in col else None,
            "ejemplos": [str(e)[:200] for e in ejemplos[:2]],
        })
    return (
        (memoria + "\n\n" if memoria else "")
        + f"Pregunta del usuario: {pregunta}\n"
        f"Consulta PPL que se ejecutó: {ppl}\n"
        f"Grupos de textos parecidos ({len(grupos)}), con cuántos textos tiene cada uno y ejemplos: "
        f"{_json.dumps(grupos, ensure_ascii=False)}\n\n"
        "Respondé en el MISMO idioma que el usuario: contá en palabras de qué hablan los 3 a 5 "
        "grupos más grandes, con su cantidad (separador de miles). En cada grupo, <*> marca lo que "
        "cambia de un texto a otro: no lo copies, explicalo. Citá entre comillas un ejemplo corto de "
        "los más grandes, en su idioma original. Los textos se agruparon por parecido de palabras, "
        "no por significado: si dos grupos dicen lo mismo, sumalos y decilo."
    )


# ── Investigar: varias consultas para un "¿por qué?" ────────────────────────
_MAX_CONSULTAS_DE_INVESTIGACION = 3
# Preguntas que piden entender algo (no contar): van a Investigar solas.
_POR_QUE = re.compile(
    r"\b(por\s*qu[eé]|a\s+qu[eé]\s+se\s+deb\w*|qu[eé]\s+caus\w*|qu[eé]\s+pas[oó]"
    r"|c[oó]mo\s+se\s+explica\w*|expl[ií]ca\w*|motivos?|raz[oó]n(es)?|a\s+qu[eé]\s+se\s+atribu\w*"
    r"|why|what\s+caus\w*|what\s+happened|explain\w*)\b", re.I)


def _es_por_que(pregunta: str) -> bool:
    return _POR_QUE.search(pregunta or "") is not None


def _plan_de_investigacion(texto: "str | None") -> list[str]:
    """Las consultas que propuso el modelo: un array JSON o, si no vino así, las
    líneas que empiezan con `source=`. Sin repetir y hasta tres."""
    import json as _json
    crudo = _limpiar_ppl(texto)
    consultas: list = []
    m = re.search(r"\[.*\]", crudo, re.S)
    if m:
        try:
            arr = _json.loads(m.group(0))
            consultas = [c for c in arr if isinstance(c, str)] if isinstance(arr, list) else []
        except ValueError:
            consultas = []
    if not consultas:
        consultas = crudo.splitlines()
    fuera: list[str] = []
    for c in consultas:
        c = c.strip().rstrip(",").strip().strip('"').strip()
        if c.lower().startswith("source=") and c not in fuera:
            fuera.append(c)
    return fuera[:_MAX_CONSULTAS_DE_INVESTIGACION]


def _prompt_de_investigacion(pregunta: str, hechas: list[dict], memoria: str, contexto: str) -> str:
    import json as _json
    partes = []
    for i, h in enumerate(hechas, 1):
        if h["ok"]:
            columnas = [c.get("name", "") for c in h["result"].get("schema", [])]
            filas = [[(str(v)[:200] if isinstance(v, str) else v) for v in fila]
                     for fila in h["result"].get("datarows", [])[:20]]
            partes.append(f"Consulta {i}: {h['ppl']}\nColumnas {columnas}: {_json.dumps(filas, ensure_ascii=False)}")
        else:
            partes.append(f"Consulta {i}: {h['ppl']}\nFalló: {h['error']}")
    return (
        (memoria + "\n\n" if memoria else "")
        + (f"Contexto: {contexto}\n" if contexto else "")
        + f"Pregunta del usuario: {pregunta}\n\n" + "\n\n".join(partes) + "\n\n"
        "Respondé en el MISMO idioma que el usuario, con un párrafo corto y hasta tres viñetas: qué "
        "muestra cada corte, con sus números (separador de miles), y la conclusión que los datos "
        "sostienen. Separá lo que los datos muestran de lo que no alcanzan a explicar: no inventes "
        "causas. Si una consulta falló, no la menciones salvo que haga falta para responder. No "
        "muestres JSON ni las consultas."
    )


def _investigar(pregunta: str, historial: list, campos: dict[str, str], predecir_ppl,
                predecir_llm, ejecutar, contexto: str = "") -> "PplChatResponse | None":
    """Hasta tres consultas que, juntas, expliquen un "¿por qué?", y una
    respuesta que las cruza. None si no hay plan o no corrió ninguna: entonces
    se contesta con una sola consulta, como siempre."""
    memoria = _memoria(historial)
    crudo = _limpiar_ppl(predecir_ppl(
        (memoria + "\n\n" if memoria else "")
        + (f"CONTEXT: {contexto}\n" if contexto else "")
        + f"INVESTIGATION: {pregunta}\n"
        "Output ONLY a JSON array with 2 or 3 PPL queries (strings), each starting with source=, "
        "that together explain it: break the outcome down by the most relevant fields in FIELDS, "
        "and compare it against the rest or against another period. If there is a FREE-TEXT field, "
        "one of them may read or group it. Use ONLY fields in FIELDS. If the question is about a "
        f"previous answer, or the information does not exist, follow the CONVERSATION RULES "
        f"({_SIN_CONSULTA} / {_SIN_DATO})."))
    if crudo.upper().startswith(_SIN_CONSULTA):
        return _sobre_lo_anterior(pregunta, historial, memoria, predecir_llm)
    if crudo.upper().startswith(_SIN_DATO):
        return _falta_el_dato(crudo, campos, pregunta, memoria, predecir_llm)
    consultas = _plan_de_investigacion(crudo)
    if len(consultas) < 2:
        return None
    hechas = []
    for c in consultas:
        c = _con_tope(c)
        ok, cuerpo = ejecutar(c)
        hechas.append({"ppl": c, "ok": bool(ok), "result": cuerpo if ok else {},
                       "error": "" if ok else str(cuerpo)[:300]})
    buenas = [h for h in hechas if h["ok"]]
    if not buenas:
        return None
    answer = predecir_llm(_prompt_de_investigacion(pregunta, hechas, memoria, contexto))
    return PplChatResponse(
        answer=answer or "No pude redactar la investigación: los datos están en el detalle.",
        ppl="\n".join(h["ppl"] for h in buenas), result=buenas[0]["result"], consultas=hechas)


def _prompt_de_muestra(pregunta: str, ppl: str, result: dict, memoria: str) -> str:
    """Leer las filas y responder con lo que dicen, sin extrapolar al total."""
    import json as _json
    filas = [[(str(v)[:_TEXTO_DE_MUESTRA] if isinstance(v, str) else v) for v in fila]
             for fila in result.get("datarows", [])]
    n = len(filas)
    columnas = [c.get("name", "") for c in result.get("schema", [])]
    return (
        (memoria + "\n\n" if memoria else "")
        + f"Pregunta del usuario: {pregunta}\n"
        f"Consulta PPL que se ejecutó: {ppl}\n"
        f"Filas de MUESTRA ({n}), columnas {columnas}: {_json.dumps(filas, ensure_ascii=False)}\n\n"
        "Leé las filas y respondé en el MISMO idioma que el usuario. Resumí qué dicen (temas, "
        "motivos, o el idioma si lo pregunta) indicando en cuántas de las filas aparece cada cosa "
        f"(por ejemplo: \"en 12 de {n}\"). Aclará que es una muestra de {n} filas y no el total, y "
        "no extrapoles porcentajes al total. Citá entre comillas una a tres frases cortas de "
        "ejemplo, en su idioma original. Si las filas no alcanzan para responder, decilo."
    )


def _prompt_de_respuesta(pregunta: str, ppl: str, result: dict, memoria: str) -> str:
    import json as _json
    return (
        (memoria + "\n\n" if memoria else "")
        + f"Pregunta del usuario: {pregunta}\n"
        f"Consulta PPL que se ejecutó: {ppl}\n"
        f"Resultado de la consulta (JSON): {_json.dumps(result, ensure_ascii=False)}\n\n"
        "Respondé la pregunta en el MISMO idioma que el usuario, en una o dos frases claras, con "
        "separador de miles en los números. Decí qué se midió según la consulta (por ejemplo: "
        "\"cuento las reseñas con puntaje 1\"). NO atribuyas causas, motivos ni significados que la "
        "consulta no mide: si la pregunta pide un porqué o un motivo y la consulta solo cuenta o "
        "agrupa, aclaralo. No muestres JSON ni la query."
    )


def _sobre_lo_anterior(pregunta: str, historial: list[ChatTurno], memoria: str,
                       predecir_llm) -> "PplChatResponse":
    """Una pregunta sobre la respuesta anterior: se explica la consulta que se
    usó, sin volver a consultar (y sin inventar una justificación)."""
    anterior = next((t for t in reversed(historial) if (t.pregunta or "").strip()), None)
    if anterior is None:
        return PplChatResponse(answer="No tengo una respuesta anterior en esta conversación para explicar.")
    respuesta = predecir_llm(
        memoria + "\n\n"
        f"El usuario pregunta sobre la respuesta anterior: {pregunta}\n\n"
        "Explicá, en su idioma y en pocas frases, qué consulta se ejecutó y qué mide realmente, y "
        "qué NO se puede concluir de ella. Si la respuesta anterior afirmó algo que la consulta no "
        "mide, reconocelo y corregilo. No inventes datos ni ejecutes nada nuevo.")
    return PplChatResponse(
        answer=respuesta or f"Esa respuesta salió de esta consulta: {anterior.ppl or '(ninguna)'}.",
        ppl=anterior.ppl or "")


def _etiquetas(campos: dict[str, str]) -> list[str]:
    """Cómo se llama cada campo para una persona (la etiqueta, no el path)."""
    fuera: list[str] = []
    for path, desc in campos.items():
        etiqueta = (desc or "").split(" — ")[0].split(" (in ")[0].strip() or path
        if etiqueta not in fuera:
            fuera.append(etiqueta)
    return fuera[:15]


def _falta_el_dato(salida: str, campos: dict[str, str], pregunta: str = "", memoria: str = "",
                   predecir_llm=None) -> "PplChatResponse":
    """El dato no está: se dice como en una conversación, con lo que sí hay.

    Era un texto fijo —el motivo en inglés entre paréntesis y la lista de
    paths técnicos— que se repetía igual cada vez que el usuario insistía."""
    motivo = salida.split(":", 1)[1].strip() if ":" in salida else ""
    hay = _etiquetas(campos)
    if predecir_llm is not None:
        texto = predecir_llm(
            (memoria + "\n\n" if memoria else "")
            + f"Pregunta del usuario: {pregunta}\n"
            f"Lo que falta en los datos: {motivo or '(no especificado)'}\n"
            f"Lo que sí tiene cada registro: {', '.join(hay) or '(sin campos)'}\n\n"
            "Respondé en el MISMO idioma que el usuario, conversacional, en una o dos frases: decí "
            "que ese dato no está y ofrecé una o dos preguntas concretas que SÍ se pueden responder "
            "con lo que hay. Si en la conversación ya dijiste que no está y el usuario insiste, no "
            "repitas lo mismo: explicá por qué no alcanza y proponé otro camino. No inventes datos.")
        if texto:
            return PplChatResponse(answer=texto)
    return PplChatResponse(answer=(
        "Ese dato no está en los datos"
        + (f" ({motivo})" if motivo else "")
        + (f". Lo que sí tiene cada registro: {', '.join(hay)}." if hay else ".")))


def _conversar(pregunta: str, historial: list[ChatTurno], campos: dict[str, str],
               predecir_ppl, predecir_llm, ejecutar, investigar: bool = False,
               contexto: str = "") -> "PplChatResponse":
    """La conversación, sin HTTP ni cluster: `predecir_ppl(prompt)` y
    `predecir_llm(prompt)` devuelven texto (o None); `ejecutar(ppl)` devuelve
    `(True, {schema, datarows})` o `(False, error)`. Un "¿por qué?" (o el modo
    Investigar) se contesta con varias consultas; si no sale, con una."""
    if investigar or _es_por_que(pregunta):
        investigado = _investigar(pregunta, historial, campos, predecir_ppl, predecir_llm,
                                  ejecutar, contexto)
        if investigado is not None:
            return investigado
    memoria = _memoria(historial)
    prompt = (memoria + "\n\nPREGUNTA ACTUAL: " + pregunta) if memoria else pregunta
    if contexto:
        prompt += f"\nCONTEXT: {contexto}"
    ppl = _limpiar_ppl(predecir_ppl(prompt))
    if ppl.upper().startswith(_SIN_CONSULTA):
        return _sobre_lo_anterior(pregunta, historial, memoria, predecir_llm)
    if ppl.upper().startswith(_SIN_DATO):
        return _falta_el_dato(ppl, campos, pregunta, memoria, predecir_llm)
    if not ppl.lower().startswith("source="):
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail={"stage": "ppl_chat",
                                    "message": "No pude generar una consulta PPL válida a partir de la pregunta.",
                                    "ppl": ppl})
    ppl = _con_tope(ppl)
    ok, cuerpo = ejecutar(ppl)
    if not ok:
        # Un reintento, con el error delante: el caso típico es un campo que no
        # existe. Si la información no está, el modelo lo dice (NO_DATA).
        segundo = _limpiar_ppl(predecir_ppl(
            prompt + f"\n\nThe query `{ppl}` failed: {str(cuerpo)[:300]}\n"
            "Fix it using ONLY the fields listed in FIELDS. If the information does not exist "
            f"in those fields, output exactly {_SIN_DATO}: <the missing information>."))
        if segundo.upper().startswith(_SIN_DATO):
            return _falta_el_dato(segundo, campos, pregunta, memoria, predecir_llm)
        if segundo.lower().startswith("source="):
            ppl = _con_tope(segundo)
            ok, cuerpo = ejecutar(ppl)
        if not ok:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                detail={"stage": "ppl_chat",
                                        "message": f"El PPL no se pudo ejecutar: {str(cuerpo)[:300]}",
                                        "ppl": ppl})
    if _es_patrones(ppl) and not _grupos_utiles(cuerpo):
        # Los textos no se dejaron agrupar (típico de reseñas): se leen muestras.
        muestra = _muestra_en_vez_de_patrones(ppl)
        if muestra:
            ok_m, cuerpo_m = ejecutar(muestra)
            if ok_m:
                ppl, cuerpo = muestra, cuerpo_m
    result = cuerpo
    # Un "¿por qué?" o "¿de qué se quejan?" trae grupos o filas: se cuentan los
    # grupos, las filas se leen.
    armar = (_prompt_de_patrones if _es_patrones(ppl)
             else _prompt_de_muestra if _es_muestra(ppl) else _prompt_de_respuesta)
    answer = predecir_llm(armar(pregunta, ppl, result, memoria))
    return PplChatResponse(answer=answer or f"Resultado: {result['datarows']}", ppl=ppl, result=result)


@app.post("/api/v1/capabilities/ppl-chat", response_model=PplChatResponse, tags=["capabilities"])
def ppl_chat(request: PplChatRequest) -> PplChatResponse:
    """Chatbot PPL orquestado en el BACKEND (no un agente ml-commons: las tools nativas
    rompen con estos docs). 3 pasos, todos ya probados:
      1. modelo `platform-ppl` (`_predict`) traduce la pregunta a PPL,
      2. `POST /_plugins/_ppl` ejecuta el PPL → resultado REAL,
      3. modelo `platform-llm` frasea el resultado en lenguaje natural.
    Nunca inventa: si el PPL no ejecuta, devuelve el error + el PPL generado.
    """
    import json as _json

    terraform_dir = _active_terraform_dir()
    cluster = _cluster_with_public_access(terraform_dir)
    if not cluster.get("public_endpoint") and not cluster.get("endpoint"):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={"stage": "ppl_chat", "message": "No hay un cluster alcanzable."})
    password = request.opensearch_password or _cluster_admin_password(terraform_dir)
    user = request.opensearch_user or "admin"
    https = (request.https_enabled if request.https_enabled is not None
             else _read_https_enabled_from_state(terraform_dir))
    base = _os_base(cluster, https)

    registry = _read_capabilities(terraform_dir)
    ids = registry.get(request.slug, {})
    ppl_model, llm_model = _modelos_del_entorno(registry, request.slug) or (None, None)
    if not ppl_model or not llm_model:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"stage": "ppl_chat",
                                    "message": "El chatbot no está provisionado para este tipo: activalo con «Activar los plugins» (paso 3)."})

    # 1) NL → PPL. Pasamos el system_prompt del SLUG elegido (índice + campos + reglas)
    # para que el modelo apunte al vertical correcto. Sin esto, el _predict directo usa
    # el default del connector (que quedó con OTRO vertical) y responde sobre el índice
    # equivocado. El agente/DevTools no tiene el problema: cada PPLTool pasa su prompt.
    import agente_chat
    import capabilities as caps
    zona = agente_chat.aviso_de_zona(request.utc_offset_min, request.zona_horaria)
    predict_params: dict = {"prompt": request.question}
    # Por `_resolve_capability_spec` y no por `_CAPABILITY_SPECS`: ese dict solo
    # tiene los verticals del repo, así que un caso creado desde el Builder se
    # quedaba sin system_prompt y el chat respondía sobre el índice de otro.
    _spec = _resolve_capability_spec(request.slug, base, user, password, terraform_dir)
    # PPL 3 (Calcite): lo que detectó F0. Un entorno de antes de la detección
    # se detecta acá, una vez (dos GET de metadatos), y queda guardado.
    feats = (_read_cluster_features(terraform_dir)
             or _registrar_capacidades(cluster, user, password, https, terraform_dir) or {})
    ppl_v3 = bool(feats.get("ppl_v3"))
    if _spec:
        index_pattern = _spec.get("index_pattern", f"{request.slug}*")
        _sp = caps.build_ppl_system_prompt(
            index_pattern,
            _spec.get("operations", []),
            _spec.get("fields", {}),
            _spec.get("success_code", ""),
            _spec.get("label", request.slug),
            ppl_v3=ppl_v3,
        )
        # Ventana temporal real del índice → el modelo elige el AÑO correcto cuando el
        # usuario menciona un mes/período sin año (evita rangos vacíos).
        tw = _index_time_window(base, user, password, index_pattern)
        if tw:
            _sp += (
                f"\n\nDATA TIME WINDOW: @timestamp ranges from {tw[0]} to {tw[1]}. "
                "If the user names a month or period without a year, choose the year that falls within this window."
            )
        _sp += _reglas_del_chat(ppl_v3)
        if zona:
            _sp += f"\n\nUSER TIME ZONE: {zona}"
        predict_params["system_prompt"] = _sp.replace("\n", "\\n")

    def _predecir_ppl(prompt: str):
        return _ml_predict(base, user, password, ppl_model, {**predict_params, "prompt": prompt})

    def _predecir_llm(prompt: str):
        return _ml_predict(base, user, password, llm_model, {"prompt": prompt + (f"\n\n{zona}" if zona else "")})

    def _ejecutar(ppl: str):
        r = _os_req("POST", f"{base}/_plugins/_ppl", user, password, json_body={"query": ppl}, timeout=30)
        if r is None or r.status_code != 200:
            return False, (getattr(r, "text", "") or "sin respuesta del cluster")[:600]
        body = r.json()
        return True, {"schema": body.get("schema", []), "datarows": body.get("datarows", [])}

    indice = (_spec or {}).get("index_pattern", f"{request.slug}*")
    if request.explicar_desde:
        r = _explicar_con_herramientas(base, user, password, indice, (_spec or {}).get("pattern_field", ""),
                                       request.question, request.contexto,
                                       request.explicar_desde, request.explicar_hasta, _predecir_llm)
        if r is not None:
            return r
    else:
        import herramientas_chat as hc
        tipo = hc.pide_listado(request.question)
        if tipo:
            r = _listar_alertas_o_anomalias(base, user, password, tipo, ids, request.question, _predecir_llm)
            if r is not None:
                return r

    # La pregunta va al agente de OpenSearch: decide si consulta datos,
    # documentos o los dos, y guarda la conversación. Si el entorno no tiene
    # agente o falla, el camino de antes (consultas armadas desde acá).
    if ids.get("agent_id"):
        r = _conversar_con_el_agente(base, user, password, ids["agent_id"], request,
                                     (_spec or {}).get("label", request.slug), indice)
        if r is not None:
            return r
    return _conversar(request.question, request.history, (_spec or {}).get("fields", {}),
                      _predecir_ppl, _predecir_llm, _ejecutar,
                      investigar=request.investigar, contexto=request.contexto)


def _conversar_con_el_agente(base: str, user: str, password: str, agente: str, request: "PplChatRequest",
                             fuente: str, indice: str) -> "PplChatResponse | None":
    """`_execute` del agente conversacional; de sus trazas salen las consultas
    (tabla y gráfico) y los documentos. None si el agente no contestó."""
    import agente_chat

    params = {"question": agente_chat.pregunta_para_el_agente(
        request.question, fuente, indice, request.contexto,
        agente_chat.aviso_de_zona(request.utc_offset_min, request.zona_horaria))}
    if request.memory_id:
        params["memory_id"] = request.memory_id

    def preguntar(params: dict) -> "tuple[dict, dict] | None":
        r = _os_req("POST", f"{base}/_plugins/_ml/agents/{agente}/_execute", user, password,
                    json_body={"parameters": params}, timeout=240)
        if not _resp_ok(r):
            print(f"[ppl-chat] el agente no contestó ({_resp_motivo(r)}): sigo sin él")
            return None
        try:
            salida = agente_chat.respuesta(r.json())
        except ValueError:
            return None
        if not salida["respuesta"]:
            return None
        trazas: list = []
        if salida["parent_interaction_id"]:
            rt = _os_req("GET", f"{base}/_plugins/_ml/memory/message/{salida['parent_interaction_id']}/traces",
                         user, password, timeout=30)
            try:
                trazas = (rt.json() or {}).get("traces") or [] if _resp_ok(rt) else []
            except ValueError:
                trazas = []
        return salida, agente_chat.de_las_trazas(trazas)

    hecho = preguntar(params)
    if hecho is None:
        return None
    salida, leido = hecho
    # Con el nodo saturado OpenSearch rechaza la búsqueda y el PPLTool ve "all
    # shards failed": el agente contestaba "no pude obtener los datos". Se
    # espera a que baje la cola y se pregunta una vez más, en la misma
    # conversación.
    if agente_chat.fallo_por_carga(leido["consultas"]):
        print("[ppl-chat] las consultas fallaron por carga del cluster: espero y reintento una vez")
        _esperar_cluster_libre(base, user, password, max_s=_ESPERA_REINTENTO_CHAT_S)
        otra = preguntar({**params, "memory_id": salida["memory_id"]} if salida["memory_id"] else params)
        if otra is not None:
            salida, leido = otra
    buena = agente_chat.ultima_buena(leido["consultas"])
    resultado = (buena or {}).get("result") or {}
    # Sin el gráfico: text to visualization es otro llamado al LLM (~4 s) y se
    # pide aparte (/capabilities/visualizar), así la respuesta no lo espera.
    return PplChatResponse(answer=salida["respuesta"], ppl=(buena or {}).get("ppl", ""), result=resultado,
                           consultas=leido["consultas"] if len(leido["consultas"]) > 1 else [],
                           memory_id=salida["memory_id"],
                           busquedas=[b for b in leido.get("busquedas") or [] if b.get("frases")])


class VisualizarRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000)
    ppl: str = Field(..., min_length=1, max_length=4000)
    result: dict = Field(default_factory=dict)


@app.post("/api/v1/capabilities/visualizar", tags=["capabilities"])
def visualizar(request: VisualizarRequest) -> dict:
    """El gráfico de una respuesta del asistente, armado por el agente de text
    to visualization de OpenSearch. Se pide después de mostrar la respuesta."""
    base, user, password = _cluster_del_entorno("visualizar")
    return {"vega": _visualizar(base, user, password, request.question, request.ppl, request.result) or {}}


_AGENTE_T2VEGA: dict[str, str] = {}


def _visualizar(base: str, user: str, password: str, pregunta: str, ppl: str, resultado: dict) -> "dict | None":
    """El gráfico de la respuesta, armado por el agente de text to visualization
    de OpenSearch (Vega-Lite). None si no hay agente, si el resultado no da
    para un gráfico (una fila) o si no devolvió una especificación válida."""
    import text2viz

    if not ppl or len(resultado.get("datarows") or []) < 2:
        return None
    if base not in _AGENTE_T2VEGA:
        ids = _search_ids(base, user, password, "/_plugins/_ml/agents/_search", text2viz.AGENTE)
        if not ids:
            return None
        _AGENTE_T2VEGA[base] = ids[0]
    r = _os_req("POST", f"{base}/_plugins/_ml/agents/{_AGENTE_T2VEGA[base]}/_execute", user, password, timeout=120,
                json_body={"parameters": text2viz.parametros(pregunta, ppl, resultado)})
    if not _resp_ok(r):
        print(f"[text2viz] {_resp_motivo(r)}")
        return None
    try:
        return text2viz.especificacion(r.json())
    except ValueError:
        return None


def _provisionar_text2viz(base: str, user: str, password: str, api_key: str) -> dict:
    """Los agentes de text to visualization con el flow framework (plantilla
    oficial, con su propio modelo de MaaS sin razonamiento) y su configuración para OpenSearch
    Dashboards (`os_text2vega`, `os_text2vega_with_instructions`). Idempotente
    por nombre."""
    import capabilities as caps
    import text2viz

    ya = {n: (_search_ids(base, user, password, "/_plugins/_ml/agents/_search", n) or [None])[0]
          for n in (text2viz.AGENTE, text2viz.AGENTE_CON_INSTRUCCIONES)}
    if not all(ya.values()):
        # Su modelo, sin razonamiento (ver text2viz.build_connector).
        modelo = (_search_ids(base, user, password, "/_plugins/_ml/models/_search", text2viz.NOMBRE_DEL_MODELO) or [None])[0]
        if not modelo:
            cid = _ml_create(base, user, password, "/_plugins/_ml/connectors/_create",
                             text2viz.build_connector(api_key, caps.maas_connector_endpoint(), caps.maas_llm_model()),
                             "connector_id")
            rm = _os_req("POST", f"{base}/_plugins/_ml/models/_register", user, password, timeout=60, json_body={
                "name": text2viz.NOMBRE_DEL_MODELO, "function_name": "remote", "connector_id": cid,
                "description": "LLM de text to visualization"}) if cid else None
            try:
                datos = rm.json() if _resp_ok(rm) else {}
            except ValueError:
                datos = {}
            modelo = datos.get("model_id") or (_ml_wait_model(base, user, password, datos["task_id"])
                                               if datos.get("task_id") else None)
            if not modelo:
                return {"ok": False, "reason": f"no se pudo crear el modelo de text to visualization: {_resp_motivo(rm)}"}
        _os_req("POST", f"{base}/_plugins/_ml/models/{modelo}/_deploy", user, password, timeout=60)
        ok, estado_m = _ml_wait_deployed(base, user, password, modelo)
        if not ok:
            return {"ok": False, "reason": f"el modelo de text to visualization quedó {estado_m}"}
        rw = _os_req("POST", f"{base}/_plugins/_flow_framework/workflow?provision=true", user, password, timeout=60,
                     json_body=text2viz.build_workflow(modelo))
        # Con `provision=true` el flow framework contesta 202 (lo provisiona en
        # segundo plano), no 200/201.
        try:
            wid = (rw.json() or {}).get("workflow_id") if rw is not None and rw.status_code in (200, 201, 202) else None
        except ValueError:
            wid = None
        if not wid:
            return {"ok": False, "reason": f"flow framework: {_resp_motivo(rw)}"}
        estado = {}
        for _ in range(_ML_TASK_POLL_RETRIES):
            rs = _os_req("GET", f"{base}/_plugins/_flow_framework/workflow/{wid}/_status", user, password, timeout=20)
            try:
                estado = rs.json() if _resp_ok(rs) else {}
            except ValueError:
                estado = {}
            if estado.get("state") in ("COMPLETED", "FAILED"):
                break
            time.sleep(_ML_TASK_POLL_DELAY)
        if estado.get("state") != "COMPLETED":
            return {"ok": False, "reason": f"el workflow quedó {estado.get('state')}: {estado.get('error', '')}"[:300]}
        pasos = {x.get("workflow_step_id"): x.get("resource_id") for x in estado.get("resources_created") or []
                 if x.get("resource_type") == "agent_id"}
        ya = {text2viz.AGENTE: pasos.get("t2vega_agent"),
              text2viz.AGENTE_CON_INSTRUCCIONES: pasos.get("t2vega_instruction_based_agent")}
    for nombre, doc in text2viz.CONFIG.items():
        _os_req("PUT", f"{base}/.plugins-ml-config/_doc/{doc}", user, password, timeout=20,
                json_body={"type": "os_chat_root_agent", "configuration": {"agent_id": ya[nombre]}})
    return {"ok": True, "reason": "agentes t2vega listos (flow framework); en Dashboards: Visualize → Natural language"}


def _ml_tool(base: str, user: str, password: str, nombre: str, params: dict, timeout: int = 60):
    """Ejecuta una herramienta de ml-commons/skills (`_plugins/_ml/tools/_execute`)
    y devuelve su resultado (JSON si lo es, si no el texto), o None si falló."""
    import herramientas_chat as hc

    r = _os_req("POST", f"{base}/_plugins/_ml/tools/_execute/{nombre}", user, password,
                json_body={"parameters": {k: str(v) for k, v in params.items()}}, timeout=timeout)
    if not _resp_ok(r):
        print(f"[ppl-chat] herramienta {nombre}: {_resp_motivo(r)}")
        return None
    try:
        return hc.resultado_de_herramienta(r.json())
    except ValueError:
        return None


def _explicar_con_herramientas(base: str, user: str, password: str, indice: str, campo_de_patrones: str,
                               pregunta: str, contexto: str, desde: str, hasta: str,
                               predecir_llm) -> "PplChatResponse | None":
    """"Explicar" una anomalía o un hallazgo: qué cambió en ese intervalo respecto
    del anterior, medido por DataDistributionTool (todos los campos) y, si el caso
    declara su campo de patrones, LogPatternAnalysisTool. None si no hay nada que
    mostrar: entonces se responde como siempre, con consultas PPL."""
    import herramientas_chat as hc

    try:
        v = hc.ventanas(desde, hasta)
    except ValueError:
        return None
    comunes = {"index": indice, "timeField": "@timestamp"}
    distribucion = hc.cambios_de_distribucion(
        _ml_tool(base, user, password, "DataDistributionTool", {**comunes, **v, "size": 1000}))
    patrones: list[dict] = []
    if campo_de_patrones:
        patrones = hc.cambios_de_patrones(_ml_tool(base, user, password, "LogPatternAnalysisTool", {
            **comunes, "logFieldName": campo_de_patrones,
            "selectionTimeRangeStart": v["selectionTimeRangeStart"], "selectionTimeRangeEnd": v["selectionTimeRangeEnd"],
            "baseTimeRangeStart": v["baselineTimeRangeStart"], "baseTimeRangeEnd": v["baselineTimeRangeEnd"]}))
    if not distribucion and not patrones:
        return None
    answer = predecir_llm(hc.prompt_de_explicacion(pregunta, contexto, v, distribucion, patrones, campo_de_patrones))
    return PplChatResponse(answer=answer or "Lo que más cambió en ese intervalo está en el detalle.",
                           result=hc.tabla_de_cambios(distribucion, patrones, campo_de_patrones))


def _listar_alertas_o_anomalias(base: str, user: str, password: str, tipo: str, ids: dict,
                                pregunta: str, predecir_llm) -> "PplChatResponse | None":
    """"¿Qué alertas / anomalías hubo?": no están en el índice del caso, así que
    no salen de PPL. Las alertas del monitor del caso (SearchAlertsTool) o los
    resultados de su detector. None si el caso no tiene ese plugin."""
    import herramientas_chat as hc

    if tipo == "alertas" and ids.get("monitor_id"):
        texto = _ml_tool(base, user, password, "SearchAlertsTool", {
            "monitorId": ids["monitor_id"], "size": 10, "sortOrder": "desc", "sortString": "start_time"})
        if not isinstance(texto, str):
            return None
        alertas = hc.alertas_del_texto(texto)
        m = re.search(r"TotalAlerts=(\d+)", texto)
        total, tabla = (int(m.group(1)) if m else len(alertas)), hc.tabla_de_alertas(alertas)
    elif tipo == "anomalias" and ids.get("detector_id"):
        total, top, error = _top_anomalias(base, user, password, ids["detector_id"], 10)
        if error:
            return None
        tabla = hc.tabla_de_anomalias(top)
    else:
        return None
    if not total:
        nada = "No hay alertas de este caso." if tipo == "alertas" else "El detector de este caso no encontró anomalías."
        return PplChatResponse(answer=nada, result=tabla)
    answer = predecir_llm(hc.prompt_de_listado(pregunta, tipo, total, tabla))
    return PplChatResponse(answer=answer or f"Hay {total:,}.".replace(",", "."), result=tabla)


class DatasetPreviewResponse(BaseModel):
    slug: str
    lines: list[str] = Field(default_factory=list)


def _dataset_head(path: "Path", n: int) -> "list[str]":
    """Primeras N líneas de datos (no comentadas), truncadas a 1200 chars."""
    out: list[str] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            s = raw.rstrip("\n")
            if not s.strip() or s.lstrip().startswith("#"):
                continue
            out.append(s[:1200])
            if len(out) >= n:
                break
    return out


@app.get("/api/v1/datasets/{slug}/preview", response_model=DatasetPreviewResponse, tags=["datasets"])
def dataset_preview(slug: str, lines: int = 6) -> DatasetPreviewResponse:
    """Primeras N líneas de datos (no comentadas) del dataset bundleado del `slug` —
    para el panel 'qué va a hacer Logstash' durante el deploy. Resuelve la variante
    guión/guión_bajo del nombre (fintech es `fintech_transactions.log`). Si el tipo
    tiene VARIOS archivos (ej. el SIEM: `siem-fortigate.log`, `siem-cloudaudit.log`,
    …), hace glob de `<slug>-*.log` e INTERCALA líneas de cada uno, para que el preview
    refleje que ingiere varias fuentes. 404 si no hay ningún dataset para el tipo."""
    n = max(1, min(int(lines or 6), 20))
    # Resolver dataset_files desde el registro de verticales (source of truth).
    v = verticals.get_vertical(slug)
    ds_files = v.get("dataset_files", []) if v else []
    if ds_files and len(ds_files) == 1:
        single = _DATASETS_DIR / ds_files[0]
        if single.is_file():
            return DatasetPreviewResponse(slug=slug, lines=_dataset_head(single, n))
    if ds_files and len(ds_files) > 1:
        files = [(_DATASETS_DIR / f) for f in ds_files if (_DATASETS_DIR / f).is_file()]
        per_file = [_dataset_head(f, 3) for f in files]
        out: list[str] = []
        i = 0
        while len(out) < n and any(i < len(pf) for pf in per_file):
            for pf in per_file:
                if i < len(pf) and len(out) < n:
                    out.append(pf[i])
            i += 1
        return DatasetPreviewResponse(slug=slug, lines=out)
    # Fallback: resolver por slug (compat con verticales sin dataset_files).
    single = next(
        ((_DATASETS_DIR / f"{c}.log") for c in (slug, slug.replace("-", "_"))
         if (_DATASETS_DIR / f"{c}.log").is_file()),
        None,
    )
    if single is not None:
        return DatasetPreviewResponse(slug=slug, lines=_dataset_head(single, n))
    # Multi-archivo bajo el mismo tipo (ej. SIEM): glob e intercalar.
    files = sorted(_DATASETS_DIR.glob(f"{slug}-*.log")) or \
        sorted(_DATASETS_DIR.glob(f"{slug.replace('-', '_')}-*.log"))
    if not files:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail={"message": "sin dataset bundleado para este tipo"})
    per_file = [_dataset_head(f, 3) for f in files]   # hasta 3 por fuente
    out: list[str] = []
    i = 0
    while len(out) < n and any(i < len(pf) for pf in per_file):
        for pf in per_file:
            if i < len(pf) and len(out) < n:
                out.append(pf[i])
        i += 1
    return DatasetPreviewResponse(slug=slug, lines=out)


# Lo mínimo para que esta cuenta pueda desplegar, con el nombre que tiene el
# campo en ⚙ Configuración. En hosting multi-SA cada usuario tiene su propio
# archivo de settings: nada se hereda del admin, ni las AK/SK ni el bucket.
_CAMPOS_DE_CUENTA = [
    ("demo_bucket", "Bucket de demos y tfstate"),
    ("project_id", "Project ID"),
    ("vpc_id", "VPC"),
    ("subnet_id", "Subnet"),
    ("security_group_id", "Security group"),
    ("availability_zone", "Availability zone"),
]


def _faltantes_de_cuenta() -> list[str]:
    """Qué le falta a la cuenta actual para poder desplegar. Vacío = está lista.

    Un SA nuevo entra con la configuración en blanco y veía exactamente la misma
    pantalla que uno que ya desplegó y destruyó: "No tenés ningún entorno
    levantado", sin una palabra sobre lo que le falta ni sobre que su
    configuración es suya y no la del admin.
    """
    import maas_integrator as _mi

    valores = _mi.get_huawei_settings()
    faltan = [etiqueta for campo, etiqueta in _CAMPOS_DE_CUENTA if not valores.get(campo)]
    ak, sk = _mi.resolve_obs_creds()
    if not (ak and sk):
        faltan.insert(0, "Access Key / Secret Key de OBS")
    return faltan


@app.get(
    "/api/v1/terraform/status",
    response_model=TerraformStatusResponse,
    tags=["terraform"],
    summary="Indica si hay un entorno CSS activo (último terraform apply)",
)
def terraform_status() -> TerraformStatusResponse:
    """Indica si hay un entorno levantado POR LA PLATAFORMA.

    Dos condiciones, AMBAS necesarias:
      1. El marcador `.platform_deploy.json` existe (lo escribe el wizard al
         deployar). Sin marcador, NO reclamamos el entorno como propio —
         evita mostrar como "activo" un tfstate manual, leftover, o stale
         (cluster borrado a mano pero state sin refrescar).
      2. El tfstate existe y pesa ≥ 200 bytes (hay recursos reales).

    El frontend lo llama al cargar para renderizar "Mi Infraestructura".
    Si dice active=true, /destroy opera sobre un entorno real.
    """
    terraform_dir = _active_terraform_dir()

    marker = _read_platform_marker(terraform_dir)
    if marker is None or not tfstate.has_resources(terraform_dir):
        # Sin marcador (entorno no desplegado desde la app) o sin state real
        # → empty state. El operador solo ve lo que levantó con el wizard.
        #
        # Con una excepción que importa: si hay marcador —o sea, esta cuenta SÍ
        # desplegó— y el state remoto no se pudo leer, "no tenés ningún entorno"
        # es mentira. El cluster sigue vivo y facturando, y lo que pasó es que
        # las credenciales del bucket de state ya no sirven (rotarlas alcanza) o
        # el bucket no está. Es el modo de falla más engañoso que tiene la app.
        error = tfstate.error_remoto(terraform_dir) if marker is not None else ""
        return TerraformStatusResponse(active=False,
                                       state_error=error or None,
                                       missing_settings=_faltantes_de_cuenta())

    # Timestamp del deploy: preferimos el del marcador (momento exacto del deploy
    # por la plataforma); si no es parseable, caemos al mtime del propio marcador.
    # Antes se usaba el del tfstate, que con backend remoto no existe como
    # archivo — y el marcador es mejor fallback igual: se escribe al terminar el
    # deploy, mientras que el state se toca en cualquier operación.
    deployed_at_str = marker.get("deployed_at")
    try:
        deployed_at = datetime.fromisoformat(deployed_at_str) if deployed_at_str else None
    except (TypeError, ValueError):
        deployed_at = None
    if deployed_at is None:
        marker_file = terraform_dir / _PLATFORM_MARKER_NAME
        deployed_at = datetime.fromtimestamp(marker_file.stat().st_mtime, tz=timezone.utc)
    seconds_ago = max(0, int(time.time() - deployed_at.timestamp()))

    # `terraform output -json` para reconstruir los botones del banner
    # (Dashboards/Destruir) sin depender del state in-memory del browser.
    # Si falla (terraform CLI ausente, state corrupto, etc.) degradamos:
    # active=True con outputs None → banner muestra solo Destruir.
    outputs: dict[str, Any] = {}
    try:
        proc = subprocess.run(
            ["terraform", "output", "-json"],
            cwd=terraform_dir,
            env=tfstate.tf_env(),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            outputs = json.loads(proc.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as exc:
        print(f"[terraform_status] output -json falló ({exc!r}) — degradando a active=True sin outputs")

    def _pick(key: str) -> str | None:
        raw = outputs.get(key, {})
        if isinstance(raw, dict):
            val = raw.get("value")
            if isinstance(val, str) and val:
                return val
        return None

    # La URL de Dashboards se construye en Python desde el state + el
    # project_id del .env — NO se usa el output `dashboards_url` de
    # Terraform, que queda fijado a las vars del último apply (si el
    # project_id no estaba entonces, el output sale mal hasta redeploy).
    cluster = _cluster_with_public_access(terraform_dir)
    dashboards_url = _build_dashboards_url(cluster) or None

    # project_name: preferimos el del marcador (lo que el operador eligió al
    # deployar); luego el output de TF; y por último lo derivamos del nombre
    # del cluster ("${project_name}-opensearch").
    project_name = marker.get("project_name") or _pick("project_name")
    if not project_name:
        cluster_name = cluster.get("name", "")
        if cluster_name.endswith("-opensearch"):
            project_name = cluster_name[: -len("-opensearch")] or None
        elif cluster_name:
            project_name = cluster_name

    logstash = _read_css_resource_from_state(
        terraform_dir, "huaweicloud_css_logstash_cluster"
    )

    # Index template persistido en el deploy (lo muestra "Mi Infraestructura").
    artifact = _read_index_template_artifact(terraform_dir)

    # Pipelines corriendo en paralelo (registro persistido en el deploy).
    registry = _read_pipelines_registry(terraform_dir)
    import capabilities as _caps
    _curated_slugs = set(_caps.get_capability_slugs())
    # Qué pipelines activó Terraform de verdad. El registro local dice lo que
    # PEDIMOS; este output dice lo que quedó. Divergen cuando un apply falló a
    # medias, y hasta ahora ganaba el registro: la tarjeta decía "Ingestando"
    # igual. Si el output no está (terraform degradado), se usa el registro.
    activas_tf = None
    crudo = outputs.get("active_pipeline_names", {})
    if isinstance(crudo, dict) and isinstance(crudo.get("value"), list):
        activas_tf = {str(n) for n in crudo["value"]}
    # `available` / `unavailable`: lo que CSS dice de cada configuration file.
    # Una pipeline que no compila se veía igual que una en pausa.
    conf_estados = _estado_configuraciones(terraform_dir)
    pipelines = [
        {
            "slug": slug,
            "index": entry.get("index", ""),
            "obs_prefix": entry.get("obs_prefix", ""),
            # Sin configuración en el state y con el rechazo anotado: CSS no
            # la aceptó (no es que esté en pausa).
            "config_status": conf_estados.get(slug) or ("rechazada" if entry.get("config_rechazo") else ""),
            "config_error": "" if conf_estados.get(slug) else entry.get("config_rechazo", ""),
            "active": (f"pipeline-{slug}"[:32] in activas_tf) if activas_tf is not None
                      else bool(entry.get("start_ingestion", False)),
            "dashboards_imported": bool(entry.get("dashboards_imported", False)),
            # has_capabilities: el slug tiene spec curado (demo) O fields persistidos
            # (productivo) → el backend es la única fuente de verdad para el gate del
            # frontend (no más CAPABILITY_SLUGS hardcodeado).
            "has_capabilities": slug in _curated_slugs or bool(entry.get("fields")),
            # Para las tarjetas "Perfil por entidad" y "Accesos de demo": también
            # en un dataset nuevo (sale de sus campos), no solo en los de demo.
            "perfil": (_perfil_de(slug, entry) or {}).get("etiqueta", ""),
            "enmascarados": _enmascarados_de(slug, entry),
        }
        for slug, entry in registry.items()
    ]
    # `pipeline_conf` (lo reusa el redeploy tras un refresh) = la última
    # pipeline registrada.
    # Va enmascarado: este endpoint alimenta la vista del navegador y el `.conf`
    # lleva las credenciales de OBS embebidas. Si el front lo reenvía en un
    # redeploy, `_fill_obs_creds` las repone server-side (ver `unmask_conf`).
    last_conf = None
    if registry:
        last_conf = mask_conf(list(registry.values())[-1].get("pipeline_conf") or "") or None

    # dashboards_imported global = True si al menos una pipeline tiene dashboards.
    any_dashboards_imported = any(p.get("dashboards_imported", False) for p in pipelines)

    return TerraformStatusResponse(
        active=True,
        deployed_at=deployed_at.isoformat(),
        deployed_seconds_ago=seconds_ago,
        dashboards_url=dashboards_url,
        pipeline_conf=last_conf,
        project_name=project_name,
        opensearch_endpoint=cluster.get("endpoint") or None,
        opensearch_public_endpoint=cluster.get("public_endpoint") or None,
        logstash_endpoint=logstash.get("endpoint") or None,
        index_template_snippet=(artifact or {}).get("put_snippet"),
        index_template_name=(artifact or {}).get("template_name"),
        pipelines=pipelines,
        dashboards_imported=any_dashboards_imported,
        capabilities=_read_capabilities(terraform_dir),
        cluster_features=_read_cluster_features(terraform_dir) or None,
        security_analytics=_resumen_de_seguridad(terraform_dir),
        plugins=_plugins_de_la_vista(terraform_dir, registry, dashboards_url),
        catalogo=_catalogo_de_plugins(terraform_dir, registry),
        activando=_activando(),
        https_enabled=_read_https_enabled_from_state(terraform_dir),
    )


# Lo que se puede aplicar desde la vista Plugins (el orden es el del catálogo).
PLUGINS_APLICABLES = {"agente", "forecasting", "anomalias", "alertas", "perfil", "analista", "reporte",
                      "busqueda", "ciclo_de_vida", "rollup", "security_analytics"}
# Lo que luce en una demo. El ciclo de vida y el rollup se notan con meses de
# datos: se arman solo si se eligen.
PLUGINS_RECOMENDADOS = PLUGINS_APLICABLES - {"ciclo_de_vida", "rollup"}
_ORDEN_DEL_CATALOGO = ("agente", "forecasting", "anomalias", "alertas", "security_analytics", "perfil",
                       "analista", "busqueda", "reporte", "ciclo_de_vida", "rollup")


def _lo_que_aplica(slug: str, entry: dict, terraform_dir: Path) -> dict:
    """Qué plugins aplica la provisión a un caso, con lo mismo que usa ella (el
    spec del caso, su perfil, sus campos sensibles, su texto libre), sin tocar
    el cluster. El plan del paso 2 sale solo de los campos: en un caso curado
    no sabe de sus pronósticos (visto: Ventas con 3, el plan decía que no)."""
    import capabilities as _caps
    import ciclo_de_vida as cdv
    from index_template import index_pattern_from_name as _ip

    libre = {**(entry or {}), "excluir": []}
    fields = _campos_del_caso(slug, entry or {})
    spec = _caps_spec_de(slug) or (
        _caps.build_spec_from_fields(slug, _ip((entry or {}).get("index") or f"{slug}-%{{+YYYY.MM}}"), fields,
                                     (entry or {}).get("label") or slug) if fields else {})
    perfil, enmascarados = _perfil_de(slug, libre), _enmascarados_de(slug, libre)
    medidas = cdv.dimensiones_y_medidas(fields, spec)[1] if spec else []
    sa = slug in _specs_de_seguridad(terraform_dir) or bool((_read_security(terraform_dir).get(slug) or {}).get("detectores"))
    con_ad = bool(spec and _caps.features_de_anomalias(spec))
    return {"spec": spec, "perfil": perfil, "enmascarados": enmascarados,
            "seguridad": _specs_de_seguridad(terraform_dir).get(slug), "aplica": {
        "agente": bool(spec), "forecasting": bool(spec.get("forecasts")), "anomalias": con_ad, "alertas": con_ad,
        "security_analytics": sa, "perfil": bool(perfil), "analista": bool(enmascarados),
        "busqueda": bool(busqueda.campo_de_texto_libre(fields)), "reporte": bool((entry or {}).get("dashboard_id")),
        "ciclo_de_vida": True, "rollup": bool(medidas)}}


def _activando() -> "dict | None":
    """La activación de plugins en curso del usuario, si hay una: desde
    cuándo y cuáles (`plugins`: los elegidos de a uno; None, todos)."""
    rid = runs.running_id("capabilities")
    run = runs.get(rid) if rid else None
    return {"desde": run.get("created"), "plugins": run.get("plugins")} if run else None


def _catalogo_de_plugins(terraform_dir: Path, registry: dict) -> list[dict]:
    """Por plugin: en qué casos aplica (lo que decide la provisión) y en cuáles
    ya está aplicado (los registros, sin tocar el cluster). Lo usa la vista
    para elegir qué armar."""
    try:
        caps_reg, estados, seg = _read_capabilities(terraform_dir), _read_estados(terraform_dir), _read_security(terraform_dir)
        aplica: dict[str, list[str]] = {p: [] for p in _ORDEN_DEL_CATALOGO}
        aplicado: dict[str, list[str]] = {p: [] for p in _ORDEN_DEL_CATALOGO}
        for slug in registry:
            decide = _lo_que_aplica(slug, registry[slug] or {}, terraform_dir)["aplica"]
            ids, est = caps_reg.get(slug) or {}, estados.get(slug) or {}
            hecho = {
                "agente": bool(ids.get("agent_id")),
                "forecasting": bool(ids.get("forecaster_ids") or ids.get("forecaster_id")),
                "anomalias": bool(ids.get("detector_id")), "alertas": bool(ids.get("monitor_id")),
                "security_analytics": bool((seg.get(slug) or {}).get("detectores")),
                **{p: bool((est.get(p) or {}).get("ok")) for p in ("perfil", "analista", "reporte", "busqueda",
                                                                    "ciclo_de_vida", "rollup")},
            }
            # La búsqueda que al armarse resultó no aplicar (una categoría,
            # códigos cortos) no cuenta: si no, quedaba "sin activar" para siempre.
            busqueda_no_aplica = bool((est.get("busqueda") or {}).get("no_aplica"))
            for p in _ORDEN_DEL_CATALOGO:
                if decide.get(p) and not (p == "busqueda" and busqueda_no_aplica):
                    aplica[p].append(slug)
                if hecho.get(p):
                    aplicado[p].append(slug)
        return [{"plugin": p, "aplica": aplica[p], "aplicado": aplicado[p], "recomendado": p in PLUGINS_RECOMENDADOS}
                for p in _ORDEN_DEL_CATALOGO]
    except Exception as exc:  # noqa: BLE001 — sin catálogo, la vista igual anda
        print(f"[plugins] el catálogo no se pudo armar: {exc!r}")
        return []


def _registro_de_ejemplo(slugs: str) -> dict:
    """Los casos de demo pedidos como si estuvieran desplegados (con su
    dashboard), para la vista previa."""
    return {s: {"index": f"{s}-%{{+YYYY.MM}}", "dashboard_id": f"{s}-dashboard"}
            for s in slugs.split(",") if s and verticals.get_vertical(s) is not None}


@app.get("/api/v1/dev/catalogo-preview", tags=["dev"],
         summary="Vista previa del catálogo de plugins (casos de demo, sin cluster)")
def catalogo_preview(slugs: str = "") -> dict:
    import tempfile

    with tempfile.TemporaryDirectory() as vacio:
        return {"catalogo": _catalogo_de_plugins(Path(vacio), _registro_de_ejemplo(slugs))}


def _plugins_de_la_vista(terraform_dir: Path, registry: dict, dashboards_url: str) -> dict:
    """Las tarjetas de la vista Plugins, sin tocar el cluster. Una falla acá no
    puede tirar /terraform/status: la vista queda vacía y se dice en el log."""
    try:
        base = plugins_vista.base_de_dashboards(dashboards_url)
        caps_reg = _read_capabilities(terraform_dir)
        estados = _read_estados(terraform_dir)
        seguridad_reg = _read_security(terraform_dir)
        seguridad_specs = _specs_de_seguridad(terraform_dir)
        analistas = _read_analistas(terraform_dir)
        act = _activando()
        armando = set(act.get("plugins") or PLUGINS_RECOMENDADOS) if act else set()
        fuera: dict = {}
        for slug, entry in registry.items():
            ids = caps_reg.get(slug) or {}
            spec = _resolve_capability_spec(slug, terraform_dir=terraform_dir) if (ids or estados.get(slug)) else {}
            tarjetas = plugins_vista.mientras_se_arma(plugins_vista.tarjetas_del_caso(
                slug, entry=entry or {}, ids=ids, spec=spec, perfil=_perfil_de(slug, entry or {}),
                canal=(estados.get("_cluster") or {}).get("canal") or {},
                enmascarados=_enmascarados_de(slug, entry or {}), seguridad_reg=seguridad_reg.get(slug) or {},
                seguridad_spec=seguridad_specs.get(slug) or {}, estados=estados.get(slug) or {},
                analista_creado=slug in analistas, base=base,
                fields=(entry or {}).get("fields") or (verticals.get_vertical(slug) or {}).get("fields") or []),
                armando)
            if tarjetas:
                fuera[slug] = tarjetas
        if fuera:
            fuera["_cluster"] = plugins_vista.tarjetas_del_cluster(
                agente=any((ids or {}).get("agent_id") for ids in caps_reg.values()),
                text2viz=(estados.get("_cluster") or {}).get("text2viz") or {}, base=base,
                canal=(estados.get("_cluster") or {}).get("canal") or {},
                embeddings=(estados.get("_cluster") or {}).get("embeddings"))
        return fuera
    except Exception as exc:  # noqa: BLE001
        print(f"[plugins] la vista no se pudo armar: {exc!r}")
        return {}


@app.get("/api/v1/pipelines/health", tags=["terraform"],
         summary="¿Entraron documentos por cada pipeline?")
def pipelines_health() -> dict:
    """Documentos por pipeline: la prueba de que la ingesta funciona.

    Terraform "success" solo dice que la configuración se creó. Una pipeline
    puede no compilar, o compilar y quedarse poleando un prefijo vacío, y el
    resultado es el mismo cluster sin datos. El 9600 de Logstash no está
    expuesto (VPC privada), así que lo que se pregunta es el `_count` del índice.

    A demanda y no dentro de `/terraform/status`: ese endpoint se poléa y esto
    es una llamada de red por pipeline contra el cluster.
    """
    terraform_dir = _active_terraform_dir()
    registry = _read_pipelines_registry(terraform_dir)
    cluster = _cluster_with_public_access(terraform_dir)
    password = _cluster_admin_password(terraform_dir)
    base = _os_base(cluster, _read_https_enabled_from_state(terraform_dir))
    alcanzable = bool(base.rsplit("//", 1)[-1]) and bool(password)

    fuera = []
    for slug, entry in registry.items():
        patron = index_pattern_from_name(entry.get("index") or f"{slug}-*")
        docs = _index_doc_count(base, "admin", password, patron) if alcanzable else None
        fuera.append({"slug": slug, "index": patron, "docs": docs,
                      "active": bool(entry.get("start_ingestion", False))})
    return {"pipelines": fuera, "reachable": alcanzable}


@app.post(
    "/api/v1/terraform/destroy",
    response_model=TerraformDestroyResponse,
    tags=["terraform"],
    summary="Destruye los recursos del último deploy (FinOps: control de costos de demo)",
)
def terraform_destroy(request: TerraformDestroyRequest = Body(default_factory=TerraformDestroyRequest)) -> TerraformDestroyResponse:
    """Destroy con Terraform, protegido por el lock de deploy por-usuario."""
    _fill_obs_creds(request)
    with _deploy_guard():
        audit.record("destroy", "terraform destroy")
        run = runs.start("destroy", detail="terraform destroy")
        try:
            res = _terraform_destroy_impl(request)
        except Exception as exc:
            runs.step(run, "terraform destroy", False, str(exc)[:300])
            runs.finish(run, "error", detail=str(exc)[:200])
            raise
        runs.step(run, "terraform destroy", res.status != "error", res.message[:300])
        runs.finish(run, "complete" if res.status != "error" else "error",
                    detail=res.message[:200] or res.status)
        return res


def _terraform_destroy_impl(request: TerraformDestroyRequest) -> TerraformDestroyResponse:
    """Corre `terraform destroy -auto-approve -input=false` en terraform/.

    El provider necesita credenciales (AK/SK/password). Orden de resolución:
      1. Si el request trae creds → se escriben a `destroy.auto.tfvars.json`.
      2. Si no, se usa el `destroy.auto.tfvars.json` que persistió el deploy.
    `-input=false` evita que terraform se cuelgue pidiendo variables por stdin
    (causa del timeout de 600s): si faltan creds, falla rápido y claro.

    Si NO hay state significativo, devuelve status="noop" sin invocar terraform.
    """
    terraform_dir = _active_terraform_dir()
    if not terraform_dir.exists():
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Directorio terraform/ no encontrado",
        )

    # Guard noop: si el state no tiene recursos, no hay nada que destruir.
    if not tfstate.has_resources(terraform_dir):
        print("[terraform_destroy] state vacío → noop, no se invoca terraform")
        return TerraformDestroyResponse(
            status="noop",
            message="No hay entorno activo para destruir.",
        )

    # Si el frontend reenvió creds (entorno legacy sin creds persistidas),
    # las escribimos. Reusa el writer del deploy mapeando obs→hwc.
    if request.obs_access_key or request.obs_secret_key or request.opensearch_password:
        _write_destroy_creds(terraform_dir, request)

    creds_file = terraform_dir / _DESTROY_CREDS_NAME
    if not creds_file.exists():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "stage": "terraform_destroy",
                "message": (
                    "No hay credenciales para el teardown. El entorno se creó "
                    "antes de que se persistieran. Reingresá AK/SK + password "
                    "en el paso 3-4 del wizard y destruí desde ahí, o corré "
                    "`terraform destroy` a mano con las creds."
                ),
            },
        )

    # Antes de destruir el cluster: borrar los artefactos de capabilities por REST
    # (el cluster aún vive). Best-effort — si falla, el destroy del cluster los
    # elimina igual. Password del request (o vacío → los DELETE fallan sin romper).
    try:
        cluster = _cluster_with_public_access(terraform_dir)
        if cluster.get("public_endpoint") or cluster.get("endpoint"):
            pw = request.opensearch_password or _cluster_admin_password(terraform_dir)
            _teardown_capabilities(cluster, "admin", pw, https_enabled=False)
    except Exception as exc:  # noqa: BLE001
        print(f"[terraform_destroy] teardown de capabilities falló (best-effort): {exc!r}")

    # Un errored.tfstate tiene los recursos que el backend no conoce: sin
    # subirlo, el destroy no los ve y quedan facturando.
    ok_push, detalle_push = tfstate.push_errored_state(terraform_dir)
    if not ok_push:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"stage": "terraform_destroy",
                    "message": "Hay un state sin subir (errored.tfstate) y no se pudo "
                               "recuperar; el destroy no vería esos recursos. " + detalle_push})
    # Lo que un deploy cortado dejó en Huawei sin pasar al state: se adopta para
    # que el destroy también lo borre (si no, queda facturando).
    for ev in _recuperar_deploy_cortado(request, terraform_dir):
        print(f"[terraform_destroy] {ev.strip()}")
    print("[terraform_destroy] ejecutando terraform destroy -auto-approve -input=false...")
    result = subprocess.run(
        ["terraform", "destroy", "-auto-approve", "-input=false", "-no-color"],
        cwd=terraform_dir,
        env=tfstate.tf_env(),
        capture_output=True,
        text=True,
        timeout=900,
    )
    if result.returncode != 0:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "stage": "terraform_destroy",
                "message": result.stderr or result.stdout,
            },
        )
    # Borrar marcador + artifact del template + creds de teardown →
    # "Mi Infraestructura" vuelve a empty state y no quedan secrets en disco.
    _remove_platform_marker(terraform_dir)
    _remove_pipelines_registry(terraform_dir)
    _remove_capabilities(terraform_dir)
    for tmp in (_INDEX_TEMPLATE_ARTIFACT_NAME, _DESTROY_CREDS_NAME, "deploy.auto.tfvars.json",
                _CLUSTER_FEATURES_NAME, _SECURITY_REGISTRY_NAME):
        try:
            (terraform_dir / tmp).unlink(missing_ok=True)
        except OSError:
            pass
    print("[terraform_destroy] OK — entorno destruido")
    return TerraformDestroyResponse(
        status="success",
        message="Entorno destruido correctamente.",
    )