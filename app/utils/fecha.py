import logging
from datetime import date, datetime, timezone, timedelta
import zoneinfo

logger = logging.getLogger("app.utils.fecha")

try:
    TZ_ARGENTINA = zoneinfo.ZoneInfo("America/Argentina/Buenos_Aires")
except Exception:
    logger.warning(
        "No se pudo cargar la zona horaria IANA 'America/Argentina/Buenos_Aires'. "
        "Usando fallback a offset fijo UTC-3. Instalar 'tzdata' para soporte completo.",
        exc_info=True
    )
    TZ_ARGENTINA = timezone(timedelta(hours=-3))


def ahora_argentina() -> datetime:
    """Retorna la fecha y hora actual en zona horaria de Argentina (America/Argentina/Buenos_Aires, UTC-3)."""
    return datetime.now(TZ_ARGENTINA)


def hoy_argentina() -> date:
    """Retorna la fecha actual (date) en zona horaria de Argentina."""
    return ahora_argentina().date()


# Hasta cuántos días para adelante un día y mes sin año siguen siendo de este año.
DIAS_ADELANTE_SIN_ANIO = 31


def fecha_sin_anio(dia: int, mes: int, hoy: date) -> date | None:
    """
    Fecha de un día y mes dichos sin año ("28/12"): la de este año, salvo que falten
    más de 31 días para que llegue; ahí es la del año pasado (el 3 de enero, "28/12" es
    el diciembre que terminó). Devuelve None si ese día no existe.
    """
    try:
        fecha = date(hoy.year, mes, dia)
        if (fecha - hoy).days > DIAS_ADELANTE_SIN_ANIO:
            fecha = date(hoy.year - 1, mes, dia)
    except ValueError:
        return None
    return fecha


def fecha_dicha(dia: int, mes: int, anio: str | None, hoy: date) -> date | None:
    """Fecha con el año como lo escribió la persona ("2026", "26") o sin año (fecha_sin_anio)."""
    if not anio:
        return fecha_sin_anio(dia, mes, hoy)
    n = int(anio)
    try:
        return date(n + 2000 if n < 100 else n, mes, dia)
    except ValueError:
        return None
