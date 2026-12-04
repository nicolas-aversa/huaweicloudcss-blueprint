"""La semántica de una tabla: etiquetas, roles, unidades y preguntas.

El perfilador decide todo lo que puede romper la pipeline —separador, tipos,
formato de fecha, decimales— mirando las filas. Lo que queda es lo que una
persona entiende de los datos y una regex no: que "Estado" es el resultado de
cada trabajo, que "Cliente" sirve para agrupar, que la columna 7 de un CSV sin
header son litros. Eso lo pone el LLM, y está armado para que **no pueda romper
nada**:

  * nunca toca un tipo, un formato de fecha ni el .conf (solo el nombre de las
    columnas de un CSV sin header, y ese nombre se valida y el filter se arma
    después con él);
  * cada cosa que devuelve se valida contra el perfil: roles del vocabulario,
    medidas solo sobre números, dimensiones solo donde la cardinalidad real lo
    permite, columnas que existen;
  * si falla, tarda o no hay API key, quedan las heurísticas por nombre (en
    castellano y en inglés) y el flujo sigue igual.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable

import modelos

# El modelo de la semántica NO es el del .conf. Acá no hace falta razonar: son
# etiquetas, roles y preguntas, todo validado después, y un error no rompe nada.
# glm-5.3 razona siempre (~95 s con 14 columnas). glm-5.2 sin thinking pasaba
# el tope con un dataset ancho (FortiAnalyzer, 88 columnas: 69 s) y el caso se
# quedaba sin roles; deepseek-v4.1-flash sin thinking lo contesta en 15 s con
# los mismos roles. La sintaxis del .conf sigue con glm-5.3 y thinking.
_MODELO = modelos.DEEPSEEK   # el default; el que va es `_modelo()`


def _modelo() -> str:
    """El del chat y el análisis: el elegido en ⚙ Configuración (o el default)."""
    from maas_integrator import get_chat_model
    return get_chat_model("llm")


# Tope del llamado: el paso 1 → 2 no puede quedar colgado por la semántica. Si
# el modelo no contesta en este tiempo, siguen las heurísticas.
_TIMEOUT_S = 60
_FILAS_DE_MUESTRA = 5
_MAX_ETIQUETA = 60
_MAX_UNIDAD = 12

_ROLES = ("primary_dimension", "success_indicator", "critical_indicator",
          "entity_id", "measure", "timestamp")
_NUMERICOS = ("integer", "float")
_NOMBRE_VALIDO = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
# "las facturas", "los trabajos de impresión": artículo (que da el género) más
# una o dos palabras. Cualquier otra cosa se descarta y quedan "los registros".
_FILAS = re.compile(
    r"^(los|las) [a-záéíóúüñ]{3,20}"
    # "de impresión" sí; "de cada mes" no: después del "de" va un sustantivo.
    r"( (de|del|de la) (?!(cada|un|una|los|las|el|la|todo|todos|todas)\b)[a-záéíóúüñ]{3,20})?"
    r"(?=$| )")
_SIN_HEADER = re.compile(r"^columna_\d+$")


@dataclass
class Resultado:
    fuente: str                                   # "llm" | "heuristica"
    preguntas: list[str] = field(default_factory=list)
    filas: str = ""                               # qué es cada fila: "las facturas"
    nota: str = ""                                # por qué no se usó el LLM


# ── El llamado ──────────────────────────────────────────────────────────────
_PROMPT = """Sos analista de datos. Te paso las columnas de un dataset (ya tipadas: \
los tipos NO se discuten) y unas filas de muestra. Devolvé SOLO un JSON así:

{{"columnas": {{"<nombre>": {{"etiqueta": "...", "rol": "...", "dimension": true, \
"unidad": "...", "sensible": false}}}}, "nombres": {{"<columna_N>": "<nombre_snake_case>"}}, \
"principales": {{"entidad": "<nombre>", "medida": "<nombre>", "critico": "<nombre>"}}, \
"falla": {{"campo": "<nombre>", "ok": ["..."]}}, \
"filas": "las <cosas>", "preguntas": ["..."]}}

