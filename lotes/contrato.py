"""Contrato de datos de la salida del LLM (Pydantic) y validación de respuestas.

Reglas del contrato:
- `id` debe pertenecer al lote enviado.
- `rama` y `sub_area` deben estar en el catálogo y ser coherentes entre sí.
- `confianza` es un número entre 0 y 1.
Si algo falla, el registro se devuelve al modelo para repararlo; nunca se inventa un valor.
"""

import json
import re
from dataclasses import dataclass, field

from pydantic import BaseModel, Field, ValidationError, ValidationInfo, model_validator


class Clasificacion(BaseModel):
    id: int
    rama: str
    sub_area: str
    confianza: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def _contra_catalogo(self, info: ValidationInfo) -> "Clasificacion":
        ctx = info.context or {}
        if "ids_lote" in ctx and self.id not in ctx["ids_lote"]:
            raise ValueError(f"el id {self.id} no está en el lote")
        catalogo: dict[str, list[str]] = ctx.get("catalogo", {})
        if catalogo:
            if self.rama not in catalogo:
                raise ValueError(f"rama '{self.rama}' fuera del catálogo")
            if self.sub_area not in catalogo[self.rama]:
                raise ValueError(
                    f"sub_area '{self.sub_area}' no es válida ni coherente con la rama "
                    f"'{self.rama}'"
                )
        return self


@dataclass
class ResultadoValidacion:
    validos: dict[int, Clasificacion] = field(default_factory=dict)
    errores: dict[int, str] = field(default_factory=dict)  # por id pendiente
    avisos: list[str] = field(default_factory=list)  # problemas sin id asociado


def extraer_json(texto: str):
    """Parsea JSON tolerando cercas de markdown (```json ... ```)."""
    limpio = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", texto.strip())
    return json.loads(limpio)


def validar_respuesta(
    texto: str,
    catalogo: dict[str, list[str]],
    ids_lote: set[int],
    ids_pendientes: set[int],
) -> ResultadoValidacion:
    """Valida la respuesta del modelo frente al contrato, registro por registro."""
    res = ResultadoValidacion()
    try:
        datos = extraer_json(texto)
    except json.JSONDecodeError as e:
        msg = f"la respuesta no es JSON válido ({e.msg}, posición {e.pos})"
        res.errores = {i: msg for i in ids_pendientes}
        res.avisos.append(msg)
        return res
    if isinstance(datos, dict):
        datos = datos.get("resultados")
    if not isinstance(datos, list):
        msg = 'se esperaba {"resultados": [ ... ]}'
        res.errores = {i: msg for i in ids_pendientes}
        res.avisos.append(msg)
        return res

    contexto = {"catalogo": catalogo, "ids_lote": ids_lote}
    for pos, item in enumerate(datos):
        id_item = item.get("id") if isinstance(item, dict) else None
        try:
            c = Clasificacion.model_validate(item, context=contexto)
        except ValidationError as e:
            detalle = "; ".join(
                f"{'.'.join(map(str, x['loc'])) or 'registro'}: {x['msg']}" for x in e.errors()
            )
            if isinstance(id_item, int) and id_item in ids_pendientes:
                res.errores[id_item] = detalle
            else:
                res.avisos.append(f"elemento {pos}: {detalle}")
            continue
        if c.id in ids_pendientes and c.id not in res.validos:
            res.validos[c.id] = c
    for i in ids_pendientes - set(res.validos):
        res.errores.setdefault(i, "falta en la respuesta")
    for i in res.validos:
        res.errores.pop(i, None)
    return res
