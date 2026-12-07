"""El cotizador: el modelo validado en un cluster real (un OMS FIX de 30 sesiones
en LA-Santiago) reproduce las cifras del documento de dimensionamiento, sirve
para cualquier escenario (varias fuentes, hardware elegido, 3 AZ, precios de
otra región) y la vista pinta lo que devuelve la API. Se prueba en node con el
código real."""
import json
import math
import pathlib
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

import cotizador
import main

_INDEX = pathlib.Path(__file__).resolve().parent.parent / "static" / "index.html"
# Un OMS FIX: 8 GB por sesión por día, mensajes de 333 bytes, días hábiles, casi
# todo de 10 a 17 h y un pico de tres veces el promedio.
FIX = {"bytes_por_evento": 333, "dias_por_semana": 5, "horas_activas": 7, "pico": 3}


def _fix(sesiones, **kw):
    return cotizador.cotizar({**FIX, "gb_por_dia": 8 * sesiones, **kw})


# ── Las cifras del documento ────────────────────────────────────────────────
# Con el catálogo completo de la consola (2026-12-04) el OMS, que escribe mucho y
# guarda poco, va a Compute-intensive: los mismos vCPU con menos memoria. El
# documento decía 1.487 (8u32g), 2.953 (16u64g, el cluster medido) y 6.430
# (8 × 16u64g y 2 client).
@pytest.mark.parametrize("sesiones, total, hot, flavor, clientes, shards", [
    (15, 1438, 4, "8u16g", 0, 4),
    (30, 2861, 4, "16u32g", 0, 8),
    (60, 5722, 4, "32u64g", 0, 16),
])
def test_una_semana_en_hot_da_lo_del_documento(sesiones, total, hot, flavor, clientes, shards):
    r = _fix(sesiones, retencion_dias=7, dias_hot=7, respaldo=True)
    assert round(r["total_mes"]) == total
    c = r["cluster"]
    assert (c["hot"]["nodos"], c["hot"]["flavor"], c["clientes"], c["shards"]) == (hot, flavor, clientes, shards)
    assert round(c["uso_pico"] * 100) == 74, "el pico usa el 74 % de lo medido, en los tres"
    assert not c["a_mano"]


def test_un_anio_con_congelados_da_lo_del_documento():
    r = _fix(30, retencion_dias=365, dias_hot=30, resto="congelados", respaldo=True)
    # Distinto del documento por dos cambios: el cold storage a 720 horas por mes,
    # como la calculadora de Huawei, y los datos por nodo hot con tope según la
    # memoria (con 30 días en hot, 16u64g guardaba ~3.700 GB con 64 GB; pasa a
    # 16u128g). El documento decía 5.583, 8.974 y 87.330.
    assert round(r["progresion"][0]["usd"]) == 6211 and round(r["progresion"][-1]["usd"]) == 9577
    assert round(r["anual"]["primer_anio"]) == 94718
    assert r["cluster"]["hot"]["flavor"] == "16u128g"
    assert r["cluster"]["hot"]["disco_gb"] == 4980


def test_un_anio_con_nodos_cold():
    r = _fix(30, retencion_dias=365, dias_hot=30, resto="cold", respaldo=True)
    assert round(r["anual"]["primer_anio"], -1) == 172790, "con el tope de datos por memoria (antes 165.260)"
    cold = r["cluster"]["cold"]
    assert cold["nodos"] >= 4 and cold["nodos"] % 2 == 0, "con dos AZ, al menos 4 y en cantidad par"
    assert r["progresion"][0]["nodos_cold"] >= 4, "los cold se crean con el cluster"


def test_el_disco_queda_al_80_visto_por_opensearch():
    """÷ 0,74: el 5 % que reserva ext4 cuenta como usado (medido en un CSS 3.4)."""
    r = _fix(30, retencion_dias=7, dias_hot=7, respaldo=False)
    assert r["cluster"]["hot"]["disco_gb"] == 1300
    assert any("74 %" in s["fuente"] for s in r["supuestos"])


# ── Reglas ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("azs, replicas, minimo", [(2, 1, 4), (1, 1, 3), (2, 0, 4), (1, 0, 1), (3, 1, 3), (3, 0, 3)])
def test_minimos_por_az_y_replicas(azs, replicas, minimo):
    r = cotizador.cotizar({"gb_por_dia": 1, "azs": azs, "replicas": replicas, "retencion_dias": 7, "dias_hot": 7})
    n = r["cluster"]["hot"]["nodos"]
    assert n >= minimo and n % azs == 0


def test_tres_az():
    r = _fix(60, retencion_dias=7, dias_hot=7, azs=3)
    c = r["cluster"]
    assert c["hot"]["nodos"] % 3 == 0 and c["clientes"] in (0, 3, 6)
    assert "repartidos en 3 AZ" in r["resumen"]
    assert any("3 AZ" in a for a in r["consejos"])


def test_los_dias_hot_no_pasan_la_retencion():
    r = cotizador.cotizar({"gb_por_dia": 10, "retencion_dias": 7, "dias_hot": 30})
    assert r["entrada"]["fuentes"][0]["dias_hot"] == 7
    assert not any(c["concepto"] == "Índices congelados" for c in r["costos"])


def test_dias_con_log_como_en_el_documento():
    assert [cotizador.dias_con_log(d, 5) for d in (7, 30, 90, 365)] == [5, 22, 65, 261]
    assert cotizador.dias_con_log(30, 7) == 30


@pytest.mark.parametrize("datos, que", [
    ({"resto": "otro"}, "Pasados los días en hot"), ({"gb_por_dia": -1}, "Log por día"), ({"azs": 4}, "AZ"),
    ({"pico": "mucho"}, "Pico"), ({"enlace": "x"}, "Cómo llegan"), ({"fuentes": []}, "Fuentes"),
    ({"fuentes": [{"nombre": "FW", "gb_por_dia": 0}, {}]}, "FW · Log por día"),
    ({"nodos_hot": 2}, "al menos 4"), ({"azs": 3, "nodos_cold": 2}, "al menos 3"),
    ({"flavor_hot": "8u32g", "disco_hot_gb": 5000}, "admite hasta 3.200"), ({"flavor_hot": "99u"}, "Flavor hot"),
    ({"precios": {"flavors": {"99u": 1}}}, "no hay un flavor"), ({"precios": {"meses_pago_anual": 13}}, "Pago anual"),
])
def test_datos_invalidos(datos, que):
    with pytest.raises(cotizador.DatoInvalido, match=re.escape(que)):
        cotizador.cotizar(datos)


