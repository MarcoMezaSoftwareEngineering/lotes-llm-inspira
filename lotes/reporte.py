"""Calidad y salida: métricas con pandas, "validar antes de aplicar", Excel y Markdown."""

from dataclasses import dataclass
from pathlib import Path

import pandas as pd
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from lotes.almacen import Almacen
from lotes.config import Config
from lotes.errores import ErrorConfiguracion

DECISIONES = "aceptar,corregir,descartar"


@dataclass
class Reporte:
    corrida_id: str
    metricas: list[tuple[str, str]]  # (nombre, valor ya formateado)
    resultados: pd.DataFrame
    aplicados: pd.DataFrame
    revision: pd.DataFrame
    errores: pd.DataFrame
    por_rama: pd.DataFrame


def _pct(parte: float, total: float) -> str:
    return f"{100 * parte / total:.1f} %" if total else "n/d"


def construir_reporte(
    cfg: Config, almacen: Almacen, corrida_id: str, df_real: pd.DataFrame
) -> Reporte:
    corrida = almacen.obtener_corrida(corrida_id)
    if corrida is None:
        raise ErrorConfiguracion(f"no existe la corrida '{corrida_id}' (usa `estado` para ver)")
    res = almacen.resultados(corrida["version_prompt"], corrida["modelo"])
    llamadas = almacen.llamadas(corrida_id)

    real = df_real[["id", "universidad", "texto", "rama_real", "sub_area_real"]]
    datos = res.merge(real, left_on="id_registro", right_on="id", how="inner").drop(columns="id")
    datos = datos.rename(
        columns={"texto": "nombre", "rama": "rama_pred", "sub_area": "sub_area_pred"}
    )
    valido = datos["estado"].isin(["ok", "reparado"])
    datos["acierto_rama"] = valido & (datos["rama_pred"] == datos["rama_real"])
    datos["acierto_sub_area"] = valido & (datos["sub_area_pred"] == datos["sub_area_real"])
    coincide = datos["acierto_rama"] & datos["acierto_sub_area"]
    datos["se_aplica"] = valido & (coincide | (datos["confianza"] >= cfg.umbral_confianza))

    columnas = ["id_registro", "universidad", "nombre", "rama_real", "sub_area_real", "rama_pred",
                "sub_area_pred", "confianza", "estado", "intentos_contrato", "acierto_rama",
                "acierto_sub_area", "se_aplica"]
    datos = datos[columnas]
    aplicados = datos[datos["se_aplica"]][
        ["id_registro", "nombre", "rama_pred", "sub_area_pred", "confianza", "estado"]
    ].rename(columns={"rama_pred": "rama", "sub_area_pred": "sub_area"})

    revision = datos[~datos["se_aplica"]].copy()
    revision["motivo"] = revision["estado"].map(
        lambda e: "respuesta inválida tras reparación" if e == "invalido"
        else f"discrepa de la etiqueta real y confianza < {cfg.umbral_confianza}"
    )
    revision = revision[
        ["id_registro", "nombre", "rama_real", "sub_area_real", "rama_pred", "sub_area_pred",
         "confianza", "estado", "motivo"]
    ].copy()
    revision["decisión"] = ""

    fallos_llamada = llamadas[llamadas["error"].notna()]
    errores = pd.concat(
        [
            pd.DataFrame({
                "origen": "llamada " + fallos_llamada["tipo"],
                "referencia": "ids " + fallos_llamada["ids"].str.slice(0, 60),
                "intentos": fallos_llamada["intentos"],
                "detalle": fallos_llamada["error"],
            }),
            pd.DataFrame({
                "origen": "registro inválido",
                "referencia": "id " + datos.loc[~valido, "id_registro"].astype(str),
                "intentos": datos.loc[~valido, "intentos_contrato"],
                "detalle": res.set_index("id_registro")
                .loc[datos.loc[~valido, "id_registro"], "detalle"].to_numpy(),
            }),
        ],
        ignore_index=True,
    )

    n = len(datos)
    n_ok = int((datos["estado"] == "ok").sum())
    n_rep = int((datos["estado"] == "reparado").sum())
    n_inv = n - n_ok - n_rep
    n_val = n_ok + n_rep
    costo = float(llamadas["costo_usd"].sum())
    reintentos = int((llamadas["intentos"] - 1).sum())
    metricas = [
        ("Corrida", corrida_id),
        ("Estado de la corrida", corrida["estado"]),
        ("Proveedor / modelo", f"{corrida['proveedor']} / {corrida['modelo']}"),
        ("Versión del prompt", corrida["version_prompt"]),
        ("Registros evaluados", str(n)),
        ("Válidos al primer intento", f"{n_ok} ({_pct(n_ok, n)})"),
        ("Válidos tras reparación", f"{n_rep} ({_pct(n_rep, n)})"),
        ("Inválidos (no se inventa valor)", f"{n_inv} ({_pct(n_inv, n)})"),
        ("Accuracy de rama (sobre válidos)", _pct(datos["acierto_rama"].sum(), n_val)),
        ("Accuracy de sub-área (sobre válidos)", _pct(datos["acierto_sub_area"].sum(), n_val)),
        ("Accuracy de sub-área (sobre el total)", _pct(datos["acierto_sub_area"].sum(), n)),
        (f"Aplicados (coinciden o confianza >= {cfg.umbral_confianza})", str(len(aplicados))),
        ("Enviados a revisión", str(len(revision))),
        ("Llamadas al modelo", f"{len(llamadas)} ({int((llamadas['tipo'] == 'reparacion').sum())}"
                               " de reparación)"),
        ("Llamadas fallidas tras reintentos", str(len(fallos_llamada))),
        ("Reintentos por errores transitorios", str(reintentos)),
        ("Aperturas del circuit breaker", str(corrida["aperturas_breaker"])),
        ("Tokens de entrada", f"{int(llamadas['tokens_entrada'].sum()):,}"),
        ("Tokens de salida", f"{int(llamadas['tokens_salida'].sum()):,}"),
        ("Costo total (USD)", f"{costo:.4f}"),
        ("Costo por 1.000 registros (USD)", f"{1000 * costo / n:.4f}" if n else "n/d"),
        ("Latencia media por llamada (ms)", f"{llamadas['latencia_ms'].mean():.0f}"
                                            if len(llamadas) else "n/d"),
    ]

    por_rama = (
        datos.assign(valido=valido)
        .groupby("rama_real")
        .agg(registros=("id_registro", "count"), acc_rama=("acierto_rama", "mean"),
             acc_sub_area=("acierto_sub_area", "mean"))
        .round(3)
        .reset_index()
    )
    return Reporte(corrida_id, metricas, datos, aplicados, revision, errores, por_rama)


