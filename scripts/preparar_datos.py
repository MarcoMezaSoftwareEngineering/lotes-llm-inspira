"""Prepara data/masters.csv a partir del CSV de clasificación original.

Uso: python scripts/preparar_datos.py RUTA_AL_CSV_ORIGINAL

Se queda solo con las columnas necesarias, las renombra e imprime el catálogo
(rama -> sub-áreas) en formato YAML para pegarlo en config/masters.yaml.
"""

import sys
from pathlib import Path

import pandas as pd

COLUMNAS = {
    "id_master": "id",
    "universidad": "universidad",
    "nombre_limpio": "nombre",
    "rama": "rama_real",
    "sub_area_valor": "sub_area_real",
}


def main(origen: str) -> None:
    df = pd.read_csv(origen)[list(COLUMNAS)].rename(columns=COLUMNAS)
    destino = Path(__file__).resolve().parent.parent / "data" / "masters.csv"
    df.to_csv(destino, index=False, encoding="utf-8")
    print(f"{len(df)} filas -> {destino}", file=sys.stderr)
    print("catalogo:")
    for rama, grupo in df.groupby("rama_real"):
        print(f"  {rama}:")
        for sub in sorted(grupo["sub_area_real"].unique()):
            print(f"    - {sub}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
