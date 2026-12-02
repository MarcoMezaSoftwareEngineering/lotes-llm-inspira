"""Logs estructurados en JSON (una línea por evento) con el id de la corrida."""

import json
import logging
import sys
from datetime import UTC, datetime

_contexto = {"corrida": None}


class FormatoJSON(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        linea = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "nivel": record.levelname,
            "evento": record.getMessage(),
            "corrida": _contexto["corrida"],
            **getattr(record, "datos", {}),
        }
        if record.exc_info:
            linea["excepcion"] = self.formatException(record.exc_info)
        return json.dumps(linea, ensure_ascii=False, default=str)


def configurar_logs(corrida: str | None = None, nivel: str = "INFO") -> None:
    """Envía los logs JSON a stderr (stdout queda para la salida legible del CLI)."""
    _contexto["corrida"] = corrida
    raiz = logging.getLogger("lotes")
    raiz.handlers.clear()
    manejador = logging.StreamHandler(sys.stderr)
    manejador.setFormatter(FormatoJSON())
    raiz.addHandler(manejador)
    raiz.setLevel(nivel.upper())
    raiz.propagate = False
