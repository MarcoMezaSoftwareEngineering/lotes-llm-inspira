"""Proveedores de LLM: tres APIs REST (httpx, sin SDKs) y un proveedor simulado sin red.

Todos exponen `async completar(mensajes, modelo, temperatura) -> RespuestaLLM`.
Los mensajes son [{role: system|user|assistant, content: str}]. Los fallos HTTP se
traducen a `ErrorProveedor` (reintentable o no según el código).
"""

import asyncio
import json
import os
import random
import unicodedata
from dataclasses import dataclass
from typing import Protocol

import httpx

from lotes.config import Config, Simulador
from lotes.errores import ErrorConfiguracion, ErrorProveedor, ErrorTimeout
from lotes.prompt import MARCADOR, MARCADOR_REPARACION


@dataclass
class RespuestaLLM:
    texto: str
    tokens_entrada: int
    tokens_salida: int


class Proveedor(Protocol):
    async def completar(
        self, mensajes: list[dict[str, str]], modelo: str, temperatura: float
    ) -> RespuestaLLM: ...

    async def cerrar(self) -> None: ...


# --------------------------------------------------------------------------- REST
def _retry_after(r: httpx.Response) -> float | None:
    valor = r.headers.get("retry-after")
    try:
        return float(valor) if valor is not None else None
    except ValueError:  # formato fecha HTTP: se ignora y manda el backoff
        return None


