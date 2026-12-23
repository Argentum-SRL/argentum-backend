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
PLAZO_FUERA = "Elegí en cuánto tiempo la devolvés."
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

# Te deben, gastos compartidos, cobros y perdón (T2)
FECHA_PRESTADO_FUTURA = "Elegí la fecha en que prestaste la plata: hoy o antes."
FECHA_FUTURA_GENERAL = "Elegí una fecha de hoy o anterior."
NO_EXISTE_MOVIMIENTO_CUENTA = "No se encontró ese movimiento."
FALTA_GASTO = "Elegí el gasto que querés repartir o cargá uno nuevo."
NO_SE_REPARTE = "Este movimiento no se puede repartir. Elegí un gasto pagado desde una billetera."
GASTO_CON_TARJETA = "Por ahora se reparte solo un gasto pagado desde una billetera, no con tarjeta."
FALTAN_PERSONAS = "Agregá al menos una persona para repartir el gasto."
DEMASIADAS_PERSONAS = "Elegí 20 personas como mucho."
PERSONA_REPETIDA = "Esa persona está dos veces. Dejala una sola vez."
MONTOS_INCOMPLETOS = "Poné el monto de cada persona o de ninguna para repartir en partes iguales."
PARTE_PROPIA = "Tu parte tiene que ser mayor a 0. Si pagaste todo, anotalo como préstamo."
SOLO_INGRESO = "Esto solo se puede hacer con plata que entró a una billetera."
YA_ES_DE_DEUDA = "Esta plata ya es de una deuda. Se cambia desde Deudas."
NO_ES_COBRO = "Esta plata no figura como una devolución."
SOLO_TE_DEBEN = "Elegí una persona que te deba plata."
FALTA_A_QUIEN = "Elegí quién te devolvió la plata."
SOLO_PERSONA_PERDON = "Solo se perdona una deuda con una persona."
NADA_QUE_PERDONAR = "No falta nada por devolver."

# Descubierto (T3)
FALTA_RESPUESTA = "Elegí una respuesta: Sí, No o No sé."
SOLO_BANCO_DESCUBIERTO = "Solo una cuenta de banco en pesos puede tener descubierto."
DESCUBIERTO_SOLO_CUENTA = (
    "El descubierto sigue al saldo de la billetera. Se cambia desde la billetera."
)

# División de gastos (7.14 D2)
DE_GRUPO = "Ese saldo es de un grupo. Se cambia desde el grupo."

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
    FECHA_PRESTADO_FUTURA,
    FECHA_FUTURA_GENERAL,
    NO_EXISTE_MOVIMIENTO_CUENTA,
    FALTA_GASTO,
    NO_SE_REPARTE,
    GASTO_CON_TARJETA,
    FALTAN_PERSONAS,
    DEMASIADAS_PERSONAS,
    PERSONA_REPETIDA,
    MONTOS_INCOMPLETOS,
    PARTE_PROPIA,
    SOLO_INGRESO,
    YA_ES_DE_DEUDA,
    NO_ES_COBRO,
    SOLO_TE_DEBEN,
    FALTA_A_QUIEN,
    SOLO_PERSONA_PERDON,
    NADA_QUE_PERDONAR,
    FALTA_RESPUESTA,
    SOLO_BANCO_DESCUBIERTO,
    DESCUBIERTO_SOLO_CUENTA,
    DE_GRUPO,
)