def test_si_lo_viejo_no_entra_en_32_cold_lo_dice():
    with pytest.raises(cotizador.DatoInvalido, match="32 nodos de datos cold"):
        cotizador.cotizar({"gb_por_dia": 5000, "retencion_dias": 365, "dias_hot": 7, "resto": "cold"})


def test_avisos():
    r = _fix(60, retencion_dias=30, dias_hot=7, enlace="publico", respaldo=True)
    assert any("acceso público llega a 200" in a for a in r["avisos"])
    assert any("antes de congelarlo" in a for a in r["consejos"]), "un consejo de operación, no un aviso"
    assert not any("antes de congelarlo" in a for a in r["avisos"])
    assert r["enlace"]["contratado_mbit"] == 200
    sin = cotizador.cotizar({"gb_por_dia": 10, "retencion_dias": 30, "dias_hot": 7, "respaldo": False, "replicas": 0})
    assert any("una sola copia" in a for a in sin["consejos"]) and any("Sin réplica" in a for a in sin["consejos"])


def test_la_vpn_cuesta_el_lado_del_cluster_y_la_respuesta_corta_baja_el_trafico():
    corta = _fix(30, retencion_dias=7, dias_hot=7, enlace="vpn", respuesta_corta=True)
    larga = _fix(30, retencion_dias=7, dias_hot=7, enlace="vpn", respuesta_corta=False)
    assert 100 < corta["enlace"]["mbit_pico"] < 115, "unos 108 Mbit/s con 30 sesiones (medido: 150 B por mensaje)"
    assert larga["enlace"]["vuelta_gb_mes"] > 8 * corta["enlace"]["vuelta_gb_mes"]
    assert corta["enlace"]["usd"] < larga["enlace"]["usd"]
    assert any("lado de LA-Santiago" in a for a in corta["avisos"])


def test_pago_anual_y_por_hora():
    r = _fix(30, retencion_dias=7, dias_hot=7, respaldo=False)
    a = r["anual"]
    assert round(a["anio_siguiente_pago_anual"]) == round(r["total_mes"] * 10)
    # Por hora, los nodos cuestan un 39 % más; el disco, lo mismo.
    hot = r["cluster"]["hot"]
    assert round(a["por_hora_mes"]) == round(r["total_mes"] + hot["nodos"] * cotizador.FLAVORS[hot["flavor"]][2] * 0.39)


# ── Cualquier escenario ─────────────────────────────────────────────────────
def test_una_fuente_partida_en_dos_cuesta_lo_mismo():
    una = cotizador.cotizar({"gb_por_dia": 100, "retencion_dias": 30, "dias_hot": 7})
    dos = cotizador.cotizar({"fuentes": [{"nombre": "A", "gb_por_dia": 60, "retencion_dias": 30, "dias_hot": 7},
                                         {"nombre": "B", "gb_por_dia": 40, "retencion_dias": 30, "dias_hot": 7}]})
    assert round(una["total_mes"], 2) == round(dos["total_mes"], 2)
    assert una["cluster"]["hot"] == dos["cluster"]["hot"]


def test_varias_fuentes_con_su_retencion():
    r = cotizador.cotizar({"fuentes": [
        {"nombre": "Firewall", "gb_por_dia": 100, "retencion_dias": 90, "dias_hot": 7},
        {"nombre": "Auditoría", "gb_por_dia": 5, "retencion_dias": 365, "dias_hot": 30, "dias_por_semana": 5},
    ]})
    fw, au = r["fuentes"]
    assert (fw["nombre"], au["nombre"]) == ("Firewall", "Auditoría")
    assert r["volumen"]["gb_viejo"] == pytest.approx(100 * 1.33 * 83 + 5 * 1.33 * (261 - 22))
    n = r["cluster"]["hot"]["nodos"]
    assert fw["shards"] % n == 0 and au["shards"] % n == 0 and r["cluster"]["shards"] == fw["shards"] + au["shards"]
    assert r["supuestos"][0]["que"] == "Varias fuentes en un cluster"
    # Los picos se suman.
    assert r["volumen"]["mb_s_pico"] == pytest.approx(fw["mb_s_pico"] + au["mb_s_pico"])


def test_hardware_a_mano_que_no_alcanza():
    r = _fix(30, retencion_dias=7, dias_hot=7, flavor_hot="8u32g", nodos_hot=4, disco_hot_gb=500)
    hot = r["cluster"]["hot"]
    assert (hot["flavor"], hot["nodos"], hot["disco_gb"]) == ("8u32g", 4, 500)
    assert any("usaría cerca del" in a for a in r["avisos"]), "no escribe el pico"
    assert any("no entra" in a for a in r["avisos"]), "no entra en el disco"
    assert r["supuestos"][0]["que"] == "Hardware elegido a mano" and r["cluster"]["a_mano"]


def test_nodos_a_mano_con_flavor_automatico_elige_el_que_alcanza():
    r = _fix(30, retencion_dias=7, dias_hot=7, nodos_hot=4)
    assert r["cluster"]["hot"]["vcpu"] == 16, "con 4 de 8 vCPU no escribe el pico"
    assert not any("no entra" in a for a in r["avisos"])


def test_nodos_que_no_son_multiplo_de_las_az_avisan():
    r = cotizador.cotizar({"gb_por_dia": 10, "nodos_hot": 5})
    assert r["cluster"]["hot"]["nodos"] == 5 and any("múltiplo de 2" in a for a in r["avisos"])


def test_disco_high_y_masters_siempre():
    r = cotizador.cotizar({"gb_por_dia": 10, "disco_hot": "high", "masters": "siempre"})
    assert r["cluster"]["masters"] == 3
    assert any(c["detalle"].endswith("High I/O") for c in r["costos"] if c["concepto"] == "Disco de los nodos hot")
    assert any("Ultra-high I/O" in a for a in r["consejos"])