class ProveedorREST:
    """Base común: un cliente httpx, timeouts y traducción de errores HTTP."""

    nombre = ""
    variable_key = ""

    def __init__(
        self,
        api_key: str | None = None,
        timeout_s: float = 60,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.api_key = api_key or os.environ.get(self.variable_key, "")
        if not self.api_key:
            raise ErrorConfiguracion(
                f"falta la variable {self.variable_key} (cópiala en .env, ver .env.example)"
            )
        self._cliente = httpx.AsyncClient(timeout=timeout_s, transport=transport)

    async def cerrar(self) -> None:
        await self._cliente.aclose()

    async def _post(self, url: str, headers: dict, cuerpo: dict) -> dict:
        try:
            r = await self._cliente.post(url, headers=headers, json=cuerpo)
        except httpx.TimeoutException as e:
            raise ErrorTimeout(f"timeout llamando a {self.nombre}: {type(e).__name__}") from e
        except httpx.TransportError as e:
            raise ErrorProveedor(f"error de red con {self.nombre}: {e}", red=True) from e
        if r.status_code >= 400:
            raise ErrorProveedor(
                f"{self.nombre} respondió HTTP {r.status_code}: {r.text[:200]}",
                status=r.status_code,
                retry_after=_retry_after(r),
            )
        try:
            return r.json()
        except ValueError as e:
            raise ErrorProveedor(f"{self.nombre} devolvió un cuerpo no JSON", status=502) from e


def _extraer(datos: dict, ruta: list, nombre: str):
    """Navega `ruta` en la respuesta; si falta algo lanza un error claro (no reintentable)."""
    actual = datos
    try:
        for paso in ruta:
            actual = actual[paso]
    except (KeyError, IndexError, TypeError) as e:
        raise ErrorProveedor(f"respuesta inesperada de {nombre}: falta {ruta}", status=422) from e
    return actual


class OpenAI(ProveedorREST):
    nombre = "openai"
    variable_key = "OPENAI_API_KEY"
    url = "https://api.openai.com/v1/chat/completions"

    async def completar(self, mensajes, modelo, temperatura) -> RespuestaLLM:
        cuerpo = {
            "model": modelo,
            "messages": mensajes,
            "temperature": temperatura,
            "response_format": {"type": "json_object"},
        }
        d = await self._post(self.url, {"Authorization": f"Bearer {self.api_key}"}, cuerpo)
        return RespuestaLLM(
            texto=_extraer(d, ["choices", 0, "message", "content"], self.nombre),
            tokens_entrada=_extraer(d, ["usage", "prompt_tokens"], self.nombre),
            tokens_salida=_extraer(d, ["usage", "completion_tokens"], self.nombre),
        )


class Gemini(ProveedorREST):
    nombre = "gemini"
    variable_key = "GEMINI_API_KEY"
    url = "https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"

    async def completar(self, mensajes, modelo, temperatura) -> RespuestaLLM:
        sistema = "\n".join(m["content"] for m in mensajes if m["role"] == "system")
        cuerpo = {
            "systemInstruction": {"parts": [{"text": sistema}]},
            "contents": [
                {"role": "model" if m["role"] == "assistant" else "user",
                 "parts": [{"text": m["content"]}]}
                for m in mensajes
                if m["role"] != "system"
            ],
            "generationConfig": {
                "temperature": temperatura,
                "responseMimeType": "application/json",
            },
        }
        d = await self._post(
            self.url.format(modelo=modelo), {"x-goog-api-key": self.api_key}, cuerpo
        )
        return RespuestaLLM(
            texto=_extraer(d, ["candidates", 0, "content", "parts", 0, "text"], self.nombre),
            tokens_entrada=_extraer(d, ["usageMetadata", "promptTokenCount"], self.nombre),
            tokens_salida=d.get("usageMetadata", {}).get("candidatesTokenCount", 0),
        )


class Claude(ProveedorREST):
    nombre = "claude"
    variable_key = "ANTHROPIC_API_KEY"
    url = "https://api.anthropic.com/v1/messages"

    async def completar(self, mensajes, modelo, temperatura) -> RespuestaLLM:
        # Con la versión 2026-10-21 de la API, enviar temperature devuelve 400: la
        # temperatura de la config no se usa aquí. El razonamiento se regula con
        # `effort`; para clasificar basta "low" (menos tokens y menos costo).
        cuerpo = {
            "model": modelo,
            "max_tokens": 8000,
            "output_config": {"effort": "low"},
            "system": "\n".join(m["content"] for m in mensajes if m["role"] == "system"),
            "messages": [m for m in mensajes if m["role"] != "system"],
        }
        cabeceras = {"x-api-key": self.api_key, "anthropic-version": "2026-10-21"}
        d = await self._post(self.url, cabeceras, cuerpo)
        motivo = d.get("stop_reason")
        if motivo in ("refusal", "max_tokens"):
            raise ErrorProveedor(f"{self.nombre} terminó con stop_reason={motivo}", status=422)
        # La respuesta puede traer bloques de razonamiento antes del texto.
        textos = [b.get("text", "") for b in d.get("content", []) if b.get("type") == "text"]
        if not textos:
            raise ErrorProveedor(
                f"respuesta inesperada de {self.nombre}: sin bloque de texto", status=422
            )
        return RespuestaLLM(
            texto="".join(textos),
            tokens_entrada=_extraer(d, ["usage", "input_tokens"], self.nombre),
            tokens_salida=_extraer(d, ["usage", "output_tokens"], self.nombre),
        )


# --------------------------------------------------------------------------- simulado
# Palabras clave (sin tildes) por sub-área. Es un clasificador tosco a propósito:
# su precisión no es la de un LLM, solo sirve para ejercitar el pipeline sin red.
REGLAS: dict[str, list[str]] = {
    "BELLAS_ARTES_DISENO": ["artes visuales", "arte contemporaneo", "diseno", "creacion artistica",
                            "bellas artes", "ilustracion", "fotografia", "moda"],
    "ESTUDIOS_HUMANISTICOS": ["humanidades", "humanistic", "religio", "pensamiento",
                              "estudios culturales"],
    "FILOSOFIA_ETICA": ["filosofia", "etica", "logica"],
    "HISTORIA_ARQUEOLOGIA": ["historia", "arqueologia", "prehistoria"],
    "LINGUISTICA_TRADUCCION": ["linguistica", "traduccion", "lengua", "ingles", "frances",
                               "aleman", "idiomas", "lenguaje", "interpretacion"],
    "LITERATURA_ESTUDIOS_LITERARIOS": ["literatura", "literari", "estudios hispanicos"],
    "MUSICA_ARTES_ESCENICAS": ["musica", "musical", "artes escenicas", "teatro", "danza",
                               "flamenco", "cinematografia"],
    "PATRIMONIO_GESTION_CULTURAL": ["gestion cultural", "patrimonio", "museo", "cultura"],
    "AGROALIMENTACION": ["agroalimentari", "alimentari", "alimentos", "horticultura", "enologia",
                         "viticultura", "seguridad alimentaria"],
    "BIOLOGIA_CIENCIAS_VIDA": ["biologia", "biomedicina", "biotecnologia", "genetica",
                               "biociencias", "microbiologia", "neurociencia", "biomolecular"],
    "CIENCIA_MATERIALES": ["materiales", "nanociencia", "nanotecnologia"],
    "ESTADISTICA_CIENCIA_DATOS": ["estadistica", "ciencia de datos", "data science", "big data",
                                  "analisis de datos"],
    "FISICA": ["fisica", "astrofisica", "optica", "fotonica"],
    "MATEMATICAS": ["matematica"],
    "MEDIO_AMBIENTE_SOSTENIBILIDAD": ["medio ambiente", "ambiental", "sostenib", "ecologia",
                                      "cambio climatico", "residuos"],
    "QUIMICA": ["quimica", "quimico"],
    "ENFERMERIA_CUIDADOS": ["enfermeria", "enfermera", "cuidados", "atencion temprana",
                            "geriatria"],
    "FARMACIA_FARMACOLOGIA": ["farmac", "medicamentos"],
    "FISIOTERAPIA_REHABILITACION": ["fisioterapia", "rehabilitacion", "terapia ocupacional",
                                    "podologia"],
    "MEDICINA_CLINICA": ["medicina", "clinic", "oncologia", "cirugia", "neurologia", "sanitari",
                         "salud"],
    "NUTRICION_DIETETICA": ["nutricion", "dietetica"],
    "PSICOLOGIA_CLINICA": ["psicologia clinica", "psicopatologia", "psicoterapia"],
    "SALUD_PUBLICA_EPIDEMIOLOGIA": ["salud publica", "epidemiologia", "salud global",
                                    "sexologia"],
    "ADE_GESTION_EMPRESARIAL": ["empresa", "direccion", "administracion", "negocios",
                                "emprendimiento", "innovacion", "logistica"],
    "CIENCIAS_DEPORTE_EF": ["deporte", "deportiv", "actividad fisica", "educacion fisica",
                            "ejercicio"],
    "COMUNICACION_PERIODISMO": ["comunicacion", "periodismo", "audiovisual"],
    "DERECHO_CIENCIAS_JURIDICAS": ["derecho", "abogacia", "juridic", "procura", "penal"],
    "ECONOMIA_FINANZAS": ["economia", "finanzas", "contabilidad", "auditoria", "financier",
                          "fiscal", "tributa", "actuarial"],
    "EDUCACION_PEDAGOGIA": ["educacion", "educativ", "didactic", "docencia", "profesorado",
                            "pedagog", "ensenanza", "escolar", "secundaria", "aprendizaje"],
    "MARKETING_PUBLICIDAD": ["marketing", "publicidad", "comercial", "consumidor"],
    "PSICOLOGIA": ["psicologia", "comportamiento", "psicologico"],
    "RELACIONES_INTERNACIONALES": ["internacional", "cooperacion", "desarrollo", "migracion",
                                   "union europea", "geopolitica", "diplomacia"],
    "RRHH_ORGANIZACION": ["recursos humanos", "organizacion", "talento", "empleo",
                          "relaciones laborales"],
    "SOCIOLOGIA_CIENCIAS_POLITICAS": ["sociologia", "politica", "sociales", "gobierno",
                                      "igualdad", "violencia", "genero"],
    "TRABAJO_SOCIAL": ["trabajo social", "intervencion social"],
    "TURISMO_HOSTELERIA": ["turismo", "turistic", "hosteleria", "hoteler", "gastronomia"],
    "CIBERSEGURIDAD_IA": ["ciberseguridad", "inteligencia artificial", "seguridad informatica",
                          "machine learning"],
    "ING_AGROFORESTAL": ["agronomi", "forestal", "montes", "agricola", "agricultura"],
    "ING_BIOMEDICA_BIOTECNOLOGIA": ["ingenieria biomedica", "bioinformatica", "bioingenieria"],
    "ING_CIVIL_ARQUITECTURA": ["ingenieria civil", "caminos", "arquitectura", "edificacion",
                               "construccion", "urbanismo", "estructuras", "hidraulica",
                               "geomatica"],
    "ING_ELECTRICA_ELECTRONICA": ["electrica", "electronica", "electrico", "automatica",
                                  "robotica", "potencia"],
    "ING_ENERGETICA_RENOVABLES": ["energia", "energetica", "renovables", "solar", "eolica",
                                  "hidrogeno"],
    "ING_INDUSTRIAL_MECANICA": ["ingenieria industrial", "mecanica", "prevencion de riesgos",
                                "aeronautica", "automocion", "fabricacion", "produccion",
                                "mantenimiento", "naval"],
    "ING_INFORMATICA_SOFTWARE": ["informatica", "software", "computacion", "programacion",
                                 "transformacion digital", "tecnologias de la informacion",
                                 "videojuegos"],
    "ING_QUIMICA_MATERIALES": ["ingenieria quimica", "petroquimica", "polimeros"],
    "TELECOMUNICACIONES_REDES": ["telecomunicacion", "redes", "internet de las cosas"],
}
SUB_AREA_POR_DEFECTO = "ING_INDUSTRIAL_MECANICA"  # la más frecuente; se usa con confianza baja


def _normalizar(texto: str) -> str:
    sin_tildes = unicodedata.normalize("NFKD", texto.lower()).encode("ascii", "ignore")
    return sin_tildes.decode()


def clasificar_por_reglas(nombre: str, catalogo: dict[str, list[str]]) -> tuple[str, str, float]:
    """Devuelve (rama, sub_area, confianza) según palabras clave."""
    sub_a_rama = {s: r for r, subs in catalogo.items() for s in subs}
    texto = _normalizar(nombre)
    puntos = {
        sub: sum(len(k) for k in claves if k in texto)
        for sub, claves in REGLAS.items()
        if sub in sub_a_rama
    }
    puntos = {s: p for s, p in puntos.items() if p > 0}
    if not puntos:
        return sub_a_rama[SUB_AREA_POR_DEFECTO], SUB_AREA_POR_DEFECTO, 0.2
    orden = sorted(puntos, key=lambda s: -puntos[s])
    mejor = orden[0]
    if len(orden) == 1:
        confianza = 0.92
    elif puntos[mejor] > puntos[orden[1]]:
        confianza = 0.72
    else:
        confianza = 0.5
    return sub_a_rama[mejor], mejor, confianza


class Simulado:
    """Proveedor determinista y sin red. Con una semilla inyecta fallas reproducibles.

    Fallas: 429 (con Retry-After), 500, timeout, JSON roto, etiquetas fuera de contrato
    y una "caída" (N llamadas seguidas con 503) para ver abrirse el circuit breaker.
    Las fallas de una llamada dependen de (semilla, lote, intento), no del orden de llegada.
    """

    def __init__(self, catalogo: dict[str, list[str]], sim: Simulador):
        self.catalogo = catalogo
        self.sim = sim
        self._llamadas = 0
        self._repeticiones: dict[tuple, int] = {}

    async def cerrar(self) -> None:
        return None

    async def completar(self, mensajes, modelo, temperatura) -> RespuestaLLM:
        self._llamadas += 1
        sim = self.sim
        registros = json.loads(mensajes[3]["content"].split(MARCADOR + "\n", 1)[1])
        nombres = {r["id"]: r["nombre"] for r in registros}
        ultimo = mensajes[-1]["content"]
        reparando = MARCADOR_REPARACION in ultimo
        ids = json.loads(ultimo.split(MARCADOR_REPARACION)[1]) if reparando else list(nombres)

        clave = (tuple(ids), len(mensajes))
        n = self._repeticiones[clave] = self._repeticiones.get(clave, 0) + 1
        rng = random.Random(f"{sim.semilla}:{clave}:{n}")

        await asyncio.sleep(sim.latencia_ms / 1000)
        c = sim.caida
        if c.desde_llamada <= self._llamadas < c.desde_llamada + c.cantidad:
            raise ErrorProveedor("503 simulado: servicio caído", status=503)
        u = rng.random()
        if u < sim.p_429:
            raise ErrorProveedor("429 simulado", status=429, retry_after=0.2)
        if u < sim.p_429 + sim.p_500:
            raise ErrorProveedor("500 simulado", status=500)
        if u < sim.p_429 + sim.p_500 + sim.p_timeout:
            raise ErrorTimeout("timeout simulado")

        p_malo = sim.p_falla_reparacion if reparando else sim.p_contrato
        items = []
        for i in ids:
            rama, sub, conf = clasificar_por_reglas(nombres[i], self.catalogo)
            if rng.random() < p_malo:
                if rng.random() < 0.5:
                    sub = "OTRA_AREA"  # fuera de catálogo
                else:  # sub-área de otra rama: incoherente
                    otras = [s for r, ss in self.catalogo.items() if r != rama for s in ss]
                    sub = rng.choice(otras)
            items.append({"id": i, "rama": rama, "sub_area": sub, "confianza": conf})
        texto = json.dumps({"resultados": items}, ensure_ascii=False)
        if not reparando and rng.random() < sim.p_json_roto:
            texto = texto[: int(len(texto) * 0.6)]  # JSON truncado

        entrada = sum(len(m["content"]) for m in mensajes) // 4
        return RespuestaLLM(texto, entrada, len(texto) // 4)


# --------------------------------------------------------------------------- fábrica
def crear_proveedor(cfg: Config) -> Proveedor:
    if cfg.proveedor == "simulado":
        return Simulado(cfg.catalogo, cfg.simulador)
    clases = {"openai": OpenAI, "gemini": Gemini, "claude": Claude}
    if cfg.proveedor not in clases:
        raise ErrorConfiguracion(f"proveedor desconocido: {cfg.proveedor}")
    return clases[cfg.proveedor](timeout_s=cfg.timeout_s)

