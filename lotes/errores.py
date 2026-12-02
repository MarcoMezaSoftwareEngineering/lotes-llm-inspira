"""Excepciones del proyecto."""


class ErrorConfiguracion(Exception):
    """Configuración o datos de entrada inválidos (no tiene sentido reintentar)."""


class ErrorProveedor(Exception):
    """Fallo al llamar a un proveedor de LLM.

    Solo es reintentable si fue un 429, un 5xx o un timeout/fallo de red.
    """

    def __init__(
        self,
        mensaje: str,
        status: int | None = None,
        retry_after: float | None = None,
        red: bool = False,
    ):
        super().__init__(mensaje)
        self.status = status
        self.retry_after = retry_after
        self.red = red  # timeout o error de conexión
        self.intentos = 1  # lo rellena con_reintentos

    @property
    def reintentable(self) -> bool:
        return self.red or self.status == 429 or (self.status is not None and self.status >= 500)

    @property
    def es_429(self) -> bool:
        return self.status == 429


class ErrorTimeout(ErrorProveedor):
    def __init__(self, mensaje: str = "timeout"):
        super().__init__(mensaje, red=True)


class PresupuestoAgotado(Exception):
    """Se alcanzó el presupuesto máximo de la corrida."""
