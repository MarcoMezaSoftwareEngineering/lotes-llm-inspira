# ADR 002: SQLite como almacén de resultados e idempotencia

**Estado:** aceptada

## Contexto
Una corrida de miles de registros puede interrumpirse (caída, presupuesto, Ctrl+C). Relanzarla no debe reprocesar los registros ya guardados. La garantía es por lote: si el proceso cae en medio de un lote, ese lote se vuelve a pedir (y a pagar) al relanzar.

## Decisión
Un archivo SQLite (`runs/lotes.db`) con tres tablas: `corridas`, `resultados` y `llamadas`. La clave primaria de `resultados` es `(id_registro, version_prompt, modelo)` y se inserta con `ON CONFLICT DO NOTHING`. Al arrancar, solo se envían los ids que no estén ya en esa tabla. Los resultados de cada lote se guardan en una transacción apenas termina.

## Motivos
- Viene con Python, es transaccional y se puede consultar con SQL para auditar costos (`llamadas`).
- Cambiar la versión del prompt o el modelo cambia la clave, así que nunca se reutiliza un resultado producido con otra configuración.
- Un registro `invalido` también se guarda: es un resultado final y no se vuelve a pagar. Un lote cuya llamada falla tras los reintentos no se guarda, y se retoma al relanzar.

## Consecuencias
- Pensado para un único proceso; varias corridas simultáneas sobre el mismo archivo requerirían otro motor.
- Los accesos a SQLite son síncronos dentro del bucle asyncio; son operaciones de milisegundos frente a llamadas de segundos.
