"""Configuración por proyecto (YAML) validada con Pydantic."""

from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError, model_validator

from lotes.errores import ErrorConfiguracion


class Columnas(BaseModel):
    id: str
    texto: str
    rama_real: str
    sub_area_real: str


class Precio(BaseModel):
    entrada_1m: float
    salida_1m: float


class Concurrencia(BaseModel):
    inicial: int = Field(ge=1)
    maxima: int = Field(ge=1)


class Reintentos(BaseModel):
    maximos: int = Field(ge=1)
    base_s: float = Field(ge=0)
    tope_s: float = Field(ge=0)


class ConfigBreaker(BaseModel):
    umbral_fallos: int = Field(ge=1)
    recuperacion_s: float = Field(ge=0)


class Caida(BaseModel):
    desde_llamada: int = 0
    cantidad: int = 0


class Simulador(BaseModel):
    semilla: int = 42
    latencia_ms: float = 0
    p_429: float = 0
    p_500: float = 0
    p_timeout: float = 0
    p_json_roto: float = 0
    p_contrato: float = 0
    p_falla_reparacion: float = 0
    caida: Caida = Caida()


class Config(BaseModel):
    proyecto: str
    version_prompt: str
    entrada: str
    columnas: Columnas
    catalogo: dict[str, list[str]]
    ejemplos_ids: list[int] = Field(min_length=1, max_length=5)
    proveedor: str = "simulado"
    modelos: dict[str, str]
    temperatura: float = 0.0
    tamano_lote: int = Field(default=20, ge=1)
    timeout_s: float = 60
    precios: dict[str, Precio]
    concurrencia: Concurrencia
    reintentos: Reintentos
    breaker: ConfigBreaker
    max_reparaciones: int = Field(default=2, ge=0)
    presupuesto_usd: float = Field(gt=0)
    umbral_confianza: float = Field(default=0.85, ge=0, le=1)
    almacen: str = "runs/lotes.db"
    salida: str = "runs"
    simulador: Simulador = Simulador()

    @model_validator(mode="after")
    def _coherente(self) -> "Config":
        if self.proveedor not in self.modelos:
            raise ValueError(f"el proveedor '{self.proveedor}' no tiene modelo en 'modelos'")
        if self.modelo not in self.precios:
            raise ValueError(f"falta el precio del modelo '{self.modelo}' en 'precios'")
        if self.concurrencia.inicial > self.concurrencia.maxima:
            raise ValueError("concurrencia.inicial no puede superar concurrencia.maxima")
        return self

    @property
    def modelo(self) -> str:
        return self.modelos[self.proveedor]

    @property
    def sub_area_a_rama(self) -> dict[str, str]:
        return {sub: rama for rama, subs in self.catalogo.items() for sub in subs}

    def costo(self, tokens_entrada: int, tokens_salida: int) -> float:
        p = self.precios[self.modelo]
        return tokens_entrada / 1e6 * p.entrada_1m + tokens_salida / 1e6 * p.salida_1m

    def con_proveedor(self, proveedor: str) -> "Config":
        """Copia validada con otro proveedor (para `--proveedor` en el CLI)."""
        return Config.model_validate({**self.model_dump(), "proveedor": proveedor})


def cargar_config(ruta: str | Path) -> Config:
    ruta = Path(ruta)
    if not ruta.exists():
        raise ErrorConfiguracion(f"no existe el archivo de configuración: {ruta}")
    try:
        return Config.model_validate(yaml.safe_load(ruta.read_text(encoding="utf-8")))
    except (ValidationError, yaml.YAMLError) as e:
        raise ErrorConfiguracion(f"configuración inválida en {ruta}:\n{e}") from e
