r"""
NOESIS INTEGRAL v2 EXPERIMENTAL -- REFORMA V2 (25/08/2026)
====================================================================
Reescritura del motor de veredicto basada en principios_reforma_v2.md,
con tres correcciones adicionales sobre la version anterior, motivadas
por analisis de logs REALES de operacion en vivo (24-25/08/2026):

1. LUCHA PAREJA -> ABSTENCION OBLIGATORIA (Patron B del log real).
   Antes el motor podia devolver VERDE/ROJA igual en chop/lucha pareja
   real -- casi una moneda al aire por diseño. Ahora se detecta
   explicito (_lucha_pareja_dura) y fuerza NEUTRO, salvo que Tier 0/8i
   ya haya decidido con evidencia genuina.

2. BUG CONFIRMADO DEL STREAM CONGELADO (corregido en
   noesis_dashboard_bot.py, companero de este archivo, no aca adentro):
   cuando el activo se suspende (el 'open' no cambia por mucho tiempo),
   el bot viejo seguia acumulando ticks en el mismo AgregadorVela y, al
   recuperarse el stream, procesaba esa vela "gigante" (minutos de
   datos rotos) como si fuera una vela normal de 60s -- generando un
   veredicto corrompido justo en el peor momento posible. Ver
   noesis_dashboard_bot.py para el fix (deteccion de activo suspendido,
   descarta la vela corrupta en vez de leerla).

3. _punto6_extension_sospechosa ya no es codigo muerto: alimenta el
   disparador (a) de 8h fusionado (extension con pausa interna y
   decaimiento contra rival ausente).

Turnos ahora se agrupan por gap_propio real (Paso mecanico: Calculo de
Gap Propio, seccion 8j del documento), no por cambio de direccion
crudo -- necesario para que 8j juzgue autenticidad correctamente.
====================================================================

NOESIS INTEGRAL v1
==================================================================
Herramienta de APOYO (no operador) para lectura de velas de 60s de
EUR/USD-OTC en IQ Option, segun el marco cualitativo de Deivys
(lenguaje_lectura_de_velas_11.md).

Hace tres cosas:
  1. Se conecta al stream en vivo de IQ Option (misma API que el
     capturador_quirurgico_v3) y va viendo los ticks formandose.
  2. Ventana A (alta y angosta): muestra los MOVIMIENTOS de la vela
     actual agrupados POR TURNO (principio 1) -- pips, categoria de
     fuerza (las 5 del lector) y direccion (CALL/PUT). Arriba, una
     prediccion PROVISIONAL de la proxima vela ("si cerrara ahora"),
     como apoyo, con estilo tenue para no confundirla con la firme.
  3. Ventana B (solo color): cambia de color a la prediccion FIRME de
     la proxima vela, congelada al cierre real de la vela actual.
     Pensada para pegarse al lado de los botones de compra/venta.

NO opera. NO loguea (eso va en la v2). Solo muestra y sugiere.

------------------------------------------------------------------
HONESTIDAD SOBRE EL MOTOR DE VEREDICTO
------------------------------------------------------------------
El veredicto del marco es, en ultima instancia, un juicio de cierre
("quien tiene el aliento"). Las partes MECANIZABLES (los checklists
8b/8c/8d/8e, el terreno neto, la banda de proporcionalidad, la lucha
pareja) estan portadas aca lo mas fiel posible. Pero el desempate en
los cierres verdaderamente disputados es criterio, no formula -- este
motor lo APROXIMA con una heuristica de puntaje, no lo reproduce
exacto. En vivo, tratalo como lo que es: un apoyo para tu propia
lectura, no un oraculo. En la validacion contra las 4 velas historicas
reprodujo las lecturas hechas a mano, incluidas sus fallas -- o sea,
no acierta mas que la lectura manual, solo la muestra mas rapido.

Uso:
    # modo backtest (offline, para graduar contra CSV historicos):
    python noesis_integral_v1.py --backtest carpeta_con_csvs/

    # modo vivo (requiere iqoptionapi + .env con credenciales):
    python noesis_integral_v1.py
==================================================================
"""

import os
import sys
import csv
import time
import glob
import collections

# ------------------------------------------------------------------
# UMBRALES CALIBRADOS -- identicos al lector_velas_minimo.py
# ------------------------------------------------------------------
PAUSA_SEG = 1.85
TAG_GAP_MAX = 1.05
TAG_MIN_PIPS = 4.0
OPEN_TAG_MIN_PIPS = 6.0
MOVIMIENTO_MIN_PIPS = 2.0
OPEN_FRANJA_PIPS = 15.0

TIERS_PIPS = [
    (2.0, "CHIQUITO"),
    (4.0, "PEQUEÑO"),
    (6.0, "MEDIO"),
    (9.0, "FUERTE"),
    (float("inf"), "MUY FUERTE"),
]

# Ventana operable de Deivys: un rechazo solo es operable si ocurre
# antes de este segundo (principio 9 / seccion D del documento).
SEGUNDO_VENTANA_OPERABLE = 30.0

# Lucha pareja: ambos lados deben haber tomado control neto real
# (excursion >= este umbral) y cada lado haber liderado al menos esta
# fraccion del tiempo de la vela.
LUCHA_EXCURSION_MIN = 8.0
LUCHA_FRAC_MIN = 0.20


def clasificar_fuerza(pips):
    pips = abs(pips)
    for limite, nombre in TIERS_PIPS:
        if pips <= limite:
            return nombre
    return "MUY FUERTE"


# ==================================================================
# CAPA 1 -- INGESTA DE TICKS -> EVENTOS (cambios de precio reales)
# ==================================================================
# ==================================================================
# UMBRALES NUEVOS DE ESTE MOTOR (los demas ya vienen del header original)
# ==================================================================
TAG_CONTUNDENTE_MIN = 8.0          # 8i
AUTENTICIDAD_MIN_FRACCION = 0.5    # 8j: turno final debe ser >= mitad del pico
RATIO_ESTIRAMIENTO = 3.0           # 8h disparador (b)
DEFENSA_EXITOSA_VENTANA = 2.2      # 8c
DEFENSA_EXITOSA_MIN_PIPS = 2.0     # 8c