def test_cold_a_mano():
    r = _fix(30, retencion_dias=365, dias_hot=30, resto="cold", flavor_cold="16u128g", nodos_cold=8)
    cold = r["cluster"]["cold"]
    assert (cold["flavor"], cold["nodos"]) == ("16u128g", 8)
    assert all(m["nodos_cold"] == 8 for m in r["progresion"])


def test_precios_de_otra_region():
    base = _fix(30, retencion_dias=7, dias_hot=7, respaldo=False)
    otra = _fix(30, retencion_dias=7, dias_hot=7, respaldo=False,
                precios={"region": "Otra región", "disco_ultra_gb": 0.2, "flavors": {"16u32g": 490}})
    assert otra["precios"]["editados"] and otra["precios"]["region"] == "Otra región"
    assert base["cluster"]["hot"]["flavor"] == otra["cluster"]["hot"]["flavor"] == "16u32g"
    # 490 y no más: por encima de 507,67 conviene el 16u64g y cambia la elección.
    esperado = base["total_mes"] + 4 * (490 - 484.57) + 4 * 1300 * (0.2 - 0.171)
    assert otra["total_mes"] == pytest.approx(esperado)
    assert any("a mano para Otra región" in s["fuente"] for s in otra["supuestos"])
    # Los de lista, mandados tal cual, no cuentan como editados.
    lista = cotizador.valores()
    igual = _fix(30, retencion_dias=7, dias_hot=7, respaldo=False,
                 precios={**lista["precios"], "region": lista["region"],
                          "flavors": {f["clave"]: f["usd_mes"] for f in lista["flavors"]}})
    assert not igual["precios"]["editados"] and igual["total_mes"] == pytest.approx(base["total_mes"])


# ── El formulario simple ────────────────────────────────────────────────────
FIX_SIMPLE = {"nombre": "OMS", "cantidad": 30, "unidad": "sesiones_fix", "horario": "mercado",
              "retencion_dias": 7, "consulta_dias": 7}


def test_el_formulario_simple_da_lo_del_documento():
    """30 sesiones FIX en horario de mercado, una semana, producción crítica: lo mismo que con los datos técnicos."""
    r = cotizador.cotizar({"fuentes": [FIX_SIMPLE], "criticidad": "alta", "origen": "misma_region", "pago": "mensual"})
    assert round(r["total_mes"]) == 2861 and r["a_pagar"]["usd"] == r["total_mes"]
    f = r["entrada"]["fuentes"][0]
    assert (f["gb_por_dia"], f["bytes_por_evento"], f["dias_por_semana"], f["horas_activas"], f["pico"]) == (240, 333, 5, 7, 3)
    assert r["respuestas"][0]["respuesta"].startswith("30 sesiones FIX (unos 240 GB de log por día)")


@pytest.mark.parametrize("unidad, cantidad, bytes_ev, gb", [
    ("gb_dia", 50, None, 50), ("eventos_s", 1000, None, 1000 * 500 * 86400 / 1e9),
    ("eventos_s", 1000, 200, 1000 * 200 * 86400 / 1e9), ("millones_dia", 10, None, 5), ("sesiones_fix", 2, None, 16),
])
def test_cuanto_llega_en_cualquier_unidad(unidad, cantidad, bytes_ev, gb):
    f = {"cantidad": cantidad, "unidad": unidad, "horario": "parejo"}
    if bytes_ev:
        f["bytes_por_evento"] = bytes_ev
    r = cotizador.cotizar({"fuentes": [f]})
    assert r["entrada"]["fuentes"][0]["gb_por_dia"] == pytest.approx(gb)


def test_consulta_todo_lo_guardado():
    r = cotizador.cotizar({"fuentes": [{"cantidad": 10, "retencion_dias": 90, "consulta_dias": "todo"}]})
    assert r["entrada"]["fuentes"][0]["dias_hot"] == 90 and r["volumen"]["gb_viejo"] == 0


@pytest.mark.parametrize("criticidad, azs, replicas, respaldo", [("alta", 2, 1, True), ("media", 1, 1, True), ("prueba", 1, 0, False)])
def test_la_criticidad_decide_zonas_copias_y_respaldo(criticidad, azs, replicas, respaldo):
    e = cotizador.cotizar({"fuentes": [{"cantidad": 10}], "criticidad": criticidad})["entrada"]
    assert (e["azs"], e["replicas"], e["respaldo"]) == (azs, replicas, respaldo)


def test_lo_tecnico_gana_y_queda_dicho():
    r = cotizador.cotizar({"fuentes": [{"cantidad": 10}], "criticidad": "prueba", "replicas": 1})
    assert r["entrada"]["replicas"] == 1 and r["entrada"]["azs"] == 1
    assert r["respuestas"][-1]["que"] == "Ajustes técnicos" and "replicas" in r["respuestas"][-1]["respuesta"]


def test_lo_viejo_y_el_origen():
    r = cotizador.cotizar({"fuentes": [{"cantidad": 100, "retencion_dias": 365, "consulta_dias": 30}],
                           "viejo": "rapido", "origen": "otro_lugar"})
    assert r["entrada"]["resto"] == "cold" and r["cluster"]["cold"] and r["entrada"]["enlace"] == "vpn"
    assert any("nodos cold" in x for x in r["explicacion"]) and any("VPN" in x for x in r["explicacion"])


def test_el_tamano_de_los_nodos_depende_del_caso():
    """No todos los casos llevan los mismos nodos: poco volumen, mucha escritura o mucho guardado en hot."""
    poco = cotizador.cotizar({"fuentes": [{"cantidad": 5}]})["cluster"]["hot"]
    escritura = cotizador.cotizar({"fuentes": [{"cantidad": 2000, "consulta_dias": 3, "retencion_dias": 7}]})["cluster"]["hot"]
    guardado = cotizador.cotizar({"fuentes": [{"cantidad": 100, "retencion_dias": 180, "consulta_dias": "todo"}]})["cluster"]["hot"]
    assert poco["vcpu"] < escritura["vcpu"] and escritura["nodos"] > poco["nodos"]
    assert guardado["ram"] == 128 and guardado["nodos"] > escritura["nodos"], (
        "guardar mucho en hot pide memoria: los nodos más grandes, y más")


