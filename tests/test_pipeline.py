import random

import pandas as pd
import pytest
from openpyxl import load_workbook

from lotes.almacen import Almacen
from lotes.datos import cargar_datos, extraer_ejemplos
from lotes.pipeline import Ejecutor
from lotes.proveedores import Simulado
from lotes.reporte import construir_reporte, escribir_salidas
from tests.conftest import ProveedorGuion, crear_config


def preparar(cfg, n):
    completo = cargar_datos(cfg)
    return completo.head(n), extraer_ejemplos(cfg, completo), completo


def ejecutor(cfg, almacen, proveedor, ejemplos):
    return Ejecutor(cfg, almacen, proveedor, ejemplos, rng=random.Random(1))


async def test_reparacion_acotada_y_nunca_se_inventa_un_valor():
    cfg = crear_config(tamano_lote=3)
    df, ejemplos, _ = preparar(cfg, 3)
    prov = ProveedorGuion(df, siempre_malo=True)
    almacen = Almacen(":memory:")
    r = await ejecutor(cfg, almacen, prov, ejemplos).ejecutar(df)

    assert prov.llamadas == 1 + cfg.max_reparaciones  # 1 intento + 2 reparaciones, ni una más
    res = almacen.resultados(cfg.version_prompt, cfg.modelo)
    assert set(res["estado"]) == {"invalido"}
    assert res["rama"].isna().all() and res["sub_area"].isna().all()
    assert r.estado == "completa"  # inválido es un resultado final, no un fallo de la corrida


async def test_reparacion_recupera_registros():
    cfg = crear_config(tamano_lote=5)
    df, ejemplos, _ = preparar(cfg, 5)
    ids_malos = [int(df["id"].iloc[1])]
    prov = ProveedorGuion(df, malos=ids_malos)
    almacen = Almacen(":memory:")
    await ejecutor(cfg, almacen, prov, ejemplos).ejecutar(df)

    res = almacen.resultados(cfg.version_prompt, cfg.modelo).set_index("id_registro")
    assert res.loc[ids_malos[0], "estado"] == "reparado"
    assert (res["estado"] == "ok").sum() == 4
    assert prov.llamadas == 2


async def test_reanudacion_idempotente_no_repite_llamadas_ni_cobra_dos_veces():
    cfg = crear_config(tamano_lote=10)
    df, ejemplos, _ = preparar(cfg, 40)
    almacen = Almacen(":memory:")

    p1 = ProveedorGuion(df)
    r1 = await ejecutor(cfg, almacen, p1, ejemplos).ejecutar(df)
    costo_1 = almacen.costo_corrida(r1.corrida_id)
    assert p1.llamadas == 4 and costo_1 > 0

    p2 = ProveedorGuion(df)
    r2 = await ejecutor(cfg, almacen, p2, ejemplos).ejecutar(df)
    assert p2.llamadas == 0 and r2.pendientes_inicio == 0
    assert almacen.costo_corrida(r2.corrida_id) == costo_1
    assert len(almacen.resultados(cfg.version_prompt, cfg.modelo)) == 40


async def test_retoma_donde_quedo_solo_procesa_lo_pendiente():
    cfg = crear_config(tamano_lote=10)
    df, ejemplos, _ = preparar(cfg, 40)
    almacen = Almacen(":memory:")
    await ejecutor(cfg, almacen, ProveedorGuion(df), ejemplos).ejecutar(df.head(20))  # a medias

    p = ProveedorGuion(df)
    r = await ejecutor(cfg, almacen, p, ejemplos).ejecutar(df)
    assert r.pendientes_inicio == 20 and p.llamadas == 2
    assert len(almacen.resultados(cfg.version_prompt, cfg.modelo)) == 40


async def test_otra_version_de_prompt_o_modelo_no_reutiliza_resultados():
    almacen = Almacen(":memory:")
    cfg = crear_config(tamano_lote=10)
    df, ejemplos, _ = preparar(cfg, 10)
    await ejecutor(cfg, almacen, ProveedorGuion(df), ejemplos).ejecutar(df)

    p = ProveedorGuion(df)
    cfg2 = crear_config(tamano_lote=10, version_prompt="p2")
    await ejecutor(cfg2, almacen, p, ejemplos).ejecutar(df)
    assert p.llamadas == 1  # clave distinta -> se vuelve a pedir


