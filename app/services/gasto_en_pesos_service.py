"""
Paso a pesos de las compras en dólares con tarjeta cuyo resumen se pagó con pesos.

La deuda (Cuota y GrupoCuotas) sigue siempre en dólares: solo cambia la transacción
hija de la cuota, conservando los dólares originales como dato.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from sqlalchemy.orm import Session, joinedload

from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import PagoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.services.definiciones_service import compra_del_espejo
from app.services.fecha_pago_tarjeta_service import _clave_dt, _saldo_para_resumen
from app.services.pesificacion_service import TIPO_ESTIMADO, TIPO_INFORMADO
from app.services.resumen_tarjeta_service import _tabla_saldo_arrastrado_existe
from app.utils.cuotas import monto_efectivo_cuota

_CERO = Decimal("0")
_CENTAVO = Decimal("0.01")
_CUATRO_DEC = Decimal("0.0001")
_UUID_NULO = UUID(int=0)


@dataclass
class _Fuente:
    """Fuente en dólares (y su equivalente en pesos si vino de pesos) que cubre un grupo."""

    tipo: str  # "pesos" | "dolares" | "falta"
    usd: Decimal
    pesos: Decimal | None
    es_estimado: bool


def _redondeo(valor: Decimal) -> Decimal:
    """Redondea plata a centavos con ROUND_HALF_UP."""
    return valor.quantize(_CENTAVO, rounding=ROUND_HALF_UP)


def _es_pago_pesificado(pago: Transaccion) -> bool:
    """Indica si el pago salió en pesos para pagar deuda en dólares."""
    return (
        pago.moneda == Moneda.ARS
        and pago.moneda_original == Moneda.USD
        and pago.monto_original is not None
    )


def _fecha_compra(cuota: Cuota) -> date:
    """Fecha de la compra original (padre), o el vencimiento si falta."""
    padre = getattr(getattr(cuota, "grupo", None), "transaccion_padre", None)
    fecha_p = getattr(padre, "fecha", None)
    if isinstance(fecha_p, date):
        return fecha_p
    return cuota.fecha_vencimiento


def volver_a_la_deuda(cuota: Cuota) -> None:
    """Devuelve la hija a la moneda de la deuda si había pasado a pesos."""
    grupo = getattr(cuota, "grupo", None)
    if grupo is None or grupo.tarjeta_id is None or grupo.moneda is None:
        return
    hija = getattr(cuota, "transaccion", None)
    if hija is None:
        return
    if hija.moneda != grupo.moneda and hija.moneda_original == grupo.moneda:
        hija.monto = monto_efectivo_cuota(cuota)
        hija.moneda = grupo.moneda
        hija.monto_original = None
        hija.moneda_original = None
        hija.cotizacion_aplicada = None
        hija.tipo_dolar_usado = None


def pagado_en_pesos(cuotas: list[Cuota]) -> tuple[Decimal | None, bool]:
    """Pesos que salieron por las cuotas en dólares pagadas con pesos, y si alguno es estimado."""
    hijas = [
        c.transaccion
        for c in cuotas
        if c.transaccion is not None
        and c.transaccion.moneda == Moneda.ARS
        and c.transaccion.moneda_original == Moneda.USD
    ]
    if not hijas:
        return None, False
    total = sum((Decimal(str(h.monto)) for h in hijas), _CERO)
    return total, any(h.tipo_dolar_usado == TIPO_ESTIMADO for h in hijas)


def _pasar_hija_a_pesos(cuota: Cuota, monto_ars: Decimal, tipo_dolar: str) -> None:
    """Actualiza la transacción hija de una cuota en dólares a su monto en pesos."""
    hija = getattr(cuota, "transaccion", None)
    if hija is None:
        return
    monto_orig = monto_efectivo_cuota(cuota)
    if monto_orig == _CERO:
        return
    cot = (abs(monto_ars) / abs(monto_orig)).quantize(_CUATRO_DEC, rounding=ROUND_HALF_UP)
    hija.monto = monto_ars
    hija.moneda = Moneda.ARS
    hija.monto_original = monto_orig
    hija.moneda_original = Moneda.USD
    hija.cotizacion_aplicada = cot
    hija.tipo_dolar_usado = tipo_dolar


def _calcular_usos_pago(
    pago: Transaccion,
    psas: list[PagoSaldoArrastrado],
    grupos_del_pago: list[tuple[UUID | None, date, Decimal]],
) -> dict[tuple[str, UUID | None], Decimal | None]:
    """
    Reparte los pesos de un pago entre todos sus usos en dólares (primero sus
    PagoSaldoArrastrado, después lo propio de cada grupo), con redondeo acumulado.
    Un pago en dólares devuelve None en cada uso.
    """
    tramos: list[tuple[tuple[str, UUID | None], Decimal]] = []
    for ps in sorted(psas, key=lambda x: (_clave_dt(x.fecha_creacion), x.id)):
        tramos.append((("psa", ps.id), Decimal(str(ps.monto_aplicado))))
    for s_id, _, propio in sorted(
        grupos_del_pago, key=lambda g: (g[1], g[0] if g[0] is not None else _UUID_NULO)
    ):
        tramos.append((("propio", s_id), propio))

    if not _es_pago_pesificado(pago):
        return {clave: None for clave, _ in tramos}

    suma_usos = sum((m for _, m in tramos), _CERO)
    base = max(Decimal(str(pago.monto_original)), suma_usos)
    if base <= _CERO:
        return {clave: _CERO for clave, _ in tramos}

    monto_pesos = Decimal(str(pago.monto))
    resultado: dict[tuple[str, UUID | None], Decimal | None] = {}
    acum = _CERO
    for clave, monto_usd in tramos:
        fin = acum + monto_usd
        resultado[clave] = _redondeo(monto_pesos * fin / base) - _redondeo(
            monto_pesos * acum / base
        )
        acum = fin
    return resultado


def pasar_a_pesos_lo_pagado(db: Session, pagos_ids: set[UUID]) -> None:
    """
    Rehace desde cero el paso a pesos de las cuotas en dólares con tarjeta
    pagadas por pagos_ids. Nunca hace commit.
    """
    if not pagos_ids:
        return

    cuotas = (
        db.query(Cuota)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .options(
            joinedload(Cuota.transaccion),
            joinedload(Cuota.grupo).joinedload(GrupoCuotas.transaccion_padre),
        )
        .filter(
            Cuota.transaccion_pago_id.in_(pagos_ids),
            GrupoCuotas.tarjeta_id.is_not(None),
            GrupoCuotas.moneda == Moneda.USD,
        )
        .all()
    )
    if not cuotas:
        return

    # 1. Volver todas a la moneda de la deuda antes de recalcular
    for c in cuotas:
        volver_a_la_deuda(c)

    tarjeta_ids = {
        c.grupo.tarjeta_id
        for c in cuotas
        if c.grupo is not None and c.grupo.tarjeta_id is not None
    }
    tarjetas: dict[UUID, TarjetaCredito] = {
        t.id: t
        for t in db.query(TarjetaCredito).filter(TarjetaCredito.id.in_(tarjeta_ids)).all()
    }

    pagos_cuotas_ids = {
        c.transaccion_pago_id for c in cuotas if c.transaccion_pago_id is not None
    }
    tabla_saldos = _tabla_saldo_arrastrado_existe(db)

    saldos_por_origen: dict[UUID, list[SaldoArrastradoTarjeta]] = {}
    saldos_por_id: dict[UUID, SaldoArrastradoTarjeta] = {}
    if tabla_saldos:
        for s in (
            db.query(SaldoArrastradoTarjeta)
            .filter(SaldoArrastradoTarjeta.transaccion_origen_id.in_(pagos_cuotas_ids))
            .all()
        ):
            saldos_por_origen.setdefault(s.transaccion_origen_id, []).append(s)
            saldos_por_id[s.id] = s

    # 2. Agrupar cuotas por (pago P, saldo S)
    grupos: dict[tuple[UUID, UUID | None], list[Cuota]] = {}
    for c in cuotas:
        p_id = c.transaccion_pago_id
        if p_id is None or c.grupo is None or c.grupo.tarjeta_id is None:
            continue
        tarjeta = tarjetas.get(c.grupo.tarjeta_id)
        saldos_p = saldos_por_origen.get(p_id, [])
        saldo = (
            _saldo_para_resumen(saldos_p, tarjeta, Moneda.USD, c.fecha_vencimiento)
            if (saldos_p and tarjeta is not None)
            else None
        )
        s_id = saldo.id if saldo is not None else None
        grupos.setdefault((p_id, s_id), []).append(c)

    saldos_usados_ids = {s_id for _, s_id in grupos if s_id is not None}
    psa_por_saldo: dict[UUID, list[PagoSaldoArrastrado]] = {}
    pagos_extra_ids: set[UUID] = set()
    if tabla_saldos and saldos_usados_ids:
        for ps in (
            db.query(PagoSaldoArrastrado)
            .filter(PagoSaldoArrastrado.saldo_arrastrado_id.in_(saldos_usados_ids))
            .all()
        ):
            psa_por_saldo.setdefault(ps.saldo_arrastrado_id, []).append(ps)
            if ps.transaccion_pago_id not in pagos_cuotas_ids:
                pagos_extra_ids.add(ps.transaccion_pago_id)

    todos_pagos_ids = pagos_cuotas_ids | pagos_extra_ids
    pagos_por_id: dict[UUID, Transaccion] = {
        p.id: p
        for p in db.query(Transaccion).filter(Transaccion.id.in_(todos_pagos_ids)).all()
    }

    # Cargar cuotas y saldos de pagos que bajaron S pero no están en pagos_ids
    cuotas_extra_grupos: dict[tuple[UUID, UUID | None], list[Cuota]] = {}
    if pagos_extra_ids:
        if tabla_saldos:
            for s in (
                db.query(SaldoArrastradoTarjeta)
                .filter(SaldoArrastradoTarjeta.transaccion_origen_id.in_(pagos_extra_ids))
                .all()
            ):
                saldos_por_origen.setdefault(s.transaccion_origen_id, []).append(s)
                saldos_por_id[s.id] = s

        cuotas_extra = (
            db.query(Cuota)
            .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
            .options(joinedload(Cuota.grupo))
            .filter(
                Cuota.transaccion_pago_id.in_(pagos_extra_ids),
                GrupoCuotas.tarjeta_id.is_not(None),
                GrupoCuotas.moneda == Moneda.USD,
            )
            .all()
        )
        t_extra_ids = {
            c.grupo.tarjeta_id
            for c in cuotas_extra
            if c.grupo is not None
            and c.grupo.tarjeta_id is not None
            and c.grupo.tarjeta_id not in tarjetas
        }
        if t_extra_ids:
            for t in db.query(TarjetaCredito).filter(TarjetaCredito.id.in_(t_extra_ids)).all():
                tarjetas[t.id] = t

        for c in cuotas_extra:
            p_id = c.transaccion_pago_id
            if p_id is None or c.grupo is None or c.grupo.tarjeta_id is None:
                continue
            tarjeta = tarjetas.get(c.grupo.tarjeta_id)
            saldos_p = saldos_por_origen.get(p_id, [])
            saldo = (
                _saldo_para_resumen(saldos_p, tarjeta, Moneda.USD, c.fecha_vencimiento)
                if (saldos_p and tarjeta is not None)
                else None
            )
            s_id = saldo.id if saldo is not None else None
            cuotas_extra_grupos.setdefault((p_id, s_id), []).append(c)

    psa_por_pago: dict[UUID, list[PagoSaldoArrastrado]] = {}
    if tabla_saldos:
        for ps in (
            db.query(PagoSaldoArrastrado)
            .filter(PagoSaldoArrastrado.transaccion_pago_id.in_(todos_pagos_ids))
            .all()
        ):
            psa_por_pago.setdefault(ps.transaccion_pago_id, []).append(ps)

    # 3 y 4. Lo propio de cada grupo y los usos de cada pago (calculados una sola vez)
    grupos_por_pago: dict[UUID, list[tuple[UUID | None, date, Decimal]]] = {}
    propio_por_grupo: dict[tuple[UUID, UUID | None], Decimal] = {}
    for (p_id, s_id), cuotas_g in list(grupos.items()) + list(cuotas_extra_grupos.items()):
        saldo_obj = saldos_por_id.get(s_id) if s_id is not None else None
        suma_g = sum((monto_efectivo_cuota(c) for c in cuotas_g), _CERO)
        monto_ini = Decimal(str(saldo_obj.monto_inicial)) if saldo_obj is not None else _CERO
        propio = max(_CERO, suma_g - monto_ini)
        venc_min = min(c.fecha_vencimiento for c in cuotas_g)
        grupos_por_pago.setdefault(p_id, []).append((s_id, venc_min, propio))
        propio_por_grupo[(p_id, s_id)] = propio

    usos_por_pago: dict[UUID, dict[tuple[str, UUID | None], Decimal | None]] = {}
    for p_id, pago_obj in pagos_por_id.items():
        usos_por_pago[p_id] = _calcular_usos_pago(
            pago_obj,
            psa_por_pago.get(p_id, []),
            grupos_por_pago.get(p_id, []),
        )

    # 5 a 9. Repartir fuentes y pasar a pesos las cuotas de cada grupo pedido
    for (p_id, s_id), cuotas_g in grupos.items():
        pago_p = pagos_por_id.get(p_id)
        if pago_p is None:
            continue
        saldo_s = saldos_por_id.get(s_id) if s_id is not None else None

        positivas = [c for c in cuotas_g if monto_efectivo_cuota(c) > _CERO]
        negativas = [c for c in cuotas_g if monto_efectivo_cuota(c) < _CERO]

        fuentes_pago: list[_Fuente] = []
        propio = propio_por_grupo.get((p_id, s_id), _CERO)
        if propio > _CERO:
            pesos_propio = usos_por_pago[p_id].get(("propio", s_id))
            if pesos_propio is not None:
                fuentes_pago.append(
                    _Fuente(
                        tipo="pesos",
                        usd=propio,
                        pesos=pesos_propio,
                        es_estimado=pago_p.tipo_dolar_usado == TIPO_ESTIMADO,
                    )
                )
            else:
                fuentes_pago.append(_Fuente(tipo="dolares", usd=propio, pesos=None, es_estimado=False))

        if s_id is not None:
            psas_s = [
                (ps, pagos_por_id[ps.transaccion_pago_id])
                for ps in psa_por_saldo.get(s_id, [])
                if ps.transaccion_pago_id in pagos_por_id
            ]
            psas_s.sort(
                key=lambda item: (
                    item[1].fecha,
                    _clave_dt(item[1].fecha_creacion),
                    _clave_dt(item[0].fecha_creacion),
                )
            )
            for ps, tx_q in psas_s:
                usd_ps = Decimal(str(ps.monto_aplicado))
                if usd_ps <= _CERO:
                    continue
                pesos_ps = usos_por_pago[tx_q.id].get(("psa", ps.id))
                if pesos_ps is not None:
                    fuentes_pago.append(
                        _Fuente(
                            tipo="pesos",
                            usd=usd_ps,
                            pesos=pesos_ps,
                            es_estimado=tx_q.tipo_dolar_usado == TIPO_ESTIMADO,
                        )
                    )
                else:
                    fuentes_pago.append(
                        _Fuente(tipo="dolares", usd=usd_ps, pesos=None, es_estimado=False)
                    )

        fuentes_en_pesos = [f for f in fuentes_pago if f.tipo == "pesos"]
        total_pesos_f = sum((f.pesos for f in fuentes_en_pesos if f.pesos is not None), _CERO)
        total_usd_f = sum((f.usd for f in fuentes_en_pesos), _CERO)

        r_devuelto = sum((-monto_efectivo_cuota(c) for c in negativas), _CERO)
        pesos_r: Decimal | None = None
        fuentes: list[_Fuente] = []
        if r_devuelto > _CERO:
            if total_usd_f > _CERO:
                pesos_r = _redondeo(r_devuelto * total_pesos_f / total_usd_f)
                fuentes.append(_Fuente(tipo="pesos", usd=r_devuelto, pesos=pesos_r, es_estimado=False))
            else:
                fuentes.append(_Fuente(tipo="dolares", usd=r_devuelto, pesos=None, es_estimado=False))

        fuentes.extend(fuentes_pago)
        if saldo_s is not None and Decimal(str(saldo_s.monto_restante)) > _CERO:
            fuentes.append(
                _Fuente(
                    tipo="falta",
                    usd=Decimal(str(saldo_s.monto_restante)),
                    pesos=None,
                    es_estimado=False,
                )
            )

        tipo_dolar_grupo = (
            TIPO_ESTIMADO
            if any(f.es_estimado for f in fuentes_en_pesos)
            else TIPO_INFORMADO
        )

        # 6 y 7. Cuotas positivas de la compra más vieja a la más nueva
        positivas.sort(key=lambda c: (_fecha_compra(c), c.fecha_vencimiento, c.id))
        positivas_en_pesos: list[Cuota] = []
        idx_f = 0
        usado_f = _CERO

        for c in positivas:
            monto_c = monto_efectivo_cuota(c)
            falta_c = monto_c
            dp = _CERO
            pp = _CERO
            dd = _CERO
            df = _CERO

            while falta_c > _CERO and idx_f < len(fuentes):
                f = fuentes[idx_f]
                disp = f.usd - usado_f
                if disp <= _CERO:
                    idx_f += 1
                    usado_f = _CERO
                    continue
                toma = min(falta_c, disp)
                a = usado_f
                b = usado_f + toma
                if f.tipo == "pesos" and f.pesos is not None:
                    pp += _redondeo(f.pesos * b / f.usd) - _redondeo(f.pesos * a / f.usd)
                    dp += toma
                elif f.tipo == "dolares":
                    dd += toma
                else:
                    df += toma
                usado_f = b
                falta_c -= toma
                if usado_f >= f.usd:
                    idx_f += 1
                    usado_f = _CERO

            if falta_c > _CERO:
                df += falta_c

            if df > _CERO or dp == _CERO:
                continue
            if dp >= dd:
                monto_ars = pp if dd == _CERO else _redondeo(monto_c * pp / dp)
                _pasar_hija_a_pesos(c, monto_ars, tipo_dolar_grupo)
                positivas_en_pesos.append(c)

        # 8. Cuotas negativas (reintegros o devoluciones)
        if negativas and r_devuelto > _CERO and pesos_r is not None:
            padres_positivas = {
                c.grupo.transaccion_padre_id for c in positivas if c.grupo is not None
            }
            padres_positivas_en_pesos = {
                c.grupo.transaccion_padre_id
                for c in positivas_en_pesos
                if c.grupo is not None
            }
            todas_pasaron = bool(positivas) and len(positivas_en_pesos) == len(positivas)

            negativas.sort(key=lambda c: (_fecha_compra(c), c.fecha_vencimiento, c.id))
            acum_neg = _CERO
            for c in negativas:
                abs_c = -monto_efectivo_cuota(c)
                fin_neg = acum_neg + abs_c
                parte_pesos = _redondeo(pesos_r * fin_neg / r_devuelto) - _redondeo(
                    pesos_r * acum_neg / r_devuelto
                )
                acum_neg = fin_neg

                padre_neg = getattr(getattr(c, "grupo", None), "transaccion_padre", None)
                compra_id = compra_del_espejo(padre_neg)
                if compra_id is not None and compra_id in padres_positivas:
                    pasa = compra_id in padres_positivas_en_pesos
                else:
                    pasa = todas_pasaron
                if pasa:
                    _pasar_hija_a_pesos(c, -parte_pesos, tipo_dolar_grupo)