@pytest.mark.parametrize("datos, que", [
    ({"fuentes": [{"cantidad": 10, "unidad": "litros"}]}, "Unidad"),
    ({"fuentes": [{"cantidad": 10, "horario": "noche"}]}, "Cuándo llega"),
    ({"fuentes": [{"cantidad": 1e9, "unidad": "eventos_s"}]}, "Cuánto llega"),
    ({"fuentes": [{"cantidad": 10}], "criticidad": "mucha"}, "Qué tan crítico"),
    ({"fuentes": [{"cantidad": 10}], "origen": "marte"}, "Dónde están"),
    ({"fuentes": [{"cantidad": 10}], "pago": "trueque"}, "Cómo se va a pagar"),
])
def test_respuestas_invalidas(datos, que):
    with pytest.raises(cotizador.DatoInvalido, match=re.escape(que)):
        cotizador.cotizar(datos)


# ── Qué cargar en la calculadora ────────────────────────────────────────────
@pytest.mark.parametrize("pago, total", [("mensual", "total_mes"), ("anual", "anio_siguiente_pago_anual"),
                                         ("por_hora", "por_hora_mes")])
@pytest.mark.parametrize("extra", [{}, {"origen": "otro_lugar"}, {"origen": "internet"}, {"viejo": "rapido"},
                                   {"ingesta": "logstash", "origen": "otro_lugar"}, {"ingesta": "lotes", "origen": "otro_lugar"},
                                   {"ingesta": "diario", "horas_lote": 2, "procesamiento": "simple"}])
def test_la_calculadora_suma_lo_mismo_que_la_cotizacion(pago, total, extra):
    r = cotizador.cotizar({"fuentes": [{**FIX_SIMPLE, "retencion_dias": 365, "consulta_dias": 30}], "pago": pago, **extra})
    esperado = r["total_mes"] if total == "total_mes" else r["anual"][total]
    assert r["calculadora"]["total"] == pytest.approx(esperado)
    assert r["a_pagar"]["usd"] == pytest.approx(esperado)


def test_la_calculadora_como_la_muestra_huawei():
    r = cotizador.cotizar({"fuentes": [{**FIX_SIMPLE, "retencion_dias": 365, "consulta_dias": 30}], "origen": "otro_lugar"})
    items = {it["descripcion"]: it for it in r["calculadora"]["items"]}
    hot = items["Nodos Hot"]
    assert (hot["servicio_n"], hot["region"], hot["az"], hot["modo"], hot["cantidad"]) == (
        "Cloud Search Service 1", "LA-Santiago", "General AZ", "Monthly", "1 month")
    # En el orden y con los nombres del formulario de la calculadora (leído de
    # la calculadora pública el 2026-12-04), un valor por campo.
    assert [k for k, _, _ in hot["campos"]] == ["Billing Mode", "Nodes", "CPU Architecture", "Node Specifications",
                                              "Node Storage Type", "Storage Capacity", "Public IP Address",
                                              "Enable storage and computing separation", "Standard cold storage capacity",
                                              "Required Duration"]
    campos = {k: v for k, v, _ in hot["campos"]}
    assert campos["Node Specifications"] == "Memory-optimized · ess.spec-16u128g (16 vCPUs, 128 GB)"
    assert (campos["Nodes"], campos["Storage Capacity"], campos["Billing Mode"], campos["Required Duration"]) == (
        "4", "4980 GB", "Yearly/Monthly", "1 month")
    assert campos["Public IP Address"] == "Do not use"
    obs = {k: v for k, v, _ in items["Respaldo"]["campos"]}
    assert obs["Storage Duration"] == "1 month", "OBS por uso va en meses, no en horas"


def _vpn(r):
    return next(it for it in r["calculadora"]["items"] if it["servicio"] == "Virtual Private Network")


def test_la_vpn_va_en_un_solo_item_siempre_por_uso_y_por_trafico():
    """En la calculadora (LA-Santiago, leída el 2026-12-07) el gateway y sus 2 EIP
    van en el mismo ítem de VPN, no en un Elastic IP aparte. La VPN va siempre por
    uso y por tráfico, aunque el cluster vaya con pago mensual o anual (decisión
    del usuario, 2026-12-07): US$ 0,33 por hora más 0,162 por GB de «Traffic
    Volume», que es por EIP (0,081 × 2) y sin cargo por hora de las IP."""
    campos_vpn = ["Billing Mode", "VPN Edition", "Mode", "Network Type", "Specification", "VPN Connection Groups",
                  "Using Shared Bandwidth", "Billed By", "Traffic Volume", "Required Duration"]
    for pago, horas, meses in (("mensual", 730, 1), ("por_hora", 730, 1), ("anual", 8760, 12)):
        r = cotizador.cotizar({"fuentes": [{"cantidad": 1}], "origen": "otro_lugar", "pago": pago})
        vpn = _vpn(r)
        assert not any(it["servicio"] == "Elastic IP" for it in r["calculadora"]["items"])
        assert [k for k, _, _ in vpn["campos"]] == campos_vpn
        campos = {k: v for k, v, _ in vpn["campos"]}
        assert (campos["Billing Mode"], campos["Billed By"], campos["Required Duration"]) == (
            "Pay-per-use", "Traffic", f"{horas} hour"), pago
        por_eip = int(campos["Traffic Volume"].split()[0])
        assert r["enlace"]["vuelta_gb_mes"] < 300 and por_eip == 300 * meses,             "en Traffic Volume va un tope de 300 GB por mes (si sale menos, se cobra menos)"
        assert vpn["usd"] == pytest.approx(0.33 * horas + 2 * por_eip * 0.081), pago
    assert _vpn(cotizador.cotizar({"fuentes": [{"cantidad": 1}], "origen": "otro_lugar"}))["usd"] == pytest.approx(
        289.5, abs=0.01), "1 mes por uso: 240,90 del gateway + 300 GB × 2 EIP × 0,081 (con 1 GB la calculadora da 241,06)"
    mucho = cotizador.cotizar({"fuentes": [{"cantidad": 3000}], "origen": "otro_lugar", "pago": "por_hora"})
    assert mucho["enlace"]["vuelta_gb_mes"] > 300
    assert {k: v for k, v, _ in _vpn(mucho)["campos"]}["Traffic Volume"] ==         f"{math.ceil(mucho['enlace']['vuelta_gb_mes'] - 1e-9)} GB", "si se estima más, lo estimado"


