import asyncio
import random

import pytest

from lotes.config import ConfigBreaker, Reintentos
from lotes.errores import ErrorProveedor, ErrorTimeout
from lotes.estabilidad import (
    ABIERTO,
    CERRADO,
    MEDIO_ABIERTO,
    CircuitBreaker,
    LimitadorAIMD,
    calcular_espera,
    con_reintentos,
)

POLITICA = Reintentos(maximos=4, base_s=1.0, tope_s=8.0)


class Operacion:
    """Falla con los errores indicados y luego devuelve 'ok'."""

    def __init__(self, *errores):
        self.errores = list(errores)
        self.llamadas = 0

    async def __call__(self):
        self.llamadas += 1
        if self.errores:
            raise self.errores.pop(0)
        return "ok"


async def ejecutar(op, politica=POLITICA):
    esperas: list[float] = []

    async def dormir(s):
        esperas.append(s)

    resultado = await con_reintentos(
        op,
        politica=politica,
        breaker=CircuitBreaker(ConfigBreaker(umbral_fallos=50, recuperacion_s=0)),
        limitador=LimitadorAIMD(2, 4),
        dormir=dormir,
        rng=random.Random(1),
    )
    return resultado, esperas


@pytest.mark.parametrize("status", [400, 401, 403, 404])
async def test_no_reintenta_errores_no_reintentables(status):
    op = Operacion(ErrorProveedor("x", status=status))
    with pytest.raises(ErrorProveedor):
        await ejecutar(op)
    assert op.llamadas == 1


@pytest.mark.parametrize(
    "error",
    [ErrorProveedor("x", status=429), ErrorProveedor("x", status=503), ErrorTimeout()],
)
async def test_reintenta_429_5xx_y_timeout(error):
    op = Operacion(error, error)
    (resultado, intentos), esperas = await ejecutar(op)
    assert (resultado, intentos, len(esperas)) == ("ok", 3, 2)


async def test_backoff_crece_y_respeta_retry_after():
    op = Operacion(
        ErrorProveedor("x", status=429, retry_after=5.0), ErrorProveedor("x", status=500)
    )
    _, esperas = await ejecutar(op)
    assert esperas[0] >= 5.0  # Retry-After manda sobre el backoff
    assert 1.0 <= esperas[1] <= 2.0  # 2.º fallo: techo 2 s, jitter entre 1 y 2


def test_espera_acotada_por_el_tope():
    assert all(calcular_espera(20, POLITICA) <= POLITICA.tope_s for _ in range(50))


async def test_agota_intentos_y_propaga_el_ultimo_error():
    op = Operacion(*[ErrorProveedor("x", status=500)] * 10)
    with pytest.raises(ErrorProveedor) as e:
        await ejecutar(op)
    assert op.llamadas == POLITICA.maximos and e.value.intentos == POLITICA.maximos


async def test_breaker_abre_y_se_recupera():
    b = CircuitBreaker(ConfigBreaker(umbral_fallos=3, recuperacion_s=0.05))
    for _ in range(3):
        b.fallo()
    assert b.estado == ABIERTO and b.aperturas == 1

    await b.antes()  # espera la recuperación y deja pasar la llamada de prueba
    assert b.estado == MEDIO_ABIERTO
    b.fallo()  # la prueba falla: vuelve a abrir
    assert b.estado == ABIERTO and b.aperturas == 2

    await b.antes()
    b.exito()  # la prueba sale bien: cerrado
    assert b.estado == CERRADO


async def test_en_medio_abierto_solo_pasa_una_llamada():
    b = CircuitBreaker(ConfigBreaker(umbral_fallos=1, recuperacion_s=0.01))
    b.fallo()
    await b.antes()  # la sonda
    segunda = asyncio.create_task(b.antes())
    await asyncio.sleep(0.05)
    assert not segunda.done()  # espera al resultado de la sonda
    b.exito()
    await asyncio.wait_for(segunda, 1)


async def test_aimd_sube_de_a_uno_y_baja_a_la_mitad():
    a = LimitadorAIMD(inicial=2, maxima=4, exitos_por_subida=3)
    for _ in range(3):
        await a.registrar_exito()
    assert a.limite == 3
    for _ in range(10):
        await a.registrar_exito()
    assert a.limite == 4  # tope
    await a.registrar_429()
    assert a.limite == 2
    await a.registrar_429()
    await a.registrar_429()
    assert a.limite == 1  # nunca baja de 1


async def test_aimd_limita_la_concurrencia_real():
    a = LimitadorAIMD(inicial=2, maxima=4)
    activos = maximo = 0

    async def tarea():
        nonlocal activos, maximo
        async with a:
            activos += 1
            maximo = max(maximo, activos)
            await asyncio.sleep(0.01)
            activos -= 1

    await asyncio.gather(*(tarea() for _ in range(10)))
    assert maximo == 2