- "etiqueta": cómo le diría una persona a la columna, en castellano, corta.
- "rol" (o null), uno de:
  primary_dimension = LA categoría principal para agrupar (una sola);
  success_indicator = el resultado de cada registro (estado, código de respuesta);
  critical_indicator = campo que solo aparece o importa cuando algo salió mal (código o motivo de error);
  entity_id = identifica a una entidad que se repite (cliente, usuario, equipo, trabajo);
  measure = número que se suma o promedia (monto, cantidad, duración);
  timestamp = la fecha del evento.
- "dimension": true si sirve para agrupar (pocos valores que se repiten).
- "unidad": solo para números, si se deduce (ml, kg, ms, ARS, %…); si no, null.
- "sensible": true si identifica a una persona o su cuenta (nombre, documento, \
email, teléfono, número de tarjeta o de cuenta, id de cliente o de paciente). Un \
analista sin permiso lo va a ver enmascarado.
- "nombres": SOLO para las columnas que se llaman columna_N, un nombre snake_case \
ASCII que diga qué son.
- "principales": de las columnas con ese rol, LA más importante para el negocio \
(o null si no hay): "entidad" = la entidad que conviene seguir en el tiempo y que \
se repite entre filas (el cliente, el usuario, el pozo, la IP de origen; nunca el \
id del propio registro); "medida" = el número principal (la facturación, la \
producción, los bytes transferidos: el volumen del negocio o del tráfico, \
nunca una duración, una latencia ni un contador técnico); "critico" = una columna \
que EXISTE y que solo tiene valor cuando algo salió mal (el error, el ataque, el \
motivo de la falla); si no hay ninguna así, null, y la falla va en "falla".
- "falla": SOLO si la señal de falla es un campo que está en TODOS los registros \
(un estado, un código de respuesta): su "campo" y cómo reconocer la falla con \
valores de valores_frecuentes, o "ok" (los valores que significan que salió \
bien; todo lo demás es falla) o "falla" (los que significan falla). Si no, null.
- "filas": qué es cada fila, en plural y con artículo: "las facturas", "los \
trabajos de impresión", "las transacciones". Si no se deduce, "los registros".
- "preguntas": 10 preguntas en castellano, **como se las harías a un colega en \
voz alta**, no como un título de reporte. Cada una tiene que poder contestarse \
con UNA operación sobre los datos (contar, sumar, promediar, máximo/mínimo, top \
N, por día) y mencionar una columna por su etiqueta. Podés filtrar por un valor \
real ("¿Cuántos trabajos terminaron en FALLIDO?"). Nada de "por qué", \
predicciones ni correlaciones, y nunca escribas la respuesta en la pregunta.

  Así SÍ: "¿Cuántas facturas hubo en cada País?" · "¿Qué Cliente compró más?" · \
"¿Cuánto vendimos por día?" · "¿Cuál es el promedio de Velocidad por Prensa?"
  Así NO: "¿Cuál es el total de FacturacionTotal por Country?" · "Distribución \
de registros por Estado" · "¿Cuál es el conteo de la dimensión Cliente?"

Columnas:
{columnas}

