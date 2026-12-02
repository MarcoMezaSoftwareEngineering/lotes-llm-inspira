# ADR 004: validar antes de aplicar y no inventar valores

**Estado:** aceptada

## Contexto
La salida de un LLM no es fiable por sí sola. Aplicar clasificaciones sin contrastarlas con datos reales propaga errores silenciosos.

## Decisión
1. **Contrato de datos** (Pydantic) sobre cada registro devuelto: id del lote, rama y sub-área del catálogo y coherentes entre sí, confianza entre 0 y 1.
2. **Reparación acotada:** lo que no cumple el contrato se devuelve al modelo con el error, máximo 2 veces. Si sigue mal, queda `invalido` con rama y sub-área vacías.
3. **Comparación con el golden set:** solo pasan a `aplicados.csv` los registros válidos que coinciden con la etiqueta real o tienen `confianza >= umbral_confianza`. El resto va a `revision.xlsx` con una columna `decisión` (aceptar/corregir/descartar).

## Motivos
- Un valor inventado para "rellenar" es peor que un hueco visible.
- La revisión humana se concentra en los casos dudosos, con el motivo a la vista.
- Las métricas (válidos al primer intento, tras reparación, inválidos, accuracy) permiten comparar modelos y versiones de prompt con números.

## Consecuencias
- Un registro con confianza alta que discrepa de la etiqueta real se aplica igualmente (así se definió la regla). Si el golden set tiene ruido esto es deseable; si es de máxima confianza, conviene exigir coincidencia y subir el umbral.
- El umbral de confianza es declarado por el propio modelo y no está calibrado: hay que revisarlo con corridas reales.
