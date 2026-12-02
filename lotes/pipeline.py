"""Orquestación de una corrida: lotes -> LLM -> contrato -> reparación -> SQLite."""

import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass

import pandas as pd

from lotes.almacen import Almacen
from lotes.config import Config
from lotes.contrato import validar_respuesta
from lotes.errores import ErrorProveedor, PresupuestoAgotado
from lotes.estabilidad import CircuitBreaker, LimitadorAIMD, con_reintentos
from lotes.prompt import construir_mensajes, mensaje_reparacion
from lotes.proveedores import Proveedor, RespuestaLLM

log = logging.getLogger("lotes.pipeline")


def id_corrida(cfg: Config) -> str:
    """Id determinista: la misma config (proyecto, modelo, prompt) retoma la misma corrida."""
    modelo = re.sub(r"[^A-Za-z0-9._-]", "_", cfg.modelo)
    return f"{cfg.proyecto}-{modelo}-{cfg.version_prompt}"


@dataclass
class ResumenEjecucion:
    corrida_id: str
    estado: str  # completa | incompleta | presupuesto_agotado
    pendientes_inicio: int = 0
    pendientes_fin: int = 0
    llamadas: int = 0
    costo_usd: float = 0.0
    aperturas_breaker: int = 0
    lotes_fallidos: int = 0
    concurrencia_min: int = 0
    concurrencia_max: int = 0


