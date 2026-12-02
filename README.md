# lotes: clasificación por lotes con LLM, validada contra datos reales

Pipeline pequeño y completo para **operar procesos por lotes con un LLM controlando costo, calidad y estabilidad**. Clasifica 916 másteres oficiales de universidades españolas (por su nombre) en **rama** y **sub-área**, y compara cada respuesta con la etiqueta real antes de darla por buena.

No es un notebook: es un CLI con configuración por proyecto, contratos de datos, reintentos, idempotencia, presupuesto y reportes en Markdown/Excel. Funciona sin red ni claves con un proveedor simulado, y con OpenAI, Gemini o Claude por REST.

## Qué problema resuelve

Pedirle a un LLM que procese miles de registros falla de formas muy concretas: respuestas que no cumplen el formato, límites de tasa (429), caídas del servicio, costos que se disparan y resultados que nadie contrastó con la realidad. Cada módulo de este repo cubre uno de esos riesgos:

```mermaid
flowchart LR
    A[CSV/Excel<br>+ config YAML] --> B[Validar datos<br>y catálogo]
    B --> C[Lotes de 20<br>solo pendientes en SQLite]
    C --> D[Llamada REST<br>backoff + breaker + AIMD]
    D --> E{Contrato<br>Pydantic}
    E -- válido --> G[(SQLite<br>resultados + llamadas)]
    E -- inválido --> F[Reparación<br>máx. 2 intentos]
    F -- válido --> G
    F -- sigue mal --> H[invalido<br>sin inventar valor]
    H --> G
    G --> I[Validar antes de aplicar]
    I -- coincide con real o confianza alta --> J[aplicados.csv]
    I -- el resto --> K[revision.xlsx<br>decisión: aceptar/corregir/descartar]
    G --> L[reporte.md + reporte.xlsx]
```

## Correrlo en 5 minutos

Requiere Python 3.11 o superior. Desde la raíz del repo:

```bash
python -m venv .venv
.venv\Scripts\activate            # en Linux/macOS: source .venv/bin/activate
pip install -e .[dev]
cp .env.example .env              # no hace falta tocarlo con el proveedor simulado

python -m lotes run --config config/masters.yaml      # proveedor simulado por defecto
python -m lotes estado                                # corridas guardadas
python -m lotes reporte --corrida masters-reglas-v1-p1
python -m lotes run --limite 50                       # solo los primeros 50 registros
```

Salidas en `runs/<id-corrida>/`: `reporte.md`, `reporte.xlsx` (hojas Resumen, Resultados, Para revisar y Errores), `aplicados.csv` y `revision.xlsx`. Los logs estructurados (JSON, una línea por evento, con el id de la corrida) salen por stderr.

Si relanzas la misma corrida, no hace ninguna llamada nueva:

```
Estado: completa | pendientes al inicio: 0 | llamadas nuevas: 0 | costo nuevo: 0.0000 USD
Nada que hacer: todos los registros ya estaban procesados (idempotencia).
```

Pruebas y lint (sin red ni claves): `ruff check .` y `pytest`.

### Con un proveedor real

1. Copia `.env.example` a `.env` y rellena solo la clave que uses (`OPENAI_API_KEY`, `GEMINI_API_KEY` o `ANTHROPIC_API_KEY`). `.env` está en `.gitignore`.
2. Revisa en `config/masters.yaml` el modelo y los precios por 1M de tokens (cambian con frecuencia) y el `presupuesto_usd`.
3. Prueba primero con pocos registros: `python -m lotes run --proveedor openai --limite 40`.

El costo se calcula con los tokens que devuelve cada API, no con estimaciones.

## Qué hace cada mecanismo

