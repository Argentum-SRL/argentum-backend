"""
Deudas por WhatsApp (7.1 T6, paridad con la web): "me prestó 200 mil mi viejo", "le presté
50 lucas a Juan", "le devolví 20 mil a Juan", "Juan me devolvió 20 mil", "saqué un préstamo
de 500 mil en 12 cuotas", "pedí un adelanto de 300 mil", "¿cuánto debo?", "¿quién me debe?",
"¿cuánto me debe Juan?" y "¿qué vence?", en pesos y en dólares.

Lee el pedido sin IA (deudas_texto_wpp), pregunta la cuenta si hace falta, propone con una
sola pregunta y anota con los mismos servicios que la web (app.services.deudas). Nada se frena
por saldo (P1): devolver o cobrar sin nada anotado anota lo que faltaba y queda saldado, como
"¿Qué es esta plata?" en la web. Textos: REGLAS_TEXTOS_WHATSAPP.md D24.

Lo demás (T6b) usa las piezas de acá: deudas_acciones_wpp ("ya me devolvió", perdonar, préstamo),
deudas_reparto_wpp (dividir un gasto), deudas_cobro_wpp ("¿Qué era?") y deudas_preguntas_wpp
(descubierto). Las preguntas para salir de las deudas (T8b) están en deudas_salida_wpp.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any, Callable, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.entidades import ENTIDADES, entidad_de_billetera, entidad_de_texto
from app.core.reglas_texto_wpp import ejemplo_wpp, fecha_corta_wpp
from app.models.billetera import Billetera, TipoCuenta
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.deuda import Deuda, SentidoDeuda, TipoDeuda
from app.models.usuario import Moneda
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.cuentas_wpp import nombre_wpp
from app.routers.whatsapp.db_lookups import _buscar_slot_filling_activo, _obtener_billeteras_activas
from app.routers.whatsapp.detectors import _es_cancelacion, _es_confirmacion, _es_saludo
from app.routers.whatsapp.deudas_texto_wpp import (
    PedidoDeuda,
    leer_pedido,
    nombre_para_guardar,
    quien_wpp,
    separar_cuenta,
)
from app.routers.whatsapp.resolvers_cascada import (
    _generar_menu_billeteras,
    ids_opciones_menu,
    resolver_billetera_cascada,
)
from app.services import recordatorios_service, whatsapp_service
from app.services.deudas import resumen_deudas
from app.services.deudas.altas import crear_adelanto, crear_deuda_persona, crear_prestamo
from app.services.deudas.calculo import plan_de_deuda
from app.services.deudas.cobros import NOTA_SIN_ANOTAR
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.nombres import clave_de_persona
from app.services.deudas.pagos import registrar_pago, saldo_a
from app.services.deudas.te_deben import anotar_alta, deuda_activa_con, deuda_te_debe, prestar
from app.services.deudas.valor_hoy import valor_de_hoy
from app.services.evento_service import emitir_evento_actualizacion
from app.utils.fecha import hoy_argentina
from app.utils.formato import formatear_monto

INTENT_DEUDA = "deuda"
INTENT_ACCION = "deuda_accion"  # las preguntas de T6b (deudas_acciones_wpp)
PASO_CUENTA = "cuenta_deuda"
PASO_CONFIRMAR = "confirmar_deuda"
DIAS_VENCE = 7
LINEAS_MAXIMAS = 8
CERO = Decimal("0")

ENTRA = ("debes_persona", "prestamo", "adelanto", "cobrar")
CON_CUENTA_OBLIGATORIA = ("prestamo", "adelanto")

TEXTO_NO = "Listo, no lo anoto."
TEXTO_NUMERO_FUERA = "Ese número no está en la lista. Elegí del 1 al {n}."
TEXTO_SIN_CUENTAS = "No tenés cuentas en {moneda}. Creala en miargentum.com"
TEXTO_SIN_CUENTA_PERSONA = "No tenés cuentas en {moneda}: va sin cuenta."
TEXTO_FALTAN_CUOTAS = "Decime también en cuántas cuotas, así: {ejemplo}."
TEXTO_NO_ANOTADO = "No tenías nada anotado con {persona}: queda saldado."
TEXTO_SIN_DEUDAS = "No tenés deudas anotadas."
TEXTO_NADIE_TE_DEBE = "No tenés anotado que alguien te deba plata."
TEXTO_NADA_VENCE = "No te vence nada en los próximos 7 días."
TEXTO_NEGATIVO = "{cuenta} quedó en negativo."
TEXTO_VALOR_HOY = "Por la inflación, equivale a unos {monto} de hoy."


# ---------------------------------------------------------------- utilidades


def _moneda(pedido_moneda: Optional[str]) -> Moneda:
    return Moneda.USD if pedido_moneda == "USD" else Moneda.ARS


def _plata(monto: Any, moneda: Any, centavos: bool = False) -> str:
    return formatear_monto(
        Decimal(str(monto)), moneda, con_decimales=None if centavos else False
    )


def _nombre_moneda(moneda: Moneda) -> str:
    return "dólares" if moneda == Moneda.USD else "pesos"


def _cuando(fecha: Optional[date], hoy: date) -> str:
    if fecha is None or fecha == hoy:
        return ""
    corta = fecha_corta_wpp(fecha, hoy)
    return f" {corta}" if corta == "ayer" else f" el {corta}"


def _cuentas(db: Session, usuario_id: UUID, moneda: Moneda) -> list[Billetera]:
    """Cuentas de día a día en esa moneda (los apartados no reciben ni pagan deudas)."""
    return [
        b for b in _obtener_billeteras_activas(usuario_id, db, moneda)
        if b.tipo_cuenta == TipoCuenta.DIA_A_DIA
    ]


def _resolver(texto: Optional[str], cuentas: list[Billetera]) -> Optional[Billetera]:
    if not texto:
        return None
    elegida, _ = resolver_billetera_cascada(texto, cuentas)
    if elegida is not None:
        return elegida
    ent = entidad_de_texto(texto)
    if ent:
        de_la_entidad = [b for b in cuentas if entidad_de_billetera(b) == ent]
        if len(de_la_entidad) == 1:
            return de_la_entidad[0]
    return None


def _nombre_de_lugar(lugar: Optional[str], cuenta: Optional[Billetera]) -> Optional[str]:
    """Nombre del banco o billetera que prestó: la entidad nombrada, el texto o la cuenta."""
    ent = entidad_de_texto(lugar) if lugar else None
    if ent and ent in ENTIDADES:
        return ENTIDADES[ent]["nombre"]
    if lugar:
        return lugar[:1].upper() + lugar[1:]
    if cuenta is not None:
        ent = entidad_de_billetera(cuenta)
        return ENTIDADES[ent]["nombre"] if ent in ENTIDADES else cuenta.nombre
    return None


def texto_error(error: ErrorDeuda) -> str:
    """El texto del servicio con las palabras del bot ("cuenta" y no "billetera")."""
    return error.mensaje.replace("billetera", "cuenta")


def linea_negativo(db: Session, cuenta: Optional[Billetera]) -> str:
    """Segunda línea de D1 cuando la plata salió y la cuenta quedó en negativo."""
    if cuenta is None:
        return ""
    db.refresh(cuenta)
    if Decimal(str(cuenta.saldo_actual or 0)) >= CERO:
        return ""
    return "\n" + TEXTO_NEGATIVO.format(cuenta=nombre_wpp(cuenta))


def _guardar(
    ctx: ContextoMensaje, texto: str, estado: Optional[dict], accion: Optional[str] = None
) -> None:
    """Guarda el ida y vuelta (con la pregunta pendiente si hay estado) y responde."""
    ctx.db.add(
        ConversacionWpp(
            usuario_id=ctx.usuario.id,
            wamid=ctx.wamid,
            mensaje_usuario=ctx.mensaje_texto,
            tipo_mensaje=TipoMensajeWpp.TEXTO,
            transcripcion=None,
            mensaje_bot=texto,
            intent_detectado=INTENT_DEUDA,
            entidades=estado or {},
            accion_ejecutada=accion,
            confianza=Decimal("1.000"),
            slot_filling_activo=estado is not None,
            slot_filling_estado=estado,
        )
    )
    ctx.db.commit()
    whatsapp_service.enviar_whatsapp(ctx.from_number, texto)


# ---------------------------------------------------------------- consultas


def nombre_de_deuda(nombre: str, tipo: str) -> str:
    """Cómo se llama una deuda en una lista: "Tu viejo", "Préstamo de Galicia"."""
    if tipo == TipoDeuda.PERSONA.value:
        return quien_wpp(nombre, al_inicio=True)
    if tipo == TipoDeuda.ADELANTO_SUELDO.value:
        return f"Adelanto de sueldo de {nombre}"
    if tipo == TipoDeuda.DESCUBIERTO.value:
        return f"Descubierto de {nombre}"
    if re.match(r"^(pr[eé]stamo|cr[eé]dito)\b", nombre, flags=re.IGNORECASE):
        return nombre
    return f"Préstamo de {nombre}"


def _linea_debes(r: Any) -> str:
    nombre = nombre_de_deuda(r.nombre, r.tipo)
    atraso = " (con atraso)" if r.cuotas_atrasadas > 0 else ""
    return f"- {nombre}: {_plata(r.saldo, r.moneda)}{atraso}"


def _linea_te_deben(r: Any, hoy: date) -> str:
    texto = f"- {quien_wpp(r.nombre, al_inicio=True)}: {_plata(r.saldo, r.moneda)}"
    if r.proximo is not None:
        texto += f", quedó para{_cuando(r.proximo.fecha, hoy) or ' hoy'}"
    return texto


def _totales(totales: dict) -> str:
    partes = [
        _plata(totales[m], m) for m in ("ARS", "USD") if totales.get(m, CERO) > CERO
    ]
    return " y ".join(partes)


def _lista(lineas: list[str]) -> list[str]:
    if len(lineas) <= LINEAS_MAXIMAS:
        return lineas
    resto = len(lineas) - (LINEAS_MAXIMAS - 1)
    return lineas[:LINEAS_MAXIMAS - 1] + [f"- y {resto} más en miargentum.com"]


def texto_debes(db: Session, usuario_id: UUID, hoy: date) -> str:
    res = resumen_deudas(db, usuario_id, hoy=hoy)
    items = [r for r in res.debes if r.saldo > CERO]
    if not items:
        return TEXTO_SIN_DEUDAS
    return "\n".join([f"Debés {_totales(res.total_debes)}:"] + _lista([_linea_debes(r) for r in items]))


def texto_te_deben(db: Session, usuario_id: UUID, hoy: date) -> str:
    res = resumen_deudas(db, usuario_id, hoy=hoy)
    items = [r for r in res.te_deben if r.saldo > CERO]
    if not items:
        return TEXTO_NADIE_TE_DEBE
    return "\n".join(
        [f"Te deben {_totales(res.total_te_deben)}:"] + _lista([_linea_te_deben(r, hoy) for r in items])
    )


def _linea_valor_hoy(db: Session, items: list, hoy: date) -> str:
    """Segunda línea con lo que falta en pesos de hoy (valor_hoy, T8a), si cambió bastante."""
    for r in items:
        valor = valor_de_hoy(db, db.get(Deuda, r.id), r.saldo, hoy)
        if valor is not None:
            return "\n" + TEXTO_VALOR_HOY.format(monto=_plata(valor, r.moneda))
    return ""


def texto_persona(db: Session, usuario_id: UUID, persona: str, debes: bool, hoy: date) -> str:
    clave = clave_de_persona(persona)
    res = resumen_deudas(db, usuario_id, hoy=hoy)
    lista = res.debes if debes else res.te_deben
    items = [
        r for r in lista
        if r.tipo == TipoDeuda.PERSONA.value and clave_de_persona(r.nombre) == clave
        and r.saldo > CERO
    ]
    saldos = [_plata(r.saldo, r.moneda) for r in items]
    nombre = nombre_para_guardar(persona)
    if debes:
        if not saldos:
            return f"No le debés nada a {quien_wpp(nombre)}."
        return f"Le debés {' y '.join(saldos)} a {quien_wpp(nombre)}." + _linea_valor_hoy(db, items, hoy)
    if not saldos:
        return f"{quien_wpp(nombre, al_inicio=True)} no te debe nada."
    return (
        f"{quien_wpp(nombre, al_inicio=True)} te debe {' y '.join(saldos)}."
        + _linea_valor_hoy(db, items, hoy)
    )


def texto_vence(db: Session, usuario: Any, hoy: date) -> str:
    items = recordatorios_service.vencimientos(db, usuario, hoy=hoy, dias=DIAS_VENCE)
    if not items:
        return TEXTO_NADA_VENCE
    lineas = []
    for it in items:
        fecha = date.fromisoformat(str(it["fecha"])[:10])
        if it["atrasado"]:
            cuando = " (atrasado)"
        elif fecha == hoy:
            cuando = " hoy"
        else:
            cuando = _cuando(fecha, hoy)
        monto = _plata(it["monto"], it["moneda"], centavos="cuota" in it["nombre"].lower())
        if it["sentido"] == "cobrar":
            lineas.append(f"- {quien_wpp(it['nombre'], al_inicio=True)} te devuelve {monto}{cuando}")
        else:
            lineas.append(f"- {it['nombre']}: {monto}{cuando}")
    return "\n".join(["En los próximos 7 días:"] + _lista(lineas))


def _responder_consulta(ctx: ContextoMensaje, pedido: PedidoDeuda, hoy: date) -> None:
    db, uid = ctx.db, ctx.usuario.id
    if pedido.accion == "consulta_debes":
        texto = texto_debes(db, uid, hoy)
    elif pedido.accion == "consulta_te_deben":
        texto = texto_te_deben(db, uid, hoy)
    elif pedido.accion == "consulta_persona_debes":
        texto = texto_persona(db, uid, pedido.persona, True, hoy)
    elif pedido.accion == "consulta_persona_te_debe":
        texto = texto_persona(db, uid, pedido.persona, False, hoy)
    else:
        texto = texto_vence(db, ctx.usuario, hoy)
    _guardar(ctx, texto, None, "consulta_deudas")


# ---------------------------------------------------------------- propuestas


def _deuda_de_persona(db: Session, usuario_id: UUID, estado: dict) -> Optional[Deuda]:
    sentido = SentidoDeuda.DEBES if estado["accion"] == "devolver" else SentidoDeuda.TE_DEBEN
    return deuda_activa_con(
        db, usuario_id, sentido, _moneda(estado["moneda"]), clave_de_persona(estado["persona"])
    )


def texto_propuesta(estado: dict, cuenta: Optional[str], hoy: date, sin_anotar: bool) -> str:
    """La pregunta única antes de anotar (D24)."""
    mon = _moneda(estado["moneda"])
    monto = _plata(estado["monto"], mon)
    fecha = date.fromisoformat(estado["fecha"]) if estado.get("fecha") else None
    cuando = _cuando(fecha, hoy)
    accion = estado["accion"]
    quien = quien_wpp(estado.get("persona") or "")
    en = f" en {cuenta}" if cuenta else ""
    desde = f" desde {cuenta}" if cuenta else ""
    lineas = []
    if sin_anotar:
        lineas.append(TEXTO_NO_ANOTADO.format(persona=quien))
    if accion == "debes_persona":
        lineas.append(f"¿Anoto que {quien} te prestó {monto}{en}{cuando}?")
    elif accion == "te_deben":
        lineas.append(f"¿Anoto que le prestaste {monto} a {quien}{desde}{cuando}?")
    elif accion == "devolver":
        lineas.append(f"¿Anoto que le devolviste {monto} a {quien}{desde}{cuando}?")
    elif accion == "cobrar":
        lineas.append(f"¿Anoto que {quien} te devolvió {monto}{en}{cuando}?")
    elif accion == "prestamo":
        de_cuota = ""
        if estado.get("cuota"):
            de_cuota = f" de {_plata(estado['cuota'], mon, centavos=True)}"
        lineas.append(
            f"¿Anoto un préstamo de {monto} en {estado['cuotas']} cuotas{de_cuota}{en}{cuando}?"
        )
    else:
        lineas.append(f"¿Anoto un adelanto de sueldo de {monto}{en}{cuando}?")
    return "\n".join(lineas)


def _pedir_confirmacion(ctx: ContextoMensaje, estado: dict, cuenta: Optional[Billetera], hoy: date,
                        prefijo: str = "") -> None:
    estado["billetera_id"] = str(cuenta.id) if cuenta is not None else None
    estado["datos_faltantes"] = [PASO_CONFIRMAR]
    sin_anotar = False
    if estado["accion"] in ("devolver", "cobrar"):
        sin_anotar = _deuda_de_persona(ctx.db, ctx.usuario.id, estado) is None
    texto = texto_propuesta(estado, nombre_wpp(cuenta) if cuenta else None, hoy, sin_anotar)
    _guardar(ctx, (prefijo + "\n" if prefijo else "") + texto, estado)


def manejar_deuda(ctx: ContextoMensaje) -> bool:
    """Pedido de deudas por WhatsApp: consulta, o pregunta la cuenta y propone antes de anotar."""
    if not ctx.usuario or not ctx.mensaje_texto:
        return False
    hoy = hoy_argentina()
    pedido = leer_pedido(ctx.mensaje_texto, hoy)
    if pedido is None:
        return False
    if pedido.accion.startswith("consulta"):
        _responder_consulta(ctx, pedido, hoy)
        return True
    return proponer_pedido(ctx, pedido, hoy)


def proponer_pedido(ctx: ContextoMensaje, pedido: PedidoDeuda, hoy: date) -> bool:
    """Pregunta la cuenta si hace falta y propone; False si no quedó claro con quién es."""
    db = ctx.db
    mon = _moneda(pedido.moneda)
    cuentas = _cuentas(db, ctx.usuario.id, mon)
    if pedido.accion == "prestamo" and not pedido.cuotas:
        ejemplo = ejemplo_wpp(f"saqué un préstamo de {int(pedido.monto)} en 12 cuotas")
        _guardar(ctx, TEXTO_FALTAN_CUOTAS.format(ejemplo=ejemplo), None, "falta_dato_deuda")
        return True

    cuenta = None
    if pedido.accion in CON_CUENTA_OBLIGATORIA:
        if not cuentas:
            _guardar(ctx, TEXTO_SIN_CUENTAS.format(moneda=_nombre_moneda(mon)), None, "falta_dato_deuda")
            return True
        cuenta = _resolver(pedido.lugar, cuentas)
    else:
        if pedido.palabras_resto:
            persona, escrita = separar_cuenta(
                pedido.palabras_resto, lambda t: _resolver(t, cuentas) is not None
            )
        else:  # viene de una deuda ya anotada (T6b): el nombre es el de la deuda
            persona, escrita = pedido.persona, pedido.lugar
        if not persona:
            return False
        pedido.persona = persona
        cuenta = _resolver(escrita, cuentas)

    if cuenta is None and pedido.palabras_cola:  # "por el Galicia", "por la app del Galicia"
        _, escrita = separar_cuenta(
            pedido.palabras_cola, lambda t: _resolver(t, cuentas) is not None
        )
        cuenta = _resolver(escrita, cuentas)

    estado = {
        "intent_origen": INTENT_DEUDA,
        "accion": pedido.accion,
        "monto": str(pedido.monto),
        "moneda": "USD" if mon == Moneda.USD else "ARS",
        "persona": nombre_para_guardar(pedido.persona) if pedido.persona else None,
        "lugar": pedido.lugar,
        "cuotas": pedido.cuotas,
        "cuota": str(pedido.cuota) if pedido.cuota else None,
        "fecha": pedido.fecha.isoformat() if pedido.fecha else None,
    }
    if cuenta is None and len(cuentas) == 1:
        cuenta = cuentas[0]
    if cuenta is None and len(cuentas) > 1:
        estado["opciones"] = ids_opciones_menu(cuentas)
        estado["datos_faltantes"] = [PASO_CUENTA]
        tipo = "ingreso" if pedido.accion in ENTRA else "egreso"
        _guardar(ctx, _generar_menu_billeteras(cuentas, tipo=tipo), estado)
        return True
    prefijo = ""
    if cuenta is None:
        prefijo = TEXTO_SIN_CUENTA_PERSONA.format(moneda=_nombre_moneda(mon))
    _pedir_confirmacion(ctx, estado, cuenta, hoy, prefijo)
    return True


# ---------------------------------------------------------------- anotar


def _uuid(valor: Any) -> Optional[UUID]:
    return UUID(str(valor)) if valor else None


def _anotar_persona(db: Session, usuario: Any, estado: dict, cuenta_id, fecha, hoy) -> tuple[Deuda, bool]:
    """Devolver o cobrar a una persona; sin nada anotado, anota lo que faltaba (P1)."""
    deuda = _deuda_de_persona(db, usuario.id, estado)
    mon = _moneda(estado["moneda"])
    monto = Decimal(estado["monto"])
    nueva = deuda is None
    if nueva and estado["accion"] == "devolver":
        deuda = crear_deuda_persona(
            db, usuario, nombre=estado["persona"], monto=monto, moneda=mon,
            fecha=fecha, nota=NOTA_SIN_ANOTAR, hoy=hoy,
        )
    elif nueva:
        deuda = deuda_te_debe(db, usuario.id, estado["persona"], mon, fecha or hoy, None)
        anotar_alta(db, deuda, monto, fecha or hoy, NOTA_SIN_ANOTAR)
    registrar_pago(db, deuda, monto=monto, fecha=fecha, billetera_id=cuenta_id, hoy=hoy)
    return deuda, nueva


def _texto_cuotas(deuda: Deuda, mon: Moneda, hoy: date) -> tuple[str, str]:
    primera = plan_de_deuda(deuda)[0]
    if deuda.cuota_informada is not None:
        cuota = _plata(deuda.cuota_informada, mon, centavos=True)
    else:
        cuota = f"unos {_plata(primera.total, mon)}"
    cuando = _cuando(primera.fecha_vencimiento, hoy) or " hoy"
    return cuota, cuando


def texto_listo(deuda: Deuda, estado: dict, cuenta: Optional[str], hoy: date, total_antes: Decimal) -> str:
    """Lo que responde después de anotar (D24)."""
    mon = _moneda(estado["moneda"])
    monto = _plata(estado["monto"], mon)
    quien = quien_wpp(deuda.nombre)
    saldo = saldo_a(deuda, hoy)
    accion = estado["accion"]
    if accion == "debes_persona":
        lineas = [f"Listo, anoté que {quien} te prestó {monto}."]
        if total_antes > CERO:
            lineas.append(f"Le debés {_plata(saldo, mon)} en total.")
    elif accion == "te_deben":
        lineas = [f"Listo, anoté que le prestaste {monto} a {quien}."]
        if total_antes > CERO:
            lineas.append(f"Te debe {_plata(saldo, mon)} en total.")
    elif accion == "devolver":
        lineas = [f"Listo, anoté que le devolviste {monto} a {quien}."]
        lineas.append(f"Le debés {_plata(saldo, mon)}." if saldo > CERO else "Ya no le debés nada.")
    elif accion == "cobrar":
        lineas = [f"Listo, anoté que {quien} te devolvió {monto}."]
        lineas.append(f"Te debe {_plata(saldo, mon)}." if saldo > CERO else "Ya no te debe nada.")
    elif accion == "prestamo":
        cuota, cuando = _texto_cuotas(deuda, mon, hoy)
        lineas = [f"Listo, anoté tu préstamo de {deuda.nombre}: {deuda.cantidad_cuotas} cuotas de {cuota}."]
        lineas.append(f"La primera sale sola de {cuenta}{cuando}.")
    else:
        cuota, cuando = _texto_cuotas(deuda, mon, hoy)
        lineas = [f"Listo, anoté tu adelanto de sueldo de {monto}."]
        lineas.append(f"Se descuenta solo de {cuenta}{cuando}: {cuota} con su costo.")
    return "\n".join(lineas)


def _ejecutar(db: Session, usuario: Any, estado: dict, cuenta: Optional[Billetera], hoy: date) -> tuple[Deuda, Decimal]:
    accion = estado["accion"]
    mon = _moneda(estado["moneda"])
    monto = Decimal(estado["monto"])
    fecha = date.fromisoformat(estado["fecha"]) if estado.get("fecha") else None
    cuenta_id = cuenta.id if cuenta is not None else None
    antes = CERO
    if accion in ("debes_persona", "te_deben"):
        sentido = SentidoDeuda.DEBES if accion == "debes_persona" else SentidoDeuda.TE_DEBEN
        previa = deuda_activa_con(db, usuario.id, sentido, mon, clave_de_persona(estado["persona"]))
        antes = saldo_a(previa, hoy) if previa is not None else CERO
        alta: Callable[..., Deuda] = crear_deuda_persona if accion == "debes_persona" else prestar
        deuda = alta(
            db, usuario, nombre=estado["persona"], monto=monto, moneda=mon,
            billetera_id=cuenta_id, fecha=fecha, hoy=hoy,
        )
    elif accion in ("devolver", "cobrar"):
        deuda, _nueva = _anotar_persona(db, usuario, estado, cuenta_id, fecha, hoy)
    elif accion == "prestamo":
        nombre = _nombre_de_lugar(estado.get("lugar"), cuenta) or "Préstamo"
        cuota = Decimal(estado["cuota"]) if estado.get("cuota") else None
        deuda = crear_prestamo(
            db, usuario, nombre=nombre, monto=monto, cuotas=int(estado["cuotas"]), moneda=mon,
            billetera_id=cuenta_id, fecha=fecha, cuota=cuota, hoy=hoy,
        )
    else:
        nombre = _nombre_de_lugar(estado.get("lugar"), cuenta) or "Sueldo"
        deuda = crear_adelanto(
            db, usuario, nombre=nombre, monto=monto, moneda=mon, billetera_id=cuenta_id,
            fecha=fecha, hoy=hoy,
        )
    return deuda, antes


def _anotar(ctx: ContextoMensaje, conv: ConversacionWpp, estado: dict, cuenta: Optional[Billetera]) -> None:
    db, usuario = ctx.db, ctx.usuario
    hoy = hoy_argentina()
    try:
        deuda, antes = _ejecutar(db, usuario, estado, cuenta, hoy)
    except ErrorDeuda as e:
        db.rollback()
        conv = db.get(ConversacionWpp, conv.id)
        if conv is not None:
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "cancelada"
        _guardar(ctx, texto_error(e), None)
        return
    texto = texto_listo(deuda, estado, nombre_wpp(cuenta) if cuenta else None, hoy, antes)
    if estado["accion"] not in ENTRA:
        texto += linea_negativo(db, cuenta)
    conv.accion_ejecutada = f"deuda:{deuda.id}"
    emitir_evento_actualizacion(db, usuario.id, "billeteras")
    emitir_evento_actualizacion(db, usuario.id, "transacciones")
    _guardar(ctx, texto, None)


def buscar_deuda_pendiente(db: Session, usuario_id: Any) -> Optional[ConversacionWpp]:
    """La pregunta de deudas que sigue abierta, si hay."""
    conv = _buscar_slot_filling_activo(usuario_id, db)
    if conv is None or not isinstance(conv.slot_filling_estado, dict):
        return None
    if conv.slot_filling_estado.get("intent_origen") != INTENT_DEUDA:
        return None
    return conv


def manejar_respuesta(ctx: ContextoMensaje) -> bool:
    """Respuesta a la pregunta de deudas: elegir la cuenta, o Sí / No. Otra cosa sigue su camino."""
    if not ctx.usuario:
        return False
    conv = buscar_deuda_pendiente(ctx.db, ctx.usuario.id)
    if conv is None:
        return False
    texto = (ctx.mensaje_texto or "").strip()
    if _es_saludo(texto):
        return False
    estado = dict(conv.slot_filling_estado)
    paso = (estado.get("datos_faltantes") or [PASO_CONFIRMAR])[0]
    if _es_cancelacion(texto):
        conv.slot_filling_activo = False
        conv.accion_ejecutada = "cancelada"
        _guardar(ctx, TEXTO_NO, None)
        return True

    if paso == PASO_CUENTA:
        cuentas = _cuentas(ctx.db, ctx.usuario.id, _moneda(estado["moneda"]))
        opciones = [c for i in estado.get("opciones", []) for c in cuentas if str(c.id) == i]
        elegida = None
        if re.fullmatch(r"\d{1,2}", texto):
            n = int(texto)
            if not 1 <= n <= len(opciones):
                _guardar(ctx, TEXTO_NUMERO_FUERA.format(n=len(opciones)), None)
                return True
            elegida = opciones[n - 1]
        else:
            elegida = _resolver(texto, cuentas)
        if elegida is None:
            conv.slot_filling_activo = False
            ctx.db.commit()
            return False
        conv.slot_filling_activo = False
        _anotar(ctx, conv, estado, elegida)
        return True

    if not (_es_confirmacion(texto) or texto == "1"):
        conv.slot_filling_activo = False
        ctx.db.commit()
        return False
    conv.slot_filling_activo = False
    cuenta = None
    if estado.get("billetera_id"):
        cuenta = ctx.db.get(Billetera, _uuid(estado["billetera_id"]))
    _anotar(ctx, conv, estado, cuenta)
    return True
