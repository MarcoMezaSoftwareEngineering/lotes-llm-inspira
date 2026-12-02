"""Fixtures compartidas. Ninguna prueba usa red ni claves de API."""

import json
from pathlib import Path

import pytest
import yaml

from lotes.config import Config
from lotes.datos import cargar_datos, extraer_ejemplos
from lotes.prompt import MARCADOR, MARCADOR_REPARACION
from lotes.proveedores import RespuestaLLM

RAIZ = Path(__file__).resolve().parent.parent


def crear_config(**cambios) -> Config:
    """Config real del repo, con tiempos mínimos y sin fallas inyectadas."""
    datos = yaml.safe_load((RAIZ / "config" / "masters.yaml").read_text(encoding="utf-8"))
    datos["entrada"] = str(RAIZ / "data" / "masters.csv")
    datos["almacen"] = ":memory:"
    datos["reintentos"] = {"maximos": 5, "base_s": 0.001, "tope_s": 0.01}
    datos["breaker"] = {"umbral_fallos": 3, "recuperacion_s": 0.05}
    datos["simulador"] = {"semilla": 7, "latencia_ms": 0}
    datos.update(cambios)
    return Config.model_validate(datos)


@pytest.fixture
def cfg() -> Config:
    return crear_config(tamano_lote=5)


@pytest.fixture
def df_ejemplos(cfg):
    df = cargar_datos(cfg)
    return df, extraer_ejemplos(cfg, df)


class ProveedorGuion:
    """Proveedor de prueba: responde con la etiqueta real salvo que se le diga otra cosa."""

    def __init__(self, df, malos=None, siempre_malo=False):
        self.real = {int(r.id): (r.rama_real, r.sub_area_real) for r in df.itertuples()}
        self.malos = set(malos or [])  # ids que fallan en la 1.ª llamada
        self.siempre_malo = siempre_malo
        self.llamadas = 0

    async def cerrar(self) -> None:
        return None

    async def completar(self, mensajes, modelo, temperatura) -> RespuestaLLM:
        self.llamadas += 1
        ultimo = mensajes[-1]["content"]
        reparando = MARCADOR_REPARACION in ultimo
        if reparando:
            ids = json.loads(ultimo.split(MARCADOR_REPARACION)[1])
        else:
            ids = [r["id"] for r in json.loads(mensajes[3]["content"].split(MARCADOR + "\n")[1])]
        items = []
        for i in ids:
            rama, sub = self.real[i]
            if self.siempre_malo or (i in self.malos and not reparando):
                sub = "NO_EXISTE"
            items.append({"id": i, "rama": rama, "sub_area": sub, "confianza": 0.9})
        texto = json.dumps({"resultados": items})
        return RespuestaLLM(texto, tokens_entrada=1000, tokens_salida=200)