def test_la_ip_publica_va_en_el_cluster():
    """El acceso público por internet es el «Public IP Address» del Cloud Search
    Service: US$ 8,016 por Mbit/s y mes, el año 10 meses y por uso US$ 0,0167 por
    Mbit/s y hora (calculadora, LA-Santiago, 2026-12-07)."""
    for pago, usd in (("mensual", 8.016), ("anual", 80.16), ("por_hora", 0.0167 * 730)):
        r = cotizador.cotizar({"fuentes": [{"cantidad": 50}], "origen": "internet", "pago": pago})
        items = r["calculadora"]["items"]
        assert [it["servicio"] for it in items] == ["Cloud Search Service", "Object Storage Service"]
        campos = {k: (v, u) for k, v, u in items[0]["campos"]}
        mbit = r["enlace"]["contratado_mbit"]
        assert campos["Public IP Address"][0] == "Automatically assign"
        assert campos["Bandwidth"] == (f"{mbit} Mbit/s", pytest.approx(mbit * usd))


# ── La API ──────────────────────────────────────────────────────────────────
def test_la_api():
    c = TestClient(main.app)
    r = c.post("/api/v1/cotizador", json={**FIX, "gb_por_dia": 240, "retencion_dias": 7, "dias_hot": 7, "respaldo": True})
    assert r.status_code == 200 and round(r.json()["total_mes"]) == 2861
    dos = c.post("/api/v1/cotizador", json={"fuentes": [{**FIX, "gb_por_dia": 120, "retencion_dias": 7, "dias_hot": 7}] * 2})
    assert dos.status_code == 200 and round(dos.json()["total_mes"]) == 2861
    mal = c.post("/api/v1/cotizador", json={"resto": "otro"})
    assert mal.status_code == 400 and "Pasados los días en hot" in mal.json()["detail"]["message"]
    v = c.get("/api/v1/cotizador/valores").json()
    assert v["defaults"] == cotizador.DEFAULTS and v["fuente"] == cotizador.FUENTE and v["region"] == "LA-Santiago"
    assert {f["clave"] for f in v["flavors"] if f["datos"]} == set(cotizador.DE_DATOS)
    assert [c["clave"] for c in v["precios_campos"]] == list(v["precios"])


# ── La vista ────────────────────────────────────────────────────────────────
def _vista(html: str) -> str:
    return html[html.index('id="view-cotizador"'):html.index("<!-- ═══ Vista: Panel de control")]


def test_la_vista_y_el_nav():
    html = _INDEX.read_text(encoding="utf-8")
    assert 'data-view="cotizador"' in html and 'id="view-cotizador"' in html
    assert "if (name === 'cotizador') initCotizador();" in html
    vista = _vista(html)
    for n in cotizador.SIMPLE:
        assert f'name="{n}"' in vista, f"el formulario simple pregunta {n}"
    for n in cotizador.FUENTE_SIMPLE:
        assert f'data-f="{n}"' in vista, f"cada fuente pregunta {n}"
    # Sin ajustes técnicos ni precios editables (2026-12-04): el SA completa el
    # formulario y nada más. La API los sigue aceptando (ver los tests de arriba).
    for n in set(cotizador.DEFAULTS) - set(cotizador.SIMPLE):
        assert f'name="{n}"' not in vista, f"el formulario ya no pregunta {n}"
    assert "Ajustes técnicos" not in vista and 'id="cot-precios"' not in vista


def _funciones(html: str) -> str:
    i = html.index("    let _cotIniciado = false")
    return html[i:html.index("    async function copiarCotizacion() {", i)]


_ARNES = r"""
const icon = (n) => `<svg data-i="${n}"></svg>`;
const escapeHtml = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
""" + "{FUNCIONES}" + r"""
const fallos = [];
const check = (n, c, x) => { if (!c) fallos.push(n + (x === undefined ? '' : ' -> ' + x)); };
const r = {UNA};
let html = cotizacionHTML(r), texto = textoDeLaCotizacion(r);
check('el total', html.includes('US$ 2.861') && html.includes('Total mensual'), html.slice(0, 400));
check('solo el total, los avisos y la calculadora', !html.includes('Dimensionamiento') && !html.includes('Detalle técnico')
  && !html.includes('Primer año') && !html.includes('Supuestos') && !html.includes('Anual'), html);
check('sin los consejos', !html.includes('UN CONSEJO'), html);
check('los renglones en castellano', html.includes('cot__lineas') && html.includes('Nodos hot')
  && html.includes('4 × 16 vCPU · 32 GB · 1.300 GB de disco'), html);
check('la calculadora, plegada', html.includes('<details class="cot__cargar">'), html);
check('los logos de los servicios', html.includes('src="/static/servicios/css.svg"')
  && html.includes('src="/static/servicios/obs.svg"'), html);
check('la calculadora', html.includes('Calculadora de Huawei Cloud')
  && html.includes('<dt>Node Specifications</dt><dd>Compute-intensive<br><span class="cot__nw">ess.spec-16u32g</span>'
    + ' <span class="cot__nw">(16 vCPUs, 32 GB)</span></dd>')
  && html.includes('<dt>Storage Capacity</dt><dd>1300 GB</dd>') && html.includes('Total · LA-Santiago')
  && html.includes('Region <b>LA-Santiago</b>'), html);
check('las zonas', html.includes('2 zonas (AZ)') && html.includes('<span class="cot__az"><b>AZ1</b> 2 nodos</span>')
  && html.includes('<span class="cot__az"><b>AZ2</b> 2 nodos</span>') && html.includes('Las 2 zonas (AZ1 y AZ2) no se cargan acá')
  && texto.includes('Zonas (se eligen al crear el cluster en la consola de CSS): AZ1, 2 nodos; AZ2, 2 nodos.'), html);
check('sin párrafos de más', !html.includes('Lo que se pidió') && !html.includes('cot__explica'));
check('los avisos', html.includes('cot__avisos'));
check('precios de lista', html.includes('Precios de lista de LA-Santiago'));
check('el texto', texto.includes('Total: US$ 2.861 por mes.') && texto.includes('Cluster: 4 nodos hot') && texto.includes('Lo que se pidió:')
  && texto.includes('- Cloud Search Service 1 (Nodos hot): ') && texto.includes('    Required Duration: 1 month')
  && texto.includes('Pago por uso:'), texto);
const v = {VARIAS};
html = cotizacionHTML(v); texto = textoDeLaCotizacion(v);
check('varias: precios a mano', html.includes('Precios cargados a mano para Otra región'));
check('varias: hardware a mano', html.includes('Hardware elegido a mano'));
check('varias: el texto', texto.includes('- Firewall: ') && texto.includes('precios cargados a mano'), texto);
console.log(fallos.join('\n'));
process.exit(fallos.length ? 1 : 0);
"""


