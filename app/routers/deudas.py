# -*- coding: utf-8 -*-
"""
Deudas (7.1). T0: lectura. T1: Debés (altas, pagos, atrasos, cambios y borrar). T2: Te deben
(prestar, gastos compartidos, cobros desde "¿Qué es esta plata?" y perdonar).

GET /deudas/resumen: lo que la persona debe y le deben, con los pagos que vienen (resumen
único de app.services.deudas).
GET /deudas/cuota-estimada: cuánto sería la cuota de un préstamo en pesos con lo recibido y
la cantidad de cuotas, con la tasa promedio del BCRA (marcado como estimado). La persona
nunca carga una tasa (P2).
T1: POST /deudas/prestamos, /deudas/personas y /deudas/adelantos (altas); GET y PATCH
/deudas/{id}; POST /deudas/{id}/cuota-real, /pagos, /cuotas/{n}/no-pagada y /cancelar;
DELETE /deudas/{id}/movimientos/{mov} y DELETE /deudas/{id}. Las altas, pagos y la
cancelación aceptan Idempotency-Key. Los servicios frenan con ErrorDeuda (textos en
app/services/deudas/errores.py) y acá se pasa a la respuesta.
T2: POST /deudas/te-deben (prestar), /deudas/gastos-compartidos (repartir un gasto ya anotado o
uno nuevo: solo tu parte es gasto), /deudas/cobros (una plata que entró es lo que te devolvió
una persona), /deudas/cobros/{transaccion_id}/deshacer (vuelve a ser ingreso) y
/deudas/{id}/perdonar (lo que falta pasa a gasto o ingreso, sin mover plata).
T3: GET /deudas/saldos-negativos (las billeteras en negativo y qué corresponde a cada una),
GET /deudas/descubierto/{billetera_id} y PUT /deudas/descubierto/{billetera_id} (la respuesta a
"¿Tu banco te deja quedar en negativo?": Sí anota el descubierto en Debés; No o No sé lo saca).
Ninguna billetera se frena por quedar en negativo (P1).
T5: GET /deudas/recordatorios (todo lo que vence en los próximos días, para pagar o cobrar, con lo
atrasado primero; sale de recordatorios_service).
T7a: GET /deudas/cerradas (las que ya terminaron, para verlas y deshacer algo mal anotado).
T7b: POST /deudas/gastos-compartidos/vista-previa (cómo queda un gasto repartido, sin guardar) y
GET /deudas/por-movimiento/{movimiento_id} (la deuda de una transacción, para abrirla).
T8a: GET /deudas/plan-salida (en qué orden pagar y cuándo se termina con plata de más) y
GET /deudas/me-falta-plata (cuánto cuesta cada forma de conseguir un monto). Solo leen.
"""
from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
from typing import Any, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.deuda import TipoDeuda
from app.models.usuario import Moneda, Usuario
from app.schemas.deudas import (
    AdelantoCreate,
    CancelarDeudaIn,
    CuentaDescubiertoRead,
    CuotaEstimadaRead,
    CobroIn,
    CuotaRealIn,
    DeudaCerradaRead,
    DetalleDeudaRead,
    DeudaPersonaCreate,
    DeudaResumenRead,
    DeudaUpdate,
    DescubiertoIn,
    FaltaPlataRead,
    GastoCompartidoIn,
    GastoCompartidoRead,
    PagoDeudaIn,
    PerdonIn,
    PlanSalidaRead,
    PrestadoCreate,
    PrestamoCreate,
    RecordatoriosRead,
    ResumenDeudasRead,
    VistaRepartoIn,
    VistaRepartoRead,
)
from app.services import idempotencia_service, recordatorios_service, transaccion_service
from app.services.deudas import errores, resumen_deudas
from app.services.deudas.altas import crear_adelanto, crear_deuda_persona, crear_prestamo
from app.services.deudas.calculo import CANTIDAD_CUOTAS_MAXIMA, plan_prestamo
from app.services.deudas.cerradas import deudas_cerradas
from app.services.deudas.cobros import cobrar_con_transaccion, deshacer_cobro
from app.services.deudas.descubierto import (
    estado_de_cuenta,
    obtener_billetera,
    responder,
    saldos_negativos,
)
from app.services.deudas.detalle import detalle_deuda, deuda_del_movimiento
from app.services.deudas.edicion import borrar_deuda, editar_deuda, informar_cuota_real
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.falta_plata import me_falta_plata
from app.services.deudas.pagos import (
    borrar_movimiento_de_deuda,
    cancelar_antes,
    marcar_no_pagada,
    obtener_deuda,
    registrar_pago,
)
from app.services.deudas.perdon import perdonar
from app.services.deudas.plan_salida import plan_para_salir
from app.services.deudas.resumen import resumir_deuda
from app.services.deudas.tasas import tasa_estimada
from app.services.deudas.te_deben import (
    ParteGasto,
    Reparto,
    prestar,
    repartir_gasto,
    vista_del_reparto,
)
from app.services.evento_service import emitir_evento_actualizacion
from app.utils.fecha import hoy_argentina

