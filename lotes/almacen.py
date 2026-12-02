"""Persistencia en SQLite: corridas, resultados (idempotencia) y llamadas (auditoría de costo).

La clave de `resultados` es (id_registro, version_prompt, modelo): si ya existe, ese registro
no se vuelve a pedir al relanzar; un lote interrumpido a la mitad sí se repite (garantía por lote).
"""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

ESQUEMA = """
CREATE TABLE IF NOT EXISTS corridas (
    id TEXT PRIMARY KEY,
    proyecto TEXT NOT NULL,
    proveedor TEXT NOT NULL,
    modelo TEXT NOT NULL,
    version_prompt TEXT NOT NULL,
    estado TEXT NOT NULL,
    total_registros INTEGER NOT NULL,
    aperturas_breaker INTEGER NOT NULL DEFAULT 0,
    inicio TEXT NOT NULL,
    fin TEXT
);
CREATE TABLE IF NOT EXISTS resultados (
    id_registro INTEGER NOT NULL,
    version_prompt TEXT NOT NULL,
    modelo TEXT NOT NULL,
    corrida_id TEXT NOT NULL,
    estado TEXT NOT NULL,            -- ok | reparado | invalido
    rama TEXT,
    sub_area TEXT,
    confianza REAL,
    intentos_contrato INTEGER NOT NULL,
    detalle TEXT,
    creado TEXT NOT NULL,
    PRIMARY KEY (id_registro, version_prompt, modelo)
);
CREATE TABLE IF NOT EXISTS llamadas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    corrida_id TEXT NOT NULL,
    tipo TEXT NOT NULL,              -- clasificacion | reparacion
    ids TEXT NOT NULL,
    tokens_entrada INTEGER NOT NULL DEFAULT 0,
    tokens_salida INTEGER NOT NULL DEFAULT 0,
    costo_usd REAL NOT NULL DEFAULT 0,
    latencia_ms REAL NOT NULL,
    intentos INTEGER NOT NULL,
    error TEXT,
    creado TEXT NOT NULL
);
"""


def _ahora() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Almacen:
    def __init__(self, ruta: str | Path):
        if str(ruta) != ":memory:":
            Path(ruta).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(ruta))
        self.db.executescript(ESQUEMA)

    def cerrar(self) -> None:
        self.db.close()

    # ---- corridas
    def iniciar_corrida(
        self, id_: str, proyecto: str, proveedor: str, modelo: str, version: str, total: int
    ) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO corridas (id, proyecto, proveedor, modelo, version_prompt, estado,"
                " total_registros, inicio) VALUES (?,?,?,?,?, 'en_curso', ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET estado='en_curso', fin=NULL,"
                " total_registros=excluded.total_registros",
                (id_, proyecto, proveedor, modelo, version, total, _ahora()),
            )

    def finalizar_corrida(self, id_: str, estado: str, aperturas_breaker: int) -> None:
        with self.db:
            self.db.execute(
                "UPDATE corridas SET estado=?, fin=?, aperturas_breaker=aperturas_breaker+?"
                " WHERE id=?",
                (estado, _ahora(), aperturas_breaker, id_),
            )

    def obtener_corrida(self, id_: str) -> dict | None:
        self.db.row_factory = sqlite3.Row
        try:
            fila = self.db.execute("SELECT * FROM corridas WHERE id=?", (id_,)).fetchone()
        finally:
            self.db.row_factory = None
        return dict(fila) if fila else None

    def listar_corridas(self) -> pd.DataFrame:
        return pd.read_sql_query(
            "SELECT c.id, c.estado, c.proveedor, c.modelo, c.total_registros AS total,"
            " (SELECT COUNT(*) FROM resultados r WHERE r.version_prompt=c.version_prompt"
            "  AND r.modelo=c.modelo) AS procesados,"
            " (SELECT ROUND(COALESCE(SUM(costo_usd),0),6) FROM llamadas l WHERE l.corrida_id=c.id)"
            "  AS costo_usd,"
            " (SELECT COUNT(*) FROM llamadas l WHERE l.corrida_id=c.id) AS llamadas,"
            " c.inicio FROM corridas c ORDER BY c.inicio DESC",
            self.db,
        )

    # ---- resultados
    def ids_hechos(self, version: str, modelo: str) -> set[int]:
        filas = self.db.execute(
            "SELECT id_registro FROM resultados WHERE version_prompt=? AND modelo=?",
            (version, modelo),
        )
        return {f[0] for f in filas}

    def guardar_resultados(self, filas: list[dict]) -> None:
        """Inserta resultados; si la clave ya existe no hace nada (idempotente)."""
        with self.db:
            self.db.executemany(
                "INSERT INTO resultados (id_registro, version_prompt, modelo, corrida_id, estado,"
                " rama, sub_area, confianza, intentos_contrato, detalle, creado)"
                " VALUES (:id_registro, :version_prompt, :modelo, :corrida_id, :estado, :rama,"
                " :sub_area, :confianza, :intentos_contrato, :detalle, :creado)"
                " ON CONFLICT(id_registro, version_prompt, modelo) DO NOTHING",
                [{"creado": _ahora(), **f} for f in filas],
            )

    def resultados(self, version: str, modelo: str) -> pd.DataFrame:
        return pd.read_sql_query(
            "SELECT * FROM resultados WHERE version_prompt=? AND modelo=? ORDER BY id_registro",
            self.db,
            params=(version, modelo),
        )

    # ---- llamadas
    def registrar_llamada(self, corrida_id: str, **campos) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO llamadas (corrida_id, tipo, ids, tokens_entrada, tokens_salida,"
                " costo_usd, latencia_ms, intentos, error, creado)"
                " VALUES (:corrida_id, :tipo, :ids, :tokens_entrada, :tokens_salida, :costo_usd,"
                " :latencia_ms, :intentos, :error, :creado)",
                {
                    "corrida_id": corrida_id,
                    "tokens_entrada": 0,
                    "tokens_salida": 0,
                    "costo_usd": 0.0,
                    "error": None,
                    "creado": _ahora(),
                    **campos,
                },
            )

    def llamadas(self, corrida_id: str) -> pd.DataFrame:
        return pd.read_sql_query(
            "SELECT * FROM llamadas WHERE corrida_id=? ORDER BY id", self.db, params=(corrida_id,)
        )

    def costo_corrida(self, corrida_id: str) -> float:
        return self.db.execute(
            "SELECT COALESCE(SUM(costo_usd), 0) FROM llamadas WHERE corrida_id=?", (corrida_id,)
        ).fetchone()[0]