async def test_presupuesto_detiene_la_corrida_limpiamente_y_se_puede_retomar():
    cfg = crear_config(tamano_lote=5, presupuesto_usd=0.0005,
                       concurrencia={"inicial": 1, "maxima": 1})
    df, ejemplos, _ = preparar(cfg, 50)
    almacen = Almacen(":memory:")
    prov = ProveedorGuion(df)
    r = await ejecutor(cfg, almacen, prov, ejemplos).ejecutar(df)

    assert r.estado == "presupuesto_agotado"
    assert 0 < r.pendientes_fin < 50 and prov.llamadas < 10
    hechos = len(almacen.resultados(cfg.version_prompt, cfg.modelo))
    assert hechos == 50 - r.pendientes_fin  # lo ya clasificado quedó guardado

    cfg_mas = crear_config(tamano_lote=5, presupuesto_usd=1.0)
    p2 = ProveedorGuion(df)
    r2 = await ejecutor(cfg_mas, almacen, p2, ejemplos).ejecutar(df)
    assert r2.estado == "completa"
    assert prov.llamadas + p2.llamadas == 10  # ni una llamada repetida


async def test_extremo_a_extremo_simulado_con_fallas_y_reporte(tmp_path):
    cfg = crear_config(
        tamano_lote=5,
        concurrencia={"inicial": 2, "maxima": 4},
        simulador={
            "semilla": 3, "latencia_ms": 0, "p_429": 0.1, "p_500": 0.05, "p_timeout": 0.05,
            "p_json_roto": 0.15, "p_contrato": 0.1, "p_falla_reparacion": 0.3,
            "caida": {"desde_llamada": 2, "cantidad": 8},
        },
        reintentos={"maximos": 8, "base_s": 0.001, "tope_s": 0.01},
    )
    df, ejemplos, completo = preparar(cfg, 50)
    almacen = Almacen(":memory:")
    prov = Simulado(cfg.catalogo, cfg.simulador)
    r = await ejecutor(cfg, almacen, prov, ejemplos).ejecutar(df)

    assert r.estado == "completa" and r.aperturas_breaker >= 1
    res = almacen.resultados(cfg.version_prompt, cfg.modelo)
    assert len(res) == 50 and res["id_registro"].is_unique
    # ningún valor inventado: todo lo válido pertenece al catálogo y es coherente
    validos = res[res["estado"] != "invalido"]
    coherentes = validos["sub_area"].map(cfg.sub_area_a_rama) == validos["rama"]
    assert coherentes.all()

    rep = construir_reporte(cfg, almacen, r.corrida_id, completo)
    assert len(rep.aplicados) + len(rep.revision) == 50
    assert set(rep.aplicados["id_registro"]).isdisjoint(rep.revision["id_registro"])
    rutas = escribir_salidas(rep, tmp_path)
    wb = load_workbook(rutas["reporte.xlsx"])
    assert wb.sheetnames == ["Resumen", "Resultados", "Para revisar", "Errores"]
    validacion = wb["Para revisar"].data_validations.dataValidation[0]
    assert "aceptar" in validacion.formula1 and validacion.type == "list"
    assert "Reporte de la corrida" in rutas["reporte.md"].read_text(encoding="utf-8")
    assert len(pd.read_csv(rutas["aplicados.csv"])) == len(rep.aplicados)

    # relanzar no hace llamadas nuevas
    p2 = Simulado(cfg.catalogo, cfg.simulador)
    r2 = await ejecutor(cfg, almacen, p2, ejemplos).ejecutar(df)
    assert r2.llamadas == 0 and p2._llamadas == 0


async def test_lote_fallido_no_se_guarda_y_se_reintenta_al_relanzar():
    from lotes.errores import ErrorProveedor

    class SiempreCaido(ProveedorGuion):
        async def completar(self, *a, **k):
            self.llamadas += 1
            raise ErrorProveedor("503", status=503)

    cfg = crear_config(tamano_lote=5, breaker={"umbral_fallos": 100, "recuperacion_s": 0})
    df, ejemplos, _ = preparar(cfg, 5)
    almacen = Almacen(":memory:")
    r = await ejecutor(cfg, almacen, SiempreCaido(df), ejemplos).ejecutar(df)
    assert r.estado == "incompleta" and r.lotes_fallidos == 1
    assert almacen.resultados(cfg.version_prompt, cfg.modelo).empty

    r2 = await ejecutor(cfg, almacen, ProveedorGuion(df), ejemplos).ejecutar(df)
    assert r2.estado == "completa"


def test_datos_rechazan_etiquetas_fuera_de_catalogo(tmp_path):
    from lotes.errores import ErrorConfiguracion

    csv = tmp_path / "x.csv"
    csv.write_text("id,universidad,nombre,rama_real,sub_area_real\n"
                   "1,UAL,Máster X,CIENCIAS_SALUD,FISICA\n", encoding="utf-8")
    cfg = crear_config(entrada=str(csv), ejemplos_ids=[1])
    with pytest.raises(ErrorConfiguracion, match="fuera del catálogo"):
        cargar_datos(cfg)
