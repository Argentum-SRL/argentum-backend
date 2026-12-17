"""
Errores de las deudas (7.1 T1).

Los servicios de deudas no importan fastapi (regla A2 de tests/deudas): frenan con ErrorDeuda
y el router lo pasa a la respuesta con el mismo texto y código. Todos los textos cumplen
REGLAS_TEXTOS_WEB.md (los revisa tests/deudas/test_deudas_textos.py).
"""
from __future__ import annotations


class ErrorDeuda(Exception):
    """Algo que la persona tiene que corregir (400) o que no existe (404)."""

    def __init__(self, mensaje: str, codigo: int = 400) -> None:
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.codigo = codigo


# No existe
NO_EXISTE_DEUDA = "No se encontró esa deuda."
NO_EXISTE_CUENTA = "No se encontró esa billetera."
NO_EXISTE_MOVIMIENTO = "No se encontró ese movimiento de la deuda."

# Datos que faltan o no cierran
FALTA_NOMBRE = "Escribí con quién es la deuda."
MONTO_CERO = "Ingresá un monto mayor a 0."
CUOTAS_FUERA = "Elegí entre 1 y 120 cuotas."
FECHA_FUTURA = "Elegí la fecha en que te dieron la plata: hoy o antes."
PAGO_FUTURO = "Elegí la fecha del pago: hoy o antes."
PRIMERA_CUOTA_ANTES = "La primera cuota no puede vencer antes de que te den la plata."
PRIMERA_CUOTA_LEJOS = "Elegí una primera cuota dentro del año."
ACORDADA_ANTES = "La fecha para devolver tiene que ser después de que te prestaron."
COBRO_ANTES = "Elegí una fecha de cobro posterior al adelanto."
COBRO_LEJOS = "Elegí una fecha de cobro dentro de los próximos 3 meses."
NOTA_LARGA = "Escribí una nota de 300 letras como mucho."
NOMBRE_LARGO = "Escribí un nombre de 120 letras como mucho."

# Cuentas
CUENTA_MONEDA = "La deuda y la billetera tienen que ser de la misma moneda. Elegí otra billetera."
CUENTA_INVERSION = "Una deuda no puede salir de una cuenta de inversión. Elegí otra billetera."
CUENTA_PLAZO_FIJO = "Un plazo fijo no mueve plata. Elegí otra billetera."
CUENTA_ARCHIVADA = "Esa billetera está archivada. Elegí otra."

# Lo que no corresponde a esa deuda
SOLO_PRESTAMO = "La cuota se cambia solo en un préstamo de banco o billetera."
SOLO_PERSONA = "La fecha para devolver se cambia solo en una deuda con una persona."
SOLO_ADELANTO = "La fecha de cobro se cambia solo en un adelanto de sueldo."
CUOTA_IMPOSIBLE = "Con esa cuota no dan las cuentas. Revisá el monto."
SIN_CUOTAS_PENDIENTES = "No quedan cuotas por pagar. Si querés terminarlo antes, usá Cancelar."
CUOTA_NO_EXISTE = "Ese préstamo no tiene esa cuota."
CUOTA_YA_PAGA = "Esa cuota ya figura pagada."
CUOTA_NO_PAGA = "Esa cuota no figura pagada."
CUOTA_NO_VENCIO = "Esa cuota todavía no venció."
ADELANTO_YA_COBRADO = "El adelanto ya se descontó. No se puede cambiar la fecha de cobro."
UNICA_ALTA = "Es lo único anotado de esta deuda. Para sacarla, eliminá la deuda."
YA_CERRADA = "Esta deuda ya está cerrada."
OTRA_CON_ESE_NOMBRE = "Ya hay otra deuda activa con esa persona en esa moneda."

TODOS = (
    NO_EXISTE_DEUDA,
    NO_EXISTE_CUENTA,
    NO_EXISTE_MOVIMIENTO,
    FALTA_NOMBRE,
    MONTO_CERO,
    CUOTAS_FUERA,
    FECHA_FUTURA,
    PAGO_FUTURO,
    PRIMERA_CUOTA_ANTES,
    PRIMERA_CUOTA_LEJOS,
    ACORDADA_ANTES,
    COBRO_ANTES,
    COBRO_LEJOS,
    NOTA_LARGA,
    NOMBRE_LARGO,
    CUENTA_MONEDA,
    CUENTA_INVERSION,
    CUENTA_PLAZO_FIJO,
    CUENTA_ARCHIVADA,
    SOLO_PRESTAMO,
    SOLO_PERSONA,
    SOLO_ADELANTO,
    CUOTA_IMPOSIBLE,
    SIN_CUOTAS_PENDIENTES,
    CUOTA_NO_EXISTE,
    CUOTA_YA_PAGA,
    CUOTA_NO_PAGA,
    CUOTA_NO_VENCIO,
    ADELANTO_YA_COBRADO,
    UNICA_ALTA,
    YA_CERRADA,
    OTRA_CON_ESE_NOMBRE,
)
