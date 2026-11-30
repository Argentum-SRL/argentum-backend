"""Control estático de pyflakes sobre app/ (fase_j4b_chicos_y_email)."""
from pathlib import Path

from pyflakes import api as pyflakes_api

# Tope máximo permitido de mensajes de pyflakes en app/. Solo puede bajar.
TOPE_PYFLAKES = 0

_RAIZ_BACKEND = Path(__file__).resolve().parents[1]
_DIR_APP = _RAIZ_BACKEND / "app"


class _ReporterContador:
    """Reporter de pyflakes que junta cada aviso o error sin imprimir."""

    def __init__(self) -> None:
        self.mensajes: list[str] = []

    def unexpectedError(self, filename: str, msg: str) -> None:
        self.mensajes.append(f"{filename}: unexpectedError: {msg}")

    def syntaxError(
        self,
        filename: str,
        msg: str,
        lineno: int,
        offset: int,
        text: str,
    ) -> None:
        self.mensajes.append(f"{filename}:{lineno}:{offset}: syntaxError: {msg}")

    def flake(self, message) -> None:
        self.mensajes.append(str(message))


def test_tp1_pyflakes_app_en_cero():
    """TP.1: todos los módulos de app/ tienen <= TOPE_PYFLAKES mensajes de pyflakes."""
    reporter = _ReporterContador()
    archivos = sorted(_DIR_APP.rglob("*.py"))
    assert len(archivos) > 0, "No se encontraron archivos Python en app/"

    for archivo in archivos:
        codigo = archivo.read_text(encoding="utf-8")
        ruta_rel = str(archivo.relative_to(_RAIZ_BACKEND)).replace("\\", "/")
        pyflakes_api.check(codigo, ruta_rel, reporter=reporter)

    total = len(reporter.mensajes)
    detalle = "\n".join(reporter.mensajes[:30])
    assert total <= TOPE_PYFLAKES, (
        f"Se encontraron {total} mensajes de pyflakes (tope {TOPE_PYFLAKES}):\n{detalle}"
    )