router = APIRouter(prefix="/deudas", tags=["deudas"])


def _hacer(operar: Callable[[], Any]) -> Any:
    """Corre una operación de deudas y pasa ErrorDeuda a la respuesta (mismo texto y código)."""
    try:
        return operar()
    except ErrorDeuda as e:
        raise HTTPException(status_code=e.codigo, detail=e.mensaje)


def _detalle(db: Session, usuario: Usuario, deuda_id: UUID) -> dict:
    detalle = detalle_deuda(db, usuario.id, deuda_id, hoy_argentina())
    return DetalleDeudaRead.model_validate(asdict(detalle)).model_dump(mode="json")


def _avisar(db: Session, usuario: Usuario) -> None:
    """Las cuentas y los movimientos cambiaron: la web vuelve a pedirlos."""
    emitir_evento_actualizacion(db, usuario.id, "billeteras")
    emitir_evento_actualizacion(db, usuario.id, "transacciones")


def _correr(db: Session, usuario: Usuario, operar: Callable[[], Any], commit: bool) -> Any:
    """Corre la operación y avisa a la web; commit=False deja el único commit a quien llama."""
    deuda_id = _hacer(operar)
    _avisar(db, usuario)
    if commit:
        db.commit()
    return deuda_id


def _financiera(
    db: Session, request: Request, usuario: Usuario, cuerpo: dict, operar: Callable[[], Any],
    codigo: int, serializar: Callable[[Any], dict] | None = None,
):
    """Alta, pago o cancelación: idempotente, un solo commit, responde el detalle."""
    return idempotencia_service.ejecutar(
        db=db,
        request=request,
        usuario_id=usuario.id,
        cuerpo=cuerpo,
        operar=lambda: _correr(db, usuario, operar, commit=False),
        serializar=serializar or (lambda deuda_id: _detalle(db, usuario, deuda_id)),
        codigo=codigo,
    )


