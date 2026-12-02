"""CLI: `python -m lotes run | reporte | estado`."""

import argparse
import asyncio
import logging
import random
import sys
from pathlib import Path

from dotenv import load_dotenv

from lotes.almacen import Almacen
from lotes.config import cargar_config
from lotes.datos import cargar_datos, extraer_ejemplos
from lotes.errores import ErrorConfiguracion
from lotes.logs import configurar_logs
from lotes.pipeline import Ejecutor, id_corrida
from lotes.proveedores import crear_proveedor
from lotes.reporte import construir_reporte, escribir_salidas

log = logging.getLogger("lotes.cli")
CONFIG_POR_DEFECTO = "config/masters.yaml"


def _generar_reporte(cfg, almacen: Almacen, corrida_id: str) -> None:
    rep = construir_reporte(cfg, almacen, corrida_id, cargar_datos(cfg))
    rutas = escribir_salidas(rep, Path(cfg.salida) / corrida_id)
    print("\nResumen de la corrida:")
    for nombre, valor in rep.metricas:
        print(f"  {nombre}: {valor}")
    print("\nArchivos generados:")
    for ruta in rutas.values():
        print(f"  {ruta}")


def _run(args: argparse.Namespace) -> int:
    cfg = cargar_config(args.config)
    if args.proveedor:
        cfg = cfg.con_proveedor(args.proveedor)
    corrida_id = id_corrida(cfg)
    configurar_logs(corrida_id, args.log_nivel)

    completo = cargar_datos(cfg)
    ejemplos = extraer_ejemplos(cfg, completo)
    df = completo.head(args.limite) if args.limite else completo
    proveedor = crear_proveedor(cfg)  # falla antes de empezar si falta la API key
    almacen = Almacen(cfg.almacen)
    try:
        print(f"Corrida {corrida_id}: {len(df)} registros, proveedor {cfg.proveedor} "
              f"({cfg.modelo}), presupuesto {cfg.presupuesto_usd:.2f} USD")
        rng = random.Random(cfg.simulador.semilla)
        ejecutor = Ejecutor(cfg, almacen, proveedor, ejemplos, rng=rng)
        r = asyncio.run(ejecutor.ejecutar(df))
        print(
            f"Estado: {r.estado} | pendientes al inicio: {r.pendientes_inicio} | "
            f"llamadas nuevas: {r.llamadas} | costo nuevo: {r.costo_usd:.4f} USD | "
            f"aperturas del breaker: {r.aperturas_breaker} | "
            f"concurrencia (min-max): {r.concurrencia_min}-{r.concurrencia_max}"
        )
        if r.pendientes_inicio == 0:
            print("Nada que hacer: todos los registros ya estaban procesados (idempotencia).")
        if r.estado == "presupuesto_agotado":
            print(f"Corrida detenida por presupuesto; quedan {r.pendientes_fin} registros. "
                  "Sube presupuesto_usd y relanza para continuar.")
        elif r.estado == "incompleta":
            print(f"Quedan {r.pendientes_fin} registros sin resultado; relanza para reintentarlos.")
        _generar_reporte(cfg, almacen, corrida_id)
    finally:
        almacen.cerrar()
    return 0 if r.estado == "completa" else 2


def _reporte(args: argparse.Namespace) -> int:
    cfg = cargar_config(args.config)
    almacen = Almacen(cfg.almacen)
    try:
        _generar_reporte(cfg, almacen, args.corrida)
    finally:
        almacen.cerrar()
    return 0


def _estado(args: argparse.Namespace) -> int:
    cfg = cargar_config(args.config)
    almacen = Almacen(cfg.almacen)
    try:
        df = almacen.listar_corridas()
    finally:
        almacen.cerrar()
    print(df.to_string(index=False) if not df.empty else "Todavía no hay corridas.")
    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv()  # lee .env (claves de API) si existe
    p = argparse.ArgumentParser(prog="lotes", description=__doc__)
    sub = p.add_subparsers(dest="comando", required=True)

    def con_config(sp):
        sp.add_argument("--config", default=CONFIG_POR_DEFECTO, help="YAML del proyecto")
        return sp

    pr = con_config(sub.add_parser("run", help="lanza (o retoma) una corrida"))
    pr.add_argument("--proveedor", choices=["simulado", "openai", "gemini", "claude"])
    pr.add_argument("--limite", type=int, help="procesa solo los N primeros registros")
    pr.add_argument("--log-nivel", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    pr.set_defaults(fn=_run)

    rp = con_config(sub.add_parser("reporte", help="regenera el reporte de una corrida"))
    rp.add_argument("--corrida", required=True)
    rp.set_defaults(fn=_reporte)

    e = con_config(sub.add_parser("estado", help="lista las corridas guardadas"))
    e.set_defaults(fn=_estado)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except ErrorConfiguracion as ex:
        print(f"Error: {ex}", file=sys.stderr)
        return 1
