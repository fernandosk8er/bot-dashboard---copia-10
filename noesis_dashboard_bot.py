r"""
noesis_dashboard_bot.py
==================================================================
Bot de trading EUR/USD-OTC (o el activo que elijas) que:

  1. Se conecta al stream de IQ Option (mismo patron que
     capturador_quirurgico_v3.py: deteccion de cierre de vela por
     cambio real de 'open', sin depender de temporizador).
  2. Al CERRAR cada vela de 60s, corre el motor de veredicto de
     noesis_integral_v2_experimental.py (leer_vela) sobre los ticks
     de esa vela recien cerrada -> color VERDE/ROJA/NEUTRO.
  3. Si el veredicto es VERDE o ROJA, abre la operacion INMEDIATAMENTE
     (CALL o PUT) sobre la vela que arranca ahora, con duracion de 1
     minuto. Si es NEUTRO (abstencion), SALTA esa vela: no opera y no
     gasta nivel de martingala.
  4. Gestiona el monto con martingala de N_NIVELES_MARTINGALA niveles
     (8 por defecto, 26/08/2026) de interes compuesto:
       - Nivel 1 (monto del recuadro 1) al empezar.
       - Si GANA -> vuelve siempre al Nivel 1.
       - Si PIERDE -> sube un nivel.
       - Si PIERDE tambien en el ultimo nivel -> reinicia a Nivel 1 y
         sigue operando (asume la perdida del ciclo; no se detiene solo).
       - Empate (refund) -> no cuenta como ganada ni perdida, se
         mantiene el mismo nivel para la proxima.
  5. Guarda cada vela (ticks) en datos/ igual que el capturador, para
     que siga alimentando tu expediente de velas, y cada operacion
     en historial_operaciones.csv.
  6. Boton Pausa/Reanudar (26/08/2026): mientras esta pausado, el bot
     sigue leyendo y guardando velas normalmente (no corta el stream,
     no pierde datos), pero NO abre ninguna operacion nueva -- ni
     siquiera si el veredicto es VERDE/ROJA. Reanudar vuelve a operar
     desde la proxima vela que cierre. El nivel de martingala no se
     mueve mientras esta pausado (no hay resultado que registrar).

------------------------------------------------------------------
SEGURIDAD / MODO DE CUENTA
------------------------------------------------------------------
Por defecto este bot opera en cuenta PRACTICE (demo), pase lo que
pase en el .env, A MENOS que definas explicitamente:

    IQ_MODO=REAL

en tu .env. Es una decision deliberada: un bot que ejecuta ordenes
solo, con martingala de varios niveles, no deberia poder tocar dinero real
"por accidente" solo porque alguien lo dejo corriendo. Verifica en la
barra de titulo que dice "REAL" (rojo) antes de asumir que esta
jugando con dinero de verdad.

------------------------------------------------------------------
NOTA HONESTA SOBRE LA API DE RESULTADOS (check_win)
------------------------------------------------------------------
La forma exacta de consultar si una operacion gano/perdio varia entre
forks de iqoptionapi (check_win_v4, check_win_v3, check_win a secas;
algunos devuelven ("win"/"loose", profit), otros solo el profit). Este
script intenta las tres variantes y normaliza el resultado, pero
NO PUDE PROBARSE en vivo aca (sin acceso a red/credenciales en este
entorno). Antes de operar con dinero real: corre un rato en PRACTICE
y confirma en el historial que "resultado" y "profit" coinciden con
lo que ves en la plataforma.

Requiere: iqoptionapi, python-dotenv, pandas (los mismos que ya usa
tu capturador). Debe vivir en la MISMA carpeta que
noesis_integral_v2_experimental.py (lo importa como modulo) y que tu
.env con IQ_EMAIL / IQ_PASSWORD.
==================================================================
"""

import os
import sys
import csv
import json
import time
import queue
import logging
import threading
from datetime import datetime

import pandas as pd
import tkinter as tk
from tkinter import ttk, messagebox

from dotenv import load_dotenv
from iqoptionapi.stable_api import IQ_Option

# --- Carpeta de este script: todo (imports, datos, config) es relativo
# a donde vive el .py, no a donde se lance el proceso. ---
CARPETA_DEL_SCRIPT = os.path.dirname(os.path.abspath(__file__))
if CARPETA_DEL_SCRIPT not in sys.path:
    sys.path.insert(0, CARPETA_DEL_SCRIPT)

try:
    import noesis_integral_v2_experimental as noesis
except ImportError:
    print("[ERROR] No encontre noesis_integral_v2_experimental.py junto a este script.")
    print(f"        Debe estar en: {CARPETA_DEL_SCRIPT}")
    raise SystemExit(1)

# ---------------------------------------------------------------------------
# Credenciales y configuracion
# ---------------------------------------------------------------------------
load_dotenv(os.path.join(CARPETA_DEL_SCRIPT, ".env"))
EMAIL = os.getenv("IQ_EMAIL")
PASSWORD = os.getenv("IQ_PASSWORD")
ACTIVO_DEFAULT = os.getenv("IQ_ACTIVO", "EURUSD-OTC")

# Blindaje: PRACTICE siempre, salvo que el .env diga REAL a proposito.
MODO_CUENTA = os.getenv("IQ_MODO", "PRACTICE").strip().upper()
if MODO_CUENTA not in ("PRACTICE", "REAL"):
    MODO_CUENTA = "PRACTICE"

DURACION_OPCION_MIN = 1        # opcion turbo de 1 minuto, calza con la vela de 60s
MIN_TICKS_SANOS = 300          # igual que el capturador, para marcar velas pobres
AVISO_SI_VELA_SUPERA_SEGUNDOS = 75

