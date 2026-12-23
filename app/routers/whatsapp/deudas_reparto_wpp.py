"""
Dividir un gasto por WhatsApp (7.1 T6b): "dividilo con Juan y Ana", "dividí la cena con Juan",
"la mitad es de Juan", "dividilo con Juan 20 mil y Ana 10 mil" y, en un solo mensaje, "gasté 60
mil en la cena, dividilo con Juan y Ana".

Mismo servicio que la web (te_deben.repartir_gasto): solo tu parte queda como gasto y la de cada
persona pasa a Te deben. Sin nombre de gasto, es el último que anotó por acá. Siempre propone con
una sola pregunta. Cuando el gasto viene en el mismo mensaje, primero se anota como cualquier
gasto (con sus preguntas si hacen falta) y después el bot pregunta si lo divide
(preguntar_reparto, desde deudas_preguntas_wpp). Textos: REGLAS_TEXTOS_WHATSAPP.md D24.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select

from app.core.reglas_texto_wpp import LARGO_MAXIMO_LINEA_WPP, ejemplo_wpp
from app.models.conversacion_wpp import ConversacionWpp
from app.models.transaccion import OrigenTransaccion, TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.db_lookups import (
    PLAZO_DESHACER_CORREGIR_MINUTOS,
    _buscar_propuesta_pendiente,
    _buscar_slot_filling_activo,
    _buscar_ultimo_movimiento_whatsapp,
)
from app.routers.whatsapp.deudas_texto_acciones_wpp import (
    DIVIDIR,
    DIVIDIR_SIN_NOMBRES,
    ParteEscrita,
    PedidoAccion,
)
from app.routers.whatsapp.deudas_texto_wpp import nombre_para_guardar, quien_wpp
from app.routers.whatsapp.deudas_wpp import (
    INTENT_ACCION,
    _cuando,
    _guardar,
    _plata,
    texto_error,
)
from app.routers.whatsapp.reintegro_wpp import nombre_compra
from app.services import whatsapp_service
from app.services.definiciones_service import (
    Naturaleza,
    cond_sin_cuota_hija,
    naturaleza,
)
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.te_deben import (
    ParteGasto,
    gasto_repartible,
    partes_del_gasto,
    repartir_gasto,
)
from app.services.evento_service import emitir_evento_actualizacion
from app.services.que_es_plata_service import gastos_para_vincular
from app.utils.texto import normalizar_texto

CENTAVO = Decimal("0.01")
MARCA = "dividir_con"  # en entidades: el gasto de este mensaje se divide cuando quede anotado
PASO = "confirmar_accion_deuda"
CANDIDATOS = 50

TEXTO_CON_QUIEN = "Decime con quién, así: {ejemplo}."
TEXTO_QUE_GASTO = "Decime cuál, así: {ejemplo}."
TEXTO_NO_ENCONTRE = "No encontré ese gasto. Mandámelo así: {ejemplo}."
TEXTO_PRIMERO_CONFIRMA = "Primero contestá si anoto el gasto y después lo divido."
TEXTO_CON_TARJETA = "Ojo: con tarjeta o en cuotas todavía no se puede dividir."


# ---------------------------------------------------------------- textos


def _unir(partes: list[str]) -> str:
    return partes[0] if len(partes) == 1 else ", ".join(partes[:-1]) + f" y {partes[-1]}"


def pregunta_reparto(partes: list[ParteEscrita], montos: list[Decimal], moneda: Any) -> str:
    """La pregunta en una sola línea (también sale al final de un registro)."""
    quienes = [quien_wpp(p.nombre) for p in partes]
    if partes[0].monto is None:
        texto = f"¿Lo divido con {_unir(quienes)}: {_plata(montos[0], moneda)} cada uno?"
        corto = f"¿Lo divido con esas {len(partes)} personas: {_plata(montos[0], moneda)} cada uno?"
    else:
        con_monto = [f"{q} {_plata(m, moneda)}" for q, m in zip(quienes, montos)]
        texto = f"¿Lo divido: {_unir(con_monto)}?"
        corto = f"¿Lo divido así con esas {len(partes)} personas?"
    return texto if len(texto) <= LARGO_MAXIMO_LINEA_WPP else corto


def _texto_listo(tx: Transaccion, mia: Decimal, partes: list[ParteEscrita], montos: list[Decimal]) -> str:
    lineas = [f"Listo, tu parte de {nombre_compra(tx)} es {_plata(mia, tx.moneda)}."]
    if len(partes) == 1:
        quien = quien_wpp(partes[0].nombre, al_inicio=True)
        lineas.append(f"{quien} te debe su parte: {_plata(montos[0], tx.moneda)}.")
    else:
        cada = [f"{quien_wpp(p.nombre)} {_plata(m, tx.moneda)}" for p, m in zip(partes, montos)]
        lineas.append(f"Te deben su parte: {_unir(cada)}.")
    return "\n".join(lineas)


# ---------------------------------------------------------------- qué gasto


def _ultimo_gasto(ctx: ContextoMensaje) -> Optional[Transaccion]:
    """El último gasto anotado por acá en los últimos 30 minutos (uno solo)."""
    mov, _motivo = _buscar_ultimo_movimiento_whatsapp(ctx.usuario.id, ctx.db)
    if isinstance(mov, (list, tuple)):
        mov = mov[0] if len(mov) == 1 else None
    if not isinstance(mov, Transaccion) or mov.tipo != TipoTransaccion.EGRESO:
        return None
    return mov


def _buscar_gasto(
    ctx: ContextoMensaje, nombre: Optional[str], monto: Optional[Decimal], hoy: date
) -> Optional[Transaccion]:
    """El gasto más nuevo que se llama así (y es de ese monto, si lo dijo)."""
    buscado = normalizar_texto(nombre or "")
    encontrados: list[Transaccion] = []
    for moneda in (Moneda.ARS, Moneda.USD):
        for c in gastos_para_vincular(
            ctx.db, ctx.usuario.id, moneda, hoy, CENTAVO, limite=CANDIDATOS
        ):
            if c["fecha"] > hoy:
                continue
            textos = (normalizar_texto(c.get("descripcion")), normalizar_texto(c.get("subcategoria_nombre")))
            if buscado and not any(buscado in t for t in textos):
                continue
            if monto is not None and Decimal(str(c["monto"])) != monto:
                continue
            encontrados.append(ctx.db.get(Transaccion, c["id"]))
            break
    return max(encontrados, key=lambda t: (t.fecha, t.fecha_creacion), default=None)


# ---------------------------------------------------------------- pedido


def _a_dict(partes: list[ParteEscrita]) -> list[dict]:
    return [{"nombre": p.nombre, "monto": str(p.monto) if p.monto is not None else None} for p in partes]


def _de_dict(datos: list[dict]) -> list[ParteEscrita]:
    return [
        ParteEscrita(nombre=d["nombre"], monto=Decimal(d["monto"]) if d.get("monto") else None)
        for d in datos
    ]


def _estado(tx: Transaccion, partes: list[ParteEscrita]) -> dict:
    return {
        "intent_origen": INTENT_ACCION, "accion": DIVIDIR, "datos_faltantes": [PASO],
        "transaccion_id": str(tx.id), "personas": _a_dict(partes),
    }


def _montos(tx: Transaccion, partes: list[ParteEscrita]) -> list[Decimal]:
    total = Decimal(str(tx.monto)).quantize(CENTAVO)
    _mia, montos = partes_del_gasto(total, [ParteGasto(p.nombre, p.monto) for p in partes])
    return montos


def manejar_dividir(ctx: ContextoMensaje, pedido: PedidoAccion, hoy: date) -> bool:
    """Propone dividir un gasto; False si primero hay que anotar el que viene en el mensaje."""
    if pedido.accion == DIVIDIR_SIN_NOMBRES:
        que = f"dividí {pedido.gasto} con Juan y Ana" if pedido.gasto else "dividilo con Juan y Ana"
        _guardar(ctx, TEXTO_CON_QUIEN.format(ejemplo=ejemplo_wpp(que)), None, "falta_dato_deuda")
        return True
    partes = [ParteEscrita(nombre_para_guardar(p.nombre), p.monto) for p in pedido.personas]
    if pedido.cabeza:
        ctx.mensaje_texto, ctx.dividir_con = pedido.cabeza, _a_dict(partes)
        return False
    if pedido.gasto is None and pedido.monto is None:
        propuesta = _buscar_propuesta_pendiente(
            ctx.usuario.id, ctx.db
        ) or _buscar_slot_filling_activo(ctx.usuario.id, ctx.db)
        if propuesta is not None:
            propuesta.entidades = {**(propuesta.entidades or {}), MARCA: _a_dict(partes)}
            ctx.db.commit()
            whatsapp_service.enviar_whatsapp(ctx.from_number, TEXTO_PRIMERO_CONFIRMA)
            return True
        tx = _ultimo_gasto(ctx)
        if tx is None:
            ejemplo = ejemplo_wpp("dividí la cena con Juan y Ana")
            _guardar(ctx, TEXTO_QUE_GASTO.format(ejemplo=ejemplo), None, "falta_dato_deuda")
            return True
    else:
        tx = _buscar_gasto(ctx, pedido.gasto, pedido.monto, hoy)
        if tx is None and pedido.gasto and pedido.monto is not None:
            # "dividí 60 mil de la cena con Juan": todavía no estaba anotado
            ctx.mensaje_texto = f"gasté {pedido.monto.normalize():f} en {pedido.gasto}"
            ctx.dividir_con = _a_dict(partes)
            return False
        if tx is None:
            ejemplo = ejemplo_wpp("gasté 60000 en la cena, dividilo con Juan y Ana")
            _guardar(ctx, TEXTO_NO_ENCONTRE.format(ejemplo=ejemplo), None, "falta_dato_deuda")
            return True
    try:
        gasto_repartible(ctx.db, tx)
        montos = _montos(tx, partes)
    except ErrorDeuda as e:
        _guardar(ctx, texto_error(e), None, "falta_dato_deuda")
        return True
    linea = f"{nombre_compra(tx)}: {_plata(tx.monto, tx.moneda)}{_cuando(tx.fecha, hoy)}."
    texto = f"{linea}\n{pregunta_reparto(partes, montos, tx.moneda)}"
    _guardar(ctx, texto, _estado(tx, partes))
    return True


def hacer_reparto(ctx: ContextoMensaje, conv: ConversacionWpp, estado: dict, hoy: date) -> bool:
    """Contestó que sí: el gasto baja a su parte y cada persona pasa a deberle la suya."""
    db, usuario, conv_id = ctx.db, ctx.usuario, conv.id
    partes = _de_dict(estado["personas"])
    try:
        tx = db.get(Transaccion, UUID(estado["transaccion_id"]))
        montos = _montos(tx, partes) if tx is not None else []
        reparto = repartir_gasto(
            db, usuario, UUID(estado["transaccion_id"]),
            [ParteGasto(p.nombre, p.monto) for p in partes], hoy=hoy,
        )
        texto = _texto_listo(tx, reparto.mi_parte, partes, montos)
        conv.accion_ejecutada = f"deuda:{reparto.deudas[0]}"
        emitir_evento_actualizacion(db, usuario.id, "billeteras")
        emitir_evento_actualizacion(db, usuario.id, "transacciones")
    except ErrorDeuda as e:
        db.rollback()
        conv = db.get(ConversacionWpp, conv_id)
        if conv is not None:
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "cancelada"
        texto = texto_error(e)
    _guardar(ctx, texto, None)
    return True


# ---------------------------------------------------------------- el gasto vino en el mensaje


def _marcadas(ctx: ContextoMensaje) -> list[ConversacionWpp]:
    limite = datetime.now(timezone.utc) - timedelta(minutes=PLAZO_DESHACER_CORREGIR_MINUTOS)
    filas = ctx.db.execute(
        select(ConversacionWpp)
        .where(ConversacionWpp.usuario_id == ctx.usuario.id, ConversacionWpp.fecha >= limite)
        .order_by(ConversacionWpp.fecha.desc(), ConversacionWpp.id.desc())
        .limit(10)
    ).scalars().all()
    return [c for c in filas if isinstance(c.entidades, dict) and c.entidades.get(MARCA)]


def _marcar(ctx: ContextoMensaje) -> None:
    """El gasto todavía no se anotó (falta la cuenta o un sí): queda pendiente en su mensaje."""
    conv = ctx.db.execute(
        select(ConversacionWpp)
        .where(ConversacionWpp.usuario_id == ctx.usuario.id, ConversacionWpp.wamid == ctx.wamid)
        .order_by(ConversacionWpp.fecha.desc(), ConversacionWpp.id.desc())
        .limit(1)
    ).scalars().first()
    if conv is not None:
        conv.entidades = {**(conv.entidades or {}), MARCA: ctx.dividir_con}
        ctx.db.commit()


def preguntar_reparto(ctx: ContextoMensaje, desde: datetime) -> tuple[Optional[str], Optional[dict]]:
    """
    Si el mensaje anotó el gasto que había que dividir: la pregunta (o un aviso) y su estado.
    Si todavía falta anotarlo, lo deja pendiente. (None, None) si no hay nada que dividir.
    """
    marcadas = _marcadas(ctx)
    if not ctx.dividir_con and not marcadas:
        return None, None
    gastos = ctx.db.execute(
        select(Transaccion).where(
            Transaccion.usuario_id == ctx.usuario.id,
            Transaccion.origen == OrigenTransaccion.IA_WPP,
            Transaccion.tipo == TipoTransaccion.EGRESO,
            Transaccion.movimiento_deuda_id.is_(None),
            Transaccion.anotacion_division_id.is_(None),
            cond_sin_cuota_hija(),
            Transaccion.fecha_creacion >= desde,
        )
    ).scalars().all()
    if not gastos:
        if ctx.dividir_con:
            _marcar(ctx)
        return None, None
    partes = _de_dict(ctx.dividir_con or marcadas[0].entidades[MARCA])
    for conv in marcadas:
        conv.entidades = {k: v for k, v in conv.entidades.items() if k != MARCA}
    ctx.db.commit()
    tx = gastos[0]
    if len(gastos) > 1:
        return f"Ojo: anoté {len(gastos)} gastos; decime cuál divido.", None
    if tx.tarjeta_id is not None or naturaleza(tx) is not Naturaleza.EGRESO:
        return TEXTO_CON_TARJETA, None
    try:
        gasto_repartible(ctx.db, tx)
        montos = _montos(tx, partes)
    except ErrorDeuda:
        return "Ojo: no lo pude dividir. Hacelo en miargentum.com", None
    return pregunta_reparto(partes, montos, tx.moneda), _estado(tx, partes)
