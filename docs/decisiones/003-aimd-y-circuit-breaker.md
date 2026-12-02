# ADR 003: AIMD para la concurrencia y circuit breaker por proveedor

**Estado:** aceptada

## Contexto
Los proveedores responden con 429 cuando se les pide demasiado y con 5xx o timeouts cuando están caídos. Son dos problemas distintos y piden respuestas distintas.

## Decisión
- **429 (límite de tasa):** el control de concurrencia AIMD sube el límite en 1 tras 5 éxitos seguidos y lo divide a la mitad ante un 429. Además, el reintento espera al menos el `Retry-After`.
- **5xx y timeouts (servicio enfermo):** un circuit breaker cuenta fallos seguidos; al llegar al umbral abre y bloquea las llamadas durante `recuperacion_s`. Luego pasa a medio abierto y deja pasar una sola llamada de prueba: si sale bien, cierra; si falla, vuelve a abrir.
- Un 429 no cuenta como fallo del breaker (el servicio está sano, solo saturado) y los errores 4xx tampoco (son errores nuestros y reintentar no ayuda).
- Los llamadores esperan mientras el breaker está abierto y la espera no consume intentos de reintento.

## Motivos
- AIMD encuentra solo la concurrencia sostenible sin configurarla a mano, y es el mismo principio que usa TCP.
- El breaker evita martillar a un servicio caído y gastar intentos y tiempo inútilmente.

## Consecuencias
- Los umbrales (`umbral_fallos`, `recuperacion_s`, `exitos_por_subida`) son heurísticas razonables, no valores calibrados con tráfico real.
- El breaker es uno por proveedor dentro de la corrida; no se comparte entre procesos.
