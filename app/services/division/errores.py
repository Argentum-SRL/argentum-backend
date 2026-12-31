"""
Errores de la división de gastos (7.14 D0).

Los servicios de división no importan fastapi (regla DV2 de tests/division): frenan con
ErrorDivision y el router lo pasa a la respuesta con el mismo texto y código. Todos los textos
cumplen REGLAS_TEXTOS_WEB.md (los revisa tests/division/test_division_api.py).
"""
from __future__ import annotations


class ErrorDivision(Exception):
    """Algo que la persona tiene que corregir (400) o que no existe (404)."""

    def __init__(self, mensaje: str, codigo: int = 400) -> None:
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.codigo = codigo


# Personas
FALTAN_PERSONAS = "Agregá al menos 2 personas para dividir."
FALTA_NOMBRE = "Escribí el nombre de cada persona."
PERSONA_REPETIDA = "Hay dos personas con el mismo nombre. Cambiá uno."
PERSONA_NO_ESTA = "Un consumo tiene una persona que no está en la lista. Revisalo."
NADIE_PAGA = "Dejá al menos una persona que pague."

# Montos
FALTA_TOTAL = "Ingresá cuánto se gastó o cuánto puso cada persona."
TOTAL_CERO = "Ingresá un monto mayor a 0."
MONTO_NEGATIVO = "Ingresá montos mayores a 0."
PAGOS_NO_SUMAN = "Lo que puso cada persona no suma el total. Revisá los montos."
EXTRAS_DE_MAS = "La propina, el cubierto y el envío suman más que el total. Revisá los montos."

# Forma de dividir
FALTAN_CONSUMOS = "Agregá al menos un consumo."
AJUSTES_DE_MAS = "Los ajustes suman más que el total. Revisá los montos."
PARTES_CERO = "Ingresá al menos una parte mayor a 0."
PORCENTAJE_NO_SUMA = "Los porcentajes tienen que sumar 100."
MONTOS_NO_SUMAN = "Los montos de cada persona no suman el total. Revisalos o dejá uno vacío."

# Grupos, gastos y pases (D1)
NO_EXISTE_GRUPO = "No se encontró ese grupo."
NO_EXISTE_PERSONA = "No se encontró esa persona en el grupo."
NO_EXISTE_GASTO = "No se encontró ese gasto."
NO_EXISTE_PASE = "No se encontró ese pase."
GRUPO_CAMBIO = "El grupo cambió mientras lo editabas. Volvé a abrirlo."
GASTO_CAMBIO = "El gasto cambió mientras lo editabas. Volvé a abrirlo."
GRUPO_CERRADO = "Este grupo está archivado. Reabrilo para cambiarlo."
FALTA_NOMBRE_GRUPO = "Escribí el nombre del grupo."
FALTA_DESCRIPCION = "Escribí en qué se gastó."
FALTA_PAGADOR = "Elegí quién pagó."
PERSONA_DOS_VECES = "Una persona está dos veces en el gasto. Dejala una sola vez."
PERSONA_SE_FUE = "Una persona del gasto ya no está en el grupo. Sacala o sumala de nuevo."
FECHA_FUTURA = "Elegí una fecha de hoy o de antes."
CATEGORIA_NO_ESTA = "Elegí una categoría de la lista."
DUENO_SIGUE = "No se puede sacar a quien creó el grupo. Si terminó, archivalo."
GRUPO_LLENO = "El grupo ya tiene 50 personas. Sacá una para sumar otra."
PASE_MISMA_PERSONA = "Elegí dos personas distintas."
GASTO_ELIMINADO = "Este gasto está eliminado. Restauralo para cambiarlo."

# Anotar en mis cuentas (D2 parte 1)
PAGO_NO_EXISTE = "No se encontró ese movimiento."
PAGO_NO_SIRVE = "Elegí un gasto tuyo, ya confirmado, que no sea de otro grupo ni de una deuda."
PAGO_OTRA_MONEDA = "El gasto y el pago tienen que ser en la misma moneda."
PAGO_CHICO = "Ese movimiento es por menos de lo que pusiste. Sumá otro o dejá el resto sin anotar."
PAGO_SIN_PONER = "No figurás entre quienes pagaron. Cambiá quién pagó o sacá el pago."
PAGO_CON_REINTEGRO = "Primero quitá el reintegro de ese gasto."
PAGO_PREPAGADO = "Esa compra tiene cuotas prepagadas. Solo podés cambiar nombre, categoría o reparto."
PAGO_YA_PREPAGADO = "Ya prepagaste esa compra. Elegí ese prepago o eliminalo antes."
CUENTA_NO_EXISTE = "No se encontró esa cuenta."
CUENTA_OTRA_MONEDA = "Elegí una cuenta en la misma moneda."
CUENTA_NO_MUEVE = "Esa cuenta no puede mover plata. Elegí otra."
PASE_AJENO = "Ese pase es entre otras dos personas. No sale ni entra en tus cuentas."
PLATA_NO_SIRVE = "Ese movimiento no coincide. Elegí otro o decí qué parte es del grupo."