# --------------------------------------------------------------------------- salidas
def _tabla_md(df: pd.DataFrame) -> str:
    cab = "| " + " | ".join(map(str, df.columns)) + " |"
    sep = "|" + "|".join("---" for _ in df.columns) + "|"
    filas = ["| " + " | ".join(map(str, f)) + " |" for f in df.itertuples(index=False)]
    return "\n".join([cab, sep, *filas])


def markdown(rep: Reporte) -> str:
    resumen = pd.DataFrame(rep.metricas, columns=["Métrica", "Valor"])
    return (
        f"# Reporte de la corrida `{rep.corrida_id}`\n\n"
        f"{_tabla_md(resumen)}\n\n"
        "## Acierto por rama real (sobre el total de cada rama; inválidos cuentan como fallo)\n\n"
        f"{_tabla_md(rep.por_rama)}\n\n"
        "Los registros aplicados están en `aplicados.csv`; el resto, en `revision.xlsx` "
        "(columna `decisión` con lista aceptar/corregir/descartar).\n"
    )


def _formatear_hoja(ws) -> None:
    for celda in ws[1]:
        celda.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for i, col in enumerate(ws.columns, start=1):
        ancho = max(len(str(c.value)) if c.value is not None else 0 for c in col[:200])
        ws.column_dimensions[get_column_letter(i)].width = min(max(ancho + 2, 10), 60)


def _lista_decision(ws, filas: int, columna: int) -> None:
    dv = DataValidation(type="list", formula1=f'"{DECISIONES}"', allow_blank=True)
    dv.error = "Elige aceptar, corregir o descartar"
    ws.add_data_validation(dv)
    letra = get_column_letter(columna)
    dv.add(f"{letra}2:{letra}{max(filas + 1, 2)}")


def escribir_salidas(rep: Reporte, carpeta: Path) -> dict[str, Path]:
    carpeta.mkdir(parents=True, exist_ok=True)
    rutas = {
        "reporte.md": carpeta / "reporte.md",
        "aplicados.csv": carpeta / "aplicados.csv",
        "revision.xlsx": carpeta / "revision.xlsx",
        "reporte.xlsx": carpeta / "reporte.xlsx",
    }
    rutas["reporte.md"].write_text(markdown(rep), encoding="utf-8")
    rep.aplicados.to_csv(rutas["aplicados.csv"], index=False, encoding="utf-8")

    col_decision = list(rep.revision.columns).index("decisión") + 1
    with pd.ExcelWriter(rutas["revision.xlsx"], engine="openpyxl") as xl:
        rep.revision.to_excel(xl, sheet_name="Para revisar", index=False)
        _formatear_hoja(xl.sheets["Para revisar"])
        _lista_decision(xl.sheets["Para revisar"], len(rep.revision), col_decision)

    hojas = {
        "Resumen": pd.DataFrame(rep.metricas, columns=["Métrica", "Valor"]),
        "Resultados": rep.resultados,
        "Para revisar": rep.revision,
        "Errores": rep.errores,
    }
    with pd.ExcelWriter(rutas["reporte.xlsx"], engine="openpyxl") as xl:
        for nombre, df in hojas.items():
            df.to_excel(xl, sheet_name=nombre, index=False)
            _formatear_hoja(xl.sheets[nombre])
        _lista_decision(xl.sheets["Para revisar"], len(rep.revision), col_decision)
    return rutas
