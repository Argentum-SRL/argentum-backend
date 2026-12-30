"""
Altas de lo que la persona debe (7.1 T1, Debés).

- Préstamo de banco o billetera: lo recibido y la cantidad de cuotas (P2: nunca la tasa). La
  cuota se estima con la tasa del BCRA (tasas.py) y se marca "estimado"; si la persona sabe la
  cuota, la tasa sale de ahí. Lo recibido entra a la cuenta (no es ingreso) y cada cuota sale
  sola de esa cuenta en su vencimiento (programa.py).
- Deuda con una persona: sin interés; un solo saldo por persona y moneda (si ya le debía, crece
  la misma deuda). Puede tener una fecha para devolver.
- Adelanto de sueldo: un solo pago que se descuenta el próximo día de cobro (el que empieza el
  mes de la persona, o el que diga), con interés simple por los días + IVA, estimado.
Nada se frena por saldo (P1). Sin cuenta, la deuda se anota igual y no mueve ningún saldo.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Optional
from uuid import UUID

from dateutil.relativedelta import relativedelta
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.entidades import ENTIDADES, entidad_de_billetera, inferir_entidad
from app.models.billetera import Billetera
from app.models.deuda import (
    ROL_PEDIDO,
    Deuda,
    EstadoDeuda,
    MovimientoDeuda,
    OrigenTasaDeuda,
    SentidoDeuda,
    TipoDeuda,
    TipoMovimientoDeuda,
)
from app.models.usuario import Moneda, Usuario
from app.services.deudas import errores
from app.services.deudas.calculo import CANTIDAD_CUOTAS_MAXIMA, tna_desde_cuota
from app.services.deudas.nombres import clave_de_persona
from app.services.deudas.programa import es_automatico, programar_cuotas, reprogramar
from app.services.deudas.tasas import tasa_estimada
from app.services.deudas.vinculos import (
    agregar_transaccion,
    borrar_movimiento,
    cuenta_de,
    transacciones_de,
)
from app.services.mes_persona_service import registrar_correr_adelantos
from app.utils.fecha import hoy_argentina

CENTAVO = Decimal("0.01")
MESES_COBRO_MAXIMO = 3


def _monto(valor) -> Decimal:
    monto = Decimal(str(valor)).quantize(CENTAVO)
    if monto <= Decimal("0"):
        raise errores.ErrorDeuda(errores.MONTO_CERO)
    return monto


def _nombre(valor: Optional[str]) -> str:
    nombre = " ".join((valor or "").split())
    if not nombre:
        raise errores.ErrorDeuda(errores.FALTA_NOMBRE)
    if len(nombre) > 120:
        raise errores.ErrorDeuda(errores.NOMBRE_LARGO)
    return nombre


def nota_limpia(valor: Optional[str]) -> Optional[str]:
    """Nota sin espacios de más; vacía es None; frena si es muy larga."""
    nota = (valor or "").strip()
    if len(nota) > 300:
        raise errores.ErrorDeuda(errores.NOTA_LARGA)
    return nota or None


def _fecha_recibido(fecha: Optional[date], hoy: date) -> date:
    fecha = fecha or hoy
    if fecha > hoy:
        raise errores.ErrorDeuda(errores.FECHA_FUTURA)
    return fecha


def _cuenta(db: Session, usuario_id: UUID, billetera_id: Optional[UUID], moneda) -> Optional[Billetera]:
    return cuenta_de(db, usuario_id, billetera_id, moneda) if billetera_id is not None else None


def _alta(
    db: Session, deuda: Deuda, monto: Decimal, fecha: date, billetera: Optional[Billetera],
    descripcion: str, hoy: date,
) -> MovimientoDeuda:
    """Anota lo recibido: movimiento de alta y, si hay cuenta, la plata que entró."""
    mov = MovimientoDeuda(
        deuda_id=deuda.id, usuario_id=deuda.usuario_id, tipo=TipoMovimientoDeuda.ALTA,
        monto_capital=monto, fecha=fecha,
    )
    deuda.movimientos.append(mov)
    db.add(mov)
    db.flush()
    if billetera is not None:
        agregar_transaccion(db, deuda, mov, billetera, ROL_PEDIDO, monto, fecha, descripcion, hoy)
    return mov


def crear_prestamo(
    db: Session,
    usuario: Usuario,
    *,
    nombre: str,
    monto,
    cuotas: int,
    moneda: Moneda = Moneda.ARS,
    billetera_id: Optional[UUID] = None,
    fecha: Optional[date] = None,
    fecha_primer_vencimiento: Optional[date] = None,
    cuota=None,
    entidad_id: Optional[str] = None,
    nota: Optional[str] = None,
    hoy: Optional[date] = None,
) -> Deuda:
    """
    Préstamo de banco, billetera o financiera. Sin primera cuota, vence al mes de recibirlo.
    Con la cuota real la tasa se deduce; si no, se estima (o queda sin dato y sin costo).
    """
    hoy = hoy or hoy_argentina()
    nombre = _nombre(nombre)
    capital = _monto(monto)
    if not 1 <= int(cuotas) <= CANTIDAD_CUOTAS_MAXIMA:
        raise errores.ErrorDeuda(errores.CUOTAS_FUERA)
    fecha = _fecha_recibido(fecha, hoy)
    primera = fecha_primer_vencimiento or fecha + relativedelta(months=1)
    if primera < fecha:
        raise errores.ErrorDeuda(errores.PRIMERA_CUOTA_ANTES)
    if primera > fecha + relativedelta(years=1):
        raise errores.ErrorDeuda(errores.PRIMERA_CUOTA_LEJOS)
    billetera = _cuenta(db, usuario.id, billetera_id, moneda)

    tna, origen, informada = None, OrigenTasaDeuda.ESTIMADA, None
    if cuota is not None:
        informada = _monto(cuota)
        tna = tna_desde_cuota(capital, int(cuotas), informada)
        if tna is None:
            raise errores.ErrorDeuda(errores.CUOTA_IMPOSIBLE)
        origen = OrigenTasaDeuda.SIN_COSTO if tna == 0 else OrigenTasaDeuda.DEDUCIDA
    elif moneda == Moneda.ARS:
        tna = tasa_estimada(db, TipoDeuda.PRESTAMO, hoy)

    if entidad_id not in ENTIDADES:
        entidad_id = inferir_entidad(nombre) or entidad_de_billetera(billetera)
    deuda = Deuda(
        usuario_id=usuario.id, sentido=SentidoDeuda.DEBES, tipo=TipoDeuda.PRESTAMO,
        estado=EstadoDeuda.ACTIVA, nombre=nombre, entidad_id=entidad_id, moneda=moneda,
        billetera_id=billetera.id if billetera else None, capital=capital,
        cantidad_cuotas=int(cuotas), tna=tna, origen_tasa=origen, cuota_informada=informada,
        fecha_primer_vencimiento=primera, fecha_inicio=fecha, nota=nota_limpia(nota),
    )
    db.add(deuda)
    db.flush()
    _alta(db, deuda, capital, fecha, billetera, f"Préstamo de {nombre}", hoy)
    programar_cuotas(db, deuda, billetera, hoy)
    db.flush()
    return deuda


def crear_deuda_persona(
    db: Session,
    usuario: Usuario,
    *,
    nombre: str,
    monto,
    moneda: Moneda = Moneda.ARS,
    billetera_id: Optional[UUID] = None,
    fecha: Optional[date] = None,
    fecha_acordada: Optional[date] = None,
    nota: Optional[str] = None,
    hoy: Optional[date] = None,
) -> Deuda:
    """
    Te prestó una persona (familiar, amigo, conocido). Sin interés. Si ya le debías en esa
    moneda, crece la misma deuda (un solo saldo por persona) y la fecha para devolver, si viene,
    reemplaza a la anterior.
    """
    hoy = hoy or hoy_argentina()
    nombre = _nombre(nombre)
    capital = _monto(monto)
    fecha = _fecha_recibido(fecha, hoy)
    if fecha_acordada is not None and fecha_acordada < fecha:
        raise errores.ErrorDeuda(errores.ACORDADA_ANTES)
    billetera = _cuenta(db, usuario.id, billetera_id, moneda)
    clave = clave_de_persona(nombre)
    deuda = db.execute(
        select(Deuda).where(
            Deuda.usuario_id == usuario.id,
            Deuda.sentido == SentidoDeuda.DEBES,
            Deuda.tipo == TipoDeuda.PERSONA,
            Deuda.estado == EstadoDeuda.ACTIVA,
            Deuda.moneda == moneda,
            Deuda.clave_persona == clave,
        )
    ).scalar_one_or_none()
    if deuda is None:
        deuda = Deuda(
            usuario_id=usuario.id, sentido=SentidoDeuda.DEBES, tipo=TipoDeuda.PERSONA,
            estado=EstadoDeuda.ACTIVA, nombre=nombre, clave_persona=clave, moneda=moneda,
            billetera_id=billetera.id if billetera else None, fecha_inicio=fecha,
            fecha_acordada=fecha_acordada, nota=nota_limpia(nota),
        )
        db.add(deuda)
        db.flush()
    else:
        if fecha_acordada is not None:
            deuda.fecha_acordada = fecha_acordada
        if billetera is not None and deuda.billetera_id is None:
            deuda.billetera_id = billetera.id
    _alta(db, deuda, capital, fecha, billetera, f"Te prestó {deuda.nombre}", hoy)
    db.flush()
    return deuda


def proximo_cobro(db: Session, usuario: Usuario, desde: date) -> date:
    """
    Próximo día de cobro de la fuente mayor en pesos posterior a `desde`.
    Si no hay ingreso habitual en pesos o no surge ninguna fecha posterior, devuelve
    el comienzo del ciclo siguiente de la persona.
    """
    from dataclasses import replace

    from app.services.cobros_esperados_service import cobros_pendientes
    from app.services.dashboard_service import get_ciclo_fechas
    from app.services.ingreso_habitual_service import obtener_ingreso_habitual

    res = obtener_ingreso_habitual(db, usuario, hoy=desde, moneda=Moneda.ARS)
    fuentes = getattr(res, "fuentes", None) or []
    if res.monto is not None and fuentes:
        grupos: dict[tuple[str | None, str | None], list] = {}
        for fuente in fuentes:
            clave = (fuente.categoria_id, fuente.subcategoria_id)
            grupos.setdefault(clave, []).append(fuente)

        fuentes_mayor = max(
            grupos.values(),
            key=lambda lista: sum((Decimal(str(f.monto)) for f in lista), Decimal("0")),
        )
        solo_mayor = replace(
            res,
            fuentes=fuentes_mayor,
            tiene_aguinaldo=False,
            proximo_aguinaldo_fecha=None,
            proximo_aguinaldo_monto=None,
        )
        pendientes = cobros_pendientes(
            db,
            usuario,
            solo_mayor,
            hoy=desde,
            hasta=desde + timedelta(days=62),
            moneda="ARS",
        )
        posteriores = [c.fecha for c in pendientes if c.fecha > desde]
        if posteriores:
            return posteriores[0]

    _inicio, fin = get_ciclo_fechas(usuario, desde)
    return fin + timedelta(days=1)


def validar_fecha_cobro(fecha_cobro: date, fecha: date) -> None:
    """El cobro va después del adelanto y dentro de los próximos 3 meses."""
    if fecha_cobro <= fecha:
        raise errores.ErrorDeuda(errores.COBRO_ANTES)
    if fecha_cobro > fecha + relativedelta(months=MESES_COBRO_MAXIMO):
        raise errores.ErrorDeuda(errores.COBRO_LEJOS)


def crear_adelanto(
    db: Session,
    usuario: Usuario,
    *,
    nombre: str,
    monto,
    billetera_id: Optional[UUID] = None,
    moneda: Moneda = Moneda.ARS,
    fecha: Optional[date] = None,
    fecha_cobro: Optional[date] = None,
    nota: Optional[str] = None,
    hoy: Optional[date] = None,
) -> Deuda:
    """
    Adelanto de sueldo del banco: entra a la cuenta sueldo y se descuenta entero (con su
    interés estimado) el próximo día de cobro.
    """
    hoy = hoy or hoy_argentina()
    nombre = _nombre(nombre)
    capital = _monto(monto)
    fecha = _fecha_recibido(fecha, hoy)
    billetera = _cuenta(db, usuario.id, billetera_id, moneda)
    cobro = fecha_cobro or proximo_cobro(db, usuario, fecha)
    validar_fecha_cobro(cobro, fecha)
    tna = tasa_estimada(db, TipoDeuda.ADELANTO_SUELDO, hoy) if moneda == Moneda.ARS else None
    deuda = Deuda(
        usuario_id=usuario.id, sentido=SentidoDeuda.DEBES, tipo=TipoDeuda.ADELANTO_SUELDO,
        estado=EstadoDeuda.ACTIVA, nombre=nombre,
        entidad_id=inferir_entidad(nombre) or entidad_de_billetera(billetera), moneda=moneda,
        billetera_id=billetera.id if billetera else None, capital=capital, cantidad_cuotas=1,
        tna=tna, origen_tasa=OrigenTasaDeuda.ESTIMADA, fecha_primer_vencimiento=cobro,
        fecha_inicio=fecha, nota=nota_limpia(nota),
    )
    db.add(deuda)
    db.flush()
    _alta(db, deuda, capital, fecha, billetera, f"Adelanto de sueldo de {nombre}", hoy)
    programar_cuotas(db, deuda, billetera, hoy)
    db.flush()
    return deuda


def _debito_pendiente(db: Session, deuda: Deuda, hoy: date) -> Optional[MovimientoDeuda]:
    """Débito automático del adelanto todavía sin salir de la cuenta (fecha >= hoy)."""
    for mov in deuda.movimientos:
        if not es_automatico(mov) or mov.fecha < hoy:
            continue
        txs = transacciones_de(db, mov)
        if (txs and all(not tx.saldo_aplicado for tx in txs)) or (not txs and not deuda.billetera_id):
            return mov
    return None


def correr_adelantos(
    db: Session, usuario: Usuario, hoy: date, entro_el_cobro: bool = False
) -> None:
    """Ajusta el vencimiento de adelantos activos cuando el mes sigue al cobro (S3)."""
    from app.services.dashboard_service import (
        MIN_DIAS_MES, _filas_de_mes, esperando_cobro, sigue_al_cobro, siguiente_de_siempre,
    )

    filas = _filas_de_mes(usuario) if sigue_al_cobro(usuario) else ()
    if not filas:
        return
    adelantos = db.execute(
        select(Deuda).where(
            Deuda.usuario_id == usuario.id,
            Deuda.sentido == SentidoDeuda.DEBES,
            Deuda.tipo == TipoDeuda.ADELANTO_SUELDO,
            Deuda.estado == EstadoDeuda.ACTIVA,
        )
    ).scalars().all()
    if not adelantos:
        return

    fecha_s = siguiente_de_siempre(usuario, filas[-1] + timedelta(days=MIN_DIAS_MES))
    esperando_o_hoy = esperando_cobro(usuario) or fecha_s == hoy
    manana = hoy + timedelta(days=1)
    fechas_cobro = {
        f.fecha for f in (getattr(usuario, "inicios_mes", None) or ()) if f.origen == "cobro"
    }

    for deuda in adelantos:
        mov = _debito_pendiente(db, deuda, hoy)
        if mov is None:
            continue
        cuenta = db.get(Billetera, deuda.billetera_id) if deuda.billetera_id else None
        if entro_el_cobro and deuda.fecha_primer_vencimiento in (hoy, manana):
            deuda.fecha_primer_vencimiento = hoy
            for m in [x for x in list(deuda.movimientos) if es_automatico(x) and x.fecha >= hoy]:
                borrar_movimiento(db, m)
            programar_cuotas(db, deuda, cuenta, hoy, solo_futuras=False)
            db.flush()
            continue

        ya_cobro = any(f > deuda.fecha_inicio for f in fechas_cobro)
        if (
            esperando_o_hoy
            and deuda.fecha_primer_vencimiento == hoy
            and not ya_cobro
            and hoy < fecha_s + timedelta(days=7)
        ):
            deuda.fecha_primer_vencimiento = manana
            if mov.fecha == hoy:
                borrar_movimiento(db, mov)
            reprogramar(db, deuda, cuenta, hoy)


registrar_correr_adelantos(correr_adelantos)
