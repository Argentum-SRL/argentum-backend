"""Acomoda los períodos de presupuestos mensuales cuando el mes sigue al cobro (S3)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.core.config import settings
from app.models.periodo_presupuesto import PeriodoPresupuesto
from app.models.presupuesto import (
    EstadoPresupuesto,
    PeriodoPresupuestoTipo,
    Presupuesto,
    RenovacionPresupuesto,
)
from app.models.usuario import Usuario
from app.services.dashboard_service import (
    MIN_DIAS_MES,
    _filas_de_mes,
    get_ciclo_fechas,
    sigue_al_cobro,
    siguiente_de_siempre,
)


def _insertar_periodo_si_falta(
    db: Session,
    presu: Presupuesto,
    fecha_inicio: date,
    fecha_fin: date,
    monto_limite: Optional[Decimal] = None,
) -> None:
    """Inserta el período con on_conflict_do_nothing sobre (presupuesto_id, fecha_inicio)."""
    dialect_name = db.bind.dialect.name if db.bind is not None else "postgresql"
    if dialect_name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    else:
        from sqlalchemy.dialects.postgresql import insert as dialect_insert

    valores = {
        "id": uuid4(),
        "presupuesto_id": presu.id,
        "fecha_inicio": fecha_inicio,
        "fecha_fin": fecha_fin,
        "monto_limite": presu.monto if monto_limite is None else monto_limite,
        "fecha_creacion": datetime.now(timezone.utc),
    }
    stmt = dialect_insert(PeriodoPresupuesto).values(**valores).on_conflict_do_nothing(
        index_elements=["presupuesto_id", "fecha_inicio"]
    )
    db.execute(stmt)
    db.flush()


def _dias_en_comun(per: PeriodoPresupuesto, ini: date, fin: date) -> int:
    """Cuántos días de `per` caen entre `ini` y `fin` (0 o menos si no se tocan)."""
    return (min(per.fecha_fin, fin) - max(per.fecha_inicio, ini)).days + 1


def volver_a_siempre(db: Session, usuario: Usuario, hoy: date) -> None:
    """Devuelve los últimos períodos mensuales al calendario de siempre, sin crear avisos ni commit."""
    meses = [get_ciclo_fechas(usuario, hoy)]
    for _ in range(2):
        meses.append(get_ciclo_fechas(usuario, meses[-1][0] - timedelta(days=1)))
    presupuestos = (
        db.execute(
            select(Presupuesto)
            .options(selectinload(Presupuesto.periodos))
            .where(
                Presupuesto.usuario_id == usuario.id,
                Presupuesto.eliminado_en.is_(None),
                Presupuesto.estado != EstadoPresupuesto.FINALIZADO,
                Presupuesto.periodo == PeriodoPresupuestoTipo.MENSUAL,
            )
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )
    for presu in presupuestos:
        se_renueva = (
            presu.estado == EstadoPresupuesto.ACTIVO
            and presu.renovacion == RenovacionPresupuesto.AUTOMATICA
        )
        # El tope que valía en cada mes: el del período que más días le cubría; el de hoy, el actual
        topes = {}
        for ini, fin in meses:
            tocaban = [p for p in presu.periodos if _dias_en_comun(p, ini, fin) > 0]
            if tocaban:
                mayor = max(tocaban, key=lambda p: (_dias_en_comun(p, ini, fin), p.fecha_inicio))
                topes[ini] = presu.monto if ini <= hoy <= fin else mayor.monto_limite

        libres = list(presu.periodos)
        faltan: list[tuple[date, date]] = []
        quedan: list[tuple[PeriodoPresupuesto, date, date]] = []
        for ini, fin in meses:
            tocan = [p for p in libres if _dias_en_comun(p, ini, fin) > 0]
            if not tocan:
                faltan.append((ini, fin))
                continue
            per = max(tocan, key=lambda p: (_dias_en_comun(p, ini, fin), p.fecha_inicio))
            libres.remove(per)
            quedan.append((per, ini, fin))
        for sobra in [p for p in libres if p.fecha_fin >= meses[-1][0]]:
            db.delete(sobra)
        db.flush()
        # Dos pasadas: (presupuesto, comienzo) es único y los comienzos se pueden cruzar
        for i, (per, _, fin) in enumerate(quedan):
            per.fecha_inicio, per.fecha_fin = date(1900, 1, 1 + i), fin
        db.flush()
        for per, ini, _ in quedan:
            per.fecha_inicio = ini
            per.monto_limite = topes[ini]
        db.flush()
        for ini, fin in faltan:
            # Solo rellena un hueco: nunca crea un período antes del primero que tenía,
            # ni en uno que renueva la persona si ese mes no lo tenía.
            if (ini in topes or se_renueva) and any(p.fecha_fin < ini for p in libres):
                _insertar_periodo_si_falta(db, presu, ini, fin, topes.get(ini))
        db.expire(presu, ["periodos"])


def acomodar_periodos(db: Session, usuario: Usuario, hoy: date) -> None:
    """Alinea los períodos de presupuestos mensuales a m0, m1 y m2 sin crear avisos ni commit."""
    m0_ini, m0_fin = get_ciclo_fechas(usuario, hoy)
    m1_ini, _ = get_ciclo_fechas(usuario, m0_ini - timedelta(days=1))
    m2_ini, _ = get_ciclo_fechas(usuario, m1_ini - timedelta(days=1))
    inicios_m = (m0_ini, m1_ini, m2_ini)
    filas_set = set(_filas_de_mes(usuario))

    presupuestos = (
        db.execute(
            select(Presupuesto)
            .options(selectinload(Presupuesto.periodos))
            .where(
                Presupuesto.usuario_id == usuario.id,
                Presupuesto.eliminado_en.is_(None),
                Presupuesto.estado != EstadoPresupuesto.FINALIZADO,
                Presupuesto.periodo == PeriodoPresupuestoTipo.MENSUAL,
            )
        )
        .scalars()
        .all()
    )

    for presu in presupuestos:
        grupos: dict[int, list[PeriodoPresupuesto]] = {0: [], 1: [], 2: []}
        for per in presu.periodos:
            if per.fecha_fin < m2_ini:
                continue
            idx = min(
                (0, 1, 2),
                key=lambda i: (abs((per.fecha_inicio - inicios_m[i]).days), i),
            )
            grupos[idx].append(per)

        g0, g1, g2 = grupos[0], grupos[1], grupos[2]
        p0_antes_inicio: date | None = None

        if g0:
            p0 = min(g0, key=lambda p: (p.fecha_inicio, str(p.id)))
            p0_antes_inicio = p0.fecha_inicio
            sobrantes = [p for p in g0 if p.id != p0.id]
            for sobra in sobrantes:
                db.delete(sobra)
            if sobrantes:
                db.flush()
            p0.fecha_inicio = m0_ini
            p0.fecha_fin = m0_fin
            db.flush()
        elif (
            presu.estado == EstadoPresupuesto.ACTIVO
            and presu.renovacion == RenovacionPresupuesto.AUTOMATICA
        ):
            _insertar_periodo_si_falta(db, presu, m0_ini, m0_fin)

        if g1:
            p1 = max(g1, key=lambda p: (p.fecha_fin, p.fecha_inicio))
            p1_antes_inicio = p1.fecha_inicio
            ref_corte = min(m0_ini, p0_antes_inicio) if p0_antes_inicio else m0_ini
            fin_siempre_p1 = siguiente_de_siempre(
                usuario, p1.fecha_inicio + timedelta(days=MIN_DIAS_MES)
            ) - timedelta(days=1)
            toca_o_pegado = (
                p1.fecha_fin >= ref_corte - timedelta(days=1)
                or (m0_ini in filas_set and p1.fecha_fin >= fin_siempre_p1)
            )
            nuevo_fin_1 = m0_ini - timedelta(days=1)
            if toca_o_pegado and (
                nuevo_fin_1 >= p1.fecha_inicio or m1_ini in filas_set
            ):
                p1.fecha_fin = nuevo_fin_1

            if m1_ini in filas_set:
                if p1.fecha_inicio != m1_ini:
                    colisiones = [
                        p for p in g1 if p.id != p1.id and p.fecha_inicio == m1_ini
                    ]
                    for col in colisiones:
                        db.delete(col)
                    if colisiones:
                        db.flush()
                    p1.fecha_inicio = m1_ini
                if p1.fecha_fin < p1.fecha_inicio:
                    p1.fecha_fin = nuevo_fin_1

                if g2:
                    p2 = max(g2, key=lambda p: (p.fecha_fin, p.fecha_inicio))
                    ref_corte_2 = min(m1_ini, p1_antes_inicio)
                    nuevo_fin_2 = m1_ini - timedelta(days=1)
                    if (
                        p2.fecha_fin >= ref_corte_2 - timedelta(days=1)
                        and nuevo_fin_2 >= p2.fecha_inicio
                    ):
                        p2.fecha_fin = nuevo_fin_2
        elif (
            g2
            and m1_ini in filas_set
            and presu.estado == EstadoPresupuesto.ACTIVO
            and presu.renovacion == RenovacionPresupuesto.AUTOMATICA
        ):
            # Un período se partió en dos meses: se agrega el del medio para que nada quede afuera.
            p2 = max(g2, key=lambda p: (p.fecha_fin, p.fecha_inicio))
            if p2.fecha_inicio < m1_ini <= p2.fecha_fin:
                p2.fecha_fin = m1_ini - timedelta(days=1)
                _insertar_periodo_si_falta(db, presu, m1_ini, m0_ini - timedelta(days=1))

        db.flush()
        db.expire(presu, ["periodos"])


def acomodar_si_sigue_cobro(
    db: Session,
    presupuesto: Presupuesto,
    hoy: date,
    usuario: Optional[Usuario] = None,
) -> Optional[PeriodoPresupuesto]:
    """Si el presupuesto es mensual y el usuario sigue al cobro, acomoda y devuelve el de hoy."""
    p_tipo = (
        presupuesto.periodo.value
        if hasattr(presupuesto.periodo, "value")
        else str(presupuesto.periodo)
    )
    if p_tipo != PeriodoPresupuestoTipo.MENSUAL.value:
        return None
    usr = (
        usuario
        or getattr(presupuesto, "usuario", None)
        or db.get(Usuario, presupuesto.usuario_id)
    )
    if usr is None or not sigue_al_cobro(usr):
        return None
    acomodar_periodos(db, usr, hoy)
    db.refresh(presupuesto, attribute_names=["periodos"])
    return next(
        (p for p in presupuesto.periodos if p.fecha_inicio <= hoy <= p.fecha_fin),
        None,
    )


def cortar_estirado_si_esta_apagado(
    presupuesto: Presupuesto,
    usuario: Optional[Usuario],
    nuevo_inicio: date,
) -> None:
    """Con la función apagada, corta el período que quedó estirado esperando el cobro: nada cuenta en dos."""
    if settings.MES_SIGUE_COBRO or getattr(usuario, "mes_modo", "fijo") != "cobro":
        return
    for per in presupuesto.periodos:
        if per.fecha_inicio < nuevo_inicio <= per.fecha_fin:
            per.fecha_fin = nuevo_inicio - timedelta(days=1)


def reajustar_si_tiene_filas(
    db: Session,
    usuario: Usuario,
    hoy: date,
    commit: bool = True,
) -> bool:
    """Si el usuario tiene filas en inicios_mes, acomoda sus presupuestos y devuelve True."""
    if not _filas_de_mes(usuario):
        return False
    acomodar_periodos(db, usuario, hoy)
    if commit:
        db.commit()
    else:
        db.flush()
    return True