| Mecanismo | Qué hace | Dónde |
|---|---|---|
| **Configuración por proyecto** | Un YAML define archivo y columnas, catálogo permitido, modelo, temperatura, tamaño de lote, concurrencia, precios, reintentos, presupuesto y versión del prompt. | `config/masters.yaml`, `lotes/config.py` |
| **Preparar y validar datos** | Comprueba columnas, quita filas vacías o con id repetido y exige que las etiquetas reales pertenezcan al catálogo. Acepta CSV y Excel. | `lotes/datos.py` |
| **Contrato de datos** | La salida del modelo es `{"resultados": [{id, rama, sub_area, confianza}]}`. Pydantic exige que el id esté en el lote, que rama y sub-área existan en el catálogo, que sean coherentes entre sí y que la confianza esté entre 0 y 1. | `lotes/contrato.py` |
| **Reparación acotada** | Lo que no valida se devuelve al modelo con el error concreto, hasta 2 veces. Si sigue mal, el registro queda `invalido`: nunca se inventa un valor. | `lotes/pipeline.py` |
| **Backoff exponencial + jitter** | Solo reintenta 429, 5xx y timeouts; respeta `Retry-After`. Un 400/401/403 falla de inmediato. | `lotes/estabilidad.py` |
| **Circuit breaker** | Cerrado, abierto o medio abierto. Tras N fallos seguidos (5xx/timeout) deja de llamar al proveedor y, pasado un tiempo, prueba con una sola llamada. | `lotes/estabilidad.py` |
| **Concurrencia AIMD** | Sube 1 la concurrencia tras 5 éxitos seguidos y la divide a la mitad ante un 429 (como TCP). | `lotes/estabilidad.py` |
| **Idempotencia (SQLite)** | Cada resultado se guarda con la clave `(id_registro, version_prompt, modelo)`. Relanzar retoma lo pendiente sin reprocesar lo ya guardado (garantía por lote: un lote interrumpido a la mitad se repite). Cada llamada registra tokens, costo, latencia, intentos y error. | `lotes/almacen.py` |
| **Presupuesto** | Si el costo acumulado de la corrida llega a `presupuesto_usd`, no se lanzan más llamadas, se guarda lo hecho y se reporta `presupuesto_agotado`. Subes el límite y relanzas para continuar. | `lotes/pipeline.py` |
| **Validar antes de aplicar** | Pasan a `aplicados.csv` solo los registros válidos que coinciden con la etiqueta real o tienen confianza >= umbral. El resto va a `revision.xlsx` con una columna `decisión` (lista desplegable aceptar/corregir/descartar). | `lotes/reporte.py` |
| **Secretos** | Las claves se leen de variables de entorno (`.env` con python-dotenv); `.env` no se versiona y nunca aparece en logs ni errores. | `lotes/cli.py`, `.gitignore` |

El proveedor simulado (`lotes/proveedores.py`) clasifica con palabras clave y, con una semilla, inyecta fallas reproducibles: 429 con `Retry-After`, 500, timeout, JSON roto, etiquetas fuera de contrato y una caída de 6 llamadas seguidas (503) que abre el breaker. Por eso la demo y los tests ejercitan todos los mecanismos sin gastar nada.

## Resultados

### Corrida simulada (916 registros, proveedor `simulado`, semilla 42)

Clasificador de palabras clave con fallas inyectadas. **No es un LLM**: su precisión solo demuestra que el pipeline mide y filtra bien, no la calidad de un modelo.

| Métrica | Valor |
|---|---|
| Registros evaluados | 916 |
| Válidos al primer intento | 823 (89.8 %) |
| Válidos tras reparación | 87 (9.5 %) |
| Inválidos (no se inventa valor) | 6 (0.7 %) |
| Accuracy de rama (sobre válidos) | 73.8 % |
| Accuracy de sub-área (sobre válidos) | 58.1 % |
| Aplicados / enviados a revisión | 649 / 267 |
| Llamadas (de reparación) | 70 (24) |
| Reintentos por errores transitorios | 12 |
| Aperturas del circuit breaker | 3 |
| Tokens entrada / salida | 95.851 / 25.628 |
| Costo (con precios de ejemplo) | 0.0298 USD (0.0325 USD por 1.000 registros) |