# ==================================================================
# CAPA 1 -- INGESTA DE TICKS -> EVENTOS (cambios de precio reales)
# ==================================================================
class AgregadorVela:
    """Recibe ticks crudos (precio, timestamp) y mantiene la lista de
    eventos (cambios de precio) anotados, mas los turnos agrupados.
    Se usa igual en vivo (tick a tick) que en backtest (de un tiro).

    FIX de fidelidad (reescritura completa del motor, 25/08/2026 -- REFORMA V2):
    ahora calcula gap_propio por grupo (tiempo desde el ULTIMO tick del
    MISMO lado, ignorando ticks del rival intercalados -- el "Paso
    mecanico: Calculo de Gap Propio" de principios_reforma_v2.md,
    seccion 8j) y usa ESE gap, no el cambio de direccion crudo, para
    decidir donde arranca un turno nuevo. La version anterior agrupaba
    turnos solo por "misma direccion consecutiva en el orden crudo de
    eventos", lo cual NO parte un turno cuando hay una pausa real
    (>=1.85s) dentro de una racha del mismo lado sin que el rival haya
    tocado nada en el medio -- eso rompia la mecanica exacta que 8j
    exige para juzgar autenticidad del golpe final."""

    def __init__(self, open_px, t0):
        self.open_px = open_px
        self.t0 = t0
        self.eventos = []
        self._prev_p = None
        self._prev_t = None
        self._max_visto = None
        self._min_visto = None
        self._ultimo_tiempo_propio = {"COMPRADOR": None, "VENDEDOR": None}

    def agregar_tick(self, precio, timestamp):
        p, t = precio, timestamp
        if self._prev_p is not None and p != self._prev_p:
            ev = {
                "elapsed": round(t - self.t0, 2),
                "dt": round(t - self._prev_t, 2),
                "precio": p,
                "d_pips": round((p - self._prev_p) * 100000, 1),
                "dist_open": round((p - self.open_px) * 100000, 1),
                "direccion": "COMPRADOR" if p > self._prev_p else "VENDEDOR",
            }
            self._anotar(ev)
            self.eventos.append(ev)
        if p != self._prev_p:
            self._prev_p, self._prev_t = p, t

    def _anotar(self, ev):
        ev["fuerza"] = clasificar_fuerza(ev["d_pips"])
        ev["imperceptible"] = abs(ev["d_pips"]) < MOVIMIENTO_MIN_PIPS
        ev["pausa"] = ev["dt"] >= PAUSA_SEG
        ev["latigazo"] = (ev["fuerza"] == "MUY FUERTE") and (ev["dt"] <= TAG_GAP_MAX)

        ev["tag"] = False
        if self.eventos:
            prev = self.eventos[-1]
            toco_max = self._max_visto is not None and prev["precio"] >= self._max_visto
            toco_min = self._min_visto is not None and prev["precio"] <= self._min_visto
            toco_open = abs(prev["precio"] - self.open_px) * 100000 <= OPEN_FRANJA_PIPS
            reviro = ev["direccion"] != prev["direccion"]
            inmediato = ev["dt"] <= TAG_GAP_MAX
            umbral_ok = (
                (toco_max or toco_min) and abs(ev["d_pips"]) >= TAG_MIN_PIPS
            ) or (toco_open and abs(ev["d_pips"]) >= OPEN_TAG_MIN_PIPS)
            if umbral_ok and reviro and inmediato:
                ev["tag"] = True

        # gap_propio / gap_rival (paso mecanico de principios_reforma_v2.md 8j)
        d = ev["direccion"]
        contrario = "VENDEDOR" if d == "COMPRADOR" else "COMPRADOR"
        t_prev_propio = self._ultimo_tiempo_propio[d]
        ev["gap_propio"] = (
            round(ev["elapsed"] - t_prev_propio, 2) if t_prev_propio is not None else None
        )
        t_prev_rival = self._ultimo_tiempo_propio[contrario]
        ev["gap_rival"] = (
            round(ev["elapsed"] - t_prev_rival, 2) if t_prev_rival is not None else None
        )
        self._ultimo_tiempo_propio[d] = ev["elapsed"]

        self._max_visto = ev["precio"] if self._max_visto is None else max(self._max_visto, ev["precio"])
        self._min_visto = ev["precio"] if self._min_visto is None else min(self._min_visto, ev["precio"])

    def turnos(self):
        """Agrupa eventos en turnos (principio 1): un turno nuevo
        arranca cuando gap_propio es None o >=PAUSA_SEG -- es decir,
        el criterio real del documento, no solo "cambio de direccion
        en el orden crudo". Esto respeta que un turno puede tener
        ticks del rival intercalados sin partirse (si el gap propio
        sigue siendo chico), y SI se parte si hay una pausa real
        propia aunque la direccion no haya cambiado en el medio."""
        turnos = []
        cur = None
        do_prev = 0.0
        for ev in self.eventos:
            d = ev["direccion"]
            nuevo_turno = (
                cur is None
                or cur["dir"] != d
                or (ev["gap_propio"] is not None and ev["gap_propio"] >= PAUSA_SEG)
                or ev["gap_propio"] is None
            )
            if nuevo_turno:
                if cur is not None:
                    turnos.append(cur)
                cur = {
                    "dir": d, "net": 0.0,
                    "do_start": do_prev, "do_end": ev["dist_open"],
                    "t_start": ev["elapsed"], "t_end": ev["elapsed"],
                    "gap_entrada": ev["dt"], "max_gap": ev["dt"],
                    "has_lat": False, "has_tag": False, "n_lat": 0,
                    "n_ticks": 0, "tiene_pausa_interna": False,
                    "magnitudes": [],
                }
            cur["net"] += ev["d_pips"]
            cur["do_end"] = ev["dist_open"]
            cur["t_end"] = ev["elapsed"]
            cur["max_gap"] = max(cur["max_gap"], ev["dt"])
            cur["n_ticks"] += 1
            cur["magnitudes"].append(ev["d_pips"])
            if cur["n_ticks"] > 1 and ev["gap_propio"] is not None and ev["gap_propio"] >= PAUSA_SEG:
                cur["tiene_pausa_interna"] = True
            if ev["latigazo"]:
                cur["has_lat"] = True
                cur["n_lat"] += 1
            if ev["tag"]:
                cur["has_tag"] = True
            do_prev = ev["dist_open"]
        if cur is not None:
            turnos.append(cur)
        for t in turnos:
            t["net"] = round(t["net"], 1)
            t["cat"] = clasificar_fuerza(t["net"])
        return turnos


# ==================================================================
# CAPA 2 -- MOTOR DE VEREDICTO
# ==================================================================
# Reescritura completa (25/08/2026 -- REFORMA V2) para reflejar el razonamiento
# aplicado en vivo sesion tras sesion (17/18, luego 20/22 sin perdida
# real) en vez de la heuristica de puntaje simetrico del motor viejo.
# Esa heuristica vieja tenia un problema estructural concreto: el
# termino "direccion del ultimo turno real" pesaba lo mismo (+-3.0)
# que el bonus de "cierre a 90%+ de su extremo", asi que CUALQUIER
# pullback chiquito de 1 tick justo antes del cierre cancelaba una
# senal de dominio de terreno neto clarisima -- eso es lo que producia
# tantos NEUTRO y probablemente parte de las rachas de perdida: el
# motor descartaba (o invertia) lecturas que a ojo eran claras.
#
# La correccion de fondo no es "ajustar un peso" sino cambiar el
# ORDEN DE PRECEDENCIA: terreno neto extremo (Tier 3/8m) y forma de
# curva completa (Tier 2/8j+8l) se evaluan ANTES y con jerarquia
# propia -- un solo tick de ruido al cierre no puede tumbar una lectura
# ya sostenida por el RECORRIDO COMPLETO de la vela. Fiel al principio
# 5 del documento: comparar cada grupo CONTRA SI MISMO a lo largo de
# TODA la formacion, no solo mirar quien toco el ultimo precio.

_ORDEN_CONF = ["baja", "moderada", "moderada-alta", "alta"]


def _res(color, confianza, lucha, motivo, score=0.0, bajo_voltaje=False,
         abstiene=False, tier=None, tension=False, pullback=None):
    return {"color": color, "confianza": confianza, "lucha_pareja": lucha,
            "motivo": motivo, "score": round(score, 1),
            "bajo_voltaje": bajo_voltaje, "abstiene": abstiene,
            "tier": tier, "tension": tension, "pullback": pullback}


def _flip(c):
    return "ROJA" if c == "VERDE" else ("VERDE" if c == "ROJA" else c)


def _contrario(g):
    return "VENDEDOR" if g == "COMPRADOR" else "COMPRADOR"


def _color_de_grupo(g):
    return "VERDE" if g == "COMPRADOR" else "ROJA"


def _turnos_de(turnos, grupo):
    return [t for t in turnos if t["dir"] == grupo]


def _pico_abs(turnos_grupo):
    if not turnos_grupo:
        return 0.0
    return max(abs(t["net"]) for t in turnos_grupo)


def _reales(turnos):
    """Turnos con magnitud real (no puramente imperceptible)."""
    return [t for t in turnos if abs(t["net"]) >= MOVIMIENTO_MIN_PIPS or t["n_ticks"] > 1]


# ------------------------------------------------------------------
# Tier 0 -- 8i: Tag Contundente en el Tramo Final
# ------------------------------------------------------------------
def _tier0_8i(agg):
    """El grupo que avanza debe hacerlo en ausencia REAL del otro
    (silencio real, >=5s, del que luego aparece con el tag). El tag
    debe ser >=8p y caer dentro de los ultimos ~3s de la vela."""
    eventos = agg.eventos
    if not eventos:
        return None
    t_cierre = eventos[-1]["elapsed"]
    ventana = [e for e in eventos if t_cierre - e["elapsed"] <= 3.0]
    # buscar, dentro de la ventana final, un tick >=8p cuyo propio gap
    # (silencio previo del MISMO grupo que lo hace) sea >=5s
    for e in reversed(ventana):
        if abs(e["d_pips"]) >= TAG_CONTUNDENTE_MIN:
            if e["gap_propio"] is not None and e["gap_propio"] >= 5.0:
                return {
                    "grupo": e["direccion"], "magnitud": e["d_pips"],
                    "silencio_previo": e["gap_propio"], "t": e["elapsed"],
                }
    return None


# ------------------------------------------------------------------
# Tier 1 -- gate de regimen
# ------------------------------------------------------------------
def _es_bajo_voltaje(eventos):
    return not any(e["fuerza"] in ("FUERTE", "MUY FUERTE") for e in eventos)