# 26/08/2026: ampliado de 5 a 8 niveles (3 slots mas), a pedido. Los 3 nuevos
# valores por defecto siguen aprox. la misma razon de escalada que ya tenian
# los 5 originales -- son editables desde la UI como los demas, esto es
# solo el default antes de que config_martingala.json exista o se edite.
N_NIVELES_MARTINGALA = 8
MONTOS_DEFAULT = [1.0, 2.0, 4.0, 9.0, 20.0, 43.0, 92.0, 197.0]

HISTORIAL_ACTIVOS_PATH = os.path.join(CARPETA_DEL_SCRIPT, "activos_historial.json")
CONFIG_MARTINGALA_PATH = os.path.join(CARPETA_DEL_SCRIPT, "config_martingala.json")
HISTORIAL_OPERACIONES_PATH = os.path.join(CARPETA_DEL_SCRIPT, "historial_operaciones.csv")

if not EMAIL or not PASSWORD:
    print("[ERROR] Faltan credenciales. Verifica que exista un .env con IQ_EMAIL e IQ_PASSWORD.")
    raise SystemExit(1)

os.makedirs(os.path.join(CARPETA_DEL_SCRIPT, "datos"), exist_ok=True)
os.makedirs(os.path.join(CARPETA_DEL_SCRIPT, "logs"), exist_ok=True)

logging.basicConfig(
    filename=os.path.join(CARPETA_DEL_SCRIPT, "logs", f'bot_{datetime.now().strftime("%Y%m%d")}.log'),
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)


def log_y_print(msg, nivel='info'):
    print(msg)
    getattr(logging, nivel)(msg)


