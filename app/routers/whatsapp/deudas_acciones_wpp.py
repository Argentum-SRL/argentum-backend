"""
Lo demás de deudas por WhatsApp (7.1 T6b), sin IA y con los mismos servicios que la web:

- Responder a un recordatorio o saldar sin decir el monto ("ya me devolvió", "ya le devolví a
  Juan", "ya lo pagué"): busca qué falta (primero lo que el bot recordó) y propone el total con la
  misma pregunta de deudas_wpp. Lo que sale solo (cuotas de préstamos, adelanto, cuotas sin
  tarjeta) no se anota: avisa que no hace falta.
- Perdonar, en los dos sentidos.
- Anotar una deuda que ya venía ("Juan me debe 20 mil"), sin mover ninguna cuenta.
- Préstamo: pagar una cuota atrasada, avisar que una cuota no se pagó, cambiar la cuota por la
  real y cancelarlo antes.

Si no hay una deuda que corresponda, el mensaje sigue su camino. Con más de una posible, pregunta
cuál con una lista. Las respuestas de dividir un gasto, "¿Qué era?" y el descubierto también
entran por manejar_respuesta. Textos: REGLAS_TEXTOS_WHATSAPP.md D24.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select

from app.core.entidades import entidad_de_texto
from app.core.reglas_texto_wpp import ejemplo_wpp
from app.models.billetera import Billetera
from app.models.conversacion_wpp import ConversacionWpp
from app.models.deuda import Deuda, SentidoDeuda, TipoDeuda, TipoMovimientoDeuda
from app.models.notificacion import Notificacion, TipoNotificacion
from app.routers.whatsapp import deudas_cobro_wpp, deudas_preguntas_wpp, deudas_reparto_wpp
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.cuentas_wpp import nombre_wpp
from app.routers.whatsapp.db_lookups import (
    _buscar_propuesta_pendiente,
    _buscar_slot_filling_activo,
)
from app.routers.whatsapp.detectors import _es_cancelacion, _es_confirmacion, _es_saludo
from app.routers.whatsapp.deudas_texto_acciones_wpp import (
    CANCELAR_PRESTAMO,
    CUOTA_REAL,
    DE_PRESTAMO,
    DIVIDIR,
    DIVIDIR_SIN_NOMBRES,
    LE_DEBO,
    ME_DEBE,
    ME_PERDONARON,
    NO_PAGUE_CUOTA,
    PAGUE_CUOTA,
    PERDONAR,
    YA_COBRE,
    YA_DEVOLVI,
    YA_PAGUE,
    PedidoAccion,
    leer_accion,
)
from app.routers.whatsapp.deudas_texto_wpp import (
    PedidoDeuda,
    nombre_para_guardar,
    quien_wpp,
    separar_cuenta,
)
from app.routers.whatsapp.deudas_wpp import (
    INTENT_ACCION,
    TEXTO_NO,
    TEXTO_NUMERO_FUERA,
    _cuando,
    _cuentas,
    _guardar,
    _moneda,
    _plata,
    _resolver,
    linea_negativo,
    proponer_pedido,
    texto_error,
)
from app.services.deudas import DeudaResumen, PagoPendiente, resumen_deudas
from app.services.deudas.altas import crear_deuda_persona
from app.services.deudas.edicion import informar_cuota_real
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.nombres import clave_de_persona
from app.services.deudas.pagos import (
    cancelar_antes,
    marcar_no_pagada,
    obtener_deuda,
    registrar_pago,
    saldo_a,
)
from app.services.deudas.perdon import perdonar
from app.services.deudas.te_deben import prestar
from app.services.evento_service import emitir_evento_actualizacion
from app.utils.fecha import hoy_argentina

CERO = Decimal("0")
DIAS_PENDIENTES = 30
DIAS_RECORDADO = 10
OPCIONES_MAXIMAS = 9
DIFERENCIA_CUOTA = Decimal("0.01")  # 1%: menos que eso es la misma cuota (el IVA baja mes a mes)

PASO_ELEGIR = "elegir_deuda"
PASO_CONFIRMAR = "confirmar_accion_deuda"

_RX_FAMILIA = (
    r"\b(?:mama|papa|mis? viej[oa]s?|mis? padres|abuel[oa]s?|hij[oa]s?|herman[oa]s?|ti[oa]s?|"
    r"prim[oa]s?|suegr[oa]s?|cunad[oa]s?|sobrin[oa]s?|niet[oa]s?|mi (?:mujer|marido|espos[oa]))\b"
)

TEXTO_CUAL = {
    YA_COBRE: "¿Quién te devolvió?",
    YA_DEVOLVI: "¿A quién le devolviste?",
    YA_PAGUE: "¿Cuál pagaste?",
    PERDONAR: "¿Cuál perdonaste?",
    ME_PERDONARON: "¿Cuál te perdonaron?",
    "prestamo": "¿Qué préstamo?",
}
TEXTO_FALTA_MONTO = "No lo tenía anotado. Decime cuánto fue, así: {ejemplo}."
TEXTO_NADA_CON = "No tenés nada anotado con {persona}."
TEXTO_RESUMEN = "El pago del resumen se carga en miargentum.com, no por acá."
TEXTO_TODO_EL_RESTO = "Se perdona todo lo que falta."


# ---------------------------------------------------------------- nombres y lectura de la base


def _de_deuda(nombre: str, tipo: Any) -> str:
    """"tu préstamo de Galicia", "tu préstamo personal" o "tu adelanto de sueldo de Galicia"."""
    valor = tipo.value if hasattr(tipo, "value") else str(tipo)
    if valor == TipoDeuda.ADELANTO_SUELDO.value:
        return "tu adelanto de sueldo" if nombre == "Sueldo" else f"tu adelanto de sueldo de {nombre}"
    if re.match(r"^(pr[eé]stamo|cr[eé]dito)\b", nombre, flags=re.IGNORECASE):
        return f"tu {nombre[:1].lower()}{nombre[1:]}"
    return f"tu préstamo de {nombre}"


def _recordados(ctx: ContextoMensaje, hoy: date) -> list[dict]:
    """Los vencimientos que el bot ya le recordó por acá en los últimos días, sin repetir."""
    desde = datetime.now(timezone.utc) - timedelta(days=DIAS_RECORDADO)
    filas = ctx.db.execute(
        select(Notificacion)
        .where(
            Notificacion.usuario_id == ctx.usuario.id,
            Notificacion.tipo == TipoNotificacion.CUOTA_VENCE,
            Notificacion.enviada_whatsapp.is_(True),
            Notificacion.created_at >= desde,
        )
        .order_by(Notificacion.created_at.desc())
    ).scalars().all()
    vistos: dict[tuple, dict] = {}
    for n in filas:
        datos = n.datos_template.get("recordatorio") if isinstance(n.datos_template, dict) else None
        if not isinstance(datos, dict) or not datos.get("fecha"):
            continue
        clave = (
            datos.get("tipo"), datos.get("deuda_id") or datos.get("cuota_id") or datos.get("nombre"),
            datos.get("numero_cuota"), datos["fecha"],
        )
        vistos.setdefault(clave, datos)
    return list(vistos.values())


def _fue_recordado(p: PagoPendiente, recordados: list[dict]) -> bool:
    return any(
        d.get("deuda_id") == str(p.deuda_id) and d.get("numero_cuota") == p.numero_cuota
        and d["fecha"] == p.fecha.isoformat()
        for d in recordados
    )


# ---------------------------------------------------------------- preguntar y elegir


def _estado(accion: str, paso: str, **datos: Any) -> dict:
    return {"intent_origen": INTENT_ACCION, "accion": accion, "datos_faltantes": [paso], **datos}


def _proponer(ctx: ContextoMensaje, texto: str, accion: str, **datos: Any) -> bool:
    _guardar(ctx, texto, _estado(accion, PASO_CONFIRMAR, **datos))
    return True


def _elegir_o_seguir(ctx: ContextoMensaje, opciones: list[dict], cual: str, hoy: date) -> bool:
    """Una sola opción sigue directo; con varias pregunta cuál."""
    if len(opciones) == 1:
        return _seguir(ctx, opciones[0], hoy)
    opciones = opciones[:OPCIONES_MAXIMAS]
    lineas = [TEXTO_CUAL[cual]] + [f"{i}. {op['texto']}" for i, op in enumerate(opciones, 1)]
    _guardar(ctx, "\n".join(lineas), _estado("elegir", PASO_ELEGIR, opciones=opciones))
    return True


def _seguir(ctx: ContextoMensaje, op: dict, hoy: date) -> bool:
    """Propone (o avisa) sobre la deuda elegida."""
    if op["tipo"] == "info":
        _guardar(ctx, op["mensaje"], None, "consulta_deudas")
        return True
    deuda = obtener_deuda(ctx.db, ctx.usuario.id, UUID(op["deuda_id"]))
    return _PROPONER[op["tipo"]](ctx, deuda, op, hoy)


# ---------------------------------------------------------------- "ya me devolvió", "ya lo pagué"


def _opcion_saldar(r_id: UUID, nombre: str, monto: Decimal, moneda: str, cobrar: bool,
                   pedido: PedidoAccion, cuenta: Optional[str]) -> dict:
    quien = quien_wpp(nombre, al_inicio=True)
    texto = f"{quien} {_plata(monto, moneda)}"
    return {
        "tipo": "saldar", "deuda_id": str(r_id), "texto": texto, "monto": str(monto),
        "cobrar": cobrar, "cuenta": cuenta,
        "fecha": pedido.fecha.isoformat() if pedido.fecha else None,
    }


def _opcion_cuota(p: PagoPendiente, hoy: date) -> dict:
    de = _de_deuda(p.nombre, p.tipo)
    monto = _plata(p.monto, p.moneda, centavos=True)
    es_adelanto = p.tipo == TipoDeuda.ADELANTO_SUELDO.value
    texto = f"Adelanto de sueldo de {p.nombre}" if es_adelanto else f"Cuota {p.numero_cuota} de {p.nombre} {monto}"
    if p.atrasado:
        return {"tipo": PAGUE_CUOTA, "deuda_id": str(p.deuda_id), "numero": p.numero_cuota, "texto": texto}
    cuando = _cuando(p.fecha, hoy) or " hoy"
    if es_adelanto:
        mensaje = f"No hace falta que lo anotes: {de} se descuenta solo{cuando}."
    else:
        mensaje = f"No hace falta que la anotes: la cuota {p.numero_cuota} de {de} sale sola{cuando}."
    return {"tipo": "info", "texto": texto, "mensaje": mensaje}


def _opcion_de_aviso(datos: dict, hoy: date) -> Optional[dict]:
    """Cuota sin tarjeta o resumen de tarjeta que el bot recordó y todavía no pasó."""
    fecha = date.fromisoformat(datos["fecha"])
    if fecha < hoy:
        return None
    nombre = str(datos.get("nombre") or "")
    if datos.get("tipo") == "cuota":
        cuando = _cuando(fecha, hoy) or " hoy"
        numero = datos.get("numero_cuota")
        return {
            "tipo": "info", "texto": f"Cuota {numero} de {nombre}",
            "mensaje": f"No hace falta que la anotes: la cuota {numero} de {nombre} sale sola{cuando}.",
        }
    if datos.get("tipo") == "resumen_tarjeta":
        return {"tipo": "info", "texto": f"Resumen de {nombre}", "mensaje": TEXTO_RESUMEN}
    return None


def _saldar_sin_nombre(ctx: ContextoMensaje, pedido: PedidoAccion, hoy: date) -> bool:
    db, uid = ctx.db, ctx.usuario.id
    if _buscar_propuesta_pendiente(uid, db) or _buscar_slot_filling_activo(uid, db):
        return False
    res = resumen_deudas(db, uid, hoy=hoy, horizonte_dias=DIAS_PENDIENTES)
    recordados = _recordados(ctx, hoy)
    lado = SentidoDeuda.TE_DEBEN.value if pedido.accion == YA_COBRE else SentidoDeuda.DEBES.value
    pend = [
        p for p in res.pagos_proximos
        if p.grupo_id is None and p.sentido == lado and p.monto > CERO
        and (pedido.accion != YA_DEVOLVI or p.tipo == TipoDeuda.PERSONA.value)
    ]
    vistos = [p for p in pend if _fue_recordado(p, recordados)]
    avisos = [_opcion_de_aviso(d, hoy) for d in recordados] if pedido.accion == YA_PAGUE else []
    avisos = [a for a in avisos if a is not None]
    if vistos or avisos:
        pend = vistos
    opciones = [
        _opcion_saldar(p.deuda_id, p.nombre, p.monto, p.moneda, pedido.accion == YA_COBRE, pedido, None)
        if p.tipo == TipoDeuda.PERSONA.value else _opcion_cuota(p, hoy)
        for p in pend
    ] + avisos
    if not opciones:
        return False
    return _elegir_o_seguir(ctx, opciones, pedido.accion, hoy)


def _de_persona(lista: list[DeudaResumen], persona: str) -> list[DeudaResumen]:
    clave = clave_de_persona(persona)
    return [
        r for r in lista
        if r.grupo_id is None
        and r.tipo == TipoDeuda.PERSONA.value
        and r.saldo > CERO
        and clave_de_persona(r.nombre) == clave
    ]


def _manejar_saldado(ctx: ContextoMensaje, pedido: PedidoAccion, hoy: date) -> bool:
    if pedido.persona is None:
        return _saldar_sin_nombre(ctx, pedido, hoy)
    cobrar = pedido.accion == YA_COBRE
    res = resumen_deudas(ctx.db, ctx.usuario.id, hoy=hoy)
    lista = res.te_deben if cobrar else res.debes
    persona, cuenta = pedido.persona, None
    items = _de_persona(lista, persona)
    if not items:  # "ya me devolvió Juan en efectivo"
        todas = _cuentas(ctx.db, ctx.usuario.id, _moneda("ARS")) + _cuentas(
            ctx.db, ctx.usuario.id, _moneda("USD")
        )
        persona, cuenta = separar_cuenta(
            persona.split(), lambda t: _resolver(t, todas) is not None
        )
        items = _de_persona(lista, persona) if cuenta else []
    if not items:
        if not pedido.nombra_deuda:
            return False
        nombre = pedido.persona
        frase = f"{nombre} me devolvió 20000" if cobrar else f"le devolví 20000 a {nombre}"
        _guardar(ctx, TEXTO_FALTA_MONTO.format(ejemplo=ejemplo_wpp(frase)), None, "falta_dato_deuda")
        return True
    opciones = [
        _opcion_saldar(r.id, r.nombre, r.saldo, r.moneda, cobrar, pedido, cuenta) for r in items
    ]
    return _elegir_o_seguir(ctx, opciones, pedido.accion, hoy)


def _proponer_saldar(ctx: ContextoMensaje, deuda: Deuda, op: dict, hoy: date) -> bool:
    return proponer_pedido(
        ctx,
        PedidoDeuda(
            accion="cobrar" if op["cobrar"] else "devolver",
            monto=Decimal(op["monto"]),
            moneda=getattr(deuda.moneda, "value", str(deuda.moneda)),
            persona=deuda.nombre,
            lugar=op.get("cuenta"),
            fecha=date.fromisoformat(op["fecha"]) if op.get("fecha") else None,
        ),
        hoy,
    )


# ---------------------------------------------------------------- perdonar


def _manejar_perdon(ctx: ContextoMensaje, pedido: PedidoAccion, hoy: date) -> bool:
    res = resumen_deudas(ctx.db, ctx.usuario.id, hoy=hoy)
    lista = res.te_deben if pedido.accion == PERDONAR else res.debes
    items = _de_persona(lista, pedido.persona or "")
    if not items:
        if not pedido.nombra_deuda:
            return False
        quien = quien_wpp(nombre_para_guardar(pedido.persona or ""))
        _guardar(ctx, TEXTO_NADA_CON.format(persona=quien), None, "consulta_deudas")
        return True
    opciones = [
        {
            "tipo": PERDONAR, "deuda_id": str(r.id), "texto": _plata(r.saldo, r.moneda),
            "parcial": pedido.monto is not None and pedido.monto < r.saldo,
        }
        for r in items
    ]
    return _elegir_o_seguir(ctx, opciones, pedido.accion, hoy)


def _proponer_perdon(ctx: ContextoMensaje, deuda: Deuda, op: dict, hoy: date) -> bool:
    monto = _plata(saldo_a(deuda, hoy), deuda.moneda)
    quien = quien_wpp(deuda.nombre)
    te_deben = deuda.sentido == SentidoDeuda.TE_DEBEN
    lineas = [TEXTO_TODO_EL_RESTO] if op.get("parcial") else []
    if deuda.billetera_id is not None:
        que = "gasto" if te_deben else "ingreso"
        lineas.append(f"Pasa a ser un {que} de hoy, sin tocar tus cuentas.")
    if te_deben:
        lineas.append(f"¿Anoto que le perdonaste {monto} a {quien}?")
    else:
        lineas.append(f"¿Anoto que {quien} te perdonó {monto}?")
    return _proponer(ctx, "\n".join(lineas), PERDONAR, deuda_id=str(deuda.id))


def _hacer_perdon(ctx: ContextoMensaje, deuda: Deuda, estado: dict, hoy: date) -> str:
    monto = _plata(saldo_a(deuda, hoy), deuda.moneda)
    quien = quien_wpp(deuda.nombre)
    familiar = re.search(_RX_FAMILIA, clave_de_persona(deuda.nombre)) is not None
    perdonar(ctx.db, deuda, familiar=familiar, hoy=hoy)
    if deuda.sentido == SentidoDeuda.TE_DEBEN:
        return f"Listo, anoté que le perdonaste {monto} a {quien}.\nYa no te debe nada."
    return f"Listo, anoté que {quien} te perdonó {monto}.\nYa no le debés nada."


# ---------------------------------------------------------------- "Juan me debe 20 mil"


def _manejar_debe(ctx: ContextoMensaje, pedido: PedidoAccion) -> bool:
    """Una deuda que ya venía: se anota sin cuenta (la plata no se movió hoy)."""
    moneda = "USD" if pedido.moneda == "USD" else "ARS"
    persona = nombre_para_guardar(pedido.persona or "")
    monto = _plata(pedido.monto, moneda)
    if pedido.accion == ME_DEBE:
        texto = f"¿Anoto que {quien_wpp(persona)} te debe {monto}?"
    else:
        texto = f"¿Anoto que le debés {monto} a {quien_wpp(persona)}?"
    return _proponer(
        ctx, texto, pedido.accion, persona=persona, monto=str(pedido.monto), moneda=moneda
    )


def _hacer_debe(ctx: ContextoMensaje, estado: dict, hoy: date) -> tuple[Deuda, str]:
    alta = prestar if estado["accion"] == ME_DEBE else crear_deuda_persona
    deuda = alta(
        ctx.db, ctx.usuario, nombre=estado["persona"], monto=Decimal(estado["monto"]),
        moneda=_moneda(estado["moneda"]), hoy=hoy,
    )
    monto, quien = _plata(estado["monto"], deuda.moneda), quien_wpp(deuda.nombre)
    saldo = saldo_a(deuda, hoy)
    total = f"\nEn total son {_plata(saldo, deuda.moneda)}." if saldo > Decimal(estado["monto"]) else ""
    if estado["accion"] == ME_DEBE:
        return deuda, f"Listo, anoté que {quien} te debe {monto}.{total}"
    return deuda, f"Listo, anoté que le debés {monto} a {quien}.{total}"


# ---------------------------------------------------------------- préstamo


def _es_ese_prestamo(nombre: str, lugar: Optional[str]) -> bool:
    if not lugar:
        return True
    a, b = clave_de_persona(nombre), clave_de_persona(lugar)
    ent = entidad_de_texto(lugar)
    return a in b or b in a or (ent is not None and ent == entidad_de_texto(nombre))


def _manejar_prestamo(ctx: ContextoMensaje, pedido: PedidoAccion, hoy: date) -> bool:
    res = resumen_deudas(ctx.db, ctx.usuario.id, hoy=hoy)
    items = [
        r for r in res.debes
        if r.tipo == TipoDeuda.PRESTAMO.value and _es_ese_prestamo(r.nombre, pedido.lugar)
    ]
    if not items:
        return False
    opciones = [
        {
            "tipo": pedido.accion, "deuda_id": str(r.id), "texto": r.nombre,
            "monto": str(pedido.monto) if pedido.monto is not None else None,
            "numero": pedido.numero, "cuenta": pedido.cuenta,
        }
        for r in items
    ]
    return _elegir_o_seguir(ctx, opciones, "prestamo", hoy)


def _cuenta_de_pago(ctx: ContextoMensaje, deuda: Deuda, op: dict) -> Optional[Billetera]:
    """La cuenta que nombró o, si no, la de la deuda."""
    if op.get("cuenta"):
        elegida = _resolver(op["cuenta"], _cuentas(ctx.db, ctx.usuario.id, deuda.moneda))
        if elegida is not None:
            return elegida
    return ctx.db.get(Billetera, deuda.billetera_id) if deuda.billetera_id is not None else None


def _resumen_de(ctx: ContextoMensaje, deuda: Deuda, hoy: date) -> Optional[DeudaResumen]:
    res = resumen_deudas(ctx.db, ctx.usuario.id, hoy=hoy)
    return next((r for r in res.debes if r.id == deuda.id), None)


def _misma_cuota(deuda: Deuda, monto: Decimal, plan: Decimal) -> bool:
    """Si lo que pagó es la cuota del plan o la que ya había dicho."""
    conocidas = [plan] + ([deuda.cuota_informada] if deuda.cuota_informada is not None else [])
    return any(abs(monto - c) <= c * DIFERENCIA_CUOTA for c in conocidas)


def _cuota_para_mostrar(deuda: Deuda, plan: Decimal) -> Decimal:
    """La que dijo la persona si es la del plan salvo centavos de redondeo."""
    dicha = deuda.cuota_informada
    return dicha if dicha is not None and abs(dicha - plan) < Decimal("0.05") else plan


def _proponer_pago_cuota(ctx: ContextoMensaje, deuda: Deuda, op: dict, hoy: date) -> bool:
    """Una cuota atrasada se paga a mano; las demás salen solas."""
    de = _de_deuda(deuda.nombre, deuda.tipo)
    r = _resumen_de(ctx, deuda, hoy)
    pendientes = list(r.pendientes) if r is not None else []
    atrasadas = [p for p in pendientes if p.atrasado and op.get("numero") in (None, p.numero_cuota)]
    monto = Decimal(op["monto"]) if op.get("monto") else None
    if atrasadas:
        p = atrasadas[0]
        cuenta = _cuenta_de_pago(ctx, deuda, op)
        pagado = monto if monto is not None else _cuota_para_mostrar(deuda, p.monto)
        desde = f" desde {nombre_wpp(cuenta)}" if cuenta is not None else ""
        texto = (
            f"¿Anoto que pagaste la cuota {p.numero_cuota} de {de}: "
            f"{_plata(pagado, deuda.moneda, centavos=True)}{desde}?"
        )
        return _proponer(
            ctx, texto, PAGUE_CUOTA, deuda_id=str(deuda.id), numero=p.numero_cuota,
            monto=str(pagado), billetera_id=str(cuenta.id) if cuenta is not None else None,
        )
    aviso = f"No hace falta que la anotes: las cuotas de {de} salen solas."
    proxima = pendientes[0] if pendientes else None
    if monto is not None and proxima is not None and not _misma_cuota(deuda, monto, proxima.monto):
        return _proponer_cuota_real(ctx, deuda, {**op, "aviso": aviso}, hoy)
    if proxima is not None:
        cuando = _cuando(proxima.fecha, hoy) or " hoy"
        cuota = _plata(_cuota_para_mostrar(deuda, proxima.monto), deuda.moneda, centavos=True)
        unos = "unos " if proxima.es_estimado else ""
        aviso += f"\nLa próxima cuota es de {unos}{cuota}{cuando}."
    _guardar(ctx, aviso, None, "consulta_deudas")
    return True


def _hacer_pago_cuota(ctx: ContextoMensaje, deuda: Deuda, estado: dict, hoy: date) -> str:
    cuenta_id = UUID(estado["billetera_id"]) if estado.get("billetera_id") else None
    monto = Decimal(estado["monto"])
    registrar_pago(
        ctx.db, deuda, monto=monto, billetera_id=cuenta_id, numero_cuota=int(estado["numero"]), hoy=hoy
    )
    de = _de_deuda(deuda.nombre, deuda.tipo)
    texto = (
        f"Listo, anoté la cuota {estado['numero']} de {de}: "
        f"{_plata(monto, deuda.moneda, centavos=True)}."
    )
    r = _resumen_de(ctx, deuda, hoy)
    if r is not None and r.cuotas_atrasadas > 0:
        n = r.cuotas_atrasadas
        texto += f"\nTe queda{'' if n == 1 else 'n'} {n} cuota{'' if n == 1 else 's'} con atraso."
    cuenta = ctx.db.get(Billetera, cuenta_id) if cuenta_id else None
    return texto + linea_negativo(ctx.db, cuenta)


def _proponer_no_pagada(ctx: ContextoMensaje, deuda: Deuda, op: dict, hoy: date) -> bool:
    de = _de_deuda(deuda.nombre, deuda.tipo)
    pagas = {
        m.numero_cuota: m.monto_capital + (m.monto_costo or CERO)
        for m in deuda.movimientos
        if m.tipo == TipoMovimientoDeuda.PAGO and m.numero_cuota is not None and m.fecha <= hoy
    }
    r = _resumen_de(ctx, deuda, hoy)
    atrasadas = [p.numero_cuota for p in r.pendientes if p.atrasado] if r is not None else []
    numero = op.get("numero")
    if numero is None:
        numero = max(list(pagas) + atrasadas, default=None)
    if numero in atrasadas:
        _guardar(ctx, f"La cuota {numero} de {de} ya figura sin pagar.", None, "consulta_deudas")
        return True
    if numero not in pagas:
        texto = (
            f"Todavía no venció ninguna cuota de {de}." if numero is None
            else f"La cuota {numero} de {de} todavía no venció."
        )
        _guardar(ctx, texto, None, "consulta_deudas")
        return True
    monto = _plata(_cuota_para_mostrar(deuda, pagas[numero]), deuda.moneda, centavos=True)
    return _proponer(
        ctx, f"¿Anoto que no pagaste la cuota {numero} de {de}: {monto}?",
        NO_PAGUE_CUOTA, deuda_id=str(deuda.id), numero=numero,
    )


def _hacer_no_pagada(ctx: ContextoMensaje, deuda: Deuda, estado: dict, hoy: date) -> str:
    marcar_no_pagada(ctx.db, deuda, int(estado["numero"]), hoy=hoy)
    ejemplo = ejemplo_wpp("pagué la cuota del préstamo")
    return (
        f"Listo, la cuota {estado['numero']} de {_de_deuda(deuda.nombre, deuda.tipo)} "
        f"queda sin pagar.\nCuando la pagues, decime {ejemplo}."
    )


def _proponer_cuota_real(ctx: ContextoMensaje, deuda: Deuda, op: dict, hoy: date) -> bool:
    lineas = [op["aviso"]] if op.get("aviso") else []
    r = _resumen_de(ctx, deuda, hoy)
    if not lineas and r is not None and r.proximo is not None and r.es_estimado:
        lineas.append(f"Hoy la cuota está en unos {_plata(r.proximo.monto, deuda.moneda)}.")
    monto = _plata(op["monto"], deuda.moneda, centavos=True)
    lineas.append(f"¿Cambio la cuota de {_de_deuda(deuda.nombre, deuda.tipo)} a {monto}?")
    return _proponer(ctx, "\n".join(lineas), CUOTA_REAL, deuda_id=str(deuda.id), monto=op["monto"])


def _hacer_cuota_real(ctx: ContextoMensaje, deuda: Deuda, estado: dict, hoy: date) -> str:
    informar_cuota_real(ctx.db, deuda, Decimal(estado["monto"]), hoy=hoy)
    monto = _plata(estado["monto"], deuda.moneda, centavos=True)
    return f"Listo, la cuota de {_de_deuda(deuda.nombre, deuda.tipo)} es de {monto}."


def _proponer_cancelar(ctx: ContextoMensaje, deuda: Deuda, op: dict, hoy: date) -> bool:
    de = _de_deuda(deuda.nombre, deuda.tipo)
    falta = saldo_a(deuda, hoy)
    lineas = []
    if op.get("monto"):
        pagado = Decimal(op["monto"])
    else:
        pagado = max(falta, CERO)
        ejemplo = ejemplo_wpp("cancelé el préstamo con 400000")
        lineas = [
            f"Según lo anotado, faltaba devolver {_plata(pagado, deuda.moneda)}.",
            f"Si pagaste otro monto, decime {ejemplo}.",
        ]
    cuenta = _cuenta_de_pago(ctx, deuda, op)
    desde = f" desde {nombre_wpp(cuenta)}" if cuenta is not None else ""
    lineas.append(f"¿Anoto que cancelaste {de} con {_plata(pagado, deuda.moneda)}{desde}?")
    return _proponer(
        ctx, "\n".join(lineas), CANCELAR_PRESTAMO, deuda_id=str(deuda.id), monto=str(pagado),
        billetera_id=str(cuenta.id) if cuenta is not None else None,
    )


def _hacer_cancelar(ctx: ContextoMensaje, deuda: Deuda, estado: dict, hoy: date) -> str:
    monto = Decimal(estado["monto"])
    cuenta_id = UUID(estado["billetera_id"]) if estado.get("billetera_id") else None
    cancelar_antes(
        ctx.db, deuda, monto=monto if monto > CERO else None, billetera_id=cuenta_id, hoy=hoy
    )
    cuenta = ctx.db.get(Billetera, cuenta_id) if cuenta_id else None
    return (
        f"Listo, anoté que cancelaste {_de_deuda(deuda.nombre, deuda.tipo)} "
        f"con {_plata(monto, deuda.moneda)}.\nNo salen más cuotas."
        + linea_negativo(ctx.db, cuenta)
    )


_PROPONER = {
    "saldar": _proponer_saldar,
    PERDONAR: _proponer_perdon,
    PAGUE_CUOTA: _proponer_pago_cuota,
    NO_PAGUE_CUOTA: _proponer_no_pagada,
    CUOTA_REAL: _proponer_cuota_real,
    CANCELAR_PRESTAMO: _proponer_cancelar,
}
_HACER = {
    PERDONAR: _hacer_perdon,
    PAGUE_CUOTA: _hacer_pago_cuota,
    NO_PAGUE_CUOTA: _hacer_no_pagada,
    CUOTA_REAL: _hacer_cuota_real,
    CANCELAR_PRESTAMO: _hacer_cancelar,
}


# ---------------------------------------------------------------- entrada


def manejar_accion(ctx: ContextoMensaje) -> bool:
    """Lo demás de deudas: True si contestó; False si el mensaje sigue su camino."""
    if not ctx.usuario or not ctx.mensaje_texto:
        return False
    hoy = hoy_argentina()
    if deudas_cobro_wpp.manejar_me_debia(ctx, hoy):
        return True
    pedido = leer_accion(ctx.mensaje_texto, hoy)
    if pedido is None:
        return False
    if pedido.accion in (DIVIDIR, DIVIDIR_SIN_NOMBRES):
        return deudas_reparto_wpp.manejar_dividir(ctx, pedido, hoy)
    if pedido.accion in (YA_COBRE, YA_DEVOLVI, YA_PAGUE):
        return _manejar_saldado(ctx, pedido, hoy)
    if pedido.accion in (PERDONAR, ME_PERDONARON):
        return _manejar_perdon(ctx, pedido, hoy)
    if pedido.accion in (ME_DEBE, LE_DEBO):
        return _manejar_debe(ctx, pedido)
    if pedido.accion in DE_PRESTAMO:
        return _manejar_prestamo(ctx, pedido, hoy)
    return False


def _buscar_pendiente(ctx: ContextoMensaje) -> Optional[ConversacionWpp]:
    conv = _buscar_slot_filling_activo(ctx.usuario.id, ctx.db)
    if conv is None or not isinstance(conv.slot_filling_estado, dict):
        return None
    return conv if conv.slot_filling_estado.get("intent_origen") == INTENT_ACCION else None


def _elegida(texto: str, opciones: list[dict]) -> Optional[dict]:
    """La opción que eligió, por número o por el nombre."""
    if re.fullmatch(r"\d{1,2}", texto):
        n = int(texto)
        return opciones[n - 1] if 1 <= n <= len(opciones) else None
    clave = clave_de_persona(texto)
    iguales = [op for op in opciones if clave and clave in clave_de_persona(op["texto"])]
    return iguales[0] if len(iguales) == 1 else None


def manejar_respuesta(ctx: ContextoMensaje) -> bool:
    """Respuesta a una pregunta de T6b: elegir de la lista, Sí o No. Otra cosa sigue su camino."""
    if not ctx.usuario:
        return False
    conv = _buscar_pendiente(ctx)
    if conv is None:
        return False
    texto = (ctx.mensaje_texto or "").strip()
    if _es_saludo(texto):
        return False
    estado = dict(conv.slot_filling_estado)
    accion = estado["accion"]
    hoy = hoy_argentina()
    if accion == deudas_preguntas_wpp.ACCION_DESCUBIERTO:
        return deudas_preguntas_wpp.responder_descubierto(ctx, conv, estado, texto, hoy)
    if _es_cancelacion(texto):
        conv.slot_filling_activo = False
        conv.accion_ejecutada = "cancelada"
        _guardar(ctx, TEXTO_NO, None)
        return True

    if accion in ("elegir", deudas_cobro_wpp.ACCION_COBRO):
        opciones = estado.get("opciones", [])
        op = _elegida(texto, opciones)
        if op is None and re.fullmatch(r"\d{1,2}", texto):
            _guardar(ctx, TEXTO_NUMERO_FUERA.format(n=len(opciones)), None)
            return True
        conv.slot_filling_activo = False
        if op is None:
            ctx.db.commit()
            return False
        if accion == deudas_cobro_wpp.ACCION_COBRO:
            return deudas_cobro_wpp.cobrar(ctx, UUID(estado["transaccion_id"]), hoy, conv=conv,
                                           deuda_id=UUID(op["deuda_id"]))
        return _seguir(ctx, op, hoy)

    conv.slot_filling_activo = False
    if not (_es_confirmacion(texto) or texto == "1"):
        ctx.db.commit()
        return False
    if accion == DIVIDIR:
        return deudas_reparto_wpp.hacer_reparto(ctx, conv, estado, hoy)
    return _hacer(ctx, conv, estado, hoy)


def _hacer(ctx: ContextoMensaje, conv: ConversacionWpp, estado: dict, hoy: date) -> bool:
    db, uid, conv_id = ctx.db, ctx.usuario.id, conv.id
    try:
        if estado["accion"] in (ME_DEBE, LE_DEBO):
            deuda, texto = _hacer_debe(ctx, estado, hoy)
        else:
            deuda = obtener_deuda(db, uid, UUID(estado["deuda_id"]))
            texto = _HACER[estado["accion"]](ctx, deuda, estado, hoy)
        conv.accion_ejecutada = f"deuda:{deuda.id}"
        emitir_evento_actualizacion(db, uid, "billeteras")
        emitir_evento_actualizacion(db, uid, "transacciones")
    except ErrorDeuda as e:
        db.rollback()
        conv = db.get(ConversacionWpp, conv_id)
        if conv is not None:
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "cancelada"
        texto = texto_error(e)
    _guardar(ctx, texto, None)
    return True
