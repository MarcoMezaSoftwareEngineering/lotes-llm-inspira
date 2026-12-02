import json

import pytest
from pydantic import ValidationError

from lotes.contrato import Clasificacion, validar_respuesta

CATALOGO = {"CIENCIAS": ["FISICA", "QUIMICA"], "CIENCIAS_SALUD": ["MEDICINA_CLINICA"]}
CTX = {"catalogo": CATALOGO, "ids_lote": {1, 2, 3}}


def item(**kw):
    return {"id": 1, "rama": "CIENCIAS", "sub_area": "FISICA", "confianza": 0.9, **kw}


def test_acepta_registro_valido():
    c = Clasificacion.model_validate(item(), context=CTX)
    assert (c.id, c.sub_area) == (1, "FISICA")


@pytest.mark.parametrize(
    "malo",
    [
        item(rama="MAGIA"),  # rama fuera del catálogo
        item(sub_area="ASTROLOGIA"),  # sub-área fuera del catálogo
        item(sub_area="MEDICINA_CLINICA"),  # sub-área incoherente con la rama
        item(id=99),  # id que no está en el lote
        item(confianza=1.5),  # confianza fuera de rango
        {"id": 1, "rama": "CIENCIAS"},  # faltan campos
    ],
)
def test_rechaza_registro_invalido(malo):
    with pytest.raises(ValidationError):
        Clasificacion.model_validate(malo, context=CTX)


def test_respuesta_parcial_conserva_los_validos_y_reporta_el_resto():
    texto = json.dumps({"resultados": [item(), item(id=2, sub_area="MEDICINA_CLINICA")]})
    v = validar_respuesta(texto, CATALOGO, {1, 2, 3}, {1, 2, 3})
    assert set(v.validos) == {1}
    assert set(v.errores) == {2, 3}
    assert "coherente" in v.errores[2]
    assert v.errores[3] == "falta en la respuesta"


def test_json_roto_deja_todo_pendiente():
    v = validar_respuesta('{"resultados": [{"id": 1,', CATALOGO, {1, 2}, {1, 2})
    assert not v.validos and set(v.errores) == {1, 2}


def test_tolera_cercas_markdown_y_lista_directa():
    texto = "```json\n" + json.dumps([item()]) + "\n```"
    v = validar_respuesta(texto, CATALOGO, {1}, {1})
    assert set(v.validos) == {1}