# ---------------------------------------------------------------------------
# Historial de activos persistente (identico al del capturador)
# ---------------------------------------------------------------------------
def cargar_historial_activos():
    if os.path.exists(HISTORIAL_ACTIVOS_PATH):
        try:
            with open(HISTORIAL_ACTIVOS_PATH, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if isinstance(data, list) and data:
                    return data
        except Exception:
            pass
    return [ACTIVO_DEFAULT] if ACTIVO_DEFAULT else []


def guardar_historial_activos(lista):
    try:
        with open(HISTORIAL_ACTIVOS_PATH, 'w', encoding='utf-8') as f:
            json.dump(lista, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log_y_print(f"No se pudo guardar historial de activos: {e}", 'warning')


# ---------------------------------------------------------------------------
# Gestor de martingala: N_NIVELES_MARTINGALA niveles de interes compuesto.
# ---------------------------------------------------------------------------
class GestorMartingala:
    def __init__(self):
        self.montos = self._cargar()
        self.nivel = 0  # indice 0..N_NIVELES_MARTINGALA-1 == "Nivel 1".."Nivel N"

    def _cargar(self):
        if os.path.exists(CONFIG_MARTINGALA_PATH):
            try:
                with open(CONFIG_MARTINGALA_PATH, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    montos = data.get('montos')
                    if isinstance(montos, list) and len(montos) == N_NIVELES_MARTINGALA:
                        return [float(x) for x in montos]
                    if isinstance(montos, list) and len(montos) == 5:
                        # config vieja de 5 niveles -- la extendemos con los
                        # defaults nuevos en vez de descartarla entera.
                        log_y_print(
                            "config_martingala.json tenia 5 niveles (formato viejo); "
                            "se completan los 3 nuevos con el default.", 'warning'
                        )
                        return [float(x) for x in montos] + list(MONTOS_DEFAULT[5:])
            except Exception:
                pass
        return list(MONTOS_DEFAULT)

    def guardar(self):
        try:
            with open(CONFIG_MARTINGALA_PATH, 'w', encoding='utf-8') as f:
                json.dump({'montos': self.montos}, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log_y_print(f"No se pudo guardar config de martingala: {e}", 'warning')

    def set_montos(self, nuevos_5_valores):
        self.montos = [float(x) for x in nuevos_5_valores]
        self.guardar()

    def monto_actual(self):
        return self.montos[self.nivel]

    def nivel_actual_humano(self):
        return self.nivel + 1

    def registrar_resultado(self, resultado):
        """resultado: 'win' | 'loss' | 'empate'. Devuelve el nivel (1-N)
        que se acaba de usar (antes de moverse al proximo)."""
        nivel_usado = self.nivel + 1
        if resultado == 'win':
            self.nivel = 0
        elif resultado == 'loss':
            if self.nivel < N_NIVELES_MARTINGALA - 1:
                self.nivel += 1
            else:
                # Perdio tambien el ultimo nivel -> se asume la perdida del
                # ciclo completo y se reinicia a Nivel 1 (confirmado).
                self.nivel = 0
        # 'empate' (refund): no se mueve el nivel, se repite el mismo monto.
        return nivel_usado


# ---------------------------------------------------------------------------
# Motor: conexion + captura + veredicto (Noesis) + ejecucion + martingala.
# ---------------------------------------------------------------------------
class MotorBot:

    def __init__(self, eventos_queue: queue.Queue):
        self.eventos_queue = eventos_queue
        self.stop_event = threading.Event()
        self.cambiar_activo_event = threading.Event()
        self.pausado_event = threading.Event()  # set = en pausa, no opera
        self.activo_actual = None
        self.activo_pedido = None
        self.hilo = None
        self.iq = None
        self.contador_vela_sesion = 0
        self.martingala = GestorMartingala()

    def _emitir(self, tipo, **kwargs):
        self.eventos_queue.put({'tipo': tipo, **kwargs})

    # --- conexion ---
    def _conectar(self):
        self.iq = IQ_Option(EMAIL, PASSWORD)
        self.iq.connect()
        if not self.iq.check_connect():
            self._emitir('error', mensaje="No se pudo conectar a IQ Option. Revisa credenciales/.env")
            return False
        try:
            self.iq.change_balance(MODO_CUENTA)
        except Exception as e:
            log_y_print(f"No se pudo fijar el modo de cuenta {MODO_CUENTA}: {e}", 'warning')
        self._emitir('balance', balance=self._leer_balance(), modo=MODO_CUENTA)
        return True

    def _asegurar_conexion(self):
        if not self.iq.check_connect():
            log_y_print("Conexion perdida. Intentando reconectar...", 'warning')
            try:
                self.iq.connect()
                if self.iq.check_connect():
                    self.iq.start_candles_stream(self.activo_actual, 60, 1)
                    log_y_print("Reconexion exitosa.")
                    return True
                return False
            except Exception as e:
                log_y_print(f"Excepcion al reconectar: {e}", 'error')
                return False
        return True

    def _leer_balance(self):
        try:
            return self.iq.get_balance()
        except Exception:
            return None

    # --- guardado de velas (igual que el capturador, para el expediente) ---
    def _guardar_vela(self, ticks_log, id_vela_fecha, activo):
        if not ticks_log:
            log_y_print(f"[AVISO] Vela {id_vela_fecha} sin ticks capturados, se omite guardado.", 'warning')
            return

        df = pd.DataFrame(ticks_log)
        n_antes = len(df)
        conteo_opens = df['open'].value_counts()
        open_dominante = conteo_opens.index[0]
        df = df[df['open'] == open_dominante].reset_index(drop=True)
        n_descartados = n_antes - len(df)
        if n_descartados > 0:
            log_y_print(f"  -> {n_descartados} ticks descartados (open distinto al dominante de esta vela).")

        if len(df) < MIN_TICKS_SANOS:
            log_y_print(
                f"  -> [ALERTA] Solo sobrevivieron {len(df)} ticks (minimo esperado: {MIN_TICKS_SANOS}).",
                'warning'
            )

        cierre_real = df['precio'].iloc[-1]
        df['cierre_final_vela'] = cierre_real

        nombre = os.path.join(CARPETA_DEL_SCRIPT, "datos", f"TICKS_{activo}_{id_vela_fecha}.csv")
        df.to_csv(nombre, index=False)
        log_y_print(f"[OK] Vela {id_vela_fecha} ({activo}) guardada | {len(df)} ticks | cierre: {cierre_real}")

    # --- registro de operaciones (para tu propia auditoria) ---
    def _registrar_operacion_csv(self, hora, direccion, monto, nivel, resultado, profit, balance, vela_origen):
        existe = os.path.exists(HISTORIAL_OPERACIONES_PATH)
        with open(HISTORIAL_OPERACIONES_PATH, 'a', newline='', encoding='utf-8') as f:
            w = csv.writer(f)
            if not existe:
                w.writerow(['fecha_hora', 'activo', 'vela_origen', 'direccion', 'monto', 'nivel',
                             'resultado', 'profit', 'balance'])
            w.writerow([datetime.now().strftime('%Y-%m-%d %H:%M:%S'), self.activo_actual, vela_origen,
                        direccion, monto, nivel, resultado, profit, balance])

    # --- ciclo de vida ---
    def iniciar(self, activo_inicial):
        self.activo_pedido = activo_inicial
        self.stop_event.clear()
        self.hilo = threading.Thread(target=self._loop_principal, daemon=True)
        self.hilo.start()

    def detener(self):
        self.stop_event.set()

    def pausar(self):
        self.pausado_event.set()

    def reanudar(self):
        self.pausado_event.clear()

    def esta_pausado(self):
        return self.pausado_event.is_set()

    def cambiar_activo(self, nuevo_activo):
        self.activo_pedido = nuevo_activo
        self.cambiar_activo_event.set()

    def actualizar_montos_martingala(self, nuevos_5_valores):
        self.martingala.set_montos(nuevos_5_valores)

    def _esperar_open_inicial(self):
        open_actual = None
        while open_actual is None and not self.stop_event.is_set():
            if not self._asegurar_conexion():
                time.sleep(1)
                continue
            try:
                raw = self.iq.get_realtime_candles(self.activo_actual, 60)
                if raw:
                    v = list(raw.values())[0]
                    open_actual = v.get('open')
            except Exception as e:
                log_y_print(f"Error leyendo tick inicial: {e}", 'error')
            time.sleep(0.02)
        return open_actual

    def _loop_principal(self):
        try:
            self._loop_principal_interno()
        except Exception as e:
            log_y_print(f"[CRITICO] El hilo del bot murio por un error no controlado: {e}", 'critical')
            self._emitir('crash', mensaje=str(e))

    def _loop_principal_interno(self):
        if not self._conectar():
            raise RuntimeError("conexion inicial fallida")

        self.activo_actual = self.activo_pedido
        try:
            self.iq.start_candles_stream(self.activo_actual, 60, 1)
        except Exception as e:
            raise RuntimeError(f"no se pudo iniciar stream de {self.activo_actual}: {e}")

        self._emitir('activo_cambiado', activo=self.activo_actual)
        log_y_print(f"--- BOT INICIADO: {self.activo_actual} (cuenta {MODO_CUENTA}) ---")

        open_actual = self._esperar_open_inicial()
        if self.stop_event.is_set():
            return

        self.contador_vela_sesion += 1
        id_vela_fecha = datetime.now().strftime('%Y%m%d_%H_%M')
        ts_inicio_vela = time.time()
        ticks_log = []
        agg = noesis.AgregadorVela(open_actual, ts_inicio_vela)
        self._emitir('vela_iniciada', vela_id=id_vela_fecha, contador=self.contador_vela_sesion,
                     nivel_martingala=self.martingala.nivel_actual_humano(),
                     monto_siguiente=self.martingala.monto_actual())

        while not self.stop_event.is_set():
            if self.cambiar_activo_event.is_set():
                self.cambiar_activo_event.clear()
                nuevo = self.activo_pedido
                if nuevo and nuevo != self.activo_actual:
                    self._guardar_vela(ticks_log, id_vela_fecha, self.activo_actual)
                    self.activo_actual = nuevo
                    try:
                        self.iq.start_candles_stream(self.activo_actual, 60, 1)
                    except Exception as e:
                        self._emitir('error', mensaje=f"No se pudo iniciar stream de {self.activo_actual}: {e}")
                        continue
                    self._emitir('activo_cambiado', activo=self.activo_actual)

                    open_actual = self._esperar_open_inicial()
                    if self.stop_event.is_set():
                        return

                    self.contador_vela_sesion += 1
                    id_vela_fecha = datetime.now().strftime('%Y%m%d_%H_%M')
                    ts_inicio_vela = time.time()
                    ticks_log = []
                    agg = noesis.AgregadorVela(open_actual, ts_inicio_vela)
                    self._emitir('vela_iniciada', vela_id=id_vela_fecha, contador=self.contador_vela_sesion,
                                 nivel_martingala=self.martingala.nivel_actual_humano(),
                                 monto_siguiente=self.martingala.monto_actual())
                    continue

            if not self._asegurar_conexion():
                time.sleep(1)
                continue

            try:
                raw = self.iq.get_realtime_candles(self.activo_actual, 60)
                if raw:
                    v = list(raw.values())[0]
                    open_tick = v.get('open')
                    precio = v.get('close')
                    ahora = time.time()

                    if open_tick != open_actual:
                        # --- EVENTO DE CIERRE REAL DE VELA ---
                        # Guardamos referencias a la vela que cierra y
                        # AVANZAMOS el estado a la vela nueva ANTES de
                        # guardar/procesar. Asi, si guardar_vela o
                        # procesar_cierre_vela revientan por cualquier
                        # motivo, el loop ya quedo apuntando a la vela
                        # siguiente en vez de trabarse reprocesando la
                        # vela vieja para siempre (bug visto: 'abstiene').
                        agg_cerrado = agg
                        ticks_cerrados = ticks_log
                        id_vela_cerrada = id_vela_fecha

                        self.contador_vela_sesion += 1
                        id_vela_fecha = datetime.now().strftime('%Y%m%d_%H_%M')
                        ts_inicio_vela = ahora
                        ticks_log = []
                        open_actual = open_tick
                        agg = noesis.AgregadorVela(open_actual, ts_inicio_vela)
                        self._emitir('vela_iniciada', vela_id=id_vela_fecha, contador=self.contador_vela_sesion,
                                     nivel_martingala=self.martingala.nivel_actual_humano(),
                                     monto_siguiente=self.martingala.monto_actual())

                        try:
                            self._guardar_vela(ticks_cerrados, id_vela_cerrada, self.activo_actual)
                            self._procesar_cierre_vela(agg_cerrado, id_vela_cerrada)
                        except Exception as e:
                            log_y_print(f"[ERROR] guardado/veredicto de vela {id_vela_cerrada} fallo: {e}", 'error')

                    ticks_log.append({
                        'vela_id': id_vela_fecha,
                        'vela_id_sesion': self.contador_vela_sesion,
                        'timestamp': ahora,
                        'precio': precio,
                        'high': v.get('max') if v.get('max') is not None else v.get('high'),
                        'low': v.get('min') if v.get('min') is not None else v.get('low'),
                        'open': open_tick
                    })
                    agg.agregar_tick(precio, ahora)

                    self._emitir('tick', ticks_acumulados=len(ticks_log),
                                 segundo=int(max(0, min(60, ahora - ts_inicio_vela))))

                    if ahora - ts_inicio_vela > AVISO_SI_VELA_SUPERA_SEGUNDOS:
                        log_y_print(
                            f"[AVISO] Vela {id_vela_fecha} lleva mas de {AVISO_SI_VELA_SUPERA_SEGUNDOS}s "
                            f"sin que el broker cambie el open. Revisa el stream.",
                            'warning'
                        )
                        ts_inicio_vela = ahora - AVISO_SI_VELA_SUPERA_SEGUNDOS + 15

            except Exception as e:
                log_y_print(f"Error capturando tick: {e}", 'error')

            time.sleep(0.02)

        if ticks_log:
            self._guardar_vela(ticks_log, id_vela_fecha, self.activo_actual)
        self._emitir('detenido')

    # --- veredicto + decision de operar ---
    def _procesar_cierre_vela(self, agg_cerrado, vela_id):
        try:
            r = noesis.leer_vela(agg_cerrado)
        except Exception as e:
            self._emitir('error', mensaje=f"Fallo el motor de veredicto (Noesis): {e}")
            log_y_print(f"[ERROR] leer_vela fallo en vela {vela_id}: {e}", 'error')
            return

        self._emitir('veredicto', vela_id=vela_id, color=r['color'], confianza=r['confianza'],
                     motivo=r['motivo'])

        if self.pausado_event.is_set():
            self._emitir('vela_saltada', vela_id=vela_id, motivo=f"PAUSADO (veredicto habria sido {r['color']})")
            log_y_print(f"[PAUSA] Vela {vela_id}: bot en pausa, no se opera. "
                        f"(veredicto habria sido {r['color']}, {r['motivo']})")
            return

        if r.get('abstiene', False) or r['color'] == 'NEUTRO':
            self._emitir('vela_saltada', vela_id=vela_id, motivo=r['motivo'])
            log_y_print(f"[SALTO] Vela {vela_id}: veredicto NEUTRO, no se opera. ({r['motivo']})")
            return

        direccion = 'call' if r['color'] == 'VERDE' else 'put'
        monto = self.martingala.monto_actual()
        nivel = self.martingala.nivel_actual_humano()
        threading.Thread(target=self._ejecutar_operacion, args=(direccion, monto, nivel, vela_id),
                          daemon=True).start()

    # --- ejecucion de la orden (en hilo aparte para no bloquear el loop de ticks) ---
    def _ejecutar_operacion(self, direccion, monto, nivel, vela_id_origen):
        try:
            ok, id_operacion = self.iq.buy(monto, self.activo_actual, direccion, DURACION_OPCION_MIN)
        except Exception as e:
            self._emitir('error', mensaje=f"Excepcion al enviar la orden: {e}")
            log_y_print(f"[ERROR] Excepcion en iq.buy: {e}", 'error')
            return

        if not ok:
            self._emitir('error', mensaje=f"Orden rechazada por el broker (monto={monto}, dir={direccion}).")
            log_y_print(f"[RECHAZADA] monto={monto} dir={direccion} vela_origen={vela_id_origen}", 'warning')
            return

        hora = datetime.now().strftime('%H:%M:%S')
        self._emitir('operacion_abierta', hora=hora, direccion=direccion, monto=monto, nivel=nivel,
                     vela_id=vela_id_origen)
        log_y_print(f"[OPERACION] {direccion.upper()} monto={monto} nivel={nivel} (vela origen {vela_id_origen})")

        resultado, profit = self._esperar_resultado(id_operacion)
        if resultado is None:
            self._emitir('error', mensaje=f"No se pudo confirmar el resultado de la operacion {id_operacion}.")
            return

        nivel_usado = self.martingala.registrar_resultado(resultado)
        balance = self._leer_balance()

        self._registrar_operacion_csv(hora, direccion, monto, nivel_usado, resultado, profit, balance,
                                       vela_id_origen)

        self._emitir('operacion_cerrada', hora=hora, direccion=direccion, monto=monto, nivel=nivel_usado,
                     resultado=resultado, profit=profit, balance=balance,
                     siguiente_monto=self.martingala.monto_actual(),
                     siguiente_nivel=self.martingala.nivel_actual_humano())

    def _esperar_resultado(self, id_operacion):
        """Bloquea (en su propio hilo) hasta que el broker confirme
        resultado. Intenta las variantes conocidas del fork de
        iqoptionapi y normaliza a ('win'|'loss'|'empate', profit)."""
        resultado_bruto = None
        try:
            if hasattr(self.iq, 'check_win_v4'):
                resultado_bruto = self.iq.check_win_v4(id_operacion)
            elif hasattr(self.iq, 'check_win_v3'):
                resultado_bruto = self.iq.check_win_v3(id_operacion)
            elif hasattr(self.iq, 'check_win'):
                resultado_bruto = self.iq.check_win(id_operacion)
        except Exception as e:
            log_y_print(f"Error consultando resultado de operacion {id_operacion}: {e}", 'error')
            return None, None

        if resultado_bruto is None:
            log_y_print(f"No hay metodo check_win disponible en esta version de iqoptionapi.", 'error')
            return None, None

        status, profit = None, None
        if isinstance(resultado_bruto, (tuple, list)):
            status = resultado_bruto[0]
            profit = resultado_bruto[1] if len(resultado_bruto) > 1 else None
        else:
            profit = resultado_bruto

        if status is not None:
            status_l = str(status).lower()
            if status_l in ('win', 'won'):
                resultado = 'win'
            elif status_l in ('loose', 'lose', 'lost'):
                resultado = 'loss'
            elif status_l in ('equal', 'draw', 'tie'):
                resultado = 'empate'
            else:
                resultado = 'win' if (profit is not None and profit > 0) else 'loss'
        elif profit is not None:
            if profit > 0:
                resultado = 'win'
            elif profit < 0:
                resultado = 'loss'
            else:
                resultado = 'empate'
        else:
            resultado = None

        return resultado, profit


# ---------------------------------------------------------------------------
# GUI: dashboard reducido, mismo lenguaje visual del capturador (Tkinter,
# ventana propia sin barra nativa, arrastrable, siempre-arriba opcional).
# ---------------------------------------------------------------------------
class PanelBot(tk.Tk):
    # Paleta sacada directamente de modelo_dashboard_definitivo.png
    # (muestreo de pixeles: fondo casi negro-navy, paneles azul oscuro,
    # acento azul cielo de los botones/seleccion, verde/rojo de las velas
    # del chart para ganadas/perdidas).
    COLOR_FONDO = "#060a18"
    COLOR_BARRA = "#03060f"
    COLOR_PANEL = "#0a1330"
    COLOR_TEXTO = "#e8ecf5"
    COLOR_SUBTEXTO = "#8a8fa4"
    COLOR_ACENTO = "#3a9ffc"
    COLOR_OK = "#2ee29f"
    COLOR_WARN = "#ffb020"
    COLOR_PERDIDA = "#df2731"
    COLOR_NEUTRO = "#4a5570"

    def __init__(self):
        super().__init__()
        self.overrideredirect(True)
        self.geometry("460x700+200+80")
        self.configure(bg=self.COLOR_FONDO)

        self.eventos_queue = queue.Queue()
        self.motor = MotorBot(self.eventos_queue)

        self.historial_activos = cargar_historial_activos()
        self.activo_capturando = None
        self.reinicios_automaticos = 0
        self._reinicio_pendiente = False
        self.SEGUNDOS_ANTES_DE_REINTENTAR = 5

        self.ganadas = 0
        self.perdidas = 0
        self.profit_sesion = 0.0

        self._construir_barra_titulo()
        self._construir_panel()
        self._bind_arrastrar_ventana()

        self.after(150, self._procesar_eventos)

        if self.historial_activos:
            self.combo_activo.set(self.historial_activos[0])
        self._log(f"Cuenta: {MODO_CUENTA}. Elige el activo y presiona Aplicar para iniciar.")
        self._refrescar_cajas_martingala(nivel_activo=1)

    # --- barra de titulo propia ---
    def _construir_barra_titulo(self):
        barra = tk.Frame(self, bg=self.COLOR_BARRA, height=32)
        barra.pack(fill="x", side="top")

        color_modo = self.COLOR_PERDIDA if MODO_CUENTA == "REAL" else self.COLOR_OK
        tk.Label(barra, text="●", bg=self.COLOR_BARRA, fg=color_modo,
                 font=("Segoe UI", 12, "bold")).pack(side="left", padx=(10, 2))
        tk.Label(barra, text=f"Noesis Bot · {MODO_CUENTA}", bg=self.COLOR_BARRA,
                 fg=self.COLOR_TEXTO, font=("Segoe UI", 10, "bold")).pack(side="left")

        tk.Button(barra, text="x", command=self._on_cerrar, bg=self.COLOR_BARRA, fg=self.COLOR_TEXTO,
                  bd=0, font=("Segoe UI", 11, "bold"), activebackground=self.COLOR_PERDIDA, width=3,
                  cursor="hand2").pack(side="right")
        tk.Button(barra, text="-", command=self._on_minimizar, bg=self.COLOR_BARRA, fg=self.COLOR_TEXTO,
                  bd=0, font=("Segoe UI", 11, "bold"), activebackground="#45475a", width=3,
                  cursor="hand2").pack(side="right")

        self._barra_titulo = barra

    def _bind_arrastrar_ventana(self):
        self._barra_titulo.bind("<Button-1>", self._empezar_arrastre)
        self._barra_titulo.bind("<B1-Motion>", self._arrastrando)

    def _empezar_arrastre(self, event):
        self._offset_x = event.x
        self._offset_y = event.y

    def _arrastrando(self, event):
        x = self.winfo_pointerx() - self._offset_x
        y = self.winfo_pointery() - self._offset_y
        self.geometry(f"+{x}+{y}")

    def _on_minimizar(self):
        self.overrideredirect(False)
        self.iconify()
        self.bind("<Map>", self._al_restaurar)

    def _al_restaurar(self, event):
        if self.state() == "normal":
            self.overrideredirect(True)
            self.unbind("<Map>")

    def _on_cerrar(self):
        if messagebox.askyesno("Cerrar", "¿Detener el bot y cerrar el panel?"):
            self.motor.detener()
            self.after(300, self.destroy)

    # --- panel principal ---
    def _construir_panel(self):
        cont = tk.Frame(self, bg=self.COLOR_FONDO, padx=14, pady=12)
        cont.pack(fill="both", expand=True)

        # --- activo ---
        tk.Label(cont, text="Activo:", bg=self.COLOR_FONDO, fg=self.COLOR_TEXTO,
                 font=("Segoe UI", 9)).pack(anchor="w")
        fila_activo = tk.Frame(cont, bg=self.COLOR_FONDO)
        fila_activo.pack(fill="x", pady=(2, 8))

        self.var_activo = tk.StringVar()
        vcmd = (self.register(self._validar_mayusculas), "%P")
        self.combo_activo = ttk.Combobox(fila_activo, textvariable=self.var_activo,
                                          values=self.historial_activos, font=("Consolas", 10),
                                          validate="key", validatecommand=vcmd)
        self.combo_activo.pack(side="left", fill="x", expand=True)
        self.combo_activo.bind("<Return>", lambda e: self._iniciar_o_cambiar_activo())

        tk.Button(fila_activo, text="Aplicar", command=self._iniciar_o_cambiar_activo,
                  bg=self.COLOR_ACENTO, fg=self.COLOR_BARRA, bd=0, font=("Segoe UI", 9, "bold"),
                  cursor="hand2", padx=10).pack(side="left", padx=(6, 0))

        self.btn_pausa = tk.Button(fila_activo, text="⏸ Pausar", command=self._toggle_pausa,
                                    bg=self.COLOR_WARN, fg=self.COLOR_BARRA, bd=0,
                                    font=("Segoe UI", 9, "bold"), cursor="hand2", padx=8)
        self.btn_pausa.pack(side="left", padx=(6, 0))

        # --- estado ---
        estado_frame = tk.Frame(cont, bg=self.COLOR_PANEL, padx=10, pady=8)
        estado_frame.pack(fill="x", pady=(0, 8))

        self.lbl_capturando = self._fila_estado(estado_frame, "Capturando:", "— sin iniciar —")
        self.lbl_vela = self._fila_estado(estado_frame, "Vela / seg:", "—")
        self.lbl_veredicto_prov = self._fila_estado(estado_frame, "Lectura provisional:", "—", chico=True)
        self.lbl_veredicto_firme = self._fila_estado(estado_frame, "Veredicto (op. actual):", "—")

        # --- balance / resultado sesion ---
        balance_frame = tk.Frame(cont, bg=self.COLOR_PANEL, padx=10, pady=8)
        balance_frame.pack(fill="x", pady=(0, 8))

        self.lbl_balance = self._fila_estado(balance_frame, "Balance:", "—")
        self.lbl_resultado_sesion = self._fila_estado(balance_frame, "Ganancia/Pérdida sesión:", "0.00")
        self.lbl_racha = self._fila_estado(balance_frame, "Ganadas / Perdidas:", "0 / 0")

        # --- martingala: N_NIVELES_MARTINGALA recuadros, en filas de 4 para
        # que entren en el ancho fijo de la ventana (460px) ---
        tk.Label(cont, text=f"Martingala ({N_NIVELES_MARTINGALA} niveles, interés compuesto):",
                 bg=self.COLOR_FONDO, fg=self.COLOR_TEXTO, font=("Segoe UI", 9)).pack(anchor="w", pady=(2, 2))

        self.entries_montos = []
        self.frames_montos = []
        POR_FILA = 4
        for inicio in range(0, N_NIVELES_MARTINGALA, POR_FILA):
            fila_montos = tk.Frame(cont, bg=self.COLOR_FONDO)
            fila_montos.pack(fill="x", pady=(0, 4))
            for i in range(inicio, min(inicio + POR_FILA, N_NIVELES_MARTINGALA)):
                caja = tk.Frame(fila_montos, bg=self.COLOR_PANEL, padx=4, pady=4)
                caja.pack(side="left", expand=True, fill="x", padx=2)
                tk.Label(caja, text=f"N{i + 1}", bg=self.COLOR_PANEL, fg=self.COLOR_SUBTEXTO,
                         font=("Segoe UI", 8)).pack()
                entry = tk.Entry(caja, width=6, justify="center", font=("Consolas", 10),
                                  bg="#040814", fg=self.COLOR_TEXTO, insertbackground=self.COLOR_TEXTO, bd=0)
                entry.insert(0, str(self.motor.martingala.montos[i]))
                entry.pack()
                entry.bind("<Return>", lambda e: self._guardar_montos())
                entry.bind("<FocusOut>", lambda e: self._guardar_montos())
                self.entries_montos.append(entry)
                self.frames_montos.append(caja)

        # --- historial de operaciones ---
        tk.Label(cont, text="Bot history:", bg=self.COLOR_FONDO, fg=self.COLOR_TEXTO,
                 font=("Segoe UI", 9)).pack(anchor="w")

        cols = ("hora", "dir", "monto", "nivel", "resultado", "profit")
        self.tree = ttk.Treeview(cont, columns=cols, show="headings", height=6)
        anchos = {"hora": 55, "dir": 40, "monto": 50, "nivel": 35, "resultado": 60, "profit": 55}
        titulos = {"hora": "Hora", "dir": "Dir", "monto": "Monto", "nivel": "Niv",
                   "resultado": "Result.", "profit": "Profit"}
        for c in cols:
            self.tree.heading(c, text=titulos[c])
            self.tree.column(c, width=anchos[c], anchor="center")
        self.tree.pack(fill="x", pady=(2, 8))
        self.tree.tag_configure("win", foreground=self.COLOR_OK)
        self.tree.tag_configure("loss", foreground=self.COLOR_PERDIDA)
        self.tree.tag_configure("empate", foreground=self.COLOR_WARN)

        estilo = ttk.Style()
        estilo.theme_use("default")
        estilo.configure("Treeview", background="#040814", fieldbackground="#040814",
                          foreground=self.COLOR_TEXTO, borderwidth=0)
        estilo.configure("Treeview.Heading", background=self.COLOR_PANEL, foreground=self.COLOR_TEXTO,
                          borderwidth=0)

        # --- log ---
        tk.Label(cont, text="Actividad:", bg=self.COLOR_FONDO, fg=self.COLOR_TEXTO,
                 font=("Segoe UI", 9)).pack(anchor="w")
        self.txt_log = tk.Text(cont, height=5, bg="#040814", fg=self.COLOR_TEXTO, bd=0,
                                font=("Consolas", 8), wrap="word", state="disabled")
        self.txt_log.pack(fill="both", expand=True, pady=(2, 0))

    def _fila_estado(self, padre, etiqueta, valor_inicial, chico=False):
        fila = tk.Frame(padre, bg=self.COLOR_PANEL)
        fila.pack(fill="x", pady=1)
        tk.Label(fila, text=etiqueta, bg=self.COLOR_PANEL, fg=self.COLOR_SUBTEXTO, font=("Segoe UI", 9),
                 width=22, anchor="w").pack(side="left")
        fuente = ("Consolas", 9) if chico else ("Consolas", 10, "bold")
        lbl = tk.Label(fila, text=valor_inicial, bg=self.COLOR_PANEL, fg=self.COLOR_OK, font=fuente,
                        anchor="w")
        lbl.pack(side="left", fill="x", expand=True)
        return lbl

    def _validar_mayusculas(self, texto):
        return not any(c.islower() for c in texto)

    def _toggle_pausa(self):
        if self.motor.esta_pausado():
            self.motor.reanudar()
            self.btn_pausa.configure(text="⏸ Pausar", bg=self.COLOR_WARN)
            self._log("[PAUSA] Bot reanudado -- vuelve a operar desde la próxima vela.")
        else:
            self.motor.pausar()
            self.btn_pausa.configure(text="▶ Reanudar", bg=self.COLOR_OK)
            self._log("[PAUSA] Bot en pausa -- sigue leyendo velas pero no va a operar hasta que reanudes.")

    def _guardar_montos(self):
        try:
            valores = [float(e.get().replace(",", ".")) for e in self.entries_montos]
        except ValueError:
            self._log("[AVISO] Los montos de martingala deben ser numeros. No se guardo el cambio.")
            return
        if any(v <= 0 for v in valores):
            self._log("[AVISO] Todos los montos deben ser mayores a 0. No se guardo el cambio.")
            return
        self.motor.actualizar_montos_martingala(valores)
        self._log(f"Montos de martingala actualizados: {valores}")

    def _refrescar_cajas_martingala(self, nivel_activo):
        for i, caja in enumerate(self.frames_montos):
            if i == nivel_activo - 1:
                caja.configure(bg=self.COLOR_ACENTO)
                for w in caja.winfo_children():
                    w.configure(bg=self.COLOR_ACENTO)
            else:
                caja.configure(bg=self.COLOR_PANEL)
                for w in caja.winfo_children():
                    if isinstance(w, tk.Label):
                        w.configure(bg=self.COLOR_PANEL)

    def _iniciar_o_cambiar_activo(self):
        activo = self.var_activo.get().strip().upper()
        if not activo:
            return

        if activo in self.historial_activos:
            self.historial_activos.remove(activo)
        self.historial_activos.insert(0, activo)
        guardar_historial_activos(self.historial_activos)
        self.combo_activo["values"] = self.historial_activos

        if not self.motor.hilo or not self.motor.hilo.is_alive():
            self._log(f"Iniciando bot en {activo}...")
            self.motor.iniciar(activo)
        else:
            self._log(f"Cambiando activo a {activo}...")
            self.motor.cambiar_activo(activo)

    def _log(self, mensaje):
        self.txt_log.configure(state="normal")
        hora = datetime.now().strftime("%H:%M:%S")
        self.txt_log.insert("end", f"[{hora}] {mensaje}\n")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    # --- bucle de refresco: consume eventos del motor ---
    def _procesar_eventos(self):
        try:
            while True:
                ev = self.eventos_queue.get_nowait()
                tipo = ev.get('tipo')

                if tipo == 'activo_cambiado':
                    self.activo_capturando = ev['activo']
                    self.lbl_capturando.config(text=ev['activo'], fg=self.COLOR_OK)
                    self._log(f"Capturando ahora: {ev['activo']}")

                elif tipo == 'balance':
                    bal = ev.get('balance')
                    self.lbl_balance.config(text=f"{bal:.2f}" if bal is not None else "—")

                elif tipo == 'vela_iniciada':
                    self.lbl_vela.config(text=f"{ev['vela_id']} / 0s")
                    self.lbl_veredicto_prov.config(text="—", fg=self.COLOR_SUBTEXTO)
                    self._refrescar_cajas_martingala(ev.get('nivel_martingala', 1))

                elif tipo == 'tick':
                    txt_actual = self.lbl_vela.cget("text").split(" / ")[0]
                    self.lbl_vela.config(text=f"{txt_actual} / {ev.get('segundo', 0)}s")

                elif tipo == 'veredicto':
                    color = ev['color']
                    fg = {"VERDE": self.COLOR_OK, "ROJA": self.COLOR_PERDIDA,
                          "NEUTRO": self.COLOR_NEUTRO}.get(color, self.COLOR_TEXTO)
                    self.lbl_veredicto_firme.config(text=f"{color} · {ev['confianza']}", fg=fg)

                elif tipo == 'vela_saltada':
                    self._log(f"Vela {ev['vela_id']} saltada (NEUTRO), no se operó.")

                elif tipo == 'operacion_abierta':
                    self._log(f"Operación abierta: {ev['direccion'].upper()} monto={ev['monto']} "
                              f"(nivel {ev['nivel']})")

                elif tipo == 'operacion_cerrada':
                    resultado = ev['resultado']
                    profit = ev.get('profit') or 0.0
                    self.profit_sesion += profit if resultado != 'empate' else 0.0
                    if resultado == 'win':
                        self.ganadas += 1
                    elif resultado == 'loss':
                        self.perdidas += 1

                    self.lbl_resultado_sesion.config(
                        text=f"{self.profit_sesion:+.2f}",
                        fg=self.COLOR_OK if self.profit_sesion >= 0 else self.COLOR_PERDIDA)
                    self.lbl_racha.config(text=f"{self.ganadas} / {self.perdidas}")
                    if ev.get('balance') is not None:
                        self.lbl_balance.config(text=f"{ev['balance']:.2f}")

                    tag = {"win": "win", "loss": "loss"}.get(resultado, "empate")
                    self.tree.insert("", 0, values=(ev['hora'], ev['direccion'].upper(), ev['monto'],
                                                     ev['nivel'], resultado.upper(), f"{profit:+.2f}"),
                                     tags=(tag,))
                    self._log(f"Resultado: {resultado.upper()} ({profit:+.2f}). "
                              f"Siguiente: nivel {ev['siguiente_nivel']} / monto {ev['siguiente_monto']}")

                elif tipo == 'error':
                    self._log(f"[ERROR] {ev['mensaje']}")
                    self.lbl_capturando.config(fg=self.COLOR_WARN)

                elif tipo == 'crash':
                    self._log(f"[CRÍTICO] El bot se cayó: {ev['mensaje']}")
                    self._programar_reintento()

                elif tipo == 'detenido':
                    self._log("Bot detenido.")

        except queue.Empty:
            pass

        self.after(150, self._procesar_eventos)

    def _programar_reintento(self):
        if self._reinicio_pendiente or not self.activo_capturando:
            return
        self._reinicio_pendiente = True
        self.lbl_capturando.config(text="reconectando...", fg=self.COLOR_WARN)
        self._log(f"Reintentando en {self.SEGUNDOS_ANTES_DE_REINTENTAR}s...")
        self.after(self.SEGUNDOS_ANTES_DE_REINTENTAR * 1000, self._reintentar)

    def _reintentar(self):
        self._reinicio_pendiente = False
        self.reinicios_automaticos += 1
        if not self.activo_capturando:
            return
        self._log(f"Reiniciando bot en {self.activo_capturando}...")
        self.motor.iniciar(self.activo_capturando)


if __name__ == "__main__":
    app = PanelBot()
    app.mainloop()
