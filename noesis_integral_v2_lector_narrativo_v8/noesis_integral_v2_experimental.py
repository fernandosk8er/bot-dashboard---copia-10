r"""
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

# Ventana de "tramo final" para el chequeo 8k-v2 (reversion tardia sostenida
# del rival) -- portado de lector_narrativo_v8.py.
VENTANA_FINAL_SEG = 10.0


def clasificar_fuerza(pips):
    pips = abs(pips)
    for limite, nombre in TIERS_PIPS:
        if pips <= limite:
            return nombre
    return "MUY FUERTE"


# ==================================================================
# CAPA 1 -- INGESTA DE TICKS -> EVENTOS (cambios de precio reales)
# ==================================================================
class AgregadorVela:
    """Recibe ticks crudos (precio, timestamp) y mantiene la lista de
    eventos (cambios de precio) anotados, mas los turnos agrupados.
    Se usa igual en vivo (tick a tick) que en backtest (de un tiro)."""

    def __init__(self, open_px, t0):
        self.open_px = open_px
        self.t0 = t0
        self.eventos = []
        self._prev_p = None
        self._prev_t = None
        self._max_visto = None
        self._min_visto = None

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

        self._max_visto = ev["precio"] if self._max_visto is None else max(self._max_visto, ev["precio"])
        self._min_visto = ev["precio"] if self._min_visto is None else min(self._min_visto, ev["precio"])

    def turnos(self):
        """Agrupa eventos consecutivos del mismo lado en un turno
        (principio 1). Imperceptibles se funden dentro de su turno
        (suman al neto), no se muestran como lineas sueltas."""
        turnos = []
        cur = None
        do_prev = 0.0  # dist_open antes del primer tick de la vela
        for ev in self.eventos:
            d = ev["direccion"]
            if cur is None or cur["dir"] != d:
                if cur is not None:
                    turnos.append(cur)
                cur = {
                    "dir": d, "net": 0.0,
                    "do_start": do_prev, "do_end": ev["dist_open"],
                    "t_start": ev["elapsed"], "t_end": ev["elapsed"],
                    "gap_entrada": ev["dt"], "max_gap": ev["dt"],
                    "has_lat": False, "has_tag": False, "n_lat": 0,
                }
            cur["net"] += ev["d_pips"]
            cur["do_end"] = ev["dist_open"]
            cur["t_end"] = ev["elapsed"]
            cur["max_gap"] = max(cur["max_gap"], ev["dt"])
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
# CAPA 2 -- MOTOR DE VEREDICTO (portado del marco, aproxima el juicio)
# ==================================================================
def _res(color, confianza, lucha, motivo, score=0.0, bajo_voltaje=False, abstiene=False):
    return {"color": color, "confianza": confianza, "lucha_pareja": lucha,
            "motivo": motivo, "score": round(score, 1),
            "bajo_voltaje": bajo_voltaje, "abstiene": abstiene}


def _flip(c):
    return "ROJA" if c == "VERDE" else ("VERDE" if c == "ROJA" else c)


def leer_vela(agg):
    """Motor de lectura — REFORMA v2 (jerarquia de tiers A0).

    Corre los chequeos en orden de tier; el primer tier que da señal
    clara decide (no votacion por mayoria). Si ningun tier resuelve y la
    mecanica base (Tier 5) tambien queda ambigua -> ABSTENCION: no se
    fuerza color. 8k corre transversal: la irregularidad del lado que
    'gana' es evidencia direccional EN CONTRA -> se reporta veredicto
    viejo vs 8k, y si difieren manda 8k (etiquetado v-prueba)."""
    turnos = agg.turnos()
    reales = [t for t in turnos if abs(t["net"]) >= MOVIMIENTO_MIN_PIPS]
    if not reales:
        return _res("NEUTRO", "—", False, "sin turnos reales todavia", abstiene=True)

    eventos = agg.eventos
    dos = [e["dist_open"] for e in eventos]
    do_close = eventos[-1]["dist_open"]
    max_do, min_do = max(dos), min(dos)
    last_elapsed = eventos[-1]["elapsed"]
    bajo_v = _es_bajo_voltaje(eventos)

    frac_pos, frac_neg = _fracciones_control(eventos)
    lucha_pareja = (min(frac_pos, frac_neg) >= LUCHA_FRAC_MIN
                    and max_do >= LUCHA_EXCURSION_MIN and min_do <= -LUCHA_EXCURSION_MIN)

    color = None; via = None; confianza = "moderada"; motivos = []

    # ===== Tier 0 — 8i tag contundente final (gana sobre todo) =====
    flip8i, txt8i = _8i_tag_contundente(turnos, agg)
    if flip8i:
        color = flip8i; via = "Tier0/8i"; motivos.append(txt8i)

    # ===== Tier 1 — gate de regimen =====
    if color is None and bajo_v:
        lado = _8g(eventos) or _8f(eventos)
        confianza = "baja"
        if lado:
            color = "VERDE" if lado == "COMPRADOR" else "ROJA"
            via = "Tier1/bajo voltaje"; motivos.append("8g/8f: rafaga local/ritmo manda")

    # ===== Tier 2 (forma: 8j+8l) y Tier 3 (apagon: 8m) — alto voltaje =====
    if color is None and not bajo_v:
        lado_t2, txt_t2 = _tier2_forma(turnos, agg)
        lado_t3, txt_t3 = _tier3_8m(turnos, agg, do_close, max_do, min_do)
        if lado_t2 and lado_t3 and lado_t2 != lado_t3:
            color = lado_t2; via = "Tier2/3 CONTRADICEN"; confianza = "baja"
            motivos.append(f"contradiccion 2v3 (caso abierto): T2={txt_t2} / T3={txt_t3}")
        elif lado_t2:
            color = lado_t2; via = "Tier2/forma"; motivos.append(txt_t2)
            if lado_t3:
                motivos.append(f"T3 coincide: {txt_t3}")
        elif lado_t3:
            color = lado_t3; via = "Tier3/8m"; motivos.append(txt_t3)

    # ===== Tier 4 — 8c defensa exitosa (candado de margen real) =====
    if color is None:
        defensa, trivial = _defensa_exitosa(turnos, last_elapsed)
        if defensa and not trivial:
            color = "VERDE" if defensa == "COMPRADOR" else "ROJA"
            via = "Tier4/8c"; motivos.append("defensa exitosa con margen real")

    # ===== Tier 5 — mecanica base (decide solo si nada resolvio) =====
    score = _score_base(reales, do_close, max_do, min_do, turnos, last_elapsed)
    if color is None:
        if abs(score) >= 3.0:
            color = "VERDE" if score > 0 else "ROJA"
            via = "Tier5/base"; motivos.append(f"mecanica base (score {score:+.0f})")
        else:
            return _res("NEUTRO", "—", lucha_pareja,
                        f"ABSTENCION: ningun tier resolvio y base ambigua (score {score:+.0f})",
                        score=score, bajo_voltaje=bajo_v, abstiene=True)

    # ajustes de confianza
    if _8h_desespero(turnos):
        confianza = _bajar(confianza); motivos.append("8h estiramiento -> -conf")
    if lucha_pareja:
        confianza = "baja"; motivos.append("lucha pareja (ppio 9) -> rechazo esperado")

    # ===== Transversal 8k -- VOTO PONDERADO (portado de lector_narrativo_v8) =====
    # Antes: cualquier irregularidad aislada (8h/8j/8e/ratio) volteaba el color
    # con un OR binario (_irregularidad_del_lado). Ahora: cada señal aporta un
    # voto con peso (alto=2, medio=1) hacia el rival; solo se voltea si el voto
    # acumulado alcanza el umbral (2.0, equivalente a UNA señal de peso alto o
    # DOS de peso medio coincidiendo). Se agrega 8b-6 (extension injustificada,
    # antes definida pero nunca conectada a leer_vela) y 8k-v2 (reversion tardia
    # sostenida del rival en los ultimos 10s), ambas tomadas de v8.
    #
    # MANDATO 8m+8n: si el color se decidio por Tier3/8m (control limpio:
    # presencia constante del rival + ausencia de fisura extrema, que ya es
    # la combinacion 8m+8n) y el voto transversal no acumulo NADA en contra,
    # se fija confianza alta y esa vela queda inmune al voto de 8k (no hay
    # nada que objetarle). Si alguna señal SI vota en contra, el mandato no
    # aplica y se procesa como cualquier otra vela.
    color_viejo = color
    votos_rival, detalle_votos = _votos_transversal_8k(turnos, agg, color, last_elapsed)

    if via == "Tier3/8m" and votos_rival == 0.0:
        confianza = "alta"
        motivos.append("mandato 8m+8n: control limpio sin ninguna señal en contra -> confianza alta, inmune a 8k")
    elif votos_rival >= 2.0:
        color_8k = _flip(color)
        motivos.append(f"8k[voto={votos_rival:+.1f}][viejo:{color_viejo}|8k:{color_8k}] "
                        + "; ".join(detalle_votos) + " -> vuelca por voto acumulado")
        color = color_8k
        confianza = _bajar(confianza)
    elif votos_rival > 0.0:
        motivos.append(f"8k[voto={votos_rival:+.1f}] irregularidad parcial (no alcanza umbral 2.0): "
                        + "; ".join(detalle_votos) + " -> -conf, sin voltear")
        confianza = _bajar(confianza)

    motivo = " | ".join([via] + motivos)
    return _res(color, confianza, lucha_pareja, motivo, score=score, bajo_voltaje=bajo_v)


def _fracciones_control(eventos):
    if len(eventos) < 2:
        return 0.0, 0.0
    t_pos = t_neg = 0.0
    for i in range(1, len(eventos)):
        dur = eventos[i]["elapsed"] - eventos[i - 1]["elapsed"]
        do = eventos[i - 1]["dist_open"]
        if do > 0:
            t_pos += dur
        elif do < 0:
            t_neg += dur
    total = max(t_pos + t_neg, 1e-9)
    return t_pos / total, t_neg / total


def _defensa_exitosa(turnos, last_elapsed=None):
    """8c: el ultimo tag/latigazo decisivo, fue respondido por el lado
    tageado con >=2p dentro de ~2.2s, y el atacante NO volvio a
    presionar? Devuelve (lado_que_defendio, trivial) o (None, False).

    Candado v14: 'trivial' es True cuando la no-repress ocurre solo
    porque la vela se acabo ahi (la respuesta es el ultimo turno y queda
    <2.2s de vela despues) -> no hay informacion real de si el atacante
    iba a reinsistir, asi que 8c no debe decidir, solo apoyar."""
    idx_dec = None
    for i, t in enumerate(turnos):
        if t["has_tag"] or t["has_lat"]:
            idx_dec = i
    if idx_dec is None or idx_dec + 1 >= len(turnos):
        return (None, False)
    atacante = turnos[idx_dec]["dir"]
    respuesta = turnos[idx_dec + 1]
    if respuesta["dir"] == atacante:
        return (None, False)
    respondio = abs(respuesta["net"]) >= MOVIMIENTO_MIN_PIPS and respuesta["gap_entrada"] <= 2.2
    if not respondio:
        return (None, False)
    repress = any(t["dir"] == atacante and abs(t["net"]) >= MOVIMIENTO_MIN_PIPS
                  for t in turnos[idx_dec + 2:])
    if repress:
        return (None, False)
    trivial = False
    if idx_dec + 1 == len(turnos) - 1 and last_elapsed is not None:
        if (last_elapsed - respuesta["t_end"]) < 2.2:
            trivial = True   # la vela se acabo justo despues: activacion trivial
    return (respuesta["dir"], trivial)


def _punto6_extension_sospechosa(turnos, agg):
    """8b-6: el lado dominante remata con una pausa real dentro de su
    propia secuencia final y un ultimo golpe MENOR que el anterior,
    contra un rival ausente al cierre. Aproximacion sobre el ultimo turno."""
    if not turnos:
        return False
    ult = turnos[-1]
    # rival ausente al cierre: el ultimo turno es del lado dominante y
    # el rival no aparecio en los ultimos segundos.
    ticks_ult = [ev for ev in agg.eventos if ev["elapsed"] >= ult["t_start"]]
    if len(ticks_ult) < 3:
        return False
    hubo_pausa = any(ev["pausa"] for ev in ticks_ult[1:])
    ult_golpe = abs(ticks_ult[-1]["d_pips"])
    penult = max((abs(ev["d_pips"]) for ev in ticks_ult[:-1]), default=0)
    decae = ult_golpe < penult
    return hubo_pausa and decae


def _8e_desorden_dominante(turnos, color):
    """8e: el lado dominante mete 3+ latigazos y sus magnitudes suben y
    bajan sin patron (no escalan ni se sostienen), con el rival presente."""
    if color == "NEUTRO":
        return False
    lado = "COMPRADOR" if color == "VERDE" else "VENDEDOR"
    rival = "VENDEDOR" if lado == "COMPRADOR" else "COMPRADOR"
    grandes = [abs(t["net"]) for t in turnos if t["dir"] == lado and t["has_lat"]]
    if len(grandes) < 3:
        return False
    # rival presente: defendio con magnitud real en el tramo
    rival_presente = any(abs(t["net"]) >= 4.0 for t in turnos if t["dir"] == rival)
    if not rival_presente:
        return False  # rival ausente -> lo cubre 8b-6, no 8e
    # erratico: no monotono (ni todo subiendo ni sostenido dentro de +-2)
    monotono = all(grandes[i] <= grandes[i + 1] for i in range(len(grandes) - 1))
    sostenido = (max(grandes) - min(grandes)) <= 3.0
    return not (monotono or sostenido)


def _es_bajo_voltaje(eventos):
    """8f/8g solo aplican en vela de BAJO VOLTAJE: sin ningun golpe
    FUERTE o MUY_FUERTE (|d_pips| > 6p). Si hay al menos un golpe fuerte,
    ese evento impone direccion y 8g deja de predominar."""
    return not any(abs(e["d_pips"]) > 6.0 for e in eventos)


def _racha_densa(ts_imp):
    """Racha mas densa de un grupo: run mas largo de >=3 ticks propios
    con gaps <= 1.2s (CONTANDO imperceptibles, principio de 8g).
    ts_imp: lista de (elapsed, imperceptible) del mismo grupo, en orden.
    Devuelve (t_ini, t_fin, n_ticks, n_no_imperceptibles) o None."""
    best = None
    i, n = 0, len(ts_imp)
    while i < n:
        j = i
        while j + 1 < n and (ts_imp[j + 1][0] - ts_imp[j][0]) <= 1.2:
            j += 1
        run = ts_imp[i:j + 1]
        if len(run) >= 3:
            nonimp = sum(1 for _, imp in run if not imp)
            cand = (run[0][0], run[-1][0], len(run), nonimp)
            if best is None or (cand[1] - cand[0]) > (best[1] - best[0]):
                best = cand
        i = j + 1 if j > i else i + 1
    return best


def _silencio_largo(ts):
    """Silencio mas largo de un grupo: (dur, ini, fin)."""
    if len(ts) < 2:
        return (0.0, None, None)
    best = (0.0, None, None)
    for k in range(1, len(ts)):
        gap = ts[k] - ts[k - 1]
        if gap > best[0]:
            best = (gap, ts[k - 1], ts[k])
    return best


def _8g(eventos):
    """8g: rafaga densa de un grupo cruzada con el silencio mas largo del
    rival en esa misma ventana. Devuelve el lado con aliento, o None.
    En bajo voltaje PREDOMINA sobre terreno neto y ultima palabra."""
    comp = [(e["elapsed"], e["imperceptible"]) for e in eventos if e["direccion"] == "COMPRADOR"]
    vend = [(e["elapsed"], e["imperceptible"]) for e in eventos if e["direccion"] == "VENDEDOR"]
    burst_c = _racha_densa(comp)
    burst_v = _racha_densa(vend)
    sil_c = _silencio_largo([t for t, _ in comp])
    sil_v = _silencio_largo([t for t, _ in vend])

    def cruza(burst, sil_rival):
        if burst is None or sil_rival[1] is None:
            return False
        bs, be = burst[0], burst[1]
        ss, se = sil_rival[1], sil_rival[2]
        return not (se < bs or ss > be)   # solapan en el tiempo

    comp_cross = cruza(burst_c, sil_v)    # rafaga comprador dentro del silencio vendedor
    vend_cross = cruza(burst_v, sil_c)
    if comp_cross and not vend_cross:
        return "COMPRADOR"
    if vend_cross and not comp_cross:
        return "VENDEDOR"
    if comp_cross and vend_cross:
        if sil_v[0] > sil_c[0] + 0.3:
            return "COMPRADOR"
        if sil_c[0] > sil_v[0] + 0.3:
            return "VENDEDOR"
        if burst_c[3] != burst_v[3]:
            return "COMPRADOR" if burst_c[3] > burst_v[3] else "VENDEDOR"
    return None


def _8f(eventos):
    """8f: densidad de reentrada. El grupo con ritmo mas constante (gap
    promedio mas corto, menos pausas) retiene mas aliento. Solo mide
    ticks con magnitud real (>=2p), a diferencia de 8g."""
    def ritmo(grupo):
        ts = [e["elapsed"] for e in eventos
              if e["direccion"] == grupo and not e["imperceptible"]]
        if len(ts) < 2:
            return None
        gaps = [ts[k] - ts[k - 1] for k in range(1, len(ts))]
        avg = sum(gaps) / len(gaps)
        pausas = sum(1 for g in gaps if g >= PAUSA_SEG) / len(gaps)
        return avg, pausas
    rc, rv = ritmo("COMPRADOR"), ritmo("VENDEDOR")
    if rc is None or rv is None:
        return None
    if abs(rc[0] - rv[0]) > 0.15:
        return "COMPRADOR" if rc[0] < rv[0] else "VENDEDOR"
    if abs(rc[1] - rv[1]) > 0.05:
        return "COMPRADOR" if rc[1] < rv[1] else "VENDEDOR"
    return None


def _grupo_ticks(agg, grupo, t_ini=None, t_fin=None):
    out = []
    for e in agg.eventos:
        if e["direccion"] != grupo:
            continue
        if t_ini is not None and e["elapsed"] < t_ini:
            continue
        if t_fin is not None and e["elapsed"] > t_fin:
            continue
        out.append(e)
    return out


def _mejor_par_fuerte(agg, grupo):
    """Mejor par consecutivo (mismo grupo) de golpes FUERTE/MUY_FUERTE
    (>6p) en TODA la vela. Devuelve (suma, (t0, t1)) o (0, None)."""
    evg = [e for e in agg.eventos if e["direccion"] == grupo and abs(e["d_pips"]) > 6.0]
    best = (0.0, None)
    for k in range(1, len(evg)):
        if evg[k]["elapsed"] - evg[k - 1]["elapsed"] <= 2.2:
            s = abs(evg[k]["d_pips"]) + abs(evg[k - 1]["d_pips"])
            if s > best[0]:
                best = (s, (evg[k - 1]["elapsed"], evg[k]["elapsed"]))
    return best


def _8j_autenticidad(turnos, agg):
    """8j (v19, OBLIGATORIO): autenticidad del golpe final. Devuelve
    (flip_color|None, baja_conf_bool, motivo).
    - Sintoma B: parte el turno final en su pausa propia (>=1.85s) y se
      queda con el primer fragmento continuo.
    - Sintoma A: si ese fragmento < ~50% del pico propio del grupo -> el
      golpe final claudica aunque gane el ratio.
    - Punto 5: si claudica, busca la rafaga fuerte del rival en el cierre;
      si el mejor par fuerte del rival cae en los ultimos ~15s y el
      ganador tuvo pausas reales ahi -> el rival retiene el aliento (flip)."""
    reales = [t for t in turnos if abs(t["net"]) >= MOVIMIENTO_MIN_PIPS]
    if not reales:
        return (None, False, "")
    final = reales[-1]
    grupo = final["dir"]
    # Sintoma B: recortar en la pausa propia interna (primer fragmento)
    evs = _grupo_ticks(agg, grupo, final["t_start"], final["t_end"])
    frag = 0.0; prev_t = None
    for e in evs:
        if prev_t is not None and (e["elapsed"] - prev_t) >= PAUSA_SEG:
            break
        frag += e["d_pips"]; prev_t = e["elapsed"]
    final_mag = abs(frag) if frag else abs(final["net"])
    pico = max((abs(t["net"]) for t in turnos if t["dir"] == grupo), default=final_mag)
    if final_mag >= 0.5 * pico:
        return (None, False, "")   # golpe final legitimo vs su propio estandar
    # Sintoma A disparado -> punto 5: rafaga local del rival en el cierre
    rival = "VENDEDOR" if grupo == "COMPRADOR" else "COMPRADOR"
    win_ini = agg.eventos[-1]["elapsed"] - 15.0
    par_rival = _mejor_par_fuerte(agg, rival)
    rival_cierra = par_rival[1] is not None and par_rival[1][1] >= win_ini
    pausas_ganador = any(e["pausa"] for e in _grupo_ticks(agg, grupo, win_ini, None))
    if rival_cierra and pausas_ganador:
        flip = "VERDE" if rival == "COMPRADOR" else "ROJA"
        return (flip, True, f"8j: golpe final claudica (<50% pico propio) + rafaga fuerte del rival al cierre -> {('CALL' if rival=='COMPRADOR' else 'PUT')}")
    return (None, True, "8j: golpe final claudica (<50% pico propio), sin rafaga rival clara")


def _8i_tag_contundente(turnos, agg):
    """8i (v19): un grupo avanza en ausencia real del rival (silencio 5-8s+)
    y el rival reaparece con un TAG >=8p en los ultimos ~3s. Ese tag
    predomina como ultima palabra (flip hacia el tageador). Devuelve
    (flip_color|None, motivo)."""
    if not agg.eventos:
        return (None, "")
    fin = agg.eventos[-1]["elapsed"]
    ult3 = [e for e in agg.eventos if e["elapsed"] >= fin - 3.0]
    for e in reversed(ult3):
        if e["tag"] and abs(e["d_pips"]) >= 8.0:
            tagger = e["direccion"]
            rival = "VENDEDOR" if tagger == "COMPRADOR" else "COMPRADOR"
            # el rival venia avanzando en ausencia real del tagger?
            prev = [x for x in agg.eventos if x["direccion"] == tagger and x["elapsed"] < e["elapsed"]]
            silencio = (e["elapsed"] - prev[-1]["elapsed"]) if prev else e["elapsed"]
            if silencio >= 5.0:
                flip = "VERDE" if tagger == "COMPRADOR" else "ROJA"
                return (flip, f"8i: tag contundente {abs(e['d_pips']):.0f}p en cierre tras ausencia -> {('CALL' if tagger=='COMPRADOR' else 'PUT')}")
    return (None, "")


def _8h_desespero(turnos):
    """8h (v19): el lado que domina venia con golpes chicos/parejos y de
    repente mete uno >=3x su promedio reciente sin provocacion del rival.
    Devuelve True si hay estiramiento desesperado (baja confianza)."""
    if len(turnos) < 4:
        return False
    ult = turnos[-1]
    grupo = ult["dir"]
    previos = [abs(t["net"]) for t in turnos[:-1] if t["dir"] == grupo][-3:]
    if len(previos) < 2:
        return False
    prom = sum(previos) / len(previos)
    if prom <= 0:
        return False
    salto = abs(ult["net"]) >= 3.0 * prom and abs(ult["net"]) > 6.0
    # provocacion: el rival venia con magnitud real justo antes?
    rival = "VENDEDOR" if grupo == "COMPRADOR" else "COMPRADOR"
    rival_prev = [abs(t["net"]) for t in turnos[:-1] if t["dir"] == rival][-1:]
    provocacion = bool(rival_prev) and rival_prev[0] >= 4.0
    return salto and not provocacion


def _score_base(reales, do_close, max_do, min_do, turnos, last_elapsed):
    """Tier 5: capa mecanica base (terreno neto + ultima palabra + cierre
    en extremo + defensa). Solo decide si ningun tier superior resolvio."""
    s = 0.0
    s += 1.0 if do_close > 0 else (-1.0 if do_close < 0 else 0.0)
    s += 3.0 if reales[-1]["dir"] == "COMPRADOR" else -3.0
    if do_close >= 0 and max_do > 0 and (1 - (max_do - do_close) / max(max_do, 1e-9)) >= 0.90:
        s += 3.0
    if do_close <= 0 and min_do < 0 and (1 - (do_close - min_do) / max(-min_do, 1e-9)) >= 0.90:
        s -= 3.0
    defensa, triv = _defensa_exitosa(turnos, last_elapsed)
    if defensa == "COMPRADOR":
        s += 1.0 if triv else 3.0
    elif defensa == "VENDEDOR":
        s -= 1.0 if triv else 3.0
    return s


def _forma_curva(turnos, grupo):
    """8l: forma de la trayectoria de un grupo desde su pico al cierre.
    Devuelve 'monotona' | 'fluctuante' | 'sostenida' | 'escalada' | 'insuf'."""
    mags = [abs(t["net"]) for t in turnos if t["dir"] == grupo and abs(t["net"]) >= MOVIMIENTO_MIN_PIPS]
    if len(mags) < 2:
        return "insuf"
    pi = mags.index(max(mags))
    post = mags[pi:]
    if len(post) < 2:
        return "sostenida"
    escalada = any(m >= mags[pi] for m in post[1:])
    monotona = len(post) >= 4 and all(post[i] <= post[i - 1] for i in range(1, len(post)))
    rebote = any(post[i] > post[i - 1] * 1.3 for i in range(1, len(post)))
    if escalada:
        return "escalada"
    if monotona:
        return "monotona"
    if rebote:
        return "fluctuante"
    return "sostenida"


def _tier2_forma(turnos, agg):
    """Tier 2: 8j (autenticidad) alimenta 8l (forma). Devuelve (color|None, txt)."""
    flip8j, baja8j, txt8j = _8j_autenticidad(turnos, agg)
    if flip8j:
        return flip8j, "8j: golpe final claudica -> rival retiene aliento"
    fc = _forma_curva(turnos, "COMPRADOR")
    fv = _forma_curva(turnos, "VENDEDOR")
    NM = {"sostenida", "fluctuante", "escalada"}
    if fc == "monotona" and fv in NM:
        return "ROJA", f"8l: CALL decae monotono vs PUT {fv}"
    if fv == "monotona" and fc in NM:
        return "VERDE", f"8l: PUT decae monotono vs CALL {fc}"
    if fc == "monotona" and fv == "monotona":
        return None, "8l: apagon mutuo"
    if fc == "escalada" and fv != "escalada":
        return "VERDE", "8l: CALL escala contra su pico"
    if fv == "escalada" and fc != "escalada":
        return "ROJA", "8l: PUT escala contra su pico"
    return None, "8l: forma pareja"


def _tier3_8m(turnos, agg, do_close, max_do, min_do):
    """Tier 3: apagon real vs desgaste. Si el rival del dominante tuvo
    presencia constante (sin silencio real 5s+) Y no hubo fisura extrema
    -> control limpio -> CONTINUACION del dominante. Devuelve (color|None, txt)."""
    if do_close == 0:
        return None, ""
    dominante = "COMPRADOR" if do_close > 0 else "VENDEDOR"
    rival = "VENDEDOR" if dominante == "COMPRADOR" else "COMPRADOR"
    ts = [e["elapsed"] for e in agg.eventos if e["direccion"] == rival and not e["imperceptible"]]
    if len(ts) < 2:
        return None, ""
    max_sil = max([ts[0]] + [ts[k] - ts[k - 1] for k in range(1, len(ts))])
    presencia_constante = max_sil < 5.0          # sub-chequeo A
    if dominante == "COMPRADOR":
        fisura_ausente = min_do > -LUCHA_EXCURSION_MIN   # sub-chequeo B
    else:
        fisura_ausente = max_do < LUCHA_EXCURSION_MIN
    if presencia_constante and fisura_ausente:
        color = "VERDE" if dominante == "COMPRADOR" else "ROJA"
        return color, "8m: control limpio (rival presente pero nunca quebro) -> continuacion"
    return None, ""


def _irregularidad_del_lado(turnos, agg, color):
    """8k: ¿el lado que 'gana' el veredicto mostro irregularidad? (estiramiento
    del ganador, golpe final que claudica, desorden, o ratio fuera de banda
    a su favor). Si si, 8k lo lee como evidencia EN CONTRA."""
    ganador = "COMPRADOR" if color == "VERDE" else "VENDEDOR"
    if _8h_desespero(turnos) and turnos and turnos[-1]["dir"] == ganador:
        return True
    _, baja8j, _ = _8j_autenticidad(turnos, agg)
    reales = [t for t in turnos if abs(t["net"]) >= MOVIMIENTO_MIN_PIPS]
    if baja8j and reales and reales[-1]["dir"] == ganador:
        return True
    if _8e_desorden_dominante(turnos, color):
        return True
    uc = next((t for t in reversed(turnos) if t["dir"] == "COMPRADOR"), None)
    uv = next((t for t in reversed(turnos) if t["dir"] == "VENDEDOR"), None)
    if uc and uv:
        a, b = abs(uc["net"]), abs(uv["net"])
        if min(a, b) > 0:
            ratio = max(a, b) / min(a, b)
            escalador = "COMPRADOR" if a > b else "VENDEDOR"
            if ratio > 1.3 and escalador == ganador:
                return True
    return False


def _racha_final_rival(agg, rival, last_elapsed, ventana=VENTANA_FINAL_SEG):
    """8k-v2 (portado de v8): ¿el rival del ganador armo una racha REAL
    (>=2 ticks propios, desplazamiento neto >=MOVIMIENTO_MIN_PIPS) dentro
    de la ventana final de la vela? Eso es evidencia de reversion tardia
    sostenida -- distinto de un tag puntual (eso ya lo cubre Tier0/8i)."""
    ticks_final = _grupo_ticks(agg, rival, t_ini=last_elapsed - ventana, t_fin=None)
    if len(ticks_final) < 2:
        return False
    neto = sum(e["d_pips"] for e in ticks_final)
    return abs(neto) >= MOVIMIENTO_MIN_PIPS


def _votos_transversal_8k(turnos, agg, color, last_elapsed):
    """8k como VOTO PONDERADO (portado de lector_narrativo_v8.py), no como
    flip binario. Cada señal de irregularidad del lado ganador aporta un
    voto con peso hacia el rival (alto=2.0, medio=1.0). Devuelve
    (votos_rival, detalle_lista) -- quien llama decide el umbral de flip.

    Señales incluidas (todas ya validadas en el motor de tiers, salvo las
    marcadas NUEVO):
      - 8h estiramiento del ganador               (medio, 1.0)
      - 8j autenticidad: golpe final claudica      (alto,  2.0)
      - 8e desorden del dominante                  (medio, 1.0)
      - 8b-6 extension injustificada  [NUEVO, antes definida y sin usar]
                                                    (medio, 1.0)
      - ratio final desbalanceado a favor ganador  (medio, 1.0)
      - 8k-v2 reversion tardia sostenida  [NUEVO, portado de v8]
                                                    (alto,  2.0)
    """
    if color not in ("VERDE", "ROJA"):
        return 0.0, []
    ganador = "COMPRADOR" if color == "VERDE" else "VENDEDOR"
    rival = "VENDEDOR" if ganador == "COMPRADOR" else "COMPRADOR"
    reales = [t for t in turnos if abs(t["net"]) >= MOVIMIENTO_MIN_PIPS]
    votos = 0.0
    detalle = []

    if _8h_desespero(turnos) and turnos and turnos[-1]["dir"] == ganador:
        votos += 1.0; detalle.append("8h estiramiento(+1.0)")

    _, baja8j, _ = _8j_autenticidad(turnos, agg)
    if baja8j and reales and reales[-1]["dir"] == ganador:
        votos += 2.0; detalle.append("8j autenticidad(+2.0)")

    if _8e_desorden_dominante(turnos, color):
        votos += 1.0; detalle.append("8e desorden(+1.0)")

    if _punto6_extension_sospechosa(turnos, agg) and turnos and turnos[-1]["dir"] == ganador:
        votos += 1.0; detalle.append("8b-6 extension injustificada(+1.0)")

    uc = next((t for t in reversed(turnos) if t["dir"] == "COMPRADOR"), None)
    uv = next((t for t in reversed(turnos) if t["dir"] == "VENDEDOR"), None)
    if uc and uv:
        a, b = abs(uc["net"]), abs(uv["net"])
        if min(a, b) > 0:
            ratio = max(a, b) / min(a, b)
            escalador = "COMPRADOR" if a > b else "VENDEDOR"
            if ratio > 1.3 and escalador == ganador:
                votos += 1.0; detalle.append("ratio final desbalanceado(+1.0)")

    if _racha_final_rival(agg, rival, last_elapsed):
        votos += 2.0; detalle.append("8k-v2 reversion tardia sostenida(+2.0)")

    return votos, detalle


_ORDEN_CONF = ["baja", "moderada", "moderada-alta", "alta"]


def _bajar(conf):
    if conf not in _ORDEN_CONF:
        return conf
    i = _ORDEN_CONF.index(conf)
    return _ORDEN_CONF[max(0, i - 1)]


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