# Reintegro repartido y borrar un grupo (D2 parte 2)
ANOTADO_FALTA = "Elegí qué hacer con lo que ya está anotado en tus cuentas."
REINTEGRO_SIN_PAGO = "Primero elegí con qué pagaste ese gasto."
REINTEGRO_DE_OTRO = "El reintegro es de quien pagó. Elegí a una de esas personas."
REINTEGRO_GRANDE = "El reintegro no puede ser más de lo que puso esa persona."
REINTEGRO_YA_USADO = "Las partes ya devueltas y el reintegro superan ese gasto. Revisá los montos."
REINTEGRO_ELIMINADO = "Este gasto está eliminado. Restauralo para cargar el reintegro."

# Perdonar y elegir si anotar (D2 elige)
SIN_DEUDA = "Entre esas dos personas no hay nada para perdonar."
PERDON_GRANDE = "Es más de lo que falta saldar. Revisá el monto."
GRUPO_SIN_ANOTAR = "Este grupo no se anota en tus cuentas. Cambialo para elegir una cuenta."

# Varios medios, parte de transferencia y descuentos/recargos (D2 elige p2)
MEDIOS_NO_SUMAN = "Los pagos no suman lo que pusiste. Revisalos o dejá el resto sin anotar."
PARTE_GRANDE = "Esa plata no alcanza para ese monto. Revisá cuánto es del grupo."
AJUSTE_DE_OTRO = "El descuento o recargo es de quien pagó. Elegí a una de esas personas."
DESCUENTO_GRANDE = "El descuento tiene que ser menor que lo que puso esa persona."

# Grupos compartidos (D3)
SOLO_DUENO = "Eso lo puede hacer solo quien creó el grupo."
SOLO_MIRA = "En este grupo podés mirar, pero no cambiar nada."
EN_NOMBRE_DE_OTRO = "Eso lo tiene que hacer la persona que recibe la plata."
GASTO_NO_CUENTA = "Eso todavía no cuenta en el grupo. Primero hay que resolverlo."
YA_EN_DUDA = "Alguien ya dijo que este gasto no fue así. Falta resolverlo."
NO_ESTA_EN_DUDA = "Este gasto no está en duda."
RESUELVE_DUENO = "Lo resuelve quien creó el grupo o quien dijo que no fue así."
PASE_LO_CONFIRMA = "Ese pase lo confirma la persona que recibió la plata."
ES_PERDON = "Eso es un perdón, no un pase. Si no va, eliminalo."

# Links, sumarse, opciones, sumar a gastos anteriores y pasar el grupo (D3 parte 2)
LINK_NO_SIRVE = "Este link no sirve o ya venció. Pedile uno nuevo a quien te lo pasó."
NO_EXISTE_LINK = "No se encontró ese link."
DEMASIADOS_LINKS = "Ya hay 10 links activos. Apagá alguno para crear otro."
LINK_SOLO_MIRA = "Este link es solo para mirar el grupo."
NOMBRE_OCUPADO = "Ese nombre ya lo usa otra persona. Elegí otro o sumate con el tuyo."
TE_SACARON = "Quien creó el grupo te sacó. Pedile que te sume de nuevo."
ELEGI_NOMBRE = "Elegí quién sos o escribí tu nombre."
EDITA_QUIEN_CARGO = "Eso lo cambia quien lo cargó o quien creó el grupo."
DIVIDIDO_A_MANO = "Ese gasto está dividido a mano. Editalo para sumar a esa persona."
YA_ESTA_EN_GASTO = "Esa persona ya está en ese gasto."
SIN_CUENTA_PARA_GRUPO = "El grupo solo puede pasar a alguien que entre con su cuenta."

# Invitados sin cuenta (D3 parte 3)
NO_VERIFICADO = "No se pudo comprobar que seas una persona. Probá de nuevo."
DEMASIADAS_ENTRADAS = (
    "Ya hay mucha gente adentro con links. Pedile a quien creó el grupo que apague alguno."
)
YA_ESTAS = "Ya estás en este grupo con otro nombre."
NOMBRE_EN_USO = (
    "Ese nombre ya está en uso. Si sos vos, pedile a quien creó el grupo que lo libere."
)

# Correcciones de revisión (D3 parte 4)
PAGO_EN_RESUMEN = (
    "Ese gasto ya está en un resumen pagado. No podés cambiar con qué lo pagaste."
)
YA_ESTUVISTE = "Ya estuviste en este grupo con tu cuenta. Entrá con el link para volver."

