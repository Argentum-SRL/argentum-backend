"""
Para salir de las deudas por WhatsApp (7.1 T8b, paridad con la web): "¿cómo salgo de las deudas?",
"si pongo 50 mil más por mes, ¿cuándo termino?", "me faltan 100 mil, ¿qué me conviene?" y "¿qué
pasa si no pago?".

Solo contesta: no anota, no paga y no deja preguntas abiertas. Los números salen de los mismos
servicios que la web (plan_salida, falta_plata, atrasos y el resumen único, P5), sin IA y sin
pedir tasas (P2). Si la pregunta nombra a una persona sin nada anotado, el mensaje sigue su camino.
Textos: REGLAS_TEXTOS_WHATSAPP.md D24 (T8b).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional

from app.core.reglas_texto_wpp import ejemplo_wpp
from app.models.deuda import TipoDeuda
from app.models.usuario import Moneda
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.deudas_acciones_wpp import _de_persona, _es_ese_prestamo
from app.routers.whatsapp.deudas_texto_salida_wpp import (
    ATRASO,
    FALTA,
    ME_DEBE,
    PERSONA,
    PLAN,
    PRESTAMO,
    TARJETA,
    PedidoSalida,
    leer_salida,
)
from app.routers.whatsapp.deudas_texto_wpp import quien_wpp
from app.routers.whatsapp.deudas_wpp import (
    TEXTO_SIN_DEUDAS,
    _cuando,
    _guardar,
    _nombre_moneda,
    _plata,
    nombre_de_deuda,
)
from app.services import recordatorios_service
from app.services.deudas import DeudaResumen, resumen_deudas
from app.services.deudas.atrasos import explicar_atraso
from app.services.deudas.falta_plata import PLAZOS, Comparacion, Salida, me_falta_plata
from app.services.deudas.plan_salida import Camino, PasoPlan, PlanSalida, mes_texto, plan_para_salir
from app.utils.fecha import hoy_argentina

CERO = Decimal("0")
UNO = Decimal("1")
ACCION = "consulta_deudas"
ATRASADAS_MAXIMAS = 3
PASOS_MAXIMOS = 5
EN_LA_WEB = "- y {n} más en miargentum.com"

TEXTO_SIN_DEUDAS_EN = "No tenés deudas anotadas en {moneda}."
TEXTO_AL_DIA = "Primero ponete al día:"
TEXTO_AL_DIA_CORTO = "Eso, después de ponerte al día con lo atrasado."
TEXTO_UNA = "{pone} lo que puedas de más en {deuda}."
TEXTO_PRIMERO = "Poné todo lo de más en {deuda} y, al terminar, en la que sigue."
TEXTO_VARIAS = "{pone} todo lo de más en la primera y, al terminarla, en la que sigue:"
TEXTO_NO_TERMINA = "Con {extra} más por mes no se llega a terminar. Probá con un monto más alto."
TEXTO_AHORRO = "Te ahorrás unos {monto} de intereses (estimado)."
TEXTO_CHICA = "Así pagás menos intereses. Para cerrar una antes, empezá por {deuda}."
TEXTO_SUGERIDO = "Usé la mitad de lo que te suele quedar. Otro monto: {ejemplo}."
TEXTO_SUMAR = "Mirá cuánto cambia si sumás algo: {ejemplo}."
TEXTO_OTRA_MONEDA = "Las que están en dólares: {ejemplo}."

TEXTO_FALTA_CUANTO = "Decime cuánto te falta, así: {ejemplo}."
TEXTO_SOLO_PESOS = "Eso lo comparo en pesos. Decime cuánto te falta, así: {ejemplo}."
TEXTO_OTRO_PLAZO = "Comparo hasta que cobres, o a 3, 6 o 12 meses."
TEXTO_ESTIMADOS = "Son números estimados: antes de aceptar, compará con lo que te ofrecen."
TEXTO_MAS_TIEMPO = "Para más tiempo, decime {ejemplo}."
SIN_COSTO_CONOCIDO = "todavía no hay datos para estimar cuánto cuesta"
# Cómo se llama cada opción en el bot (las claves son las de falta_plata).
OPCIONES = {
    "guardado": "Usar lo que tenés guardado",
    "persona": "Pedirle a alguien de confianza",
    "adelanto": "Adelanto de sueldo",
    "descubierto": "Quedar en negativo, si tu banco te deja",
    "prestamo": "Préstamo",
    "tarjeta": "Pagar menos del total de la tarjeta",
}
NO_ALCANZA = {
    "guardado": "no alcanza, pero te faltaría menos",
    "adelanto": "no alcanza, suelen dar hasta la mitad del sueldo",
}

TEXTO_NADA_ATRASADO = "Hoy no tenés nada atrasado."
TEXTO_QUE_PASA = (
    "Con un banco o una tarjeta se suman intereses por cada día de atraso.\n"
    "Hasta 31 días, los demás bancos te siguen viendo al día.\n"
    "Después es más difícil que te den otro crédito, y se ve durante 24 meses."
)
TEXTO_PLAN_DE_PAGOS = "Si no llegás a todo, pedí un plan de pagos antes de sacar otro préstamo."
TEXTO_OTRA_FECHA = "Si necesitás más tiempo, acordá otra fecha y cambiala en miargentum.com"
TEXTO_DARLE_TIEMPO = "Si le das más tiempo, cambiá la fecha en miargentum.com y te aviso antes."
TEXTO_TAMBIEN = "También tenés con atraso: {nombres}."


def _dias(n: int) -> str:
    return "1 día" if n == 1 else f"{n} días"


def _nombre(res) -> str:
    """Una deuda en una lista: "Préstamo de Galicia", "Tu viejo"."""
    return nombre_de_deuda(res.nombre, res.tipo)


def _en_frase(res) -> str:
    """Una deuda en el medio de una frase: "el préstamo de Galicia", "lo de tu viejo"."""
    if res.tipo == TipoDeuda.PERSONA.value:
        return f"lo de {quien_wpp(res.nombre)}"
    nombre = _nombre(res)
    return f"el {nombre[:1].lower()}{nombre[1:]}"


def _con_tope(lineas: list[str], maximo: int) -> list[str]:
    if len(lineas) <= maximo:
        return lineas
    return lineas[:maximo - 1] + [EN_LA_WEB.format(n=len(lineas) - maximo + 1)]


# ---------------------------------------------------------------- plan para salir


def _sin_lo_atrasado(plan: PlanSalida, camino: Camino) -> list[PasoPlan]:
    """El orden sin las deudas que se cierran enteras al ponerse al día."""
    vencido = {a.deuda_id: a.monto for a in plan.al_dia}
    return [p for p in camino.pasos if vencido.get(p.deuda_id, CERO) < p.saldo]


def _ejemplo_extra(moneda: str) -> str:
    return ejemplo_wpp(f"si pongo {'50 dólares' if moneda == 'USD' else '50000'} más por mes")


def _lineas_resultado(plan: PlanSalida, camino: Camino) -> list[str]:
    """Cuándo termina con lo de más y cuánto se ahorra; sin nada de más, cómo viene."""
    if plan.extra <= CERO:
        solas = [p for p in camino.pasos if p.termina is None]
        if camino.termina is not None:
            linea = f"Como venís, terminás en {mes_texto(camino.termina)}."
        elif len(solas) == 1:
            linea = f"Como venís, {_en_frase(solas[0])} no baja solo."
        else:
            linea = f"Como venís, hay {len(solas)} deudas que no bajan solas."
        return [linea]
    extra = _plata(plan.extra, plan.moneda)
    if camino.termina is None:
        return [TEXTO_NO_TERMINA.format(extra=extra)]
    linea = f"Con {extra} más por mes terminás en {mes_texto(camino.termina)}"
    if camino.meses_antes:
        linea += f", {camino.meses_antes} {'mes' if camino.meses_antes == 1 else 'meses'} antes"
    lineas = [f"{linea}."]
    if camino.ahorro is not None and camino.ahorro >= UNO:
        lineas.append(TEXTO_AHORRO.format(monto=_plata(camino.ahorro, plan.moneda)))
    return lineas


def texto_con_monto(plan: PlanSalida) -> str:
    """"si pongo 50 mil más por mes": cuándo termina y a cuál ponerlo, sin repetir todo el plan."""
    if not plan.caminos:
        return plan.como_venis or TEXTO_SIN_DEUDAS
    camino = plan.caminos[0]
    lineas = _lineas_resultado(plan, camino)
    pasos = _sin_lo_atrasado(plan, camino)
    if len(pasos) > 1:
        lineas.append(TEXTO_PRIMERO.format(deuda=_en_frase(pasos[0])))
    if plan.al_dia:
        lineas.append(TEXTO_AL_DIA_CORTO)
    return "\n".join(lineas)


def texto_plan(plan: PlanSalida, dijo_moneda: bool) -> str:
    """El plan en criollo: lo atrasado, el orden y cuándo se termina."""
    lineas = []
    if plan.al_dia:
        lineas.append(TEXTO_AL_DIA)
        lineas += _con_tope([
            f"- {_nombre(a)}: {_plata(a.monto, plan.moneda)}, venció hace {_dias(a.dias_atraso)}"
            for a in plan.al_dia
        ], ATRASADAS_MAXIMAS)
    pasos = _sin_lo_atrasado(plan, plan.caminos[0]) if plan.caminos else []
    if pasos:
        pone = "Después, poné" if plan.al_dia else "Poné"
        if len(pasos) == 1:
            lineas.append(TEXTO_UNA.format(pone=pone, deuda=_en_frase(pasos[0])))
        else:
            lineas.append(TEXTO_VARIAS.format(pone=pone))
            lineas += _con_tope([
                f"{i}. {_nombre(p)}: {_plata(p.saldo, plan.moneda)}"
                for i, p in enumerate(pasos, 1)
            ], PASOS_MAXIMOS)
        lineas += _lineas_resultado(plan, plan.caminos[0])
        chica = _sin_lo_atrasado(plan, plan.caminos[-1])[0]
        if chica.deuda_id != pasos[0].deuda_id:
            lineas.append(TEXTO_CHICA.format(deuda=_en_frase(chica)))
        final = TEXTO_SUGERIDO if plan.extra > CERO else TEXTO_SUMAR
        lineas.append(final.format(ejemplo=_ejemplo_extra(plan.moneda)))
    elif plan.como_venis and not plan.al_dia:
        lineas.append(plan.como_venis)
    if len(plan.monedas) > 1 and not dijo_moneda:
        lineas.append(TEXTO_OTRA_MONEDA.format(ejemplo=ejemplo_wpp("cómo salgo de mis deudas en dólares")))
    return "\n".join(lineas)


def _responder_plan(ctx: ContextoMensaje, pedido: PedidoSalida, hoy: date) -> Optional[str]:
    plan = plan_para_salir(ctx.db, ctx.usuario, pedido.moneda, pedido.monto, hoy)
    if not plan.monedas:
        return TEXTO_SIN_DEUDAS if pedido.nombra_deudas else None
    if pedido.moneda is not None and pedido.moneda not in plan.monedas:
        return TEXTO_SIN_DEUDAS_EN.format(moneda=_nombre_moneda(Moneda(pedido.moneda)))
    if pedido.monto is not None:
        return texto_con_monto(plan)
    return texto_plan(plan, pedido.moneda is not None)


# ---------------------------------------------------------------- me falta plata


def plazo_cercano(meses: Optional[int]) -> int:
    """El plazo que se compara: al cobrar, 3, 6 o 12 meses (el primero que alcanza)."""
    if meses is None or meses <= 1:
        return 0
    return next((p for p in PLAZOS if p >= meses), PLAZOS[-1])


def _linea_opcion(s: Salida) -> str:
    titulo = OPCIONES[s.clave]
    if not s.alcanza:
        detalle = NO_ALCANZA[s.clave]
    elif s.clave == "tarjeta":
        detalle = "suele costar más que un préstamo"
    elif s.costo is None:
        detalle = SIN_COSTO_CONOCIDO
    elif s.costo <= CERO:
        detalle = "sin interés"
    else:
        detalle = f"unos {_plata(s.costo, Moneda.ARS)} de interés"
        if s.cuotas and s.cuotas > 1:
            detalle = f"{s.cuotas} cuotas de unos {_plata(s.cuota, Moneda.ARS)}, {detalle}"
    return f"- {titulo}: {detalle}"


def texto_falta(comp: Comparacion, meses: Optional[int]) -> str:
    """Las opciones en una línea cada una, de la que menos cuesta a la que más."""
    monto = _plata(comp.monto, Moneda.ARS)
    cuando = "hasta que cobres" if comp.plazo == 0 else f"a {comp.plazo} meses"
    lineas = [f"{monto} {cuando}, de la que menos cuesta a la que más:"]
    lineas += [_linea_opcion(s) for s in comp.salidas]
    for s in comp.salidas:
        if s.aviso:
            lineas += s.aviso.replace(". ", ".\n").split("\n")
    if comp.hay_dato:
        lineas.append(TEXTO_ESTIMADOS)
    if meses is None:
        ejemplo = ejemplo_wpp(f"me faltan {int(comp.monto)} a 6 meses")
        lineas.append(TEXTO_MAS_TIEMPO.format(ejemplo=ejemplo))
    elif meses not in PLAZOS:
        lineas.append(TEXTO_OTRO_PLAZO)
    return "\n".join(lineas)


def _responder_falta(ctx: ContextoMensaje, pedido: PedidoSalida, hoy: date) -> str:
    ejemplo = ejemplo_wpp("me faltan 100000, qué me conviene")
    if pedido.monto is None:
        return TEXTO_FALTA_CUANTO.format(ejemplo=ejemplo)
    if pedido.moneda == "USD":
        return TEXTO_SOLO_PESOS.format(ejemplo=ejemplo)
    comp = me_falta_plata(ctx.db, ctx.usuario, pedido.monto, plazo_cercano(pedido.meses), hoy)
    return texto_falta(comp, pedido.meses)


# ---------------------------------------------------------------- ¿qué pasa si no pago?


def _texto_atrasada(res: DeudaResumen, hoy: date) -> str:
    """El atraso de una deuda explicado (atrasos.py), una idea por línea."""
    te_deben = res.sentido == "te_deben"
    exp = explicar_atraso(res.dias_atraso, res.situacion_bcra is not None, hoy, te_deben=te_deben)
    lineas = [f"{_nombre(res)}: {exp.titulo}."] + exp.texto.replace(". ", ".\n").split("\n")
    if exp.situacion is not None:
        lineas.append(TEXTO_PLAN_DE_PAGOS)
    else:
        lineas.append(TEXTO_DARLE_TIEMPO if te_deben else TEXTO_OTRA_FECHA)
    return "\n".join(lineas)


def _texto_persona_al_dia(res: DeudaResumen, hoy: date) -> str:
    """Lo de una persona que todavía no venció (o no tiene fecha)."""
    quien, monto = quien_wpp(res.nombre), _plata(res.saldo, res.moneda)
    para = f", para{_cuando(res.proximo.fecha, hoy) or ' hoy'}" if res.proximo is not None else ""
    if res.sentido == "te_deben":
        return f"{quien_wpp(res.nombre, al_inicio=True)} te debe {monto}{para}.\n{TEXTO_DARLE_TIEMPO}"
    return f"Le debés {monto} a {quien}{para}.\n{TEXTO_OTRA_FECHA}"


def _responder_atraso(ctx: ContextoMensaje, pedido: PedidoSalida, hoy: date) -> Optional[str]:
    res = resumen_deudas(ctx.db, ctx.usuario.id, hoy=hoy)
    sobre, debes = pedido.sobre, [r for r in res.debes if r.saldo > CERO]
    if sobre == PERSONA and any(
        r.tipo == TipoDeuda.PRESTAMO.value and _es_ese_prestamo(r.nombre, pedido.nombre) for r in debes
    ):
        sobre = PRESTAMO  # "¿qué pasa si no le pago a Galicia?"
    if sobre in (PERSONA, ME_DEBE):
        items = _de_persona(res.te_deben if sobre == ME_DEBE else res.debes, pedido.nombre)
        if not items:
            return None
        items.sort(key=lambda r: -r.dias_atraso)
        elegida = items[0]
        contar = _texto_atrasada if elegida.dias_atraso > 0 else _texto_persona_al_dia
        return contar(elegida, hoy)
    if sobre == TARJETA:
        return f"{TEXTO_QUE_PASA}\n{TEXTO_PLAN_DE_PAGOS}"
    if sobre == PRESTAMO:
        debes = [
            r for r in debes
            if r.tipo == TipoDeuda.PRESTAMO.value and _es_ese_prestamo(r.nombre, pedido.nombre)
        ]
        if pedido.nombre and not debes:
            return f"{TEXTO_QUE_PASA}\n{TEXTO_PLAN_DE_PAGOS}"
    # El mismo orden que el plan: bancos y billeteras antes que personas, con más días primero
    atrasadas = sorted(
        (r for r in debes if r.dias_atraso > 0),
        key=lambda r: (r.tipo == TipoDeuda.PERSONA.value, -r.dias_atraso, r.nombre),
    )
    if atrasadas:
        texto = _texto_atrasada(atrasadas[0], hoy)
        if len(atrasadas) > 1:
            nombres = [_en_frase(r) for r in atrasadas[1:ATRASADAS_MAXIMAS]]
            if len(atrasadas) > ATRASADAS_MAXIMAS:
                nombres.append(f"{len(atrasadas) - ATRASADAS_MAXIMAS} más")
            lista = nombres[0] if len(nombres) == 1 else f"{', '.join(nombres[:-1])} y {nombres[-1]}"
            texto += "\n" + TEXTO_TAMBIEN.format(nombres=lista)
        return texto
    # "Nada atrasado" también mira resúmenes de tarjeta, facturas y cuotas de compras
    otras = recordatorios_service.vencimientos(ctx.db, ctx.usuario, hoy=hoy, dias=0)
    al_dia = not any(i["atrasado"] and i["sentido"] == "pagar" for i in otras)
    inicio = f"{TEXTO_NADA_ATRASADO}\n" if al_dia else ""
    return f"{inicio}{TEXTO_QUE_PASA}\n{TEXTO_PLAN_DE_PAGOS}"


# ---------------------------------------------------------------- entrada

_RESPONDER = {PLAN: _responder_plan, FALTA: _responder_falta, ATRASO: _responder_atraso}


def manejar_salida(ctx: ContextoMensaje) -> bool:
    """Plan, falta plata o atrasos: True si contestó; False si el mensaje sigue su camino."""
    if not ctx.usuario or not ctx.mensaje_texto:
        return False
    pedido = leer_salida(ctx.mensaje_texto)
    if pedido is None:
        return False
    texto = _RESPONDER[pedido.accion](ctx, pedido, hoy_argentina())
    if texto is None:
        return False
    _guardar(ctx, texto, None, ACCION)
    return True
