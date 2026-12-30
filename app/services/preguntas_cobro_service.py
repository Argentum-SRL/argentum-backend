"""Armado y respuesta de preguntas puntuales sobre cobros (paso S4)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Sequence
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.politica_notificaciones import aviso_activo
from app.models.billetera import Billetera, EstadoBilletera
from app.models.notificacion import TipoNotificacion
from app.models.respuesta_cobro import RespuestaCobro
from app.models.transaccion import Transaccion
from app.models.usuario import Usuario
from app.schemas.cobros import (
    AltaCobroOut,
    CobroPatchRequest,
    OpcionCobro,
    PreguntaOut,
    RespuestaPreguntaIn,
    RespuestaPreguntaOut,
)
from app.services import cobros_persona_service, mes_persona_service
from app.services.cobros_aprender_service import ParFuente, a_utc
from app.services.cobros_esperados_service import CobroEsperado
from app.services.cobros_persona_datos_service import ahora_utc, bloquear_usuario
from app.services.cobros_persona_lista_service import ItemArmado
from app.services.dashboard_service import sigue_al_cobro
from app.services.definiciones_service import condicion_ingreso
from app.services.preguntas_cobro_detectar_service import (
    ContextoPreguntas,
    _estado_respuesta_par,
    agrupar_cobros_en_turnos,
    buscar_cambio_fecha,
    buscar_cambio_monto,
    buscar_cobro_pendiente,
    buscar_ofrecer_modo,
    candidato_lista_saldo,
    cargar_contexto,
    emparejar_item,
    entro_plata_desde,
    esta_abierta,
    pendiente_de_clave,
    pendientes_moneda,
)
from app.services.respuestas_cobro_service import (
    DIAS_VOLVER_A_PREGUNTAR,
    buscar_o_crear_pregunta,
    clave_de_cobro,
    guardar_respuesta_clave,
)
from app.services.textos_avisos_web import (
    texto_opcion_cobro_lista,
    texto_pregunta_cambio_monto,
    texto_pregunta_cobro,
    texto_pregunta_cuales_entraron,
    texto_ultima_vez_cobro,
)
from app.utils.fecha import hoy_argentina

_PERIODO_POR_FORMA = {
    "semana": "Esta semana",
    "cada_14": "Esta quincena",
    "quincena": "Esta quincena",
}
_RESPUESTAS_COBRO = frozenset(
    {"si", "una_parte", "todavia_no", "no_este_mes", "ya_no"}
)
_RESPUESTAS_LISTA = frozenset({"marcados", "ninguno"})
_RESPUESTAS_MONTO = frozenset({"nuevo", "extra", "no_se"})
_RESPUESTAS_FECHA = frozenset({"si", "no", "nunca"})
_RESPUESTAS_MODO = frozenset({"si", "no"})
_RESPUESTAS_REPREGUNTA = frozenset({"si", "una_parte", "todavia_no", "no_entro"})


@dataclass(frozen=True)
class CobroQueFalta:
    """Cobro esperado (atrasado o próximo) que todavía no entró."""

    cobro_id: UUID
    nombre: str
    texto: str
    moneda: str
    fecha: date


def _botones_cobro(parcial: bool, forma: str) -> list[OpcionCobro]:
    periodo = _PERIODO_POR_FORMA.get(forma, "Este mes")
    no_mes = f"{periodo} no hay más" if parcial else f"{periodo} no cobro"
    return [
        OpcionCobro(valor="si", texto="Sí, anotarlo"),
        OpcionCobro(valor="una_parte", texto="Una parte"),
        OpcionCobro(valor="todavia_no", texto="Todavía no"),
        OpcionCobro(valor="no_este_mes", texto=no_mes),
        OpcionCobro(valor="ya_no", texto="Ya no lo cobro"),
    ]


def _botones_lista() -> list[OpcionCobro]:
    return [
        OpcionCobro(valor="marcados", texto="Listo"),
        OpcionCobro(valor="ninguno", texto="Ninguno"),
    ]


def _botones_cambio_monto() -> list[OpcionCobro]:
    return [
        OpcionCobro(valor="nuevo", texto="Es lo nuevo"),
        OpcionCobro(valor="extra", texto="Hubo algo extra"),
        OpcionCobro(valor="no_se", texto="No sé"),
    ]


def _botones_cambio_fecha() -> list[OpcionCobro]:
    return [
        OpcionCobro(valor="si", texto="Sí"),
        OpcionCobro(valor="no", texto="No"),
        OpcionCobro(valor="nunca", texto="No me lo preguntes más"),
    ]


def _botones_ofrecer_modo() -> list[OpcionCobro]:
    return [
        OpcionCobro(valor="si", texto="Sí"),
        OpcionCobro(valor="no", texto="Dejarlo como está"),
    ]


def obtener_pregunta(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
    commit: bool = True,
    solo_cobro: bool = False,
) -> PreguntaOut | None:
    """Devuelve la primera pregunta vigente sobre cobros, o None si no corresponde."""
    if not aviso_activo(db, usuario.id, TipoNotificacion.PREGUNTA_COBRO):
        return None

    ref_hoy = hoy or hoy_argentina()
    ctx = cargar_contexto(db, usuario, ref_hoy)
    if ctx is None:
        return None

    ahora = ahora_utc()

    # 1a. Lista de cobros tras ajuste de saldo (E3)
    lista_saldo = candidato_lista_saldo(db, usuario, ctx, ref_hoy)
    if lista_saldo is not None:
        if solo_cobro:
            return None
        moneda, clave, grupos = lista_saldo
        fila = buscar_o_crear_pregunta(
            db, usuario.id, "cobro", clave, ahora, commit=commit
        )
        texto, detalle = texto_pregunta_cuales_entraron()
        opciones = [
            OpcionCobro(
                valor=g.clave,
                texto=texto_opcion_cobro_lista(
                    g.principal.nombre, g.fecha, g.monto, moneda
                ),
            )
            for g in grupos
        ]
        return PreguntaOut(
            id=fila.id,
            tipo="cobro",
            texto=texto,
            detalle=detalle,
            botones=_botones_lista(),
            varias=True,
            opciones=opciones,
        )

    # 1b. "¿Ya cobraste?" (E2)
    cand_cobro = buscar_cobro_pendiente(db, usuario, ctx, ref_hoy)
    if cand_cobro is not None:
        if cand_cobro.fila_existente is not None:
            fila = cand_cobro.fila_existente
            if cand_cobro.reabrir:
                ahora_reabrir = ahora
                if fila.respondida_en is not None and ahora_reabrir <= a_utc(
                    fila.respondida_en
                ):
                    ahora_reabrir = a_utc(fila.respondida_en) + timedelta(
                        microseconds=1
                    )
                fila.preguntada_en = ahora_reabrir
                fila.volver_a_preguntar = None
                if commit:
                    db.commit()
                    db.refresh(fila)
                else:
                    db.flush()
        else:
            fila = buscar_o_crear_pregunta(
                db, usuario.id, "cobro", cand_cobro.clave, ahora, commit=commit
            )
        texto, detalle = texto_pregunta_cobro(
            cand_cobro.principal.nombre,
            cand_cobro.fecha,
            cand_cobro.monto,
            cand_cobro.moneda,
            parcial=cand_cobro.parcial,
        )
        return PreguntaOut(
            id=fila.id,
            tipo="cobro",
            texto=texto,
            detalle=detalle,
            botones=_botones_cobro(cand_cobro.parcial, cand_cobro.principal.forma),
        )

    if solo_cobro:
        return None

    # 2. Cambio de monto (E4)
    cand_monto = buscar_cambio_monto(ctx, ref_hoy)
    if cand_monto is not None:
        clave, it, f_ult, m_ult = cand_monto
        fila = buscar_o_crear_pregunta(
            db, usuario.id, "cambio_monto", clave, ahora, commit=commit
        )
        texto, detalle = texto_pregunta_cambio_monto(
            it.nombre, f_ult, m_ult, it.moneda
        )
        return PreguntaOut(
            id=fila.id,
            tipo="cambio_monto",
            texto=texto,
            detalle=detalle,
            botones=_botones_cambio_monto(),
        )

    # 3. Cambio de fecha (E5)
    cand_fecha = buscar_cambio_fecha(ctx, ref_hoy)
    if cand_fecha is not None:
        fila = buscar_o_crear_pregunta(
            db, usuario.id, "cambio_fecha", cand_fecha.clave, ahora, commit=commit
        )
        return PreguntaOut(
            id=fila.id,
            tipo="cambio_fecha",
            texto=cand_fecha.texto,
            detalle=None,
            botones=_botones_cambio_fecha(),
        )

    # 4. Ofrecer el modo (E6)
    cand_modo = buscar_ofrecer_modo(db, usuario, ctx, ref_hoy)
    if cand_modo is not None:
        _mayor, texto, detalle = cand_modo
        fila = buscar_o_crear_pregunta(
            db, usuario.id, "ofrecer_modo", "modo", ahora, commit=commit
        )
        return PreguntaOut(
            id=fila.id,
            tipo="ofrecer_modo",
            texto=texto,
            detalle=detalle,
            botones=_botones_ofrecer_modo(),
        )

    return None


def _ultima_billetera_activa(
    db: Session,
    usuario_id: UUID,
    moneda: str,
    par: ParFuente | None,
    hoy: date,
) -> UUID | None:
    """Billetera del último ingreso de esa fuente en una cuenta activa, o None."""
    cat_uuid = UUID(par[0]) if par and par[0] else None
    sub_uuid = UUID(par[1]) if par and par[1] else None
    cond = condicion_ingreso(
        usuario_id=usuario_id,
        desde=hoy - timedelta(days=800),
        hasta=hoy,
        moneda=moneda,
        hoy=hoy,
    )
    q = (
        db.query(Transaccion.billetera_id)
        .join(Billetera, Transaccion.billetera_id == Billetera.id)
        .filter(cond, Billetera.estado == EstadoBilletera.ACTIVA)
    )
    if cat_uuid is None:
        q = q.filter(Transaccion.categoria_id.is_(None))
    else:
        q = q.filter(Transaccion.categoria_id == cat_uuid)
    if sub_uuid is None:
        q = q.filter(Transaccion.subcategoria_id.is_(None))
    else:
        q = q.filter(Transaccion.subcategoria_id == sub_uuid)
    fila = (
        q.order_by(Transaccion.fecha.desc(), Transaccion.fecha_creacion.desc())
        .first()
    )
    return fila[0] if fila is not None else None


def _ultimo_monto_item(item: ItemArmado, hoy: date) -> Decimal | None:
    """Monto del último cobro (o turno) del ítem para 'La última vez: $X.'."""
    ventana = 3 if item.forma in ("semana", "cada_14") else 7
    turnos = agrupar_cobros_en_turnos(item.cobros, ventana, hoy)
    if turnos:
        return turnos[-1][1]
    if item.tipico is not None and item.tipico > Decimal("0"):
        return item.tipico
    return None


def _armar_alta(
    db: Session,
    usuario: Usuario,
    moneda: str,
    pend: CobroEsperado,
    item: ItemArmado,
    principal: ItemArmado,
    hoy: date,
) -> AltaCobroOut:
    par = pend.par
    cat_uuid = UUID(par[0]) if par and par[0] else None
    sub_uuid = UUID(par[1]) if par and par[1] else None
    billetera_id = _ultima_billetera_activa(db, usuario.id, moneda, par, hoy)
    ultimo_m = _ultimo_monto_item(item, hoy)
    ultima_vez = (
        texto_ultima_vez_cobro(ultimo_m, moneda)
        if ultimo_m is not None and ultimo_m > Decimal("0")
        else None
    )
    return AltaCobroOut(
        categoria_id=cat_uuid,
        subcategoria_id=sub_uuid,
        moneda=moneda,
        billetera_id=billetera_id,
        fecha=pend.fecha,
        nombre=principal.nombre,
        ultima_vez=ultima_vez,
    )


def _guardar_en_partes_grupo(
    db: Session,
    usuario: Usuario,
    ctx: ContextoPreguntas,
    moneda: str,
    principal: ItemArmado,
    partes: Sequence[ItemArmado],
    clave_principal: str,
    respuesta: str,
    ahora: datetime,
    volver: date | None,
    hoy: date,
) -> None:
    """Replica la misma respuesta en cada parte pendiente del grupo con fecha <= hoy + 7."""
    if not partes:
        return
    ids_grupo = {principal.id, *(pt.id for pt in partes)}
    hasta_7 = hoy + timedelta(days=7)
    pends = pendientes_moneda(db, usuario, moneda, hoy, hasta_7, mirar_ajustes=True)
    for pend in pends:
        if pend.fecha > hasta_7:
            continue
        item_p = emparejar_item(pend, moneda, ctx)
        if item_p is None or item_p.id not in ids_grupo:
            continue
        clave_p = clave_de_cobro(moneda, pend.par, pend.fecha)
        if clave_p == clave_principal:
            continue
        guardar_respuesta_clave(
            db,
            usuario.id,
            "cobro",
            clave_p,
            respuesta,
            ahora,
            volver_a_preguntar=volver,
        )


def _validar_opcion(fila: RespuestaCobro, respuesta: str) -> None:
    """Valida que `respuesta` pertenezca a los botones del tipo de pregunta."""
    if fila.tipo == "cobro":
        validas = (
            _RESPUESTAS_LISTA
            if fila.clave.startswith("saldo|")
            else _RESPUESTAS_COBRO
        )
    elif fila.tipo == "cambio_monto":
        validas = _RESPUESTAS_MONTO
    elif fila.tipo == "cambio_fecha":
        validas = _RESPUESTAS_FECHA
    else:
        validas = _RESPUESTAS_MODO
    if respuesta not in validas:
        raise HTTPException(status_code=400, detail="Elegí una de las opciones.")


def nombre_de_pregunta(
    db: Session, usuario: Usuario, pregunta_id: UUID, hoy: date | None = None
) -> str | None:
    """Nombre del cobro por el que pregunta esa fila, o None si ya no se espera. Solo lectura."""
    ref_hoy = hoy or hoy_argentina()
    fila = db.get(RespuestaCobro, pregunta_id)
    if fila is None or fila.usuario_id != usuario.id or fila.tipo != "cobro":
        return None
    ctx = cargar_contexto(db, usuario, ref_hoy)
    encontrado = (
        pendiente_de_clave(db, usuario, ctx, fila.clave, ref_hoy) if ctx is not None else None
    )
    return encontrado[3].nombre if encontrado is not None else None


def _pendientes_por_principal(
    db: Session,
    usuario: Usuario,
    hoy: date,
    moneda: str | None = None,
    dias: int = 7,
) -> dict[
    UUID,
    tuple[str, CobroEsperado, ItemArmado, ItemArmado, RespuestaCobro | None],
]:
    """Devuelve el turno pendiente más viejo por cobro principal (hasta hoy + dias)."""
    ctx = cargar_contexto(db, usuario, hoy)
    if ctx is None:
        return {}

    monedas = (moneda,) if moneda else ("ARS", "USD")
    hasta = hoy + timedelta(days=dias)
    por_princ: dict[
        UUID,
        tuple[str, CobroEsperado, ItemArmado, ItemArmado, RespuestaCobro | None],
    ] = {}
    for mon in monedas:
        pends = pendientes_moneda(db, usuario, mon, hoy, hasta)
        for pend in pends:
            if pend.fecha > hasta:
                continue
            item = emparejar_item(pend, mon, ctx)
            if item is None:
                continue
            principal, _partes = ctx.grupo_por_item.get(item.id, (item, []))
            if principal.estado != "activo":
                continue
            margen = min(7, pend.tolerancia)
            estado_r, fila_r = _estado_respuesta_par(
                ctx.respuestas, mon, pend.par, pend.fecha, margen, hoy
            )
            if (
                estado_r == "bloqueada"
                and fila_r is not None
                and fila_r.respuesta == "no_este_mes"
            ):
                continue
            prev = por_princ.get(principal.id)
            if prev is None or (pend.fecha, -pend.monto) < (
                prev[1].fecha,
                -prev[1].monto,
            ):
                por_princ[principal.id] = (mon, pend, item, principal, fila_r)
    return por_princ


def cobros_que_faltan(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
    moneda: str | None = None,
    dias: int = 7,
) -> list[CobroQueFalta]:
    """Lista de cobros activos que faltan entrar hasta hoy + `dias`. Solo lectura."""
    ref_hoy = hoy or hoy_argentina()
    por_princ = _pendientes_por_principal(db, usuario, ref_hoy, moneda=moneda, dias=dias)
    salida = [
        CobroQueFalta(
            cobro_id=principal.id,
            nombre=principal.nombre,
            texto=principal.texto,
            moneda=mon,
            fecha=pend.fecha,
        )
        for mon, pend, _item, principal, _fila_r in por_princ.values()
    ]
    salida.sort(key=lambda c: (c.fecha, c.nombre, str(c.cobro_id)))
    return salida


def alta_del_cobro(
    db: Session,
    usuario: Usuario,
    cobro_id: UUID,
    respuesta: str,
    hoy: date | None = None,
) -> AltaCobroOut | None:
    """Devuelve el alta del cobro elegido (contesta su pregunta si ya venció). Sin commit."""
    ref_hoy = hoy or hoy_argentina()
    por_princ = _pendientes_por_principal(db, usuario, ref_hoy, moneda=None, dias=7)
    encontrado = por_princ.get(cobro_id)
    if encontrado is None:
        return None
    mon, pend, item, principal, fila_r = encontrado
    if pend.fecha <= ref_hoy:
        fila = (
            fila_r
            if fila_r is not None
            else buscar_o_crear_pregunta(
                db,
                usuario.id,
                "cobro",
                clave_de_cobro(mon, pend.par, pend.fecha),
                ahora_utc(),
                commit=False,
            )
        )
        alta = responder(
            db,
            usuario,
            fila.id,
            RespuestaPreguntaIn(respuesta=respuesta),
            hoy=ref_hoy,
            commit=False,
        ).alta
        if alta is None and respuesta in ("si", "una_parte"):
            return _armar_alta(db, usuario, mon, pend, item, principal, ref_hoy)
        return alta
    return _armar_alta(db, usuario, mon, pend, item, principal, ref_hoy)


def responder(
    db: Session,
    usuario: Usuario,
    pregunta_id: UUID,
    body: RespuestaPreguntaIn,
    hoy: date | None = None,
    commit: bool = True,
) -> RespuestaPreguntaOut:
    """Registra la respuesta del usuario a una pregunta de cobro y aplica su efecto."""
    ref_hoy = hoy or hoy_argentina()
    bloquear_usuario(db, usuario)

    fila = (
        db.execute(
            select(RespuestaCobro)
            .where(RespuestaCobro.id == pregunta_id)
            .execution_options(populate_existing=True)
        )
        .scalar_one_or_none()
    )
    if fila is None or fila.usuario_id != usuario.id:
        raise HTTPException(status_code=404, detail="Esa pregunta ya no está.")

    _validar_opcion(fila, body.respuesta)

    ctx = cargar_contexto(db, usuario, ref_hoy)

    # Ya contestada y no reabierta: idempotente, no aplica nada.
    if not esta_abierta(fila, ref_hoy):
        if (
            ctx is not None
            and fila.tipo == "cobro"
            and not fila.clave.startswith("saldo|")
            and fila.respuesta in ("si", "una_parte")
        ):
            encontrado = pendiente_de_clave(db, usuario, ctx, fila.clave, ref_hoy)
            if encontrado is not None:
                mon, pend, item, principal, _partes = encontrado
                return RespuestaPreguntaOut(
                    alta=_armar_alta(db, usuario, mon, pend, item, principal, ref_hoy)
                )
        return RespuestaPreguntaOut(alta=None)

    if ctx is None:
        raise HTTPException(status_code=409, detail="Esa pregunta ya no está.")

    es_segunda = fila.respuesta is not None
    ahora = max(ahora_utc(), a_utc(fila.preguntada_en))
    alta: AltaCobroOut | None = None
    terminado: UUID | None = None

    if fila.tipo == "cobro" and fila.clave.startswith("saldo|"):
        partes_cl = fila.clave.split("|")
        mon_saldo = partes_cl[1].upper() if len(partes_cl) >= 2 else "ARS"
        lista_saldo = candidato_lista_saldo(
            db,
            usuario,
            ctx,
            ref_hoy,
            moneda_forzada=mon_saldo,
            permitir_clave_abierta=fila.clave,
        )
        if lista_saldo is None:
            raise HTTPException(status_code=409, detail="Ese cobro ya está anotado.")
        mon_s, _cl_s, grupos = lista_saldo
        claves_validas = {g.clave for g in grupos}
        marcados_set = set(body.marcados) if body.respuesta == "marcados" else set()
        if body.respuesta == "marcados" and not marcados_set.issubset(claves_validas):
            raise HTTPException(status_code=400, detail="Elegí una de las opciones.")

        fila.respuesta = body.respuesta
        fila.respondida_en = ahora
        fila.volver_a_preguntar = None
        db.flush()

        volver_no = ref_hoy + timedelta(days=DIAS_VOLVER_A_PREGUNTAR)
        for g in grupos:
            resp_g = "entro" if g.clave in marcados_set else "no_entro"
            volver_g = None if resp_g == "entro" else volver_no
            guardar_respuesta_clave(
                db,
                usuario.id,
                "cobro",
                g.clave,
                resp_g,
                ahora,
                volver_a_preguntar=volver_g,
            )
            _guardar_en_partes_grupo(
                db,
                usuario,
                ctx,
                mon_s,
                g.principal,
                g.partes,
                g.clave,
                resp_g,
                ahora,
                volver_g,
                ref_hoy,
            )

    elif fila.tipo == "cobro":
        encontrado = pendiente_de_clave(db, usuario, ctx, fila.clave, ref_hoy)
        if encontrado is None:
            if entro_plata_desde(ctx, fila.clave):
                raise HTTPException(status_code=409, detail="Ese cobro ya está anotado.")
            raise HTTPException(status_code=409, detail="Esa pregunta ya no está.")
        mon, pend, item, principal, partes = encontrado

        volver = (
            ref_hoy + timedelta(days=DIAS_VOLVER_A_PREGUNTAR)
            if (not es_segunda and body.respuesta in _RESPUESTAS_REPREGUNTA)
            else None
        )
        fila.respuesta = body.respuesta
        fila.respondida_en = ahora
        fila.volver_a_preguntar = volver
        db.flush()

        _guardar_en_partes_grupo(
            db,
            usuario,
            ctx,
            mon,
            principal,
            partes,
            fila.clave,
            body.respuesta,
            ahora,
            volver,
            ref_hoy,
        )

        if body.respuesta in ("si", "una_parte"):
            alta = _armar_alta(db, usuario, mon, pend, item, principal, ref_hoy)
        elif body.respuesta == "ya_no":
            cobros_persona_service.editar_cobro(
                db,
                usuario,
                principal.id,
                CobroPatchRequest(estado="terminado"),
                hoy=ref_hoy,
                commit=False,
            )
            terminado = principal.id

    elif fila.tipo == "cambio_monto":
        fila.respuesta = body.respuesta
        fila.respondida_en = ahora
        fila.volver_a_preguntar = None
        db.flush()

    elif fila.tipo == "cambio_fecha":
        cand_cf = buscar_cambio_fecha(ctx, ref_hoy, clave_buscada=fila.clave)
        if cand_cf is None:
            raise HTTPException(status_code=409, detail="Esa pregunta ya no está.")
        fila.respuesta = body.respuesta
        fila.respondida_en = ahora
        fila.volver_a_preguntar = None
        db.flush()
        if body.respuesta == "si":
            forma_n, regla_n, ajuste_n, desde_n, hasta_n, dia_sem_n = cand_cf.propuesta
            cobros_persona_service.editar_cobro(
                db,
                usuario,
                cand_cf.fila_cobro.id,
                CobroPatchRequest(
                    forma=forma_n,
                    regla=regla_n,
                    ajuste=ajuste_n,
                    desde_dia=desde_n,
                    hasta_dia=hasta_n,
                    dia_semana=dia_sem_n,
                ),
                hoy=ref_hoy,
                commit=False,
            )

    elif fila.tipo == "ofrecer_modo":
        cand_modo = buscar_ofrecer_modo(db, usuario, ctx, ref_hoy)
        if cand_modo is None:
            raise HTTPException(status_code=409, detail="Esa pregunta ya no está.")
        mayor, _txt, _det = cand_modo
        fila.respuesta = body.respuesta
        fila.respondida_en = ahora
        fila.volver_a_preguntar = None
        db.flush()
        if body.respuesta == "si":
            cobros_persona_service.editar_cobro(
                db,
                usuario,
                mayor.id,
                CobroPatchRequest(arranca_mes=True),
                hoy=ref_hoy,
                commit=False,
            )

    if sigue_al_cobro(usuario):
        mes_persona_service.revisar(db, usuario, hoy=ref_hoy, commit=False)

    if commit:
        db.commit()
    else:
        db.flush()
    return RespuestaPreguntaOut(alta=alta, terminado=terminado)
