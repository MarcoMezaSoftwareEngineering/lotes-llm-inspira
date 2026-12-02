"""Mecanismos de estabilidad: backoff con jitter, circuit breaker y concurrencia AIMD."""

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

from lotes.config import ConfigBreaker, Reintentos
from lotes.errores import ErrorProveedor

log = logging.getLogger("lotes.estabilidad")

T = TypeVar("T")

CERRADO = "cerrado"
ABIERTO = "abierto"
MEDIO_ABIERTO = "medio_abierto"


# --------------------------------------------------------------------------- backoff
def calcular_espera(
    intento: int,
    politica: Reintentos,
    retry_after: float | None = None,
    rng: random.Random | None = None,
) -> float:
    """Espera antes del reintento `intento` (1 = tras el primer fallo).

    Backoff exponencial acotado con jitter ("equal jitter": mitad fija, mitad aleatoria).
    Si el servidor mandó Retry-After, la espera nunca es menor.
    """
    rng = rng or random
    techo = min(politica.tope_s, politica.base_s * 2 ** (intento - 1))
    espera = techo / 2 + rng.uniform(0, techo / 2)
    if retry_after is not None:
        espera = max(espera, retry_after)
    return espera


# --------------------------------------------------------------------------- breaker
class CircuitBreaker:
    """Cerrado -> (N fallos seguidos) -> abierto -> (pasa el tiempo) -> medio abierto.

    En medio abierto deja pasar UNA llamada de prueba: si sale bien vuelve a cerrado,
    si falla vuelve a abrir. Los llamadores esperan en `antes()` mientras está abierto.
    Solo cuentan como fallo los 5xx y timeouts; un 429 lo gestiona el AIMD.
    """

    def __init__(self, cfg: ConfigBreaker, reloj: Callable[[], float] = time.monotonic):
        self.umbral = cfg.umbral_fallos
        self.recuperacion_s = cfg.recuperacion_s
        self._reloj = reloj
        self.estado = CERRADO
        self.aperturas = 0
        self._fallos_seguidos = 0
        self._abierto_desde = 0.0
        self._sonda_en_curso = False

    async def antes(self) -> None:
        """Bloquea hasta que se pueda llamar al proveedor."""
        while True:
            if self.estado == CERRADO:
                return
            if self.estado == ABIERTO:
                restante = self._abierto_desde + self.recuperacion_s - self._reloj()
                if restante > 0:
                    await asyncio.sleep(restante)
                    continue
                self.estado = MEDIO_ABIERTO
                self._sonda_en_curso = False
                log.info("breaker medio abierto", extra={"datos": {"estado": self.estado}})
            if not self._sonda_en_curso:  # medio abierto: pasa una sola llamada de prueba
                self._sonda_en_curso = True
                return
            await asyncio.sleep(0.01)

    def exito(self) -> None:
        if self.estado != CERRADO:
            log.info("breaker cerrado", extra={"datos": {"estado": CERRADO}})
        self.estado = CERRADO
        self._fallos_seguidos = 0
        self._sonda_en_curso = False

    def fallo(self) -> None:
        self._fallos_seguidos += 1
        self._sonda_en_curso = False
        if self.estado == MEDIO_ABIERTO or (
            self.estado == CERRADO and self._fallos_seguidos >= self.umbral
        ):
            self._abrir()

    def _abrir(self) -> None:
        self.estado = ABIERTO
        self._abierto_desde = self._reloj()
        self.aperturas += 1
        log.warning(
            "breaker abierto",
            extra={"datos": {"aperturas": self.aperturas, "recuperacion_s": self.recuperacion_s}},
        )


# --------------------------------------------------------------------------- AIMD
class LimitadorAIMD:
    """Límite de concurrencia adaptativo (AIMD, como el control de congestión de TCP).

    - Aumento aditivo: +1 de límite cada `exitos_por_subida` éxitos seguidos (hasta `maxima`).
    - Disminución multiplicativa: el límite se divide a la mitad ante un 429 (mínimo `minima`).
    Se usa como `async with limitador:` alrededor de cada llamada HTTP.
    """

    def __init__(self, inicial: int, maxima: int, minima: int = 1, exitos_por_subida: int = 5):
        self.limite = inicial
        self.maxima = maxima
        self.minima = minima
        self.exitos_por_subida = exitos_por_subida
        self.en_vuelo = 0
        self.limite_min_visto = inicial
        self.limite_max_visto = inicial
        self._racha = 0
        self._cond = asyncio.Condition()

    async def __aenter__(self) -> "LimitadorAIMD":
        async with self._cond:
            await self._cond.wait_for(lambda: self.en_vuelo < self.limite)
            self.en_vuelo += 1
        return self

    async def __aexit__(self, *_exc) -> None:
        async with self._cond:
            self.en_vuelo -= 1
            self._cond.notify_all()

    async def registrar_exito(self) -> None:
        self._racha += 1
        if self._racha >= self.exitos_por_subida and self.limite < self.maxima:
            self._racha = 0
            await self._cambiar(self.limite + 1)

    async def registrar_429(self) -> None:
        self._racha = 0
        await self._cambiar(max(self.minima, self.limite // 2))

    async def _cambiar(self, nuevo: int) -> None:
        async with self._cond:
            self.limite = nuevo
            self.limite_min_visto = min(self.limite_min_visto, nuevo)
            self.limite_max_visto = max(self.limite_max_visto, nuevo)
            self._cond.notify_all()
        log.debug("concurrencia ajustada", extra={"datos": {"limite": nuevo}})


# --------------------------------------------------------------------------- reintentos
async def con_reintentos(
    operacion: Callable[[], Awaitable[T]],
    *,
    politica: Reintentos,
    breaker: CircuitBreaker,
    limitador: LimitadorAIMD,
    dormir: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rng: random.Random | None = None,
    on_reintento: Callable[[int, ErrorProveedor, float], None] | None = None,
) -> tuple[T, int]:
    """Ejecuta `operacion` con reintentos. Devuelve (resultado, nº de intentos).

    Solo reintenta errores reintentables (429, 5xx, timeout). Un 400/401/403 se propaga
    de inmediato. Si se agotan los intentos propaga el último error (con `.intentos`).
    """
    intento = 0
    while True:
        intento += 1
        await breaker.antes()
        try:
            async with limitador:
                resultado = await operacion()
        except ErrorProveedor as e:
            e.intentos = intento
            if e.reintentable and not e.es_429:
                breaker.fallo()
            else:  # 429 o error no reintentable: el servidor respondió
                breaker.exito()
            if e.es_429:
                await limitador.registrar_429()
            if not e.reintentable or intento >= politica.maximos:
                raise
            espera = calcular_espera(intento, politica, e.retry_after, rng)
            if on_reintento:
                on_reintento(intento, e, espera)
            await dormir(espera)
            continue
        breaker.exito()
        await limitador.registrar_exito()
        return resultado, intento