def _racha_densa(eventos_grupo):
    """Mayor racha con gap_propio <=1.2s, 3+ ticks (cuenta imperceptibles,
    principio del documento: 8g corre ANTES de filtrar imperceptibles)."""
    mejor = None
    actual = []
    for e in eventos_grupo:
        if not actual or (e["gap_propio"] is not None and e["gap_propio"] <= 1.2):
            actual.append(e)
        else:
            if len(actual) >= 3 and (mejor is None or len(actual) > len(mejor)):
                mejor = actual
            actual = [e]
    if len(actual) >= 3 and (mejor is None or len(actual) > len(mejor)):
        mejor = actual
    return mejor


def _tier1_8g(agg):
    """Bajo voltaje: cruzar la racha mas densa de cada grupo contra el
    hueco mas largo del RIVAL en esa misma ventana temporal."""
    eventos = agg.eventos
    candidatos = []
    for grupo in ("COMPRADOR", "VENDEDOR"):
        ev_grupo = [e for e in eventos if e["direccion"] == grupo]
        racha = _racha_densa(ev_grupo)
        if not racha:
            continue
        t_ini, t_fin = racha[0]["elapsed"], racha[-1]["elapsed"]
        rival = _contrario(grupo)
        huecos_rival = [
            e["gap_propio"] for e in eventos
            if e["direccion"] == rival and e["gap_propio"] is not None
            and t_ini <= e["elapsed"] <= t_fin + 2.0
        ]
        hueco_max = max(huecos_rival) if huecos_rival else 0.0
        # tambien contar si el rival esta simplemente ausente en toda
        # esa ventana (ningun tick del rival cae ahi)
        rival_en_ventana = any(
            e["direccion"] == rival and t_ini <= e["elapsed"] <= t_fin
            for e in eventos
        )
        if not rival_en_ventana:
            hueco_max = max(hueco_max, t_fin - t_ini)
        candidatos.append({
            "grupo": grupo, "n_ticks": len(racha),
            "t_ini": t_ini, "t_fin": t_fin, "hueco_rival": hueco_max,
        })
    if not candidatos:
        return None
    ganador = max(candidatos, key=lambda c: c["hueco_rival"])
    if ganador["hueco_rival"] < 1.2:
        return None
    return ganador


# ------------------------------------------------------------------
# Tier 2 -- 8j (autenticidad, insumo) + 8h (estiramiento, insumo) + 8l
# ------------------------------------------------------------------
def _check_8j(turnos, grupo):
    """¿El ultimo turno real del grupo es autentico contra su propio
    pico historico, o es una claudicacion disfrazada?"""
    tg = _turnos_de(turnos, grupo)
    if not tg:
        return {"autentico": True, "fraccion": None}
    ultimo = tg[-1]
    pico_previo = _pico_abs(tg[:-1])
    if pico_previo == 0:
        return {"autentico": True, "fraccion": None, "ultimo": ultimo}
    fraccion = abs(ultimo["net"]) / pico_previo
    return {
        "autentico": fraccion >= AUTENTICIDAD_MIN_FRACCION,
        "fraccion": round(fraccion, 2), "ultimo": ultimo,
        "pico_previo": pico_previo,
    }


