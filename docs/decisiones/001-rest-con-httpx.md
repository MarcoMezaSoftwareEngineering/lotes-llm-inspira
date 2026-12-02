# ADR 001: llamar a los proveedores por REST con httpx, sin SDKs

**Estado:** aceptada

## Contexto
El pipeline debe funcionar con OpenAI, Gemini y Claude, controlar reintentos y timeouts con precisión y leer el uso de tokens para calcular el costo.

## Decisión
Cada proveedor es una clase de ~20 líneas sobre `httpx.AsyncClient` que arma el cuerpo JSON, lee el texto y los tokens de la respuesta y traduce los fallos HTTP a `ErrorProveedor` (con `status` y `Retry-After`).

## Motivos
- Los SDKs ya traen sus propios reintentos y timeouts; mezclarlos con los nuestros ocultaría cuántas llamadas se hacen y cuánto cuestan.
- Una sola excepción (`ErrorProveedor.reintentable`) decide el backoff, el breaker y el AIMD, igual para los tres.
- Menos dependencias y el contrato HTTP queda a la vista en el código.
- Se prueban sin red con `httpx.MockTransport` (ver `tests/test_proveedores.py`).

## Consecuencias
- Hay que mantener a mano los formatos de petición si un proveedor cambia su API.
- No se usan funciones avanzadas de los SDKs (streaming, *structured outputs* nativos); la validación estricta la hace el contrato Pydantic.
