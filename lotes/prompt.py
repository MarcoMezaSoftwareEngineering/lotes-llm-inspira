"""Construcción del prompt: instrucciones + few-shot + registros del lote."""

import json

from lotes.config import Config

MARCADOR = "REGISTROS:"
MARCADOR_REPARACION = "IDS_A_CORREGIR:"

INSTRUCCIONES = """Eres un clasificador de másteres universitarios españoles.
Para cada registro asigna UNA rama y UNA sub-área del catálogo y una confianza entre 0 y 1.

Reglas estrictas:
- Usa SOLO valores del catálogo, escritos exactamente igual.
- La sub-área debe pertenecer a la rama elegida.
- Devuelve un registro por cada id recibido, sin añadir ni omitir ids.
- Responde SOLO con JSON, sin texto adicional, con esta forma:
  {{"resultados": [{{"id": 1, "rama": "...", "sub_area": "...", "confianza": 0.9}}]}}

Catálogo (rama -> sub-áreas permitidas):
{catalogo}
"""


def _catalogo_texto(catalogo: dict[str, list[str]]) -> str:
    return "\n".join(f"- {rama}: {', '.join(subs)}" for rama, subs in catalogo.items())


def construir_mensajes(
    cfg: Config, registros: list[dict], ejemplos: list[dict]
) -> list[dict[str, str]]:
    """Mensajes [{role, content}] para un lote.

    `registros` = [{id, nombre}, ...]; `ejemplos` = [{id, nombre, rama, sub_area}, ...].
    """
    sistema = INSTRUCCIONES.format(catalogo=_catalogo_texto(cfg.catalogo))
    entrada_ej = [{"id": e["id"], "nombre": e["nombre"]} for e in ejemplos]
    salida_ej = {
        "resultados": [
            {"id": e["id"], "rama": e["rama"], "sub_area": e["sub_area"], "confianza": 0.95}
            for e in ejemplos
        ]
    }
    return [
        {"role": "system", "content": sistema},
        {"role": "user", "content": f"{MARCADOR}\n{json.dumps(entrada_ej, ensure_ascii=False)}"},
        {"role": "assistant", "content": json.dumps(salida_ej, ensure_ascii=False)},
        {"role": "user", "content": f"{MARCADOR}\n{json.dumps(registros, ensure_ascii=False)}"},
    ]


def mensaje_reparacion(errores: dict[int, str], avisos: list[str]) -> str:
    lineas = [f"- id {i}: {e}" for i, e in sorted(errores.items())]
    lineas += [f"- {a}" for a in avisos if a not in errores.values()]
    ids = sorted(errores)
    return (
        "Tu respuesta anterior no cumple el contrato:\n"
        + "\n".join(lineas)
        + '\nDevuelve de nuevo SOLO el JSON {"resultados": [...]} con los ids pendientes, '
        "corrigiendo estos errores y usando solo valores del catálogo.\n"
        f"{MARCADOR_REPARACION} {json.dumps(ids)}"
    )