Filas de muestra:
{filas}
"""


def _payload_columnas(perfil) -> str:
    fuera = []
    for c in perfil.columnas:
        fuera.append({
            "nombre": c.nombre,
            "etiqueta_original": c.etiqueta,
            "tipo": c.tipo,
            "unidad": c.unidad,
            "valores_distintos": c.distintos,
            "valores_frecuentes": c.frecuentes[:6],
        })
    return json.dumps(fuera, ensure_ascii=False)


def _llamar_al_llm(prompt: str) -> str:
    from maas_integrator import _build_client, _chat

    client = _build_client().with_options(timeout=_TIMEOUT_S, max_retries=0)
    respuesta = _chat(
        client,
        model=_modelo(),
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
        temperature=0,
        extra_body={"chat_template_kwargs": {"thinking": False}},
    )
    return respuesta.choices[0].message.content or ""


def _json_de(texto: str) -> dict:
    """El objeto JSON de la respuesta, aunque venga con `<think>`, entre
    fences de Markdown o con una frase antes (glm-5.2 las usa pese al
    `response_format`)."""
    texto = re.sub(r"<think>.*?</think>", "", texto or "", flags=re.DOTALL)
    inicio, fin = texto.find("{"), texto.rfind("}")
    if inicio < 0 or fin < inicio:
        raise ValueError("la respuesta no trae un objeto JSON")
    datos = json.loads(texto[inicio:fin + 1])
    if not isinstance(datos, dict):
        raise ValueError("la respuesta no es un objeto JSON")
    return datos


def enriquecer(perfil, llamar: Callable[[str], str] | None = None) -> Resultado:
    """Pone la semántica sobre `perfil` (lo modifica) y devuelve las preguntas
    que propuso el LLM, todavía sin validar (eso es de `preguntas.armar`).

    `llamar` existe para los tests; en la app es el LLM de la plataforma.
    """
    filas = [l for l in perfil.lineas_datos if l.strip()][:_FILAS_DE_MUESTRA]
    prompt = _PROMPT.format(columnas=_payload_columnas(perfil),
                            filas="\n".join(filas))
    try:
        crudo = (llamar or _llamar_al_llm)(prompt)
        datos = _json_de(crudo)
    except Exception as exc:  # noqa: BLE001 — cualquier falla deja las heurísticas
        return Resultado("heuristica", nota=f"{type(exc).__name__}: {str(exc)[:160]}")
    aplicar(perfil, datos)
    preguntas = datos.get("preguntas")
    return Resultado("llm",
                     [str(p) for p in preguntas if isinstance(p, str)]
                     if isinstance(preguntas, list) else [],
                     filas=_filas_validas(datos.get("filas")))


def _filas_validas(filas: Any) -> str:
    """"las facturas" si el LLM dijo algo usable, o "" si no.

    Con artículo a propósito: es de donde sale el género para armar preguntas
    que suenen bien ("¿Cuántas facturas…?" y no "¿Cuántos facturas…?").
    """
    if not isinstance(filas, str):
        return ""
    limpio = " ".join(filas.strip().lower().split())
    # Se queda con el comienzo: el modelo suele describir de más ("las
    # facturas mensuales por país"), y descartar todo por eso dejaba las
    # preguntas diciendo "registros" al lado de una del LLM que decía "facturas".
    m = _FILAS.match(limpio)
    return m.group(0) if m else ""


# ── La validación ───────────────────────────────────────────────────────────
def _sin_tildes(texto: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", texto)
                   if not unicodedata.combining(ch))


def _rol_valido(rol: Any, tipo: str) -> str | None:
    if not isinstance(rol, str):
        return None
    rol = rol.strip().lower()
    if rol not in _ROLES:
        return None
    if rol == "measure" and tipo not in _NUMERICOS:
        return None
    if rol == "timestamp" and tipo != "date":
        return None
    if rol in ("primary_dimension", "entity_id", "critical_indicator") and tipo in ("date", "float"):
        return None
    if rol == "success_indicator" and tipo not in ("string", "boolean", "integer"):
        return None
    return rol


def aplicar(perfil, datos: dict) -> None:
    """Aplica al perfil lo que haya de válido en la respuesta del LLM."""
    columnas = datos.get("columnas")
    columnas = columnas if isinstance(columnas, dict) else {}
    # La etiqueta que escribió una persona ("Páginas Totales") es el vocabulario
    # del cliente y se respeta. La del LLM entra donde la nuestra salió de un
    # nombre técnico: `CantidadFacturas`, `medio_pago`, `columna_3`, una clave
    # `src_ip` de un JSON. Antes la regla era por archivo —con header, nunca— y
    # un CSV con headers en CamelCase quedaba con "CantidadFacturas" en cada
    # panel y cada pregunta.
    unicos: set[str] = set()   # roles que tienen que ser de un solo campo

    for c in perfil.columnas:
        info = columnas.get(c.nombre)
        if not isinstance(info, dict):
            continue

        etiqueta = info.get("etiqueta")
        if (c.etiqueta_tecnica and isinstance(etiqueta, str)
                and 0 < len(etiqueta.strip()) <= _MAX_ETIQUETA):
            c.etiqueta = etiqueta.strip()

        # Una dimensión se puede apagar siempre (un texto que el perfilador no
        # reconoció como tal). Prenderla, solo si los datos lo permiten: un
        # string con valores que se repiten. Si no, el dashboard pinta una
        # barra por documento.
        dim = info.get("dimension")
        if dim is False:
            c.dimension = False
        elif dim is True and c.tipo in ("string", "boolean") and not c.dimension:
            llenos = max(1, len(c.valores) - c.vacios)
            c.dimension = c.distintos < 0.9 * llenos

        rol = _rol_valido(info.get("rol"), c.tipo)
        if rol == "primary_dimension" and not c.dimension:
            rol = None   # la torta principal de un campo que no agrupa
        if rol in ("primary_dimension", "success_indicator", "critical_indicator"):
            if rol in unicos:
                rol = None
            else:
                unicos.add(rol)
        if rol:
            c.rol = rol

        if info.get("sensible") is True and c.tipo in ("string", "text", "integer"):
            c.sensible = True

        unidad = info.get("unidad")
        if (c.unidad is None and c.tipo in _NUMERICOS and isinstance(unidad, str)
                and 0 < len(unidad.strip()) <= _MAX_UNIDAD):
            c.unidad = unidad.strip()

    # Nombres para un CSV sin header: `columna_7` → `consumo_litros`. El
    # nombre se valida (snake_case ASCII, único) y el .conf se arma después con
    # él, así que la gramática no corre ningún riesgo.
    nombres = datos.get("nombres")
    # También los del envoltorio de un log clave=valor (`columna_1` = la fecha).
    if isinstance(nombres, dict) and ((not perfil.header and perfil.formato == "delimitado")
                                      or getattr(perfil, "envoltorio", None)):
        tomados = {c.nombre for c in perfil.columnas}
        for c in perfil.columnas:
            nuevo = nombres.get(c.nombre)
            if not (isinstance(nuevo, str) and _SIN_HEADER.match(c.nombre)):
                continue
            nuevo = _sin_tildes(nuevo.strip().lower()).replace(" ", "_")
            if not _NOMBRE_VALIDO.match(nuevo) or nuevo in tomados or nuevo == "message":
                continue
            _renombrar(perfil, c, nuevo)
            tomados.add(nuevo)

    # Después de los nombres: en un CSV sin header nombra a `id_paciente`, no
    # a `columna_5`.
    _principales(perfil, datos.get("principales"))
    _entidad_por_repeticion(perfil)
    _falla(perfil, datos.get("falla"))


def _principales(perfil, principales: Any) -> None:
    """La entidad, la medida y el indicador crítico principales. Cuando hay
    varias columnas con el mismo rol (tres ids, doce medidas), de esto depende
    a quién sigue el perfil y qué se pronostica: antes era la primera en orden
    de columnas (`logid` en vez de la IP de origen, `choke_size` en vez del
    petróleo producido)."""
    if not isinstance(principales, dict):
        return
    por_nombre = {c.nombre: c for c in perfil.columnas}
    for clave, rol in (("entidad", "entity_id"), ("medida", "measure"), ("critico", "critical_indicator")):
        nombre = principales.get(clave)
        c = por_nombre.get(nombre) if isinstance(nombre, str) else None
        if c is None or _rol_valido(rol, c.tipo) is None:
            continue
        llenos = max(1, len(c.valores) - c.vacios)
        if clave == "entidad" and not 1 < c.distintos < llenos:
            continue   # un id por fila (o un solo valor) no es una entidad a seguir
        if rol == "critical_indicator":
            # Es de un solo campo: se lo saca al que lo tenía.
            for otra in perfil.columnas:
                if otra.rol == rol:
                    otra.rol = None
        c.rol = rol
        c.principal = clave


# Menos valores distintos en la muestra es una categoría (el dispositivo, el
# navegador), no una entidad a seguir.
_MIN_DISTINTOS_ENTIDAD = 10


def _entidad_por_repeticion(perfil) -> None:
    """Sin entidad principal (el LLM no dio una, o la que dio no servía), la que
    más se repite en la muestra entre los identificadores: en regalos de
    experiencias quedaba sin entidad y el perfil se armaba por dispositivo, con
    cinco valores; el prestador, que se repite, es la que conviene seguir."""
    if any(c.principal == "entidad" for c in perfil.columnas):
        return
    mejor, repeticion = None, 1.0
    for c in perfil.columnas:
        llenos = len(c.valores) - c.vacios
        if c.rol != "entity_id" or not _MIN_DISTINTOS_ENTIDAD <= c.distintos < llenos:
            continue
        if llenos / c.distintos > repeticion:
            mejor, repeticion = c, llenos / c.distintos
    if mejor is not None:
        mejor.principal = "entidad"


def _falla(perfil, falla: Any) -> None:
    """La falla dicha por los valores de un campo que está en todos los
    registros (`status=SHUT_IN`, `response_code` distinto de `000`). Contar ese
    campo daba el volumen: el .conf arma `<campo>_falla` solo en las fallas
    (ver `perfilador.armar_filter`), y ese es el crítico principal."""
    if not isinstance(falla, dict):
        return
    # Un crítico que solo aparece cuando algo sale mal (`attack`, `error_code`)
    # ya cuenta las fallas: es mejor que deducirlas de un estado.
    critico = next((o for o in perfil.columnas if o.principal == "critico"), None)
    if critico is not None and critico.nombre != falla.get("campo") and critico.vacios > 0:
        return
    c = perfil.columna(falla.get("campo")) if isinstance(falla.get("campo"), str) else None
    if c is None or c.tipo not in ("string", "integer", "boolean"):
        return
    vistos = {str(v).strip() for v in c.valores if v is not None and str(v).strip()}
    for modo in ("ok", "falla"):
        valores = falla.get(modo)
        if not (isinstance(valores, list) and valores):
            continue
        valores = [str(v).strip() for v in valores if isinstance(v, (str, int)) and str(v).strip()]
        # Solo valores de verdad. Con "ok", lo que no está es falla aunque la
        # muestra no traiga ninguna; con "falla", los valores se tienen que ver.
        if not valores or not set(valores) <= vistos:
            continue
        perfil.falla = (c, modo, sorted(set(valores)))
        if c.rol == "critical_indicator":
            c.rol = "success_indicator" if not any(o.rol == "success_indicator" for o in perfil.columnas) else None
        for otra in perfil.columnas:
            if otra.rol == "critical_indicator":
                otra.rol = None
            if otra.principal == "critico":
                otra.principal = ""
        return


def _renombrar(perfil, c, nuevo: str) -> None:
    viejo = c.nombre
    c.nombre = nuevo
    c.path = (nuevo,)
    if perfil.fecha_evento == viejo:
        perfil.fecha_evento = nuevo
    if perfil.fecha_compuesta:
        perfil.fecha_compuesta = tuple(nuevo if n == viejo else n
                                       for n in perfil.fecha_compuesta)