class Ejecutor:
    def __init__(
        self,
        cfg: Config,
        almacen: Almacen,
        proveedor: Proveedor,
        ejemplos: list[dict],
        rng: random.Random | None = None,
    ):
        self.cfg = cfg
        self.almacen = almacen
        self.proveedor = proveedor
        self.ejemplos = ejemplos
        self.rng = rng or random.Random()
        self.corrida_id = id_corrida(cfg)
        self.breaker = CircuitBreaker(cfg.breaker)
        self.limitador = LimitadorAIMD(cfg.concurrencia.inicial, cfg.concurrencia.maxima)
        self.costo_corrida = almacen.costo_corrida(self.corrida_id)  # incluye ejecuciones previas
        self.costo_nuevo = 0.0
        self.llamadas_nuevas = 0
        self.lotes_fallidos = 0
        self.presupuesto_agotado = False

    # ------------------------------------------------------------------ API
    async def ejecutar(self, df: pd.DataFrame) -> ResumenEjecucion:
        cfg = self.cfg
        self.almacen.iniciar_corrida(
            self.corrida_id, cfg.proyecto, cfg.proveedor, cfg.modelo, cfg.version_prompt, len(df)
        )
        hechos = self.almacen.ids_hechos(cfg.version_prompt, cfg.modelo)
        pendientes = df[~df["id"].isin(hechos)]
        log.info(
            "corrida iniciada",
            extra={"datos": {"total": len(df), "ya_hechos": len(df) - len(pendientes),
                             "pendientes": len(pendientes), "modelo": cfg.modelo}},
        )

        registros = [{"id": int(r.id), "nombre": r.texto} for r in pendientes.itertuples()]
        cola: asyncio.Queue = asyncio.Queue()
        for i in range(0, len(registros), cfg.tamano_lote):
            cola.put_nowait(registros[i : i + cfg.tamano_lote])
        trabajadores = [self._trabajador(cola) for _ in range(cfg.concurrencia.maxima)]
        try:
            await asyncio.gather(*trabajadores)
        finally:
            await self.proveedor.cerrar()

        quedan = len(registros) - len(
            self.almacen.ids_hechos(cfg.version_prompt, cfg.modelo) & {r["id"] for r in registros}
        )
        if self.presupuesto_agotado:
            estado = "presupuesto_agotado"
        elif quedan:
            estado = "incompleta"
        else:
            estado = "completa"
        self.almacen.finalizar_corrida(self.corrida_id, estado, self.breaker.aperturas)
        resumen = ResumenEjecucion(
            corrida_id=self.corrida_id,
            estado=estado,
            pendientes_inicio=len(registros),
            pendientes_fin=quedan,
            llamadas=self.llamadas_nuevas,
            costo_usd=self.costo_nuevo,
            aperturas_breaker=self.breaker.aperturas,
            lotes_fallidos=self.lotes_fallidos,
            concurrencia_min=self.limitador.limite_min_visto,
            concurrencia_max=self.limitador.limite_max_visto,
        )
        log.info("corrida terminada", extra={"datos": resumen.__dict__})
        return resumen

    # ------------------------------------------------------------------ internos
    async def _trabajador(self, cola: asyncio.Queue) -> None:
        while not self.presupuesto_agotado:
            try:
                lote = cola.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                await self._procesar_lote(lote)
            except PresupuestoAgotado:
                self.presupuesto_agotado = True
                log.warning(
                    "presupuesto agotado: la corrida se detiene",
                    extra={"datos": {"costo_usd": round(self.costo_corrida, 6),
                                     "presupuesto_usd": self.cfg.presupuesto_usd}},
                )

    async def _llamar(self, mensajes: list[dict], ids: list[int], tipo: str) -> RespuestaLLM:
        cfg = self.cfg
        if self.costo_corrida >= cfg.presupuesto_usd:
            raise PresupuestoAgotado()
        inicio = time.monotonic()

        def aviso(intento: int, e: ErrorProveedor, espera: float) -> None:
            log.warning(
                "reintento",
                extra={"datos": {"intento": intento, "error": str(e), "espera_s": round(espera, 2),
                                 "estado_breaker": self.breaker.estado}},
            )

        try:
            resp, intentos = await con_reintentos(
                lambda: self.proveedor.completar(mensajes, cfg.modelo, cfg.temperatura),
                politica=cfg.reintentos,
                breaker=self.breaker,
                limitador=self.limitador,
                rng=self.rng,
                on_reintento=aviso,
            )
        except ErrorProveedor as e:
            self._registrar(tipo, ids, inicio, e.intentos, error=str(e))
            raise
        costo = cfg.costo(resp.tokens_entrada, resp.tokens_salida)
        self._registrar(
            tipo, ids, inicio, intentos, resp.tokens_entrada, resp.tokens_salida, costo
        )
        return resp

    def _registrar(
        self, tipo, ids, inicio, intentos, tokens_in=0, tokens_out=0, costo=0.0, error=None
    ) -> None:
        latencia = (time.monotonic() - inicio) * 1000
        self.almacen.registrar_llamada(
            self.corrida_id, tipo=tipo, ids=",".join(map(str, ids)), tokens_entrada=tokens_in,
            tokens_salida=tokens_out, costo_usd=costo, latencia_ms=round(latencia, 1),
            intentos=intentos, error=error,
        )
        self.costo_corrida += costo
        self.costo_nuevo += costo
        self.llamadas_nuevas += 1
        log.info(
            "llamada",
            extra={"datos": {"tipo": tipo, "registros": len(ids), "intentos": intentos,
                             "tokens_entrada": tokens_in, "tokens_salida": tokens_out,
                             "costo_usd": round(costo, 6), "latencia_ms": round(latencia),
                             "error": error}},
        )

    async def _procesar_lote(self, lote: list[dict]) -> None:
        """Clasifica un lote; repara hasta `max_reparaciones` veces lo que no cumpla el contrato."""
        cfg = self.cfg
        ids_lote = {r["id"] for r in lote}
        pendientes = set(ids_lote)
        validos: dict[int, tuple] = {}  # id -> (Clasificacion, nº de intento que lo validó)
        errores: dict[int, str] = {}
        mensajes = construir_mensajes(cfg, lote, self.ejemplos)
        interrupcion: Exception | None = None

        for intento in range(1, cfg.max_reparaciones + 2):
            tipo = "clasificacion" if intento == 1 else "reparacion"
            try:
                resp = await self._llamar(mensajes, sorted(pendientes), tipo)
            except (ErrorProveedor, PresupuestoAgotado) as e:
                interrupcion = e
                break
            val = validar_respuesta(resp.texto, cfg.catalogo, ids_lote, pendientes)
            for i, c in val.validos.items():
                validos[i] = (c, intento)
            pendientes -= set(val.validos)
            errores = val.errores
            if not pendientes:
                break
            log.info("reparacion necesaria",
                     extra={"datos": {"intento": intento, "invalidos": len(pendientes)}})
            mensajes = [
                *mensajes,
                {"role": "assistant", "content": resp.texto},
                {"role": "user", "content": mensaje_reparacion(errores, val.avisos)},
            ]

        filas = [
            self._fila(i, "ok" if n == 1 else "reparado", c, n) for i, (c, n) in validos.items()
        ]
        if interrupcion is None:  # el modelo respondió pero no cumplió el contrato: invalido
            filas += [
                self._fila(i, "invalido", None, cfg.max_reparaciones + 1, errores.get(i))
                for i in sorted(pendientes)
            ]
        # lo que quedó pendiente (sin guardar) se reintenta al relanzar
        self.almacen.guardar_resultados(filas)
        if isinstance(interrupcion, PresupuestoAgotado):
            raise interrupcion
        if isinstance(interrupcion, ErrorProveedor):
            self.lotes_fallidos += 1
            log.error("lote fallido tras reintentos",
                      extra={"datos": {"error": str(interrupcion), "sin_guardar": len(pendientes)}})

    def _fila(self, id_: int, estado: str, c, intentos: int, detalle: str | None = None) -> dict:
        return {
            "id_registro": id_,
            "version_prompt": self.cfg.version_prompt,
            "modelo": self.cfg.modelo,
            "corrida_id": self.corrida_id,
            "estado": estado,
            "rama": c.rama if c else None,
            "sub_area": c.sub_area if c else None,
            "confianza": c.confianza if c else None,
            "intentos_contrato": intentos,
            "detalle": detalle,
        }