@pytest.mark.skipif(not shutil.which("node"), reason="hace falta node")
def test_la_vista_pinta_la_cotizacion(tmp_path):
    html = _INDEX.read_text(encoding="utf-8")
    una = cotizador.cotizar({**FIX, "gb_por_dia": 240, "retencion_dias": 7, "dias_hot": 7, "respaldo": True})
    assert round(una["total_mes"], 2) == round(una["calculadora"]["total"], 2)
    una["avisos"] = una["avisos"] or ["algo"]
    una["consejos"] = ["UN CONSEJO"]
    varias = cotizador.cotizar({"fuentes": [{"nombre": "Firewall", "gb_por_dia": 100, "retencion_dias": 90},
                                            {"nombre": "Aplicaciones & web", "gb_por_dia": 30}],
                                "nodos_hot": 6, "precios": {"region": "Otra región"}})
    script = tmp_path / "t.js"
    script.write_text(_ARNES.replace("{FUNCIONES}", _funciones(html)).replace("{UNA}", json.dumps(una))
                      .replace("{VARIAS}", json.dumps(varias)), encoding="utf-8")
    p = subprocess.run(["node", str(script)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr


def test_el_formulario_no_habla_de_horario_ni_de_por_hora():
    """«Horario» se leía como «el cluster se apaga» (no se apaga: corre 24 h) y
    «Por hora» como un cluster que se prende por horas (es el pago por uso)."""
    vista = _vista(_INDEX.read_text(encoding="utf-8"))
    assert "<span>Cuándo llegan los logs</span>" in vista and "<span>Horario</span>" not in vista
    assert "El cluster corre las 24 h" in vista
    assert cotizador.PAGO["por_hora"] == "Pago por uso"


def test_cada_item_de_la_calculadora_tiene_su_renglon_en_castellano():
    """El resumen muestra un renglón por ítem («Nodos hot · 4 × 4 vCPU…»); los
    campos en inglés quedan para cargar la calculadora."""
    r = cotizador.cotizar({"fuentes": [{"cantidad": 50, "unidad": "gb_dia", "retencion_dias": 30, "consulta_dias": 7}]})
    filas = [(ln["que"], ln["detalle"]) for ln in r["calculadora"]["lineas"]]
    assert filas == [("Nodos hot", "4 × 4 vCPU · 16 GB · 360 GB de disco"), ("Histórico congelado", "1.530 GB"),
                     ("Respaldo en OBS", "1.995 GB")]
    assert sum(ln["usd"] for ln in r["calculadora"]["lineas"]) == pytest.approx(r["calculadora"]["total"])
    for gb in (1, 500):  # la VPN va siempre por tráfico, sea chica o grande
        vpn = cotizador.cotizar({"gb_por_dia": gb, "enlace": "vpn", "retencion_dias": 7, "dias_hot": 7})
        assert {"VPN", "Tráfico de la VPN"} <= {ln["que"] for ln in vpn["calculadora"]["lineas"]}


def test_el_cold_storage_va_en_el_cluster_como_en_la_calculadora():
    """En la calculadora de Huawei el cold storage (índices congelados) es un
    campo del mismo Cloud Search Service: «Enable storage and computing
    separation» y «Standard cold storage capacity». No otro Cloud Search Service
    (eso es otro cluster). Y cuenta el mes de 720 horas: 1000 GB en LA-Santiago
    son US$ 23,10 (medido en la calculadora pública el 2026-12-04)."""
    r = cotizador.cotizar({"fuentes": [{"cantidad": 50, "unidad": "gb_dia", "retencion_dias": 30, "consulta_dias": 7}]})
    items = r["calculadora"]["items"]
    assert [it["servicio_n"] for it in items] == ["Cloud Search Service 1", "Object Storage Service 1"]
    campos = {k: v for k, v, _ in items[0]["campos"]}
    assert campos["Enable storage and computing separation"] == "Enable"
    assert campos["Standard cold storage capacity"] == "1530 GB"
    assert not any("Frozen" in k for it in items for k, _, _ in it["campos"])
    assert not any(it.get("nota") for it in items), "la calculadora sí lo tiene: sin la nota de sumarlo aparte"
    assert r["calculadora"]["notas"] == ["En la consola de CSS no se activa al crear el cluster: se usa al congelar los índices."]
    sin = cotizador.cotizar({"fuentes": [{"cantidad": 50, "unidad": "gb_dia", "retencion_dias": 7, "consulta_dias": 7}]})
    assert sin["calculadora"]["notas"] == [], "sin histórico congelado, sin la aclaración"
    assert r["calculadora"]["total"] == pytest.approx(r["total_mes"])
    assert 1000 * cotizador.PRECIOS["congelado_gb_hora"] * cotizador.HORAS_MES_CALCULADORA == pytest.approx(23.10, abs=0.01)


@pytest.mark.parametrize("gb, flavor", [(10, "4u16g"), (50, "4u16g"), (100, "4u32g"), (200, "8u64g"), (300, "8u64g"),
                                        (500, "16u128g")])
def test_el_flavor_crece_con_el_volumen(gb, flavor):
    """Antes quedaba en 4u32g hasta cientos de GB por día, con 2 TB por nodo:
    la guía de Huawei (hasta 1.000 GB de datos por nodo hot de 32 GB) era solo
    un aviso. Ahora es un tope que escala con la memoria, y entre opciones que
    cuestan lo mismo (±3 %) van menos nodos y más grandes."""
    r = cotizador.cotizar({"fuentes": [{"cantidad": gb, "retencion_dias": 30, "consulta_dias": 7}]})
    hot = r["cluster"]["hot"]
    assert hot["flavor"] == flavor
    assert r["cluster"]["datos_por_nodo_gb"] <= hot["ram"] * cotizador.GB_DATOS_POR_GB_RAM + 0.5
    assert not any("Huawei sugiere hasta" in a for a in r["avisos"])


def test_cada_servicio_de_la_calculadora_tiene_su_logo():
    """«Cómo cargarlo» muestra el logo de cada servicio, el mismo de la calculadora."""
    import re as _re
    html = _INDEX.read_text(encoding="utf-8")
    logos = dict(_re.findall(r"'([A-Za-z ]+)': '(\w+)'", html[html.index("const _COT_LOGOS"):][:300]))
    assert set(logos) == {"Cloud Search Service", "Object Storage Service", "Virtual Private Network", "Elastic IP"}
    for archivo in logos.values():
        assert (_INDEX.parent / "servicios" / f"{archivo}.svg").is_file(), archivo


def test_el_catalogo_es_el_de_la_consola():
    """Los once flavors de la consola de CSS en LA-Santiago, con su precio y su
    disco recomendado. Antes empezaba en 4u32g y el cotizador nunca bajaba de ahí."""
    assert len(cotizador.FLAVORS) == 11 and set(cotizador.FLAVORS) == set(cotizador.FAMILIAS)
    assert cotizador.FLAVORS["4u8g"] == (4, 8, 121.27, 1500) and cotizador.FLAVORS["32u128g"][2] == 1015.87
    assert set(cotizador.DISCO_MIN_POR_FLAVOR) == set(cotizador.FLAVORS)


def test_8_gb_solo_en_la_prueba_de_concepto():
    """Con réplica (producción) no baja de 16 GB de memoria; sin réplica, sí."""
    prod = cotizador.cotizar({"fuentes": [{"cantidad": 10, "retencion_dias": 30, "consulta_dias": 7}], "criticidad": "alta"})
    poc = cotizador.cotizar({"fuentes": [{"cantidad": 10, "retencion_dias": 30, "consulta_dias": 7}], "criticidad": "prueba"})
    assert prod["cluster"]["hot"]["ram"] >= 16 and prod["cluster"]["hot"]["flavor"] == "4u16g"
    assert poc["cluster"]["hot"]["flavor"] == "4u8g"


def test_las_zonas_salen_de_la_criticidad():
    """Las AZ que se ven en el resultado: la calculadora no las distingue (solo
    «General AZ»), se eligen en la consola. Cada tipo se reparte parejo y lo que
    sobra va a las primeras, como en la tabla de Huawei (5 nodos en 2 AZ: 3 y 2)."""
    fuente = {"cantidad": 1, "unidad": "gb_dia", "retencion_dias": 30, "consulta_dias": 7}
    zonas = {c: cotizador.cotizar({"fuentes": [fuente], "criticidad": c})["calculadora"]["zonas"]
             for c in cotizador.CRITICIDAD}
    assert zonas["alta"] == [{"az": "AZ1", "nodos": 2}, {"az": "AZ2", "nodos": 2}]
    assert zonas["media"] == [{"az": "AZ1", "nodos": 3}]
    assert zonas["prueba"] == [{"az": "AZ1", "nodos": 1}]
    assert cotizador._por_zona(2, [5]) == [{"az": "AZ1", "nodos": 3}, {"az": "AZ2", "nodos": 2}]
    assert cotizador._por_zona(3, [3, 4, 0]) == [{"az": "AZ1", "nodos": 3}, {"az": "AZ2", "nodos": 2},
                                                {"az": "AZ3", "nodos": 2}]


# ── Logstash ────────────────────────────────────────────────────────────────
_MERCADO = {"cantidad": 50, "horario": "mercado", "retencion_dias": 30, "consulta_dias": 7}


def _items(r, servicio=None):
    return [it for it in r["calculadora"]["items"] if servicio is None or it["servicio"] == servicio]


def test_sin_logstash_no_cambia_nada():
    r = cotizador.cotizar({"fuentes": [_MERCADO]})
    assert r["entrada"]["logstash"] == "no" and r["cluster"]["logstash"] is None
    assert not any(it["descripcion"] in ("Logstash", "Crudos") for it in _items(r))
    assert cotizador.valores()["opciones"]["ingesta"] == {k: v[0] for k, v in cotizador.INGESTA.items()}


@pytest.mark.parametrize("criticidad, minimo", [("alta", 2), ("media", 2), ("prueba", 1)])
def test_logstash_en_tiempo_real_aguanta_el_pico(criticidad, minimo):
    """Otro cluster de CSS, con los mismos flavors: los vCPU que pide el pico con
    lo medido para un procesamiento complejo (por defecto), al menos 2 nodos salvo
    en una prueba y 40 GB de disco fijos. En la calculadora va como otro Cloud
    Search Service."""
    r = cotizador.cotizar({"fuentes": [_MERCADO], "criticidad": criticidad, "ingesta": "logstash"})
    ls = r["cluster"]["logstash"]
    pico = r["volumen"]["mb_s_pico"]
    assert ls["procesamiento"] == "complejo"
    assert ls["vcpu_necesarios"] >= pico / cotizador.PROCESAMIENTO["complejo"][1] - 1e-9
    assert ls["nodos"] >= minimo and ls["nodos"] * ls["vcpu"] >= ls["vcpu_necesarios"]
    item = next(it for it in _items(r) if it["descripcion"] == "Logstash")
    campos = {k: v for k, v, _ in item["campos"]}
    assert item["servicio"] == "Cloud Search Service" and campos["Storage Capacity"] == "40 GB"
    assert campos["Nodes"] == str(ls["nodos"]) and "tipo Logstash" in item["nota"]
    assert r["enlace"]["tipo"] == "interno", "en tiempo real los logs llegan como siempre"
    assert any("conviene medirlo" in a for a in r["avisos"])
    assert {"que": "Procesamiento en Logstash", "respuesta": cotizador.PROCESAMIENTO["complejo"][0]} in r["respuestas"]


def test_un_procesamiento_simple_pide_menos_logstash():
    """Medido (2026-12-07): cada evento cuesta una parte fija y otra según su
    tamaño, y un filtro simple es unas 3 veces más rápido que uno complejo. Los
    vCPU son la suma de las dos partes."""
    fuente = {"cantidad": 500, "horario": "parejo", "retencion_dias": 30, "consulta_dias": 7}
    complejo = cotizador.cotizar({"fuentes": [fuente], "ingesta": "logstash"})["cluster"]["logstash"]
    simple = cotizador.cotizar({"fuentes": [fuente], "ingesta": "logstash", "procesamiento": "simple"})["cluster"]["logstash"]
    assert complejo["mb_s"] == pytest.approx(simple["mb_s"])
    assert complejo["vcpu_necesarios"] == pytest.approx(complejo["mb_s"] / 0.76 + complejo["eventos_s"] / 2100)
    assert simple["vcpu_necesarios"] == pytest.approx(simple["mb_s"] / 2.9 + simple["eventos_s"] / 3700)
    assert simple["vcpu_necesarios"] < complejo["vcpu_necesarios"] / 2
    # Los mismos GB en eventos 5 veces más chicos piden más: pesa la parte fija.
    chicos = cotizador.cotizar({"fuentes": [{**fuente, "unidad": "eventos_s", "bytes_por_evento": 100,
                                             "cantidad": complejo["eventos_s"] / 2 * 5}],
                                "ingesta": "logstash"})["cluster"]["logstash"]
    assert chicos["mb_s"] == pytest.approx(complejo["mb_s"])
    assert chicos["vcpu_necesarios"] > complejo["vcpu_necesarios"] * 1.3


def test_un_archivo_por_dia_se_carga_en_las_horas_pedidas():
    """Un archivo diario de 77 GB (28 millones de líneas de 2,75 KB) con filtro
    complejo, cargado en 4 horas: unos 8 vCPU, como lo medido en producción (un
    nodo de 8 vCPU tarda 4 horas). Los nodos hot escriben a ese ritmo, no al del
    pico ni repartido en el día; no hace falta VPN."""
    fuente = {"cantidad": 28, "unidad": "millones_dia", "bytes_por_evento": 2750, "retencion_dias": 30, "consulta_dias": 7}
    r = cotizador.cotizar({"fuentes": [fuente], "origen": "otro_lugar", "ingesta": "diario", "horas_lote": 4})
    ls = r["cluster"]["logstash"]
    assert r["entrada"]["logstash"] == "diario" and ls["modo"] == "diario"
    assert ls["mb_s"] == pytest.approx(77000 / (4 * 3600))
    assert ls["vcpu_necesarios"] == pytest.approx(7.96, abs=0.01)
    assert ls["nodos"] * ls["vcpu"] >= 8
    assert r["volumen"]["mb_s_pico"] == pytest.approx(77000 / (4 * 3600)), "los nodos hot escriben el día en 4 horas"
    assert r["enlace"]["tipo"] == "obs" and not _items(r, "Virtual Private Network")
    assert any(f["que"] == "Qué tan rápido tienen que estar en OpenSearch" and f["respuesta"].endswith("cargado en 4 h")
               for f in r["respuestas"])
    assert any(s["que"] == "Un archivo por día desde OBS" for s in r["supuestos"])
    ocho = cotizador.cotizar({"fuentes": [fuente], "ingesta": "diario", "horas_lote": 8})["cluster"]["logstash"]
    lotes = cotizador.cotizar({"fuentes": [fuente], "ingesta": "lotes"})["cluster"]["logstash"]
    assert ocho["vcpu_necesarios"] == pytest.approx(ls["vcpu_necesarios"] / 2), "el doble de horas, la mitad de vCPU"
    assert lotes["vcpu_necesarios"] < ocho["vcpu_necesarios"], "en minutos se reparte en el día"
    assert "Horas para cargar el archivo del día" in str(_error({"fuentes": [fuente], "ingesta": "diario", "horas_lote": 0}))
    assert "Procesamiento en Logstash" in str(_error({"fuentes": [fuente], "ingesta": "logstash", "procesamiento": "otra"}))


def _error(datos):
    with pytest.raises(cotizador.DatoInvalido) as e:
        cotizador.cotizar(datos)
    return e.value


def test_por_lotes_desde_obs_baja_el_pico_y_no_pide_vpn():
    """Por lotes los datos llegan en minutos: Logstash y los nodos hot procesan el
    promedio con un 25 % de margen en vez del pico, los agentes suben a OBS por
    HTTPS (sin VPN) y los archivos crudos quedan una semana en OBS."""
    directo = cotizador.cotizar({"fuentes": [_MERCADO], "origen": "otro_lugar"})
    real = cotizador.cotizar({"fuentes": [_MERCADO], "origen": "otro_lugar", "ingesta": "logstash"})
    lotes = cotizador.cotizar({"fuentes": [_MERCADO], "origen": "otro_lugar", "ingesta": "lotes"})
    assert lotes["volumen"]["mb_s_pico"] == pytest.approx(directo["volumen"]["mb_s_pico"] * 1.25 / 3)
    assert lotes["cluster"]["logstash"]["vcpu_necesarios"] < real["cluster"]["logstash"]["vcpu_necesarios"]
    assert lotes["cluster"]["hot"]["escritura"] <= directo["cluster"]["hot"]["escritura"]
    assert lotes["enlace"]["tipo"] == "obs" and lotes["enlace"]["usd"] == 0
    assert not _items(lotes, "Virtual Private Network") and _items(directo, "Virtual Private Network")
    crudos = next(it for it in _items(lotes) if it["descripcion"] == "Crudos")
    assert {k: v for k, v, _ in crudos["campos"]}["Storage Space"] == "350 GB", "7 días de 50 GB"
    assert any("no hace falta la VPN" in a for a in lotes["avisos"])
    assert lotes["total_mes"] < real["total_mes"]
