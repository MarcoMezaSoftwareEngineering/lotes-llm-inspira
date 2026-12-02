"""Carga y validación del archivo de entrada (CSV/Excel) antes de gastar un solo token."""

import logging
from pathlib import Path

import pandas as pd

from lotes.config import Config
from lotes.errores import ErrorConfiguracion

log = logging.getLogger("lotes.datos")


def cargar_datos(cfg: Config) -> pd.DataFrame:
    """Devuelve un DataFrame con columnas normalizadas: id, texto, rama_real, sub_area_real.

    Falla si el archivo o las columnas no existen, o si las etiquetas reales no
    pertenecen al catálogo. Descarta (y avisa) filas sin texto o con id repetido.
    """
    ruta = Path(cfg.entrada)
    if not ruta.exists():
        raise ErrorConfiguracion(f"no existe el archivo de entrada: {ruta}")
    if ruta.suffix.lower() in {".xlsx", ".xls"}:
        crudo = pd.read_excel(ruta)
    else:
        crudo = pd.read_csv(ruta, encoding="utf-8")

    col = cfg.columnas
    faltan = [c for c in (col.id, col.texto, col.rama_real, col.sub_area_real) if c not in crudo]
    if faltan:
        raise ErrorConfiguracion(f"faltan columnas en {ruta}: {faltan}")
    df = crudo.rename(
        columns={
            col.id: "id",
            col.texto: "texto",
            col.rama_real: "rama_real",
            col.sub_area_real: "sub_area_real",
        }
    )
    extra = [c for c in df.columns if c not in {"id", "texto", "rama_real", "sub_area_real"}]
    df = df[["id", "texto", "rama_real", "sub_area_real", *extra]].copy()

    df["texto"] = df["texto"].astype("string").str.strip().str.replace(r"\s+", " ", regex=True)
    vacios = df["texto"].isna() | (df["texto"] == "")
    if vacios.any():
        log.warning("filas sin texto descartadas", extra={"datos": {"filas": int(vacios.sum())}})
        df = df[~vacios]
    repetidos = df["id"].duplicated(keep="first")
    if repetidos.any():
        log.warning("ids repetidos descartados", extra={"datos": {"filas": int(repetidos.sum())}})
        df = df[~repetidos]
    df["id"] = df["id"].astype(int)
    df["texto"] = df["texto"].astype(str)

    incoherentes = df[df["sub_area_real"].map(cfg.sub_area_a_rama) != df["rama_real"]]
    if not incoherentes.empty:
        raise ErrorConfiguracion(
            f"{len(incoherentes)} filas con etiqueta real fuera del catálogo "
            f"(p. ej. id {incoherentes['id'].iloc[0]})"
        )
    faltan_ej = set(cfg.ejemplos_ids) - set(df["id"])
    if faltan_ej:
        raise ErrorConfiguracion(f"ejemplos_ids no están en los datos: {sorted(faltan_ej)}")

    return df.reset_index(drop=True)


def extraer_ejemplos(cfg: Config, df: pd.DataFrame) -> list[dict]:
    """Ejemplos few-shot fijos (con su etiqueta real) tomados del propio conjunto."""
    filas = df.set_index("id").loc[cfg.ejemplos_ids]
    return [
        {"id": int(i), "nombre": f.texto, "rama": f.rama_real, "sub_area": f.sub_area_real}
        for i, f in filas.iterrows()
    ]
