"""Los adaptadores REST se prueban con httpx.MockTransport: sin red ni claves reales."""

import json

import httpx
import pytest

from lotes.errores import ErrorConfiguracion, ErrorProveedor
from lotes.proveedores import Claude, Gemini, OpenAI, clasificar_por_reglas
from tests.conftest import crear_config

MENSAJES = [
    {"role": "system", "content": "sistema"},
    {"role": "user", "content": "hola"},
    {"role": "assistant", "content": "ok"},
    {"role": "user", "content": "otra"},
]


def con_respuesta(clase, respuesta: httpx.Response, capturas: list | None = None):
    def manejador(req: httpx.Request) -> httpx.Response:
        if capturas is not None:
            capturas.append(req)
        return respuesta

    return clase(api_key="clave-falsa", transport=httpx.MockTransport(manejador))


async def test_openai_lee_texto_y_tokens():
    caps: list = []
    r = httpx.Response(200, json={
        "choices": [{"message": {"content": '{"resultados": []}'}}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 30},
    })
    resp = await con_respuesta(OpenAI, r, caps).completar(MENSAJES, "gpt-x", 0.0)
    assert (resp.tokens_entrada, resp.tokens_salida) == (120, 30)
    cuerpo = json.loads(caps[0].content)
    assert cuerpo["response_format"] == {"type": "json_object"}
    assert caps[0].headers["authorization"] == "Bearer clave-falsa"


async def test_gemini_separa_system_y_traduce_roles():
    caps: list = []
    r = httpx.Response(200, json={
        "candidates": [{"content": {"parts": [{"text": "{}"}]}}],
        "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 7},
    })
    resp = await con_respuesta(Gemini, r, caps).completar(MENSAJES, "gemini-x", 0.0)
    assert (resp.tokens_entrada, resp.tokens_salida) == (50, 7)
    cuerpo = json.loads(caps[0].content)
    assert [c["role"] for c in cuerpo["contents"]] == ["user", "model", "user"]
    assert cuerpo["systemInstruction"]["parts"][0]["text"] == "sistema"
    assert "generateContent" in str(caps[0].url)


async def test_claude_usa_system_aparte_y_lee_usage():
    caps: list = []
    r = httpx.Response(200, json={
        "content": [{"type": "text", "text": "{}"}],
        "usage": {"input_tokens": 80, "output_tokens": 9},
    })
    resp = await con_respuesta(Claude, r, caps).completar(MENSAJES, "claude-x", 0.0)
    assert (resp.tokens_entrada, resp.tokens_salida) == (80, 9)
    cuerpo = json.loads(caps[0].content)
    assert cuerpo["system"] == "sistema" and len(cuerpo["messages"]) == 3
    assert caps[0].headers["x-api-key"] == "clave-falsa"
    assert caps[0].headers["anthropic-version"] == "2026-10-21"
    assert "temperature" not in cuerpo  # la API 2026-10-21 la rechaza con 400
    assert cuerpo["output_config"] == {"effort": "low"}


async def test_claude_ignora_bloques_de_razonamiento():
    r = httpx.Response(200, json={
        "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": '{"a": 1}'}],
        "usage": {"input_tokens": 10, "output_tokens": 5},
    })
    resp = await con_respuesta(Claude, r).completar(MENSAJES, "claude-x", 0.0)
    assert resp.texto == '{"a": 1}'


@pytest.mark.parametrize("motivo", ["refusal", "max_tokens"])
async def test_claude_rechazo_o_corte_no_es_reintentable(motivo):
    r = httpx.Response(200, json={"content": [], "stop_reason": motivo,
                                  "usage": {"input_tokens": 1, "output_tokens": 1}})
    with pytest.raises(ErrorProveedor) as e:
        await con_respuesta(Claude, r).completar(MENSAJES, "claude-x", 0.0)
    assert not e.value.reintentable


async def test_429_lleva_retry_after_y_es_reintentable():
    r = httpx.Response(429, headers={"retry-after": "3"}, text="demasiadas")
    with pytest.raises(ErrorProveedor) as e:
        await con_respuesta(OpenAI, r).completar(MENSAJES, "m", 0.0)
    assert e.value.status == 429 and e.value.retry_after == 3.0 and e.value.reintentable


async def test_401_no_es_reintentable_y_500_si():
    for status, esperado in [(401, False), (500, True)]:
        with pytest.raises(ErrorProveedor) as e:
            await con_respuesta(Claude, httpx.Response(status)).completar(MENSAJES, "m", 0.0)
        assert e.value.reintentable is esperado


async def test_timeout_se_traduce_a_error_reintentable():
    def manejador(req):
        raise httpx.ReadTimeout("lento")

    p = OpenAI(api_key="k", transport=httpx.MockTransport(manejador))
    with pytest.raises(ErrorProveedor) as e:
        await p.completar(MENSAJES, "m", 0.0)
    assert e.value.reintentable


def test_sin_api_key_falla_con_mensaje_claro(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ErrorConfiguracion, match="OPENAI_API_KEY"):
        OpenAI()


def test_clasificador_por_reglas():
    cat = crear_config().catalogo
    assert clasificar_por_reglas("Máster en Derecho Digital", cat)[:2] == (
        "CIENCIAS_SOCIALES_JURIDICAS", "DERECHO_CIENCIAS_JURIDICAS")
    rama, sub, conf = clasificar_por_reglas("Máster en algo rarísimo", cat)
    assert conf < 0.5  # sin coincidencias: confianza baja