@router.get("/resumen", response_model=ResumenDeudasRead)
def ver_resumen(
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Resumen de las deudas activas de la persona, calculado hoy."""
    return resumen_deudas(db, usuario.id, hoy_argentina())


@router.get("/cerradas", response_model=list[DeudaCerradaRead])
def ver_cerradas(
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Las deudas que ya terminaron, la más nueva primero (GET /deudas/{id} da el detalle)."""
    return [asdict(c) for c in deudas_cerradas(db, usuario.id, hoy_argentina())]


@router.get("/cuota-estimada", response_model=CuotaEstimadaRead)
def ver_cuota_estimada(
    monto: Decimal = Query(..., gt=0, le=Decimal("999999999999")),
    cuotas: int = Query(..., ge=1, le=CANTIDAD_CUOTAS_MAXIMA),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Cuota estimada de un préstamo en pesos; sin dato del BCRA, hay_dato es False."""
    tna = tasa_estimada(db, TipoDeuda.PRESTAMO, hoy_argentina())
    if tna is None:
        return CuotaEstimadaRead(hay_dato=False)
    plan = plan_prestamo(monto, cuotas, tna)
    total = sum((c.total for c in plan), Decimal("0.00"))
    return CuotaEstimadaRead(
        hay_dato=True,
        cuota=plan[0].total,
        total=total,
        costo_total=sum((c.costo for c in plan), Decimal("0.00")),
        tna=tna,
        es_estimado=True,
    )


@router.get("/saldos-negativos", response_model=list[CuentaDescubiertoRead])
def ver_saldos_negativos(
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Las billeteras en negativo: pregunta, descubierto o falta anotar (nada se frena, P1)."""
    return [asdict(c) for c in saldos_negativos(db, usuario.id)]


@router.get("/recordatorios", response_model=RecordatoriosRead)
def ver_recordatorios(
    dias: int = Query(recordatorios_service.DIAS_LISTA, ge=1, le=60),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Lo que vence en los próximos `dias` días (y lo atrasado): pagos y cobros pactados."""
    hoy = hoy_argentina()
    items = recordatorios_service.vencimientos(db, usuario, hoy=hoy, dias=dias)
    return {"hoy": hoy, "dias": dias, "items": items}


@router.get("/plan-salida", response_model=PlanSalidaRead)
def ver_plan_salida(
    moneda: Moneda | None = Query(None),
    extra: Decimal | None = Query(None, ge=0, le=Decimal("999999999999")),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """En qué orden conviene pagar lo que debe; sin extra, usa el monto sugerido. No escribe nada."""
    return asdict(plan_para_salir(
        db, usuario, moneda.value if moneda else None, extra, hoy_argentina()
    ))


@router.get("/me-falta-plata", response_model=FaltaPlataRead)
def ver_me_falta_plata(
    monto: Decimal = Query(..., gt=0, le=Decimal("999999999999")),
    plazo: int = Query(0, ge=0, le=12),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Cuánto cuesta cada forma de conseguir ese monto en pesos (plazo 0 = hasta el próximo cobro)."""
    return _hacer(lambda: asdict(me_falta_plata(db, usuario, monto, plazo, hoy_argentina())))


@router.get("/descubierto/{billetera_id}", response_model=CuentaDescubiertoRead)
def ver_descubierto(
    billetera_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Cómo está una billetera con respecto al negativo y al descubierto."""
    return _hacer(
        lambda: asdict(estado_de_cuenta(db, obtener_billetera(db, usuario.id, billetera_id)))
    )


@router.put("/descubierto/{billetera_id}", response_model=CuentaDescubiertoRead)
def contestar_descubierto(
    billetera_id: UUID,
    data: DescubiertoIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """"¿Tu banco te deja quedar en negativo?": Sí anota el descubierto; No o No sé lo saca."""
    cuenta = _hacer(lambda: asdict(responder(db, usuario.id, billetera_id, data.respuesta)))
    _avisar(db, usuario)
    db.commit()
    return cuenta


@router.post("/prestamos", response_model=DetalleDeudaRead, status_code=status.HTTP_201_CREATED)
def alta_prestamo(
    request: Request,
    data: PrestamoCreate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Préstamo de banco o billetera: lo recibido entra a la cuenta y las cuotas salen solas."""
    return _financiera(
        db, request, usuario, data.model_dump(mode="json"),
        lambda: crear_prestamo(db, usuario, **data.model_dump()).id,
        status.HTTP_201_CREATED,
    )


@router.post("/personas", response_model=DetalleDeudaRead, status_code=status.HTTP_201_CREATED)
def alta_deuda_persona(
    request: Request,
    data: DeudaPersonaCreate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Te prestó una persona (si ya le debías en esa moneda, crece la misma deuda)."""
    return _financiera(
        db, request, usuario, data.model_dump(mode="json"),
        lambda: crear_deuda_persona(db, usuario, **data.model_dump()).id,
        status.HTTP_201_CREATED,
    )


@router.post("/adelantos", response_model=DetalleDeudaRead, status_code=status.HTTP_201_CREATED)
def alta_adelanto(
    request: Request,
    data: AdelantoCreate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Adelanto de sueldo: se descuenta solo el próximo día de cobro."""
    return _financiera(
        db, request, usuario, data.model_dump(mode="json"),
        lambda: crear_adelanto(db, usuario, **data.model_dump()).id,
        status.HTTP_201_CREATED,
    )


@router.post("/te-deben", response_model=DetalleDeudaRead, status_code=status.HTTP_201_CREATED)
def alta_prestado(
    request: Request,
    data: PrestadoCreate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Le prestaste a una persona (si ya te debía en esa moneda, crece la misma deuda)."""
    return _financiera(
        db, request, usuario, data.model_dump(mode="json"),
        lambda: prestar(db, usuario, **data.model_dump()).id,
        status.HTTP_201_CREATED,
    )


def _reparto(db: Session, usuario: Usuario, reparto: Reparto) -> dict:
    hoy = hoy_argentina()
    deudas = []
    for deuda_id in reparto.deudas:
        res = resumir_deuda(obtener_deuda(db, usuario.id, deuda_id), hoy)
        deudas.append(DeudaResumenRead.model_validate(asdict(res)))
    return GastoCompartidoRead(
        transaccion_id=reparto.transaccion_id, mi_parte=reparto.mi_parte, deudas=deudas
    ).model_dump(mode="json")


@router.post(
    "/gastos-compartidos", response_model=GastoCompartidoRead, status_code=status.HTTP_201_CREATED
)
def gasto_compartido(
    request: Request,
    data: GastoCompartidoIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Repartir un gasto: solo tu parte es gasto y la de cada persona queda en Te deben."""
    partes = [ParteGasto(nombre=p.nombre, monto=p.monto) for p in data.personas]

    def _operar() -> Reparto:
        if (data.transaccion_id is None) == (data.gasto is None):
            raise ErrorDeuda(errores.FALTA_GASTO)
        transaccion_id = data.transaccion_id
        if data.gasto is not None:
            nuevo = transaccion_service.crear_transaccion(db, usuario.id, data.gasto, commit=False)
            transaccion_id = nuevo.id
        return repartir_gasto(db, usuario, transaccion_id, partes)

    return _financiera(
        db, request, usuario, data.model_dump(mode="json"), _operar,
        status.HTTP_201_CREATED, serializar=lambda reparto: _reparto(db, usuario, reparto),
    )


@router.post("/gastos-compartidos/vista-previa", response_model=VistaRepartoRead)
def vista_previa_reparto(
    data: VistaRepartoIn,
    usuario: Usuario = Depends(get_current_user),
):
    """Tu parte y la de cada persona antes de guardar (mismos controles). No escribe nada."""
    partes = [ParteGasto(nombre=p.nombre, monto=p.monto) for p in data.personas]
    mia, montos = _hacer(lambda: vista_del_reparto(data.monto, partes))
    return VistaRepartoRead(mi_parte=mia, partes=montos)


@router.post("/cobros", response_model=DetalleDeudaRead, status_code=status.HTTP_201_CREATED)
def cobro(
    request: Request,
    data: CobroIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """"Me devolvió plata que me debía": la plata que entró baja lo que te debe esa persona."""
    return _financiera(
        db, request, usuario, data.model_dump(mode="json"),
        lambda: cobrar_con_transaccion(
            db, usuario, data.transaccion_id, deuda_id=data.deuda_id, nombre=data.nombre
        ).id,
        status.HTTP_201_CREATED,
    )


@router.post("/cobros/{transaccion_id}/deshacer", response_model=ResumenDeudasRead)
def deshacer(
    transaccion_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """La plata que figuraba como devolución vuelve a ser un ingreso."""
    _hacer(lambda: deshacer_cobro(db, usuario, transaccion_id))
    _avisar(db, usuario)
    db.commit()
    return resumen_deudas(db, usuario.id, hoy_argentina())


@router.post("/{deuda_id}/perdonar", response_model=DetalleDeudaRead)
def perdonar_deuda(
    deuda_id: UUID,
    request: Request,
    data: PerdonIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Perdonar lo que falta: pasa a gasto (o a ingreso si te la perdonan) sin mover plata."""

    def _operar() -> UUID:
        perdonar(db, obtener_deuda(db, usuario.id, deuda_id), **data.model_dump())
        return deuda_id

    return _financiera(
        db, request, usuario, data.model_dump(mode="json"), _operar, status.HTTP_200_OK
    )


@router.get("/por-movimiento/{movimiento_id}", response_model=DetalleDeudaRead)
def ver_deuda_del_movimiento(
    movimiento_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """La deuda a la que pertenece una transacción (movimiento_deuda_id)."""
    return _hacer(
        lambda: _detalle(db, usuario, deuda_del_movimiento(db, usuario.id, movimiento_id))
    )


@router.get("/{deuda_id}", response_model=DetalleDeudaRead)
def ver_deuda(
    deuda_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Detalle de una deuda: cómo está, su plan de cuotas y lo anotado."""
    return _hacer(lambda: _detalle(db, usuario, deuda_id))


@router.patch("/{deuda_id}", response_model=DetalleDeudaRead)
def cambiar_deuda(
    deuda_id: UUID,
    data: DeudaUpdate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Cambia nombre, nota, fecha para devolver, fecha de cobro o cuenta."""
    cambios = data.model_dump(exclude_unset=True)

    def _operar() -> None:
        editar_deuda(db, obtener_deuda(db, usuario.id, deuda_id), cambios)

    _hacer(_operar)
    _avisar(db, usuario)
    db.commit()
    return _detalle(db, usuario, deuda_id)


@router.post("/{deuda_id}/cuota-real", response_model=DetalleDeudaRead)
def cuota_real(
    deuda_id: UUID,
    data: CuotaRealIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """La cuota real de un préstamo: deja de ser estimado y se rearman las cuotas."""
    _hacer(lambda: informar_cuota_real(db, obtener_deuda(db, usuario.id, deuda_id), data.cuota))
    _avisar(db, usuario)
    db.commit()
    return _detalle(db, usuario, deuda_id)


@router.post("/{deuda_id}/pagos", response_model=DetalleDeudaRead, status_code=status.HTTP_201_CREATED)
def pagar(
    deuda_id: UUID,
    request: Request,
    data: PagoDeudaIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Devolución a una persona o pago de una cuota (atrasada o de un préstamo sin cuenta)."""

    def _operar() -> UUID:
        registrar_pago(db, obtener_deuda(db, usuario.id, deuda_id), **data.model_dump())
        return deuda_id

    return _financiera(
        db, request, usuario, data.model_dump(mode="json"), _operar, status.HTTP_201_CREATED
    )


@router.post("/{deuda_id}/cuotas/{numero}/no-pagada", response_model=DetalleDeudaRead)
def cuota_no_pagada(
    deuda_id: UUID,
    numero: int,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """La cuota no se pagó: se saca su pago (vuelve la plata a la cuenta) y queda atrasada."""
    _hacer(lambda: marcar_no_pagada(db, obtener_deuda(db, usuario.id, deuda_id), numero))
    _avisar(db, usuario)
    db.commit()
    return _detalle(db, usuario, deuda_id)


@router.post("/{deuda_id}/cancelar", response_model=DetalleDeudaRead)
def cancelar(
    deuda_id: UUID,
    request: Request,
    data: CancelarDeudaIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Terminar la deuda antes: se paga lo que falta y no salen más cuotas."""

    def _operar() -> UUID:
        cancelar_antes(db, obtener_deuda(db, usuario.id, deuda_id), **data.model_dump())
        return deuda_id

    return _financiera(
        db, request, usuario, data.model_dump(mode="json"), _operar, status.HTTP_200_OK
    )


@router.delete("/{deuda_id}/movimientos/{movimiento_id}", response_model=DetalleDeudaRead)
def borrar_movimiento(
    deuda_id: UUID,
    movimiento_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Borra un pago o un alta de la deuda (devuelve el saldo que movió)."""
    _hacer(
        lambda: borrar_movimiento_de_deuda(
            db, obtener_deuda(db, usuario.id, deuda_id), movimiento_id
        )
    )
    _avisar(db, usuario)
    db.commit()
    return _detalle(db, usuario, deuda_id)


@router.delete("/{deuda_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_deuda(
    deuda_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Elimina la deuda con todo lo anotado (devuelve el saldo que movió en las cuentas)."""
    _hacer(lambda: borrar_deuda(db, obtener_deuda(db, usuario.id, deuda_id)))
    _avisar(db, usuario)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