def _check_8h(turnos, grupo):
    """Estiramiento injustificado -- OR de dos disparadores, ambos
    heredados del documento (v9): (a) el ultimo turno tiene una pausa
    real interna Y decae en magnitud dentro de si mismo, seguido de
    silencio del rival antes de arrancar -- extension sin necesidad
    (ex-8b-pt6); (b) el ultimo turno es >=3x el promedio de los 2-3
    turnos previos del mismo grupo, sin escalada gradual previa --
    salto sospechoso."""
    tg = _turnos_de(turnos, grupo)
    if len(tg) < 2:
        return {"estiramiento": False}
    ultimo = tg[-1]

    disparador_a = False
    if ultimo["tiene_pausa_interna"] and len(ultimo["magnitudes"]) >= 3:
        primera_mitad = ultimo["magnitudes"][: len(ultimo["magnitudes"]) // 2]
        segunda_mitad = ultimo["magnitudes"][len(ultimo["magnitudes"]) // 2:]
        if primera_mitad and segunda_mitad:
            decae = (sum(abs(x) for x in segunda_mitad) / len(segunda_mitad)) < \
                    (sum(abs(x) for x in primera_mitad) / len(primera_mitad))
            disparador_a = decae

    disparador_b = False
    anteriores = tg[-4:-1] if len(tg) >= 4 else tg[:-1]
    if anteriores:
        promedio = sum(abs(t["net"]) for t in anteriores) / len(anteriores)
        if promedio > 0:
            ratio = abs(ultimo["net"]) / promedio
            # sin escalada gradual previa = los anteriores no venian
            # ya subiendo hacia ese tamaño
            venia_escalando = len(anteriores) >= 2 and abs(anteriores[-1]["net"]) > abs(anteriores[0]["net"]) * 1.5
            disparador_b = ratio >= RATIO_ESTIRAMIENTO and not venia_escalando

    return {"estiramiento": disparador_a or disparador_b,
            "via_a": disparador_a, "via_b": disparador_b}


def _clasificar_forma(turnos_grupo):
    """monotona < fluctuante < sostenida < escalada, en fuerza creciente.
    None si no hay suficientes turnos para clasificar."""
    if len(turnos_grupo) < 2:
        return None
    magnitudes = [abs(t["net"]) for t in turnos_grupo]
    pico = max(magnitudes)
    idx = magnitudes.index(pico)
    post = magnitudes[idx:]
    if len(post) < 2:
        return None
    if post[-1] >= pico * 0.95:
        return "escalada"
    if len(post) >= 4 and all(post[i] <= post[i - 1] * 1.05 for i in range(1, len(post))):
        return "monotona"
    if any(post[i] > post[i - 1] * 1.15 for i in range(1, len(post))):
        return "fluctuante"
    return "sostenida"


_FUERZA_FORMA = {"ausente": -2, "fisura": -1, "monotona": 0, "fluctuante": 1,
                  "sostenida": 2, "escalada": 3, None: 1}


def _tier2(turnos):
    """8j y 8l corridos juntos: 8j y 8h alimentan la clasificacion de
    8l como filtro obligatorio -- si el turno final falla autenticidad
    o cae en estiramiento, ESE grupo se lee como 'fisura' (mas debil
    que monotona) sin importar que forma tenga el resto de su curva."""
    detalle = {}
    fuerzas = {}
    for grupo in ("COMPRADOR", "VENDEDOR"):
        tg = _turnos_de(turnos, grupo)
        j = _check_8j(turnos, grupo)
        h = _check_8h(turnos, grupo)
        detalle[grupo] = {"8j": j, "8h": h}
        if not tg:
            # FIX (26/08/2026): un grupo sin ningun turno real no es
            # "sostenida" -- es "ausente", la categoria mas debil de
            # todas. El bug anterior (default a "sostenida" cuando
            # _clasificar_forma no tenia datos) hacia que un rival
            # practicamente ausente pudiera "ganarle" al grupo
            # realmente dominante solo porque este ultimo tuvo una
            # fisura marginal en su turno final -- exactamente el tipo
            # de error que alimenta el Patron A (voltear contra una
            # tendencia real por una pausa normal).
            fuerzas[grupo] = "ausente"
        elif not j["autentico"] or h["estiramiento"]:
            fuerzas[grupo] = "fisura"
        else:
            forma = _clasificar_forma(tg)
            if forma is None:
                # FIX (26/08/2026, segunda mitad del mismo bug): un
                # grupo con UN SOLO turno tampoco tiene historial para
                # confirmar nada -- _clasificar_forma no puede
                # clasificar una trayectoria con un solo punto, y
                # defaultear eso a "sostenida" repetia el mismo error
                # que el caso "ausente" (un poke aislado sin track
                # record no es evidencia de fuerza sostenida). Se lee
                # como "fisura": mostro presencia real, pero sin nada
                # que confirme que puede sostenerla.
                forma = "fisura"
            fuerzas[grupo] = forma
        detalle[grupo]["forma"] = fuerzas[grupo]

    fc, fv = fuerzas["COMPRADOR"], fuerzas["VENDEDOR"]
    nc, nv = _FUERZA_FORMA[fc], _FUERZA_FORMA[fv]

    if nc == nv:
        return None, detalle  # Tier 2 no desambigua
    ganador = "COMPRADOR" if nc > nv else "VENDEDOR"
    return ganador, detalle


# ------------------------------------------------------------------
# Tier 3 -- 8m: Apagon Real vs. Desgaste
# ------------------------------------------------------------------
FISURA_EXTREMA_RATIO = 0.55  # AJUSTADO (29/08/2026, backtest real de 72 velas):
                              # con 0.7, el sub-chequeo "sin_fisura_extrema" era
                              # el UNICO confirmador en el 100% de los fallos de
                              # 3/8m encontrados -- demasiado permisivo, dejaba
                              # pasar como "dominio limpio" casos donde el rival
                              # si habia mostrado presencia real. Bajado a 0.55:
                              # el rival necesita menos terreno relativo para
                              # contar como fisura real, endureciendo este
                              # sub-chequeo especifico sin tocar presencia_constante.


def _dominante_por_extremo(agg):
    """FIX (26/08/2026, comparando con otro motor): el dominante de
    Tier 3 se define por quien alcanzo la EXCURSION MAS EXTREMA
    (maximo o minimo de dist_open), no por el signo del cierre. Esto
    es mas fiel al concepto de 8m ("quien tomo control real en su
    punto mas fuerte") -- el cierre puede haberse desdibujado con
    ruido de ultimo momento sin que eso signifique que el otro lado
    dejo de ser el dominante real de la vela."""
    eventos = agg.eventos
    if not eventos:
        return None
    dist_max = max(e["dist_open"] for e in eventos)
    dist_min = min(e["dist_open"] for e in eventos)
    if dist_max == 0 and dist_min == 0:
        return None
    return "COMPRADOR" if abs(dist_max) >= abs(dist_min) else "VENDEDOR"


def _tier3_8m(agg, dominante_terreno):
    """Para el grupo dominante (por extremo, no por cierre): ¿el
    contrario tuvo Presencia Constante (sin silencios reales >=5s,
    contando tambien los bordes de la vela) y/o el dominante logro
    Ausencia de Fisura Extrema (el turno mas grande del contrario
    nunca alcanzo una fraccion real del extremo del dominante)?"""
    if dominante_terreno is None:
        return None
    eventos = agg.eventos
    if not eventos:
        return None
    contrario = _contrario(dominante_terreno)
    fin_vela = eventos[-1]["elapsed"]

    # FIX: silencio real ahora incluye los bordes de la vela -- desde
    # el arranque hasta el primer tick real del contrario, y desde su
    # ultimo tick real hasta el cierre. Antes solo se median huecos
    # ENTRE ticks propios intermedios, dejando pasar sin contar una
    # ausencia total al principio o al final de la formacion.
    reales_contrario = [e for e in eventos if e["direccion"] == contrario and not e["imperceptible"]]
    if reales_contrario:
        bordes = [0.0] + [e["elapsed"] for e in reales_contrario] + [fin_vela]
    else:
        bordes = [0.0, fin_vela]
    huecos = [round(b - a, 2) for a, b in zip(bordes, bordes[1:])]
    silencio_max = max(huecos) if huecos else 0.0
    presencia_constante = silencio_max < 5.0

    # FIX: fisura extrema ahora es un ratio proporcional (rival >=70%
    # del extremo del dominante), no un umbral fijo en pips -- un
    # umbral fijo es demasiado laxo en velas grandes (8p es ruido
    # contra un extremo de 100p) y demasiado estricto en velas chicas.
    dist_max = max(e["dist_open"] for e in eventos)
    dist_min = min(e["dist_open"] for e in eventos)
    extremo_dominante = dist_max if dominante_terreno == "COMPRADOR" else abs(dist_min)
    turnos = agg.turnos()
    turnos_contrario = _turnos_de(turnos, contrario)
    mayor_turno_contrario = max((abs(t["net"]) for t in turnos_contrario), default=0.0)
    fisura_extrema = (extremo_dominante > 0) and (mayor_turno_contrario >= FISURA_EXTREMA_RATIO * extremo_dominante)
    sin_fisura_extrema = not fisura_extrema

    confirma = presencia_constante or sin_fisura_extrema
    # FIX (29/08/2026, backtest real): "sin_fisura_extrema" sola, sin
    # "presencia_constante" acompañando, resultó ser el UNICO
    # confirmador en el 100% de los fallos de este tier encontrados en
    # rachas largas -- probado con dos umbrales distintos (0.7 y 0.55),
    # sin diferencia. El problema no era el numero del umbral, era que
    # ese sub-chequeo SOLO no es confiable para decidir. confirma_fuerte
    # exige AMBOS a la vez -- se usa cuando Tier3 tiene que decidir SIN
    # el respaldo de Tier2 (ver leer_vela). El OR de "confirma" se deja
    # intacto para cuando Tier2 y Tier3 ya coinciden, caso en que una
    # segunda fuente ya esta confirmando igual y el riesgo es menor.
    confirma_fuerte = presencia_constante and sin_fisura_extrema
    return {
        "confirma": confirma,
        "confirma_fuerte": confirma_fuerte,
        "presencia_constante": presencia_constante,
        "sin_fisura_extrema": sin_fisura_extrema,
        "silencio_max_contrario": silencio_max,
    }


# ------------------------------------------------------------------
# Tier 4 -- 8c: Defensa Exitosa (con candado de trivialidad 18/08)
# ------------------------------------------------------------------
def _tier4_8c(agg):
    eventos = agg.eventos
    decisivos = [i for i, e in enumerate(eventos) if e.get("tag") or e.get("latigazo")]
    if not decisivos:
        return None
    idx = decisivos[-1]
    ev_decisivo = eventos[idx]
    tageador = ev_decisivo["direccion"]
    tageado = _contrario(tageador)

    respuesta = None
    for e in eventos[idx + 1:]:
        if e["direccion"] == tageado:
            respuesta = e
            break
    if respuesta is None:
        return None

    delta_t = respuesta["elapsed"] - ev_decisivo["elapsed"]
    respondio_real = delta_t <= DEFENSA_EXITOSA_VENTANA and abs(respuesta["d_pips"]) >= DEFENSA_EXITOSA_MIN_PIPS
    idx_resp = eventos.index(respuesta)
    volvio_a_presionar = any(e["direccion"] == tageador for e in eventos[idx_resp + 1:])
    t_cierre = eventos[-1]["elapsed"]
    en_margen_real = (t_cierre - respuesta["elapsed"]) > 1.0  # candado: no coincide con el corte

    return {
        "defensa_exitosa": respondio_real and not volvio_a_presionar and en_margen_real,
        "trivial": respondio_real and not volvio_a_presionar and not en_margen_real,
        "grupo": tageado,
    }


# ------------------------------------------------------------------
# Tier 5 -- capa mecanica base (SOLO ultimo recurso)
# ------------------------------------------------------------------
def _terreno_neto(agg):
    eventos = agg.eventos
    dos = [e["dist_open"] for e in eventos]
    return {"maximo": max(dos), "minimo": min(dos), "cierre": dos[-1]}


def _tier5(agg, turnos, terreno):
    """Ultimo recurso, y a diferencia del motor viejo, NO usa pesos
    simetricos que un solo tick de ruido puede cancelar. Jerarquia
    interna propia: (a) cierre a >=90% de su extremo -> ese dato solo
    ya decide con confianza moderada; (b) si no, terreno neto simple +
    ultimo TURNO real (no tick aislado) coincidiendo -> confianza baja;
    (c) si ni siquiera eso -> abstencion real."""
    cierre, maximo, minimo = terreno["cierre"], terreno["maximo"], terreno["minimo"]

    cerca_del_maximo = (
        cierre >= 0 and maximo > 0
        and (1 - (maximo - cierre) / max(maximo, 1e-9)) >= 0.90
    )
    cerca_del_minimo = (
        cierre <= 0 and minimo < 0
        and (1 - (cierre - minimo) / max(-minimo, 1e-9)) >= 0.90
    )
    if cerca_del_maximo:
        return "COMPRADOR", "moderada", "cierre a >=90% de su máximo (terreno neto extremo)"
    if cerca_del_minimo:
        return "VENDEDOR", "moderada", "cierre a >=90% de su mínimo (terreno neto extremo)"

    reales = _reales(turnos)
    if not reales:
        return None, None, "sin turnos reales suficientes"
    ultimo_real = reales[-1]
    signo_terreno = "COMPRADOR" if cierre > 0 else ("VENDEDOR" if cierre < 0 else None)

    if signo_terreno is not None and ultimo_real["dir"] == signo_terreno:
        return signo_terreno, "baja", "terreno neto simple coincide con último turno real"

    if abs(cierre) < 3.0:
        return None, None, "terreno neto casi plano, sin señal de ningún tier"

    # terreno neto y ultimo turno real discrepan: no forzar con
    # confianza engañosa -- esto ES la vela ambigua, se marca como tal
    return None, None, "terreno neto y último turno real discrepan sin más apoyo"


# ------------------------------------------------------------------
# Capa transversal -- 8k: irregularidad como evidencia direccional
# ------------------------------------------------------------------
def _8k_irregularidad(detalle_tier2, ganador, forma_ganador=None, requiere_solo_8h=False):
    """Si el turno final del GANADOR fallo autenticidad (8j) o cayo en
    estiramiento (8h), eso es evidencia EN CONTRA suyo -- pero solo se
    aplica si la base de su triunfo fue justamente Tier 2 (ese turno
    puntual). Si el triunfo vino de Tier 3 (terreno neto sostenido en
    TODA la vela), un tick de ruido en el cierre no debe voltear una
    lectura respaldada por el recorrido completo -- esa es la
    correccion de fondo frente al motor viejo.

    FIX (26/08/2026, regla 7 de 8m, comparando con otro motor): si
    ademas Tier3 confirma independientemente el mismo color (pasar
    `requiere_solo_8h=True`), una falla generica de 8j sola YA NO
    alcanza para voltear -- 8j falla en casi cualquier racha sostenida
    real, no es una señal rara. Solo 8h (estiramiento, mas especifico)
    puede voltear un veredicto que Tier3 ya confirmo fuerte. Caso real
    documentado: 4/4 operaciones perdidas en sesion del 26/08 por este
    exacto patron (Tier3 confirmado por ambos sub-chequeos, volteado
    por 8j generico solo).

    FIX propio (mismo dia): nunca voltear HACIA un grupo clasificado
    como 'ausente' (sin ningun turno real) -- un grupo sin presencia
    real nunca es una apuesta mejor que uno con fisura marginal pero
    presencia real."""
    if ganador is None or detalle_tier2 is None:
        return False
    info = detalle_tier2.get(ganador)
    if info is None:
        return False
    contrario = _contrario(ganador)
    forma_contrario = detalle_tier2.get(contrario, {}).get("forma")
    if forma_contrario == "ausente":
        return False  # nunca voltear hacia un lado sin presencia real
    if requiere_solo_8h:
        return bool(info["8h"]["estiramiento"])
    return (not info["8j"]["autentico"]) or info["8h"]["estiramiento"]


# ------------------------------------------------------------------
# Deteccion explicita de Lucha Pareja -> abstencion real (Patron B)
# ------------------------------------------------------------------
# Hallazgo del log real (24-25/08/2026, analisis de otra instancia):
# en chop/lucha pareja (precio oscilando en banda angosta, cambiando
# de signo vela a vela sin direccion neta) el motor viejo seguia
# devolviendo VERDE/ROJA en vez de abstenerse -- en un regimen de
# ruido puro eso es, por definicion, casi una moneda al aire, y
# contribuye a las rachas de perdida. Principio 7 del documento ya lo
# dice: "dialogo verdaderamente parejo -> gana el punto de entrada, no
# la direccion". Esto lo hace explicito y OBLIGATORIO, no opcional.
def _lucha_pareja_dura(agg):
    eventos = agg.eventos
    if not eventos:
        return False
    t_total = eventos[-1]["elapsed"] - eventos[0]["elapsed"]
    if t_total <= 0:
        return False

    max_comprador = max((e["dist_open"] for e in eventos), default=0.0)
    max_vendedor = abs(min((e["dist_open"] for e in eventos), default=0.0))
    ambos_tomaron_control = (max_comprador >= LUCHA_EXCURSION_MIN and
                              max_vendedor >= LUCHA_EXCURSION_MIN)
    if not ambos_tomaron_control:
        return False

    tiempo_comprador = 0.0
    tiempo_vendedor = 0.0
    for i in range(1, len(eventos)):
        dt = eventos[i]["elapsed"] - eventos[i - 1]["elapsed"]
        if eventos[i - 1]["dist_open"] > 0:
            tiempo_comprador += dt
        elif eventos[i - 1]["dist_open"] < 0:
            tiempo_vendedor += dt
    frac_c = tiempo_comprador / t_total
    frac_v = tiempo_vendedor / t_total
    return frac_c >= LUCHA_FRAC_MIN and frac_v >= LUCHA_FRAC_MIN



def _pullback_operable(agg):
    eventos = agg.eventos
    tempranos = [e for e in eventos if e["elapsed"] <= SEGUNDO_VENTANA_OPERABLE]
    if not tempranos:
        return None
    extremos = [e["dist_open"] for e in tempranos]
    return {"max_temprano": max(extremos), "min_temprano": min(extremos)}


# ------------------------------------------------------------------
# Memoria de tendencia entre velas (correccion Patron A, 26/08/2026)
# ------------------------------------------------------------------
# leer_vela() es stateless por diseño (lee una vela por vez) -- pero
# eso significa que no tiene forma de notar "vengo prediciendo en
# contra de un movimiento real que sigue, vela tras vela". Esta
# memoria corta (modulo, vive mientras el proceso del bot este vivo)
# guarda el color y la magnitud real de las ultimas velas cerradas
# para poder exigir mas evidencia antes de voltear en contra de una
# tendencia real de 2+ velas -- sin esto, Tier2 podia voltear el
# veredicto por una simple pausa normal dentro de una tendencia viva,
# confundiendola con agotamiento real (Patron A del log 24-25/08).
_HISTORIAL_VELAS = collections.deque(maxlen=5)
_TENDENCIA_MIN_VELAS = 2
_TENDENCIA_MIN_MAGNITUD = 15.0


def _registrar_historial(color_real, magnitud_real):
    _HISTORIAL_VELAS.append((color_real, magnitud_real))


def _tendencia_reciente():
    """¿Las ultimas _TENDENCIA_MIN_VELAS reales cerraron en el MISMO
    color con magnitud real (>=_TENDENCIA_MIN_MAGNITUD cada una)?
    Devuelve el color de la tendencia, o None si no hay una clara."""
    if len(_HISTORIAL_VELAS) < _TENDENCIA_MIN_VELAS:
        return None
    ultimas = list(_HISTORIAL_VELAS)[-_TENDENCIA_MIN_VELAS:]
    colores = {c for c, m in ultimas}
    if len(colores) != 1:
        return None
    color = colores.pop()
    if not all(abs(m) >= _TENDENCIA_MIN_MAGNITUD for c, m in ultimas):
        return None
    return color


def reset_historial_tendencia():
    """Llamar al cambiar de activo o al reiniciar sesion -- evita que
    la tendencia de un activo/sesion vieja contamine el nuevo."""
    _HISTORIAL_VELAS.clear()


# ------------------------------------------------------------------
# MOTOR PRINCIPAL
# ------------------------------------------------------------------
def leer_vela(agg):
    eventos = agg.eventos
    if len(eventos) < 3:
        return _res("NEUTRO", "baja", False, "muy pocos ticks reales para leer", abstiene=True)

    # Registrar el cierre REAL de esta vela para la memoria de
    # tendencia ANTES de cualquier return -- si no, un return temprano
    # (lucha pareja, ruleta) se saltaria el registro y la memoria de
    # tendencia se iria degradando con el tiempo.
    _terreno_para_historial = _terreno_neto(agg)
    _color_real_vela = ("VERDE" if _terreno_para_historial["cierre"] > 0
                         else ("ROJA" if _terreno_para_historial["cierre"] < 0 else None))
    if _color_real_vela:
        _registrar_historial(_color_real_vela, _terreno_para_historial["cierre"])

    turnos = agg.turnos()
    t_cierre = eventos[-1]["elapsed"]

    # --- Tier 0: 8i ---
    r0 = _tier0_8i(agg)
    if r0:
        color = _color_de_grupo(r0["grupo"])
        return _res(color, "alta", False,
                    f"Tier0/8i: tag contundente {r0['magnitud']:+.1f}p de {r0['grupo']} "
                    f"en t={r0['t']}s tras silencio real de {r0['silencio_previo']}s -- "
                    f"predomina sobre todo.",
                    tier="0/8i")

    # --- Deteccion dura de Lucha Pareja: abstencion obligatoria ---
    # FIX de orden: esto debe correr ANTES del gate de Tier 1 (8g), no
    # despues -- si no, una vela genuinamente pareja pero de bajo
    # voltaje puede colarse por el camino de 8g (que busca rafagas
    # locales puntuales) sin pasar nunca por este chequeo global. Solo
    # Tier 0/8i (el mas decisivo y menos ambiguo de todos) tiene
    # prioridad por encima de esta abstencion.
    if _lucha_pareja_dura(agg):
        return _res("NEUTRO", "—", True,
                    "Lucha pareja dura: ambos grupos tomaron control real "
                    "(excursión ≥8p cada uno) durante una fracción significativa "
                    "del tiempo -- vela genuinamente pareja, se aborda por "
                    "principio 7/9 en vez de forzar color.",
                    abstiene=True, tier="lucha_pareja")

    # --- Tier 1: gate ---
    bajo_voltaje = _es_bajo_voltaje(eventos)
    if bajo_voltaje:
        r1 = _tier1_8g(agg)
        if r1:
            color = _color_de_grupo(r1["grupo"])
            return _res(color, "moderada-alta", False,
                        f"Tier1/8g (bajo voltaje): ráfaga de {r1['grupo']} "
                        f"({r1['n_ticks']} ticks) cruza silencio de "
                        f"{r1['hueco_rival']:.1f}s del rival en esa ventana.",
                        bajo_voltaje=True, tier="1/8g")
        # sin cruce claro -> sigue a Tier 5 igual, pero marcado bajo voltaje

    # --- Tier 2: 8j + 8h -> 8l ---
    ganador_t2, detalle_t2 = _tier2(turnos)

    # --- Tier 3: 8m ---
    terreno = _terreno_neto(agg)
    dominante_terreno = "COMPRADOR" if terreno["cierre"] > 0 else (
        "VENDEDOR" if terreno["cierre"] < 0 else None)
    # FIX: 8m evalua sobre el dominante por EXTREMO (quien tomo control
    # real en su punto mas fuerte), no por el signo del cierre -- ver
    # _dominante_por_extremo. dominante_terreno (por cierre) se sigue
    # usando para Tier5/historial mas abajo, que si son sobre el cierre.
    dominante_extremo = _dominante_por_extremo(agg)
    r3 = _tier3_8m(agg, dominante_extremo)
    ganador_t3 = dominante_extremo if (r3 and r3["confirma"]) else None
    # FIX (29/08/2026): cuando Tier3 tiene que decidir SOLO (sin que
    # Tier2 lo respalde), exige confirma_fuerte (AMBOS sub-chequeos),
    # no el OR laxo -- el OR se deja solo para cuando Tier2 y Tier3 ya
    # coinciden (ahi el riesgo es menor, hay una segunda fuente).
    ganador_t3_solo = dominante_extremo if (r3 and r3.get("confirma_fuerte")) else None

    color, confianza, tier, motivo, tension = None, None, None, "", False

    if ganador_t2 and ganador_t3:
        if ganador_t2 == ganador_t3:
            color = _color_de_grupo(ganador_t2)
            confianza = "alta"
            tier = "2+3"
            motivo = (f"Tier2 y Tier3 coinciden en {ganador_t2}: forma de curva "
                      f"({detalle_t2[ganador_t2]['forma']}) y 8m "
                      f"(presencia_constante={r3['presencia_constante']}, "
                      f"sin_fisura_extrema={r3['sin_fisura_extrema']}).")
        else:
            # CORRECCION Patron A (26/08/2026): antes, Tier2 SIEMPRE
            # ganaba este empate -- incluso cuando su unica base era
            # que el lado dominante (confirmado por Tier3/terreno neto
            # de TODA la vela) cayo a "fisura" por una sola pausa/salto
            # marginal en su ultimo turno. Eso es exactamente confundir
            # una pausa normal dentro de una tendencia viva con
            # agotamiento real -- la causa identificada en el log real
            # de la peor racha (24-25/08). Ahora Tier2 solo gana este
            # empate si trae una señal ACTIVA fuerte a favor del lado
            # que propone (escalada/sostenida), no solo porque el
            # rival degrado a fisura. Si su señal es marginal Y ademas
            # hay una tendencia real de 2+ velas confirmada en la
            # MISMA direccion que Tier3, se respeta la tendencia en
            # vez de voltear.
            forma_t2 = detalle_t2[ganador_t2]["forma"]
            senal_t2_fuerte = forma_t2 in ("escalada", "sostenida")
            tendencia = _tendencia_reciente()

            if senal_t2_fuerte:
                color = _color_de_grupo(ganador_t2)
                confianza = "baja"
                tier = "2 (señal activa fuerte, Tier3 cede)"
                motivo = (f"Tier2 señala {ganador_t2} con forma ACTIVA fuerte "
                          f"({forma_t2}) contra {detalle_t2[_contrario(ganador_t2)]['forma']} "
                          f"de {_contrario(ganador_t2)}; Tier3/8m daba default {ganador_t3} "
                          f"por terreno neto, pero cede ante señal activa concreta. Caso abierto A0.")
                tension = True
            elif tendencia == ganador_t3:
                color = _color_de_grupo(ganador_t3)
                confianza = "baja"
                tier = "3 (tendencia real de 2+ velas respetada sobre fisura marginal de Tier2)"
                motivo = (f"Tier2 quería voltear a {ganador_t2} solo porque "
                          f"{ganador_t3} degradó a '{forma_t2 if ganador_t2 != ganador_t3 else detalle_t2[ganador_t3]['forma']}' "
                          f"por un turno marginal -- pero hay tendencia real confirmada de "
                          f"{_TENDENCIA_MIN_VELAS}+ velas en {ganador_t3} (≥{_TENDENCIA_MIN_MAGNITUD}p cada una). "
                          f"No se pelea contra una tendencia viva por una pausa normal.")
                tension = True
            else:
                # sin tendencia establecida que proteja al lado dominante
                # -> se mantiene el criterio anterior (Tier2 decide, con
                # confianza baja, caso abierto A0)
                color = _color_de_grupo(ganador_t2)
                confianza = "baja"
                tier = "2 (Tier3 cede, caso abierto A0, sin tendencia previa que lo proteja)"
                motivo = (f"Tier2 señala {ganador_t2} ({forma_t2} vs "
                          f"{detalle_t2[_contrario(ganador_t2)]['forma']}); Tier3/8m daba "
                          f"default {ganador_t3} por terreno neto, pero cede ante la señal "
                          f"de Tier2 (sin tendencia reciente de 2+ velas que proteja a {ganador_t3}).")
                tension = True
    elif ganador_t2:
        color = _color_de_grupo(ganador_t2)
        confianza = "moderada-alta"
        tier = "2"
        motivo = f"Tier2: {ganador_t2} con forma {detalle_t2[ganador_t2]['forma']} vs {detalle_t2[_contrario(ganador_t2)]['forma']}."
    elif ganador_t3_solo:
        color = _color_de_grupo(ganador_t3_solo)
        confianza = "moderada"
        tier = "3/8m"
        motivo = (f"Tier2 no desambiguó; Tier3/8m confirma {ganador_t3_solo} con AMBOS "
                  f"sub-chequeos (presencia_constante={r3['presencia_constante']}, "
                  f"sin_fisura_extrema={r3['sin_fisura_extrema']}) -- exigido asi porque "
                  f"Tier3 decide sin respaldo de Tier2.")

    # --- Tier 4: 8c (solo confirma/desempata, nunca tumba Tier2/3 solo) ---
    r4 = _tier4_8c(agg)
    if color is None and r4 and r4["defensa_exitosa"]:
        color = _color_de_grupo(r4["grupo"])
        confianza = "moderada"
        tier = "4/8c"
        motivo = f"Tier2/3 no desambiguaron; Defensa Exitosa confirma {r4['grupo']}."
    elif color is not None and r4 and r4["defensa_exitosa"] and r4["grupo"] == (
            "COMPRADOR" if color == "VERDE" else "VENDEDOR"):
        if confianza in _ORDEN_CONF and _ORDEN_CONF.index(confianza) < len(_ORDEN_CONF) - 1:
            confianza = _ORDEN_CONF[_ORDEN_CONF.index(confianza) + 1]
        motivo += " Reforzado por Defensa Exitosa (Tier4/8c) del mismo lado."

    # --- Tier 5: ultimo recurso ---
    if color is None:
        grupo5, conf5, motivo5 = _tier5(agg, turnos, terreno)
        if grupo5 is None:
            return _res("NEUTRO", "baja", False,
                        f"Tier5/último recurso: {motivo5} -- vela genuinamente "
                        f"ambigua, no se fuerza veredicto.",
                        bajo_voltaje=bajo_voltaje, abstiene=True, tier="5/abstención")
        color = _color_de_grupo(grupo5)
        confianza = conf5
        tier = "5"
        motivo = f"Tier5 (último recurso): {motivo5}."

    # --- 8k: irregularidad como evidencia direccional ---
    ganador_actual = "COMPRADOR" if color == "VERDE" else "VENDEDOR"
    # 8k solo puede voltear si el triunfo vino especificamente de Tier2
    # (el turno puntual evaluado) -- no si vino de Tier3/terreno neto,
    # que ya integra toda la vela y no debe caer por un tick de ruido.
    aplica_8k = tier is not None and tier.startswith("2") and "3" not in tier.split("(")[0]
    # FIX regla 7 de 8m: si Tier3 confirma (independientemente) el
    # MISMO color que ya ganó (aunque haya sido Tier2 quien decidió),
    # subir la exigencia -- 8k ya no puede voltear con 8j generico
    # solo, necesita 8h especifico.
    tier3_confirma_mismo_color = (r3 is not None and r3["confirma"]
                                   and ganador_t3 == ganador_actual)
    if aplica_8k and _8k_irregularidad(detalle_t2, ganador_actual,
                                        requiere_solo_8h=tier3_confirma_mismo_color):
        color_nuevo = _flip(color)
        motivo += (f" ⚠️ 8k: el turno final de {ganador_actual} "
                   f"{'cae en estiramiento (8h)' if tier3_confirma_mismo_color else 'falla autenticidad/8h'} "
                   f"-- evidencia EN CONTRA, no solo menos confianza. Veredicto "
                   f"invertido a {color_nuevo}.")
        color = color_nuevo
        confianza = "baja"
        tension = True
    elif aplica_8k and tier3_confirma_mismo_color and detalle_t2.get(ganador_actual, {}).get("8j", {}).get("autentico") is False:
        motivo += (f" (8k evaluado pero NO aplicado: {ganador_actual} falla 8j genérico, pero "
                   f"Tier3 ya confirmó fuerte -- una falla genérica de 8j sola no alcanza para "
                   f"voltear un veredicto tan sólido, regla 7 de 8m.)")

    pullback = _pullback_operable(agg)

    return _res(color, confianza, False, motivo, bajo_voltaje=bajo_voltaje,
                tier=tier, tension=tension, pullback=pullback)

# ==================================================================
# CAPA 3 -- BACKTEST (graduacion contra CSV historicos)
# ==================================================================
def _cargar_csv(path):
    rows = list(csv.DictReader(open(path)))
    t0 = float(rows[0]["timestamp"])
    open_px = float(rows[0]["open"])
    close_px = float(rows[0]["cierre_final_vela"])
    agg = AgregadorVela(open_px, t0)
    for r in rows:
        agg.agregar_tick(float(r["precio"]), float(r["timestamp"]))
    return agg, open_px, close_px


def modo_backtest(carpeta):
    archivos = sorted(glob.glob(os.path.join(carpeta, "TICKS_*.csv")))
    if not archivos:
        print(f"No se encontraron CSV TICKS_*.csv en {carpeta}")
        return
    print("=" * 74)
    print("GRADUACION NOESIS v1 -- veredicto del motor sobre velas historicas")
    print("=" * 74)
    prev_pred = None
    for path in archivos:
        agg, op, cl = _cargar_csv(path)
        color_real = "VERDE" if cl > op else ("ROJA" if cl < op else "DOJI")
        r = leer_vela(agg)
        nombre = os.path.basename(path).replace("TICKS_", "").replace(".csv", "")
        # verificacion de la prediccion previa contra el color real de ESTA vela
        veredicto_prev = ""
        if prev_pred is not None:
            if prev_pred == color_real:
                veredicto_prev = "  << ACIERTO"
            elif prev_pred == "NEUTRO":
                veredicto_prev = "  << neutro"
            else:
                veredicto_prev = "  << FALLO"
        turnos = agg.turnos()
        print(f"\n{nombre} | cierre real: {color_real} ({(cl-op)*100000:+.0f}p) "
              f"| turnos: {len(turnos)}{veredicto_prev}")
        print(f"   prediccion proxima vela: {r['color']} (conf {r['confianza']}, "
              f"score {r.get('score','?')}, lucha_pareja={r['lucha_pareja']})")
        print(f"   motivo: {r['motivo']}")
        prev_pred = r["color"]
    print("\n" + "=" * 74)
    print("Nota: el motor reproduce la lectura manual, fallas incluidas. No es")
    print("un oraculo -- es apoyo. El edge real se mide con conteo forward (v2).")


# ==================================================================
# CAPA 4 -- VENTANAS FLOTANTES (solo en modo vivo)
# ==================================================================
def _construir_ui():
    import tkinter as tk
    from tkinter import font as tkfont

    COL_BG = "#1e1e1e"; COL_BARRA = "#2d2d2d"
    COL_CALL = "#00ff66"; COL_PUT = "#ff4d4d"; COL_NEUTRO = "#888888"
    COL_TXT = "#f0f0f0"

    def color_de(pred):
        return {"VERDE": COL_CALL, "ROJA": COL_PUT}.get(pred, COL_NEUTRO)

    def _drag_bind(widget, win):
        def start(e): win._dx, win._dy = e.x, e.y
        def move(e):
            win.geometry(f"+{win.winfo_pointerx()-win._dx}+{win.winfo_pointery()-win._dy}")
        widget.bind("<ButtonPress-1>", start)
        widget.bind("<B1-Motion>", move)

    # ---------- Ventana A: movimientos por turno (alta y angosta) ----------
    a = tk.Tk()
    a.title("Noesis · movimientos")
    a.attributes("-topmost", True)
    a.overrideredirect(True)
    a.geometry("210x560+20+40")
    a.configure(bg=COL_BG)
    a._dx = a._dy = 0

    barra_a = tk.Frame(a, bg=COL_BARRA, height=22)
    barra_a.pack(fill="x")
    tk.Label(barra_a, text="⚡ Noesis", bg=COL_BARRA, fg="white",
             font=tkfont.Font(family="Segoe UI", size=9, weight="bold")).pack(side="left", padx=6)
    tk.Label(barra_a, text="✕", bg=COL_BARRA, fg="#aaa", cursor="hand2",
             font=tkfont.Font(family="Segoe UI", size=9, weight="bold")).pack(side="right", padx=6)
    barra_a.winfo_children()[-1].bind("<Button-1>", lambda e: (a.destroy(), sys.exit(0)))
    _drag_bind(barra_a, a)
    _drag_bind(barra_a.winfo_children()[0], a)

    # prediccion PROVISIONAL (tenue) arriba
    prov = tk.Frame(a, bg=COL_BG, highlightthickness=1, highlightbackground="#444")
    prov.pack(fill="x", padx=6, pady=(6, 2))
    lbl_prov_tit = tk.Label(prov, text="prox. vela (provisional)", bg=COL_BG, fg="#888",
                            font=tkfont.Font(family="Segoe UI", size=7))
    lbl_prov_tit.pack(anchor="w", padx=6, pady=(3, 0))
    lbl_prov = tk.Label(prov, text="—", bg=COL_BG, fg=COL_NEUTRO,
                        font=tkfont.Font(family="Segoe UI", size=13, weight="bold"))
    lbl_prov.pack(anchor="w", padx=6, pady=(0, 4))

    tk.Label(a, text="movimientos + pausas", bg=COL_BG, fg="#777",
             font=tkfont.Font(family="Segoe UI", size=7)).pack(anchor="w", padx=10)

    # cronometro estatico abajo (se reserva el fondo ANTES del feed)
    crono = tk.Frame(a, bg=COL_BG)
    crono.pack(side="bottom", fill="x")
    lbl_crono = tk.Label(crono, text="0", bg=COL_BG, fg="#ffffff",
                         font=tkfont.Font(family="Segoe UI", size=30, weight="bold"))
    lbl_crono.pack(pady=(2, 8))

    cont = tk.Frame(a, bg=COL_BG)
    cont.pack(fill="both", expand=True, padx=4, pady=(2, 4))
    txt = tk.Text(cont, bg="#141414", fg=COL_TXT, bd=0,
                  font=tkfont.Font(family="Consolas", size=9), state="disabled",
                  wrap="none", width=1, height=1)
    txt.pack(fill="both", expand=True)
    txt.tag_config("CALL", foreground=COL_CALL)
    txt.tag_config("PUT", foreground=COL_PUT)
    txt.tag_config("PAUSA", foreground="#8a8a8a")

    # ---------- Ventana B: solo color (pegar junto a los botones) ----------
    b = tk.Toplevel(a)
    b.title("Noesis · señal")
    b.attributes("-topmost", True)
    b.overrideredirect(True)
    b.geometry("120x120+250+40")
    b.configure(bg=COL_NEUTRO)
    b._dx = b._dy = 0
    lbl_b = tk.Label(b, text="—", bg=COL_NEUTRO, fg="#000",
                     font=tkfont.Font(family="Segoe UI", size=16, weight="bold"))
    lbl_b.pack(expand=True)
    _drag_bind(b, b)
    _drag_bind(lbl_b, b)

    return {
        "a": a, "txt": txt, "lbl_prov": lbl_prov, "lbl_crono": lbl_crono,
        "b": b, "lbl_b": lbl_b, "color_de": color_de,
        "COL_NEUTRO": COL_NEUTRO,
    }


def construir_feed(eventos):
    """Feed de DISPLAY (independiente del motor de veredicto). Segmenta
    los eventos por lado y CORTA en cada pausa (gap >= PAUSA_SEG), para
    mostrar los movimientos y las pausas tal como ocurren.

    La categoria de cada movimiento se toma del golpe individual MAS
    FUERTE del segmento -- la fuerza es por golpe, no por suma. Asi,
    varios golpes chiquitos siguen siendo CHIQUITO (con un contador
    ·N), no se ascienden a PEQUEÑO/MEDIO por acumulacion."""
    lineas = []
    seg = None

    def flush():
        nonlocal seg
        if seg is not None and seg["golpes"]:
            neto = round(seg["net"], 1)
            golpe_max = max(abs(g) for g in seg["golpes"])
            # mostrar si hubo desplazamiento real o algun golpe real
            if abs(neto) >= 1.0 or golpe_max >= MOVIMIENTO_MIN_PIPS:
                lineas.append({
                    "tipo": "mov", "dir": seg["dir"], "net": neto,
                    "cat": clasificar_fuerza(golpe_max), "n": len(seg["golpes"]),
                    "lat": seg["lat"], "tag": seg["tag"],
                })
        seg = None

    for ev in eventos:
        if ev["pausa"]:            # el gap ocurrio ANTES de este evento
            flush()
            lineas.append({"tipo": "pausa", "dur": ev["dt"]})
        d = ev["direccion"]
        if seg is None or seg["dir"] != d:
            flush()
            seg = {"dir": d, "net": 0.0, "golpes": [], "lat": False, "tag": False}
        seg["net"] += ev["d_pips"]
        seg["golpes"].append(ev["d_pips"])
        seg["lat"] = seg["lat"] or ev["latigazo"]
        seg["tag"] = seg["tag"] or ev["tag"]
    flush()
    return lineas


def _render_feed(ui, eventos):
    txt = ui["txt"]
    txt.config(state="normal")
    txt.delete("1.0", "end")
    for ln in construir_feed(eventos):
        if ln["tipo"] == "pausa":
            txt.insert("end", f"     ⏸ pausa {ln['dur']:.2f}s\n", "PAUSA")
        else:
            flecha = "▲ CALL" if ln["dir"] == "COMPRADOR" else "▼ PUT "
            marca = " ⚡" if ln["lat"] else (" ·t" if ln["tag"] else "")
            cnt = f" ·{ln['n']}" if ln["n"] > 1 else ""
            linea = f"{flecha} {ln['net']:+6.1f}p {ln['cat']:<10}{cnt}{marca}\n"
            txt.insert("end", linea, "CALL" if ln["dir"] == "COMPRADOR" else "PUT")
    txt.see("end")
    txt.config(state="disabled")


def _actualizar_provisional(ui, r):
    ui["lbl_prov"].config(text=f"{r['color']}  ·{r['confianza']}",
                          fg=ui["color_de"](r["color"]))


def _fijar_firme(ui, r):
    c = ui["color_de"](r["color"])
    ui["b"].configure(bg=c)
    txt = {"VERDE": "CALL", "ROJA": "PUT"}.get(r["color"], "—")
    ui["lbl_b"].configure(bg=c, text=txt)


# ==================================================================
# CAPA 5 -- MODO VIVO (conexion a IQ Option)
# ==================================================================
def modo_vivo():
    try:
        from iqoptionapi.stable_api import IQ_Option
        from dotenv import load_dotenv
    except ImportError:
        print("[ERROR] Falta iqoptionapi o python-dotenv.")
        print("  pip install python-dotenv")
        print("  pip install git+https://github.com/iqoptionapi/iqoptionapi.git")
        return

    load_dotenv()
    EMAIL = os.getenv("IQ_EMAIL")
    PASSWORD = os.getenv("IQ_PASSWORD")
    ACTIVO = os.getenv("IQ_ACTIVO", "EURUSD-OTC")
    if not EMAIL or not PASSWORD:
        print("[ERROR] Faltan credenciales en .env (IQ_EMAIL, IQ_PASSWORD).")
        return

    ui = _construir_ui()

    Iq = IQ_Option(EMAIL, PASSWORD)
    Iq.connect()
    if not Iq.check_connect():
        print("[ERROR] No conecto a IQ Option.")
        return
    Iq.start_candles_stream(ACTIVO, 60, 1)
    print(f"--- NOESIS INTEGRAL v1 EN VIVO: {ACTIVO} ---")

    estado = {"open_actual": None, "agg": None, "t0": None}

    def asegurar_conexion():
        if not Iq.check_connect():
            try:
                Iq.connect()
                if Iq.check_connect():
                    Iq.start_candles_stream(ACTIVO, 60, 1)
                    return True
                return False
            except Exception:
                return False
        return True

    def poll():
        try:
            if asegurar_conexion():
                raw = Iq.get_realtime_candles(ACTIVO, 60)
                if raw:
                    v = list(raw.values())[0]
                    open_tick = v.get("open")
                    precio = v.get("close")
                    ahora = time.time()

                    if estado["open_actual"] is None:
                        estado["open_actual"] = open_tick
                        estado["t0"] = ahora
                        estado["agg"] = AgregadorVela(open_tick, ahora)

                    if open_tick != estado["open_actual"]:
                        # ---- EVENTO DE CIERRE: la vela N cerro. ----
                        # Fijamos la prediccion FIRME en la ventana B
                        # (ese color es el actionable para la vela que
                        # justo ahora abre y donde Deivys operaria).
                        if estado["agg"] is not None:
                            r_firme = leer_vela(estado["agg"])
                            _fijar_firme(ui, r_firme)
                        # arrancamos la vela nueva
                        estado["open_actual"] = open_tick
                        estado["t0"] = ahora
                        estado["agg"] = AgregadorVela(open_tick, ahora)

                    estado["agg"].agregar_tick(precio, ahora)

                    # cronometro 0-60: ultimos 10s (>=50) en amarillo fluor
                    sec = int(max(0, min(60, ahora - estado["t0"])))
                    ui["lbl_crono"].config(
                        text=str(sec),
                        fg="#eaff00" if sec >= 50 else "#ffffff",
                    )

                    # feed (movimientos + pausas) + provisional
                    _render_feed(ui, estado["agg"].eventos)
                    r_prov = leer_vela(estado["agg"])
                    _actualizar_provisional(ui, r_prov)
        except Exception as e:
            print(f"[poll] {e}")
        ui["a"].after(60, poll)  # ~16 Hz, suficiente para el ojo

    ui["a"].after(200, poll)
    ui["a"].mainloop()


# ==================================================================
if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--backtest":
        modo_backtest(sys.argv[2])
    elif len(sys.argv) >= 2 and sys.argv[1] == "--backtest":
        print("Uso: python noesis_integral_v1.py --backtest carpeta_con_csvs/")
    else:
        modo_vivo()