# Ticket por foto y consumos (D4)
GASTO_SIN_CONSUMOS = "Ese gasto no está dividido por consumo."
UNIDADES_DE_MAS = "Se marcaron más unidades de las que hay. Revisalas."
TICKET_NO_SE_LEE = "No se pudo leer el ticket. Sacale otra foto o cargá el gasto a mano."
TICKET_NO_ES = "Eso no parece un ticket. Elegí otra foto o cargá el gasto a mano."
ARCHIVO_NO_SIRVE = "Elegí una foto o un PDF."
ARCHIVO_PESADO = "El archivo pesa más de 10 MB. Elegí uno más liviano."
PDF_LARGO = "El PDF tiene más de 6 páginas. Subí solo la del total o una foto."
PDF_CON_CLAVE = "Ese PDF tiene contraseña. Subí una foto o cargá el gasto a mano."
SIN_LECTURA_HOY = "Hoy ya no se pueden leer más fotos. Cargá el gasto a mano."

TODOS = (
    FALTAN_PERSONAS,
    FALTA_NOMBRE,
    PERSONA_REPETIDA,
    PERSONA_NO_ESTA,
    NADIE_PAGA,
    FALTA_TOTAL,
    TOTAL_CERO,
    MONTO_NEGATIVO,
    PAGOS_NO_SUMAN,
    EXTRAS_DE_MAS,
    FALTAN_CONSUMOS,
    AJUSTES_DE_MAS,
    PARTES_CERO,
    PORCENTAJE_NO_SUMA,
    MONTOS_NO_SUMAN,
    NO_EXISTE_GRUPO,
    NO_EXISTE_PERSONA,
    NO_EXISTE_GASTO,
    NO_EXISTE_PASE,
    GRUPO_CAMBIO,
    GASTO_CAMBIO,
    GRUPO_CERRADO,
    FALTA_NOMBRE_GRUPO,
    FALTA_DESCRIPCION,
    FALTA_PAGADOR,
    PERSONA_DOS_VECES,
    PERSONA_SE_FUE,
    FECHA_FUTURA,
    CATEGORIA_NO_ESTA,
    DUENO_SIGUE,
    GRUPO_LLENO,
    PASE_MISMA_PERSONA,
    GASTO_ELIMINADO,
    PAGO_NO_EXISTE,
    PAGO_NO_SIRVE,
    PAGO_OTRA_MONEDA,
    PAGO_CHICO,
    PAGO_SIN_PONER,
    PAGO_CON_REINTEGRO,
    PAGO_PREPAGADO,
    PAGO_YA_PREPAGADO,
    CUENTA_NO_EXISTE,
    CUENTA_OTRA_MONEDA,
    CUENTA_NO_MUEVE,
    PASE_AJENO,
    PLATA_NO_SIRVE,
    ANOTADO_FALTA,
    REINTEGRO_SIN_PAGO,
    REINTEGRO_DE_OTRO,
    REINTEGRO_GRANDE,
    REINTEGRO_YA_USADO,
    REINTEGRO_ELIMINADO,
    SIN_DEUDA,
    PERDON_GRANDE,
    GRUPO_SIN_ANOTAR,
    MEDIOS_NO_SUMAN,
    PARTE_GRANDE,
    AJUSTE_DE_OTRO,
    DESCUENTO_GRANDE,
    SOLO_DUENO,
    SOLO_MIRA,
    EN_NOMBRE_DE_OTRO,
    GASTO_NO_CUENTA,
    YA_EN_DUDA,
    NO_ESTA_EN_DUDA,
    RESUELVE_DUENO,
    PASE_LO_CONFIRMA,
    ES_PERDON,
    LINK_NO_SIRVE,
    NO_EXISTE_LINK,
    DEMASIADOS_LINKS,
    LINK_SOLO_MIRA,
    NOMBRE_OCUPADO,
    TE_SACARON,
    ELEGI_NOMBRE,
    EDITA_QUIEN_CARGO,
    DIVIDIDO_A_MANO,
    YA_ESTA_EN_GASTO,
    SIN_CUENTA_PARA_GRUPO,
    NO_VERIFICADO,
    DEMASIADAS_ENTRADAS,
    YA_ESTAS,
    NOMBRE_EN_USO,
    PAGO_EN_RESUMEN,
    YA_ESTUVISTE,
    GASTO_SIN_CONSUMOS,
    UNIDADES_DE_MAS,
    TICKET_NO_SE_LEE,
    TICKET_NO_ES,
    ARCHIVO_NO_SIRVE,
    ARCHIVO_PESADO,
    PDF_LARGO,
    PDF_CON_CLAVE,
    SIN_LECTURA_HOY,
)