Las cifras varían ligeramente entre ejecuciones (el orden de las llamadas concurrentes y el jitter alteran qué lotes caen en la "caída" simulada), pero el resultado de clasificación por registro es determinista.

### Corrida con proveedor real

Corrida `masters-claude-haiku-5-5-p1`, 2 de diciembre de 2026: API de Claude (`claude-haiku-5-5`, `effort: low`), prompt `p1`, precios 0,10 / 0,50 USD por millón de tokens de entrada / salida. Primero se lanzaron 40 registros de prueba y luego el resto: la corrida completa reutilizó esos 40 desde SQLite sin volver a llamar al modelo.

| Métrica | Valor |
|---|---|
| Registros evaluados | 916 |
| Válidos al primer intento | 913 (99,7 %) |
| Válidos tras reparación | 3 (0,3 %) |
| Inválidos (no se inventa valor) | 0 |
| Accuracy de rama (sobre válidos) | 86,4 % |
| Accuracy de sub-área (sobre válidos) | 68,1 % |
| Aplicados / enviados a revisión | 761 / 155 |
| Llamadas (de reparación) | 48 (2) |
| Reintentos por errores transitorios | 6 |
| Aperturas del circuit breaker | 1 |
| Tokens entrada / salida | 121.898 / 90.573 |
| Costo | 0,0575 USD (0,0627 USD por 1.000 registros) |
| Latencia media por llamada (lote de 20) | 15,5 s |

Lectura: el contrato JSON casi nunca falla con un modelo real (99,7 % al primer intento). Sobre los válidos, la rama se acierta en 86 % de los casos, pero la sub-área solo en 68 %, en parte por el ruido del *golden set* (ver limitaciones). Por eso 155 registros (17 %) no se aplican y van a `revision.xlsx`. Hubo 6 reintentos y 1 apertura del breaker durante la corrida, y terminó sin llamadas fallidas. Con Claude no se envía `temperature` (la versión 2026-10-21 de la API la rechaza), así que el `temperatura: 0.0` del YAML no aplica a esta corrida.

## Limitaciones conocidas

- La etiqueta real es un *golden set* útil pero con ruido (p. ej. algunos másteres de psicología aparecen como medicina clínica), así que "no coincide" no siempre significa "el modelo se equivocó": por eso esos casos van a revisión humana y no se descartan.
- Los 5 ejemplos del *few-shot* salen del mismo conjunto que se evalúa (5 de 916). Es un MVP; en un proyecto real se excluirían de la métrica.
- El presupuesto se comprueba antes de cada llamada: las que ya estaban en vuelo pueden superarlo ligeramente.
- Si Claude corta una respuesta (`stop_reason` `max_tokens` o `refusal`), el lote se marca como fallido sin registrar los tokens de esa llamada, así que el costo reportado queda por debajo del real; al relanzar, ese lote se repite. En la corrida real no ocurrió.
- SQLite se usa desde un único proceso asyncio; no está pensado para varias corridas simultáneas sobre el mismo archivo.

## Estructura

```
config/masters.yaml      configuración del proyecto (catálogo, modelo, precios, presupuesto...)
data/masters.csv         916 másteres con su etiqueta real (id, universidad, nombre, rama, sub-área)
lotes/                   código del pipeline (ver tabla de mecanismos)
tests/                   pytest sin red ni claves
docs/decisiones/         ADR: por qué REST, SQLite, AIMD + breaker y validar antes de aplicar
scripts/preparar_datos.py  genera data/masters.csv desde el CSV original
```

## Créditos y licencia

Los nombres de másteres y su catálogo de ramas y sub-áreas provienen de **Inspira Legal**, proyecto del autor. Son denominaciones públicas de programas universitarios oficiales.

Licencia MIT. Autor: Marco Meza Ramón.
