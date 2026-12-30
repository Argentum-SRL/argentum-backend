"""
Ayuda común para los tests de anotación en mis cuentas de división de gastos (7.14 D2 parte 1).

Fija hoy en 2026-12-22, arma el grupo Viaje (Ana dueña, Beto, Caro), la cuenta Banco (ARS,
saldo 0, día a día), su tarjeta Visa y las categorías del catálogo; expone consultas de saldo,
gasto total, ingreso total, resumen de deudas y la verificación común de invariantes.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera, ModalidadPlazoFijo, TipoCuenta
from app.models.categoria import Categoria, TipoCategoria
from app.models.deuda import Deuda, MovimientoDeuda, TipoMovimientoDeuda
from app.models.division import ANOTAR_NUNCA, AnotacionDivision, ParticipanteDivision
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import Moneda, Usuario
from app.schemas.transaccion import TransaccionCreate
from app.services import dias_habiles_service, transaccion_service
from app.services.definiciones_service import condicion_gasto, condicion_ingreso
from app.services.deudas import ResumenDeudas, resumen_deudas
from app.services.division.liquidacion import liquidar_grupos
from tests.division.ayuda_grupos import crear_cliente, crear_grupo_base, ids_personas

HOY = date(2026, 12, 22)
# La Visa cierra el 20 y vence el 5: lo comprado HOY en un pago cuenta este día.
VENCE = date(2027, 2, 5)
D = Decimal
CENTAVO = Decimal("0.01")
CERO = Decimal("0.00")


def _crear_cat(db: Session, nombre: str, tipo: TipoCategoria, subs: list[str]) -> dict[str, Any]:
    cat = Categoria(id=uuid4(), nombre=nombre, tipo=tipo)
    db.add(cat)
    db.flush()
    out: dict[str, Any] = {"categoria": cat}
    for nom in subs:
        sub = Subcategoria(id=uuid4(), categoria_id=cat.id, nombre=nom)
        db.add(sub)
        out[nom] = sub
    db.flush()
    return out


def crear_categorias_base(db: Session) -> dict[str, dict[str, Any]]:
    """Crea categorías mínimas del catálogo (Gastronomía, Transporte, Otros egreso/ingreso)."""
    return {
        "comida": _crear_cat(db, "Gastronomía", TipoCategoria.EGRESO, ["Restaurantes", "Delivery"]),
        "transporte": _crear_cat(db, "Transporte", TipoCategoria.EGRESO, ["Nafta", "Taxi y apps"]),
        "otros_gasto": _crear_cat(
            db, "Otros", TipoCategoria.EGRESO, ["Regalos", "Ayuda familiar", "Pagos a personas"]
        ),
        "otros_ingreso": _crear_cat(
            db,
            "Otros",
            TipoCategoria.INGRESO,
            ["Regalos", "Ayuda familiar", "Cobros de personas", "Pasó por mi cuenta"],
        ),
    }


def crear_cuenta(
    db: Session,
    usuario: Usuario,
    nombre: str = "Banco",
    *,
    moneda: Moneda = Moneda.ARS,
    saldo: Decimal = CERO,
    tipo_cuenta: TipoCuenta = TipoCuenta.DIA_A_DIA,
    es_efectivo: bool = False,
    es_inversion: bool = False,
    estado: EstadoBilletera = EstadoBilletera.ACTIVA,
    plazo_fijo: bool = False,
    fecha_creacion: Optional[datetime] = None,
) -> Billetera:
    """Crea una cuenta (billetera) y hace flush."""
    b = Billetera(
        id=uuid4(),
        usuario_id=usuario.id,
        nombre=nombre,
        moneda=moneda,
        saldo_inicial=saldo,
        saldo_actual=saldo,
        tipo_cuenta=tipo_cuenta,
        es_efectivo=es_efectivo,
        es_inversion=es_inversion,
        estado=estado,
        pf_monto=D("10000.00") if plazo_fijo else None,
        pf_fecha_constitucion=HOY if plazo_fijo else None,
        pf_fecha_vencimiento=date(2027, 1, 21) if plazo_fijo else None,
        pf_modalidad=ModalidadPlazoFijo.TRADICIONAL if plazo_fijo else None,
        fecha_creacion=fecha_creacion or datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )
    db.add(b)
    db.flush()
    return b


def crear_tarjeta(
    db: Session,
    usuario: Usuario,
    billetera: Billetera,
    nombre: str = "Visa",
    *,
    dia_cierre: int = 20,
    dia_vencimiento: int = 5,
    moneda: Optional[Moneda] = None,
) -> TarjetaCredito:
    """Crea una tarjeta Visa asociada a la cuenta indicada."""
    t = TarjetaCredito(
        id=uuid4(),
        usuario_id=usuario.id,
        billetera_id=billetera.id,
        nombre=nombre,
        red=RedTarjeta.VISA,
        dia_cierre=dia_cierre,
        dia_vencimiento=dia_vencimiento,
        limite_credito=Decimal("5000000.00"),
        moneda=moneda or billetera.moneda,
        estado=EstadoTarjeta.ACTIVA,
    )
    db.add(t)
    db.flush()
    return t


def armar_escenario(
    sdb: Session, monkeypatch, *, con_cuenta_usd: bool = False
) -> dict[str, Any]:
    """Escenario estándar D2: Ana (dueña), grupo Viaje (Ana, Beto, Caro), Banco ARS y Visa."""
    monkeypatch.setattr(dias_habiles_service, "_obtener_feriados_db_sync", lambda _anio: [])
    dias_habiles_service._feriados_cache.update({2025: [], 2026: [], 2027: [], 2028: []})

    api, ana = crear_cliente(sdb, monkeypatch, nombre="Ana")
    cats = crear_categorias_base(sdb)
    banco = crear_cuenta(sdb, ana, "Banco", moneda=Moneda.ARS, saldo=CERO)
    visa = crear_tarjeta(sdb, ana, banco, "Visa", dia_cierre=20, dia_vencimiento=5)
    banco_usd = (
        crear_cuenta(sdb, ana, "Banco USD", moneda=Moneda.USD, saldo=CERO)
        if con_cuenta_usd
        else None
    )
    sdb.commit()

    grupo = crear_grupo_base(api, nombre="Viaje")
    pids = ids_personas(grupo)
    return {
        "api": api,
        "ana": ana,
        "banco": banco,
        "banco_usd": banco_usd,
        "visa": visa,
        "cats": cats,
        "grupo": grupo,
        "gid": grupo["id"],
        "pids": pids,
    }


def crear_gasto_suelto(
    db: Session,
    usuario: Usuario,
    billetera: Billetera,
    cats: dict[str, dict[str, Any]],
    monto: str,
    fecha: date = HOY,
    descripcion: str = "Cena previa",
    *,
    metodo_pago: MetodoPago = MetodoPago.DEBITO,
    tarjeta_id: Optional[UUID] = None,
) -> Transaccion:
    """Crea un gasto común confirmado con transaccion_service."""
    return transaccion_service.crear_transaccion(
        db,
        usuario.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=D(monto),
            moneda=billetera.moneda,
            fecha=fecha,
            descripcion=descripcion,
            categoria_id=cats["comida"]["categoria"].id,
            subcategoria_id=cats["comida"]["Restaurantes"].id,
            metodo_pago=metodo_pago,
            billetera_id=billetera.id,
            tarjeta_id=tarjeta_id,
        ),
        commit=True,
    )


def crear_ingreso_suelto(
    db: Session,
    usuario: Usuario,
    billetera: Billetera,
    cats: dict[str, dict[str, Any]],
    monto: str,
    fecha: date = HOY,
    descripcion: str = "Transferencia recibida",
) -> Transaccion:
    """Crea un ingreso común confirmado con transaccion_service."""
    return transaccion_service.crear_transaccion(
        db,
        usuario.id,
        TransaccionCreate(
            tipo=TipoTransaccion.INGRESO,
            monto=D(monto),
            moneda=billetera.moneda,
            fecha=fecha,
            descripcion=descripcion,
            categoria_id=cats["otros_ingreso"]["categoria"].id,
            subcategoria_id=cats["otros_ingreso"]["Cobros de personas"].id,
            metodo_pago=MetodoPago.TRANSFERENCIA,
            billetera_id=billetera.id,
        ),
        commit=True,
    )


def saldo_cuenta(db: Session, billetera_id: UUID) -> Decimal:
    """Devuelve saldo_actual actualizado de la cuenta en dos decimales."""
    db.expire_all()
    b = db.get(Billetera, billetera_id)
    assert b is not None
    return Decimal(str(b.saldo_actual)).quantize(CENTAVO)


def gasto_total(
    db: Session, usuario_id: UUID, moneda: Moneda = Moneda.ARS, hoy: date = HOY
) -> Decimal:
    """Suma de gastos según condicion_gasto hasta hoy."""
    db.expire_all()
    val = db.scalar(
        select(func.coalesce(func.sum(Transaccion.monto), 0)).where(
            condicion_gasto(usuario_id, moneda=moneda, hoy=hoy)
        )
    )
    return Decimal(str(val or 0)).quantize(CENTAVO)


def ingreso_total(
    db: Session, usuario_id: UUID, moneda: Moneda = Moneda.ARS, hoy: date = HOY
) -> Decimal:
    """Suma de ingresos según condicion_ingreso hasta hoy."""
    db.expire_all()
    val = db.scalar(
        select(func.coalesce(func.sum(Transaccion.monto), 0)).where(
            condicion_ingreso(usuario_id, moneda=moneda, hoy=hoy)
        )
    )
    return Decimal(str(val or 0)).quantize(CENTAVO)


def resumen(db: Session, usuario_id: UUID, hoy: date = HOY) -> ResumenDeudas:
    """Resumen único de deudas (resumen_deudas) en la fecha indicada."""
    db.expire_all()
    return resumen_deudas(db, usuario_id, hoy=hoy)


def saldo_deuda_grupo_en_movimientos(
    db: Session, usuario_id: UUID, grupo_id: UUID, moneda: Moneda
) -> Decimal:
    """Suma con signo (ALTA positiva, PAGO/PERDON negativa) de movimientos de la deuda del grupo."""
    deuda = db.execute(
        select(Deuda).where(
            Deuda.usuario_id == usuario_id,
            Deuda.grupo_division_id == grupo_id,
            Deuda.moneda == moneda,
        )
    ).scalar_one_or_none()
    if deuda is None:
        return CERO
    movs = db.scalars(select(MovimientoDeuda).where(MovimientoDeuda.deuda_id == deuda.id)).all()
    total = CERO
    for m in movs:
        cap = Decimal(str(m.monto_capital)).quantize(CENTAVO)
        total += cap if m.tipo == TipoMovimientoDeuda.ALTA else -cap
    return total.quantize(CENTAVO)


def verificar_invariantes_grupo(
    db: Session, usuario_id: UUID, grupo_id: UUID | str, hoy: date = HOY
) -> None:
    """
    Verificación común después de cada operación:
    1) Suma con signo de los movimientos de la deuda del grupo == saldo del motor en cada moneda.
    2) Saldo de cada cuenta del usuario == saldo_inicial + suma de impactos aplicados.
    """
    db.expire_all()
    gid = UUID(str(grupo_id))
    participante = db.execute(
        select(ParticipanteDivision).where(
            ParticipanteDivision.grupo_id == gid,
            ParticipanteDivision.usuario_id == usuario_id,
        )
    ).scalar_one_or_none()
    assert participante is not None

    if participante.anotar == ANOTAR_NUNCA:
        deudas_g = db.scalars(
            select(Deuda).where(Deuda.usuario_id == usuario_id, Deuda.grupo_division_id == gid)
        ).all()
        assert deudas_g == [], f"En 'nunca' no debe haber deuda del grupo: {deudas_g}"
        marcadas = db.scalars(
            select(Transaccion.id)
            .join(AnotacionDivision, Transaccion.anotacion_division_id == AnotacionDivision.id)
            .where(AnotacionDivision.grupo_id == gid, AnotacionDivision.usuario_id == usuario_id)
        ).all()
        assert marcadas == [], f"En 'nunca' no debe haber filas marcadas: {marcadas}"
    else:
        liqs = liquidar_grupos(db, [gid], con_pases=False).get(gid, [])
        saldos_motor = {
            liq.moneda: Decimal(str(liq.saldos.get(participante.id, CERO))).quantize(CENTAVO)
            for liq in liqs
        }
        for moneda in (Moneda.ARS, Moneda.USD):
            esp = saldos_motor.get(moneda, CERO)
            real = saldo_deuda_grupo_en_movimientos(db, usuario_id, gid, moneda)
            assert real == esp, f"Deuda grupo {moneda.value}: movs={real} != motor={esp}"

    cuentas = db.scalars(select(Billetera).where(Billetera.usuario_id == usuario_id)).all()
    for cuenta in cuentas:
        txs = db.scalars(
            select(Transaccion).where(
                Transaccion.billetera_id == cuenta.id,
                Transaccion.saldo_aplicado.is_(True),
            )
        ).all()
        suma_aplicada = Decimal(str(cuenta.saldo_inicial)).quantize(CENTAVO)
        for tx in txs:
            if tx.metodo_pago == MetodoPago.CREDITO:
                continue
            if tx.es_padre_cuotas:
                continue
            m = Decimal(str(tx.monto)).quantize(CENTAVO)
            suma_aplicada += m if tx.tipo == TipoTransaccion.INGRESO else -m
        assert Decimal(str(cuenta.saldo_actual)).quantize(CENTAVO) == suma_aplicada, (
            f"Cuenta {cuenta.nombre}: saldo_actual={cuenta.saldo_actual} != aplicado={suma_aplicada}"
        )


def post_gasto(api: TestClient, gid: str, cuerpo: dict[str, Any], headers: dict[str, str] | None = None):
    return api.post(f"/division/grupos/{gid}/gastos", json=cuerpo, headers=headers or {})


def foto(db: Session, *modelos) -> dict[str, list[tuple]]:
    """Todas las columnas de todas las filas, para comprobar que algo no cambió nada."""
    from app.models.division import AnotacionDivision, EventoDivision, GastoDivision, GrupoDivision
    from app.models.division import ParteGastoDivision, PaseDivision

    db.expire_all()
    tablas = modelos or (
        Transaccion, Billetera, Deuda, MovimientoDeuda, GrupoDivision, GastoDivision,
        ParteGastoDivision, PaseDivision, AnotacionDivision, EventoDivision,
    )
    return {
        m.__tablename__: sorted((tuple(f) for f in db.execute(select(m.__table__)).all()), key=repr)
        for m in tablas
    }


def cargar_cena(esc: dict[str, Any], **cambios: Any) -> dict[str, Any]:
    """AN1: Cena de 10000 que paga Ana desde Banco, entre los tres."""
    cuerpo = {
        "descripcion": "Cena", "total": "10000",
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        "mi_pago": {"cuenta_id": str(esc["banco"].id)},
    } | cambios
    r = post_gasto(esc["api"], esc["gid"], cuerpo)
    assert r.status_code == 201, r.text
    return r.json()


def cargar_nafta(esc: dict[str, Any]) -> dict[str, Any]:
    """AN3: Nafta de 5000 que paga Beto, entre los tres."""
    r = post_gasto(esc["api"], esc["gid"], {
        "descripcion": "Nafta", "total": "5000",
        "pagadores": [{"participante_id": esc["pids"]["Beto"]}],
    })
    assert r.status_code == 201, r.text
    return r.json()


def cargar_pase(esc: dict[str, Any], de: str, a: str, monto: str, **datos: Any):
    return esc["api"].post(f"/division/grupos/{esc['gid']}/pases", json={
        "de_id": esc["pids"][de], "a_id": esc["pids"][a], "monto": monto, **datos,
    })


def numeros_usuario(
    db: Session, usuario_id: UUID, banco_id: UUID, hoy: date = HOY
) -> tuple:
    """(saldo de Banco, gasto, ingreso, Te deben, Debés) en pesos para un usuario."""
    res = resumen(db, usuario_id, hoy=hoy)
    return (
        saldo_cuenta(db, banco_id),
        gasto_total(db, usuario_id, hoy=hoy),
        ingreso_total(db, usuario_id, hoy=hoy),
        sum((d.saldo for d in res.te_deben if d.moneda == "ARS"), CERO),
        sum((d.saldo for d in res.debes if d.moneda == "ARS"), CERO),
    )


def numeros(db: Session, esc: dict[str, Any], hoy: date = HOY) -> tuple:
    """(saldo de Banco, gasto, ingreso, Te deben, Debés) en pesos."""
    return numeros_usuario(db, esc["ana"].id, esc["banco"].id, hoy=hoy)


def armar_escenario_compartido(
    sdb: Session, monkeypatch, *, con_cuenta_usd: bool = False
) -> dict[str, Any]:
    """Escenario D3: Ana (dueña) y Beto con cuenta (Banco ARS + Visa c/u), Caro solo nombre."""
    from tests.deudas.ayuda_deudas import crear_usuario

    esc = armar_escenario(sdb, monkeypatch, con_cuenta_usd=con_cuenta_usd)
    beto = crear_usuario(sdb, f"beto_{uuid4().hex[:6]}@argentum.com")
    beto.nombre = "Beto"
    sdb.flush()
    banco_beto = crear_cuenta(sdb, beto, "Banco Beto", moneda=Moneda.ARS, saldo=CERO)
    visa_beto = crear_tarjeta(sdb, beto, banco_beto, "Visa Beto", dia_cierre=20, dia_vencimiento=5)
    banco_beto_usd = (
        crear_cuenta(sdb, beto, "Banco Beto USD", moneda=Moneda.USD, saldo=CERO)
        if con_cuenta_usd
        else None
    )
    beto_part = sdb.get(ParticipanteDivision, UUID(esc["pids"]["Beto"]))
    assert beto_part is not None
    beto_part.usuario_id = beto.id
    sdb.commit()
    esc.update({
        "beto": beto,
        "banco_beto": banco_beto,
        "visa_beto": visa_beto,
        "banco_beto_usd": banco_beto_usd,
    })
    return esc


def crear_usuario_con_banco(
    sdb: Session, nombre: str = "Dani", *, con_cuenta_usd: bool = False
) -> dict[str, Any]:
    """Crea un usuario con Banco ARS (saldo 0) y Visa, opcionalmente Banco USD."""
    from tests.deudas.ayuda_deudas import crear_usuario

    u = crear_usuario(sdb, f"{nombre.lower()}_{uuid4().hex[:6]}@argentum.com")
    u.nombre = nombre
    sdb.flush()
    banco = crear_cuenta(sdb, u, f"Banco {nombre}", moneda=Moneda.ARS, saldo=CERO)
    visa = crear_tarjeta(sdb, u, banco, f"Visa {nombre}", dia_cierre=20, dia_vencimiento=5)
    banco_usd = (
        crear_cuenta(sdb, u, f"Banco {nombre} USD", moneda=Moneda.USD, saldo=CERO)
        if con_cuenta_usd
        else None
    )
    sdb.commit()
    return {"usuario": u, "banco": banco, "visa": visa, "banco_usd": banco_usd}


def verificar_ambos(db: Session, esc: dict[str, Any], hoy: date = HOY) -> None:
    """Verifica invariantes de grupo y cuentas para Ana y Beto."""
    verificar_invariantes_grupo(db, esc["ana"].id, esc["gid"], hoy=hoy)
    verificar_invariantes_grupo(db, esc["beto"].id, esc["gid"], hoy=hoy)


def sacar_todo(sdb, esc: dict, gid: str | None = None) -> None:
    """Deshace lo que el grupo anotó en mis cuentas, como al salir eligiendo sacar."""
    from app.services.division.anotar_borrado import sacar_lo_anotado

    sacar_lo_anotado(sdb, UUID(gid or esc["gid"]), esc["ana"].id)
    sdb.commit()
