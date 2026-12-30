"""Servicio público de cobros de cada persona: obtener, guardar, editar, juntar y separar."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Mapping, Sequence
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import HTTPException
from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from app.models.cobro_persona import CobroPersona
from app.models.respuesta_cobro import RespuestaCobro
from app.models.usuario import CicloAjusteDireccion, CicloTipo, Usuario
from app.schemas.cobros import (
    CobroDichoIn,
    CobroPatchRequest,
    CobrosFormaRequest,
    CobrosResponse,
    CobrosVistaPreviaRequest,
    CobrosVistaPreviaResponse,
)
from app.services.cobros_aprender_service import CobroAprendido, aprender_cobros
from app.services.cobros_dichos_service import id_texto
from app.services.cobros_persona_datos_service import (
    DatosIngresos,
    ahora_para_usuario,
    aprendidos_desde_datos,
    aprendidos_dormidos,
    arranque_elegido,
    bloquear_usuario,
    cargar_filas_usuario,
    cargar_ingresos_800,
    completar_nombres_catalogo,
    repartir_por_monedas,
)
from app.services.cobros_persona_lista_service import (
    ItemArmado,
    agrupar_partes,
    armar_items,
    armar_respuesta,
    campos_desde_aprendido,
    elegir_principal,
    puede_arrancar,
    resumen_admin_cobros,
)
from app.services.cobros_reparto_service import Reparto
from app.services.cobros_textos_service import (
    TEXTO_MES_EL_QUE_MAS_PAGA,
    TEXTOS_REGLAS_NOMBRE,
    ciclo_desde_cobros,
    texto_vista_previa_mes,
)
from app.utils.fecha import hoy_argentina

_NS_COBRO_APRENDIDO = uuid5(NAMESPACE_URL, "argentum.cobro_aprendido")
_CAMPOS_FECHA = frozenset(
    {"forma", "regla", "ajuste", "desde_dia", "hasta_dia", "dia_semana"}
)

DatosCobroNorm = tuple[str | None, str | None, int | None, int | None, int | None]


def id_de_aprendido(usuario_id: UUID, clave: str) -> UUID:
    """UUID determinístico de un cobro aprendido que todavía no tiene fila en la base."""
    return uuid5(_NS_COBRO_APRENDIDO, f"{usuario_id}|{clave}")


def aprendidos(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
    commit: bool = True,
) -> list[CobroAprendido]:
    """Calcula o lee de caché los cobros aprendidos del usuario para pesos y dólares."""
    ref_hoy = hoy or hoy_argentina()
    datos_ing = cargar_ingresos_800(db, usuario.id, ref_hoy)
    return aprendidos_desde_datos(db, usuario, ref_hoy, datos_ing, commit=commit)


def _validar_datos_cobro(
    forma: str,
    regla: str | None,
    ajuste: str | None,
    desde_dia: int | None,
    hasta_dia: int | None,
    dia_semana: int | None,
) -> DatosCobroNorm:
    """Valida forma y fecha según las reglas de cobros; devuelve valores normalizados."""
    if forma == "mes":
        if dia_semana is not None:
            raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
        if (desde_dia is None) != (hasta_dia is None):
            raise HTTPException(
                status_code=400, detail="Elegí desde qué día y hasta qué día."
            )
        if desde_dia is not None and hasta_dia is not None:
            if not (1 <= desde_dia <= 31 and 1 <= hasta_dia <= 31):
                raise HTTPException(
                    status_code=400, detail="El día tiene que ser del 1 al 31."
                )
            if regla is not None or ajuste is not None:
                raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
            return None, None, desde_dia, hasta_dia, None
        if regla is None:
            if ajuste is not None:
                raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
            return None, None, None, None, None
        regla_limpia = regla.strip()
        if regla_limpia in TEXTOS_REGLAS_NOMBRE:
            return regla_limpia, None, None, None, None
        try:
            dia = int(regla_limpia)
        except ValueError:
            raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
        if not (1 <= dia <= 31):
            raise HTTPException(
                status_code=400, detail="El día tiene que ser del 1 al 31."
            )
        return str(dia), ajuste, None, None, None

    if forma == "quincena":
        if regla is not None or ajuste is not None or dia_semana is not None:
            raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
        if (desde_dia is None) != (hasta_dia is None):
            raise HTTPException(
                status_code=400, detail="Elegí desde qué día y hasta qué día."
            )
        if desde_dia is not None and hasta_dia is not None:
            if not (1 <= desde_dia <= 31 and 1 <= hasta_dia <= 31):
                raise HTTPException(
                    status_code=400, detail="El día tiene que ser del 1 al 31."
                )
        return None, None, desde_dia, hasta_dia, None

    tiene_mes_o_rango = any(
        v is not None for v in (regla, ajuste, desde_dia, hasta_dia)
    )
    if forma in ("semana", "cada_14"):
        if tiene_mes_o_rango or (dia_semana is not None and not (0 <= dia_semana <= 6)):
            raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
        return None, None, None, None, dia_semana

    if tiene_mes_o_rango or dia_semana is not None:
        raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
    return None, None, None, None, None


def _crear_fila_desde_aprendido(
    db: Session,
    usuario_id: UUID,
    aprendido: CobroAprendido,
    cobro_id: UUID,
    ahora: datetime,
    arranca_mes: bool = False,
) -> CobroPersona:
    """Materializa en cobros_persona un cobro aprendido con su id determinístico."""
    forma, regla, ajuste, desde_d, hasta_d, dia_sem = campos_desde_aprendido(aprendido)
    fila = CobroPersona(
        id=cobro_id,
        usuario_id=usuario_id,
        nombre=None,
        forma=forma,
        regla=regla,
        ajuste=ajuste,
        desde_dia=desde_d,
        hasta_dia=hasta_d,
        dia_semana=dia_sem,
        moneda=aprendido.moneda,
        categoria_id=UUID(aprendido.par[0]) if aprendido.par[0] else None,
        subcategoria_id=UUID(aprendido.par[1]) if aprendido.par[1] else None,
        arranca_mes=arranca_mes,
        estado="activo",
        fecha_dicha=False,
        creado_en=ahora,
        actualizado_en=ahora,
    )
    db.add(fila)
    db.flush()
    return fila


def _hay_para_revivir(
    filas: Sequence[CobroPersona],
    repartos: Mapping[str, Reparto],
) -> bool:
    return any(
        f.estado == "terminado"
        and repartos[f.moneda].estado_por_id.get(str(f.id)) == "activo"
        for f in filas
    )


def _revivir_terminados(
    db: Session,
    filas: Sequence[CobroPersona],
    repartos: Mapping[str, Reparto],
) -> bool:
    """Vuelve a activo las filas terminadas que ya revivieron en el reparto (grupo entero)."""
    if not _hay_para_revivir(filas, repartos):
        return False

    ahora = ahora_para_usuario(filas)
    hay_arranca_activo = any(f.arranca_mes and f.estado == "activo" for f in filas)
    cambio = False

    for fila in filas:
        if fila.estado != "terminado":
            continue
        if repartos[fila.moneda].estado_por_id.get(str(fila.id)) != "activo":
            continue
        if fila.junto_con_id is not None or (fila.arranca_mes and hay_arranca_activo):
            fila.arranca_mes = False
        fila.estado = "activo"
        fila.actualizado_en = ahora
        if fila.arranca_mes:
            hay_arranca_activo = True
        cambio = True

    if cambio:
        db.flush()
    return cambio


def _aplicar_principal(
    db: Session,
    usuario_id: UUID,
    ganador: ItemArmado,
    filas: Sequence[CobroPersona],
) -> CobroPersona | None:
    """Persiste la elección de `arranca_mes` sin tocar `actualizado_en` si ya era fila."""
    if ganador.fila is not None:
        ganador.fila.arranca_mes = True
        db.flush()
        return ganador.fila
    if ganador.aprendido is not None:
        ahora = ahora_para_usuario(filas)
        return _crear_fila_desde_aprendido(
            db,
            usuario_id,
            ganador.aprendido,
            cobro_id=ganador.id,
            ahora=ahora,
            arranca_mes=True,
        )
    return None


def resolver_principal(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
    commit: bool = True,
) -> CobroPersona | None:
    """Elige el cobro principal cuando mes_modo='cobro' sin fuente y hay 2 meses anotados."""
    ref_hoy = hoy or hoy_argentina()
    filas = cargar_filas_usuario(db, usuario.id)
    if usuario.mes_modo != "cobro" or any(f.arranca_mes for f in filas):
        return None

    datos_ing = cargar_ingresos_800(db, usuario.id, ref_hoy)
    completar_nombres_catalogo(db, filas, datos_ing)
    lista_ap = aprendidos_desde_datos(db, usuario, ref_hoy, datos_ing, commit=False)
    repartos = repartir_por_monedas(filas, datos_ing, ref_hoy)
    items, _ = armar_items(
        usuario.id, filas, lista_ap, datos_ing, repartos, ref_hoy, id_de_aprendido
    )
    if elegir_principal(db, usuario, filas, agrupar_partes(items), ref_hoy) is None:
        return None

    # Bloquea, relee mes_modo y filas, recalcula y recién ahí escribe (2.2).
    bloquear_usuario(db, usuario)
    db.refresh(usuario, attribute_names=["mes_modo"])
    filas = cargar_filas_usuario(db, usuario.id)
    if usuario.mes_modo != "cobro" or any(f.arranca_mes for f in filas):
        return None

    completar_nombres_catalogo(db, filas, datos_ing)
    repartos = repartir_por_monedas(filas, datos_ing, ref_hoy)
    items, _ = armar_items(
        usuario.id, filas, lista_ap, datos_ing, repartos, ref_hoy, id_de_aprendido
    )
    ganador = elegir_principal(db, usuario, filas, agrupar_partes(items), ref_hoy)
    if ganador is None:
        return None

    modo_antes = usuario.mes_modo
    arrancaba_antes = arranque_elegido(filas)
    elegida = _aplicar_principal(db, usuario.id, ganador, filas)
    if elegida is not None:
        from app.services import mes_persona_service

        mes_persona_service.cambio_de_modo(
            db, usuario, modo_antes, arrancaba_antes, hoy=ref_hoy, commit=False
        )
        if commit:
            db.commit()
            db.refresh(elegida)
        else:
            db.flush()
    return elegida


def _obtener_cobros_interno(
    db: Session,
    usuario: Usuario,
    ref_hoy: date,
    commit: bool,
    ya_bloqueado: bool,
) -> CobrosResponse:
    datos_ing = cargar_ingresos_800(db, usuario.id, ref_hoy)
    filas = cargar_filas_usuario(db, usuario.id)
    completar_nombres_catalogo(db, filas, datos_ing)
    lista_ap = aprendidos_desde_datos(db, usuario, ref_hoy, datos_ing, commit=False)
    repartos = repartir_por_monedas(filas, datos_ing, ref_hoy)

    items, _ = armar_items(
        usuario.id, filas, lista_ap, datos_ing, repartos, ref_hoy, id_de_aprendido
    )
    agrupados = agrupar_partes(items)
    necesita_revivir = _hay_para_revivir(filas, repartos)
    ganador_prev = elegir_principal(db, usuario, filas, agrupados, ref_hoy)

    cambio_estado = False
    elegida: CobroPersona | None = None
    modo_antes_int: str | None = None
    arrancaba_antes_int: tuple | None = None
    if necesita_revivir or ganador_prev is not None:
        if not ya_bloqueado:
            bloquear_usuario(db, usuario)
            db.refresh(usuario, attribute_names=["mes_modo"])
            filas = cargar_filas_usuario(db, usuario.id)
            completar_nombres_catalogo(db, filas, datos_ing)
            repartos = repartir_por_monedas(filas, datos_ing, ref_hoy)

        modo_antes_int = usuario.mes_modo
        arrancaba_antes_int = arranque_elegido(filas)
        cambio_estado = _revivir_terminados(db, filas, repartos)
        if cambio_estado:
            repartos = repartir_por_monedas(filas, datos_ing, ref_hoy)

        items, _ = armar_items(
            usuario.id, filas, lista_ap, datos_ing, repartos, ref_hoy, id_de_aprendido
        )
        agrupados = agrupar_partes(items)
        ganador = elegir_principal(db, usuario, filas, agrupados, ref_hoy)
        if ganador is not None:
            elegida = _aplicar_principal(db, usuario.id, ganador, filas)
            if elegida is not None:
                filas = cargar_filas_usuario(db, usuario.id)
                completar_nombres_catalogo(db, filas, datos_ing)
                repartos = repartir_por_monedas(filas, datos_ing, ref_hoy)
                items, _ = armar_items(
                    usuario.id,
                    filas,
                    lista_ap,
                    datos_ing,
                    repartos,
                    ref_hoy,
                    id_de_aprendido,
                )
                agrupados = agrupar_partes(items)

    if not ya_bloqueado and (cambio_estado or elegida is not None):
        from app.services import mes_persona_service

        mes_persona_service.cambio_de_modo(
            db, usuario, modo_antes_int, arrancaba_antes_int, hoy=ref_hoy, commit=False
        )

    if commit:
        db.commit()
    elif cambio_estado or elegida is not None:
        db.flush()

    return armar_respuesta(usuario, filas, agrupados)


def obtener_cobros(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
    commit: bool = True,
) -> CobrosResponse:
    """Devuelve el estado de cobros (reviviendo terminados y resolviendo el que más paga)."""
    ref_hoy = hoy or hoy_argentina()
    return _obtener_cobros_interno(db, usuario, ref_hoy, commit=commit, ya_bloqueado=False)


def resumen_admin_solo_lectura(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
) -> tuple[str, list[str]]:
    """Devuelve (mes_texto, cobros_texto) para la ficha de admin sin escribir en la base."""
    ref_hoy = hoy or hoy_argentina()
    datos_ing = cargar_ingresos_800(db, usuario.id, ref_hoy)
    filas = cargar_filas_usuario(db, usuario.id)
    completar_nombres_catalogo(db, filas, datos_ing)
    lista_ap = (
        aprender_cobros(datos_ing.por_moneda_par["ARS"], "ARS", ref_hoy)
        + aprender_cobros(datos_ing.por_moneda_par["USD"], "USD", ref_hoy)
    )
    repartos = repartir_por_monedas(filas, datos_ing, ref_hoy)
    items, _ = armar_items(
        usuario.id, filas, lista_ap, datos_ing, repartos, ref_hoy, id_de_aprendido
    )
    agrupados = agrupar_partes(items)
    return resumen_admin_cobros(usuario, filas, agrupados)


def _finalizar_respuesta(
    db: Session,
    usuario: Usuario,
    ref_hoy: date,
    commit: bool,
    modo_antes: str | None = None,
    arrancaba_antes: tuple | None = None,
    dia_antes: str | None = None,
) -> CobrosResponse:
    resp = _obtener_cobros_interno(db, usuario, ref_hoy, commit=False, ya_bloqueado=True)
    from app.services import mes_persona_service

    mes_persona_service.cambio_de_modo(
        db, usuario, modo_antes, arrancaba_antes, hoy=ref_hoy, commit=False, dia_antes=dia_antes
    )
    if commit:
        db.commit()
    else:
        db.flush()
    return resp


def _borrar_ya_no_recien_contestado(db: Session, usuario_id: UUID, terminados: Sequence[CobroPersona]) -> None:
    """Al reactivar un cobro deshace también el "ya no lo cobro" que lo había terminado."""
    for f in terminados:
        prefijo = f"{f.moneda}|{id_texto(f.categoria_id) or ''}|{id_texto(f.subcategoria_id) or ''}|"
        db.execute(
            delete(RespuestaCobro)
            .where(
                RespuestaCobro.usuario_id == usuario_id,
                RespuestaCobro.tipo == "cobro",
                RespuestaCobro.respuesta == "ya_no",
                RespuestaCobro.clave.startswith(prefijo, autoescape=True),
                RespuestaCobro.respondida_en >= f.actualizado_en - timedelta(minutes=1),
            )
            .execution_options(synchronize_session="fetch")
        )


def _preparar_escritura(
    db: Session,
    usuario: Usuario,
    ref_hoy: date,
) -> tuple[
    DatosIngresos,
    list[CobroPersona],
    list[CobroAprendido],
    dict[str, Reparto],
    dict[UUID, CobroAprendido],
]:
    """Bloquea el usuario, lee filas frescas, revive terminados y arma aprendidos sueltos."""
    bloquear_usuario(db, usuario)
    db.refresh(usuario, attribute_names=["mes_modo"])
    datos_ing = cargar_ingresos_800(db, usuario.id, ref_hoy)
    filas = cargar_filas_usuario(db, usuario.id)
    completar_nombres_catalogo(db, filas, datos_ing)
    lista_ap = aprendidos_desde_datos(db, usuario, ref_hoy, datos_ing, commit=False)
    repartos = repartir_por_monedas(filas, datos_ing, ref_hoy)
    if _revivir_terminados(db, filas, repartos):
        repartos = repartir_por_monedas(filas, datos_ing, ref_hoy)
    _, sueltos_por_id = armar_items(
        usuario.id, filas, lista_ap, datos_ing, repartos, ref_hoy, id_de_aprendido
    )
    return datos_ing, filas, lista_ap, repartos, sueltos_por_id


def _validar_forma_request(
    cobros: Sequence[CobroDichoIn],
    mes: str | None,
) -> tuple[list[tuple[CobroDichoIn, DatosCobroNorm]], str, int | None]:
    """Valida los cobros y el modo de mes; compartido por guardar_forma y vista_previa."""
    normalizados: list[tuple[CobroDichoIn, DatosCobroNorm]] = []
    for item in cobros:
        norm = _validar_datos_cobro(
            item.forma,
            item.regla,
            item.ajuste,
            item.desde_dia,
            item.hasta_dia,
            item.dia_semana,
        )
        normalizados.append((item, norm))

    arranca_idx: int | None = None
    if mes in (None, "siempre"):
        nuevo_mes_modo = "fijo"
    elif mes == "el_que_mas_paga":
        nuevo_mes_modo = "cobro"
    else:
        nuevo_mes_modo = "cobro"
        if not normalizados:
            raise HTTPException(
                status_code=400, detail="Elegí con qué cobro arranca tu mes."
            )
        if len(normalizados) == 1:
            arranca_idx = 0
        else:
            marcados = [i for i, (it, _) in enumerate(normalizados) if it.arranca_mes]
            if len(marcados) != 1:
                raise HTTPException(
                    status_code=400, detail="Elegí con qué cobro arranca tu mes."
                )
            arranca_idx = marcados[0]
        if not puede_arrancar(normalizados[arranca_idx][0].forma):
            raise HTTPException(
                status_code=400,
                detail="Con ese cobro no puede arrancar tu mes. Elegí otro.",
            )

    return normalizados, nuevo_mes_modo, arranca_idx


def _ajuste_de_ciclo(
    ciclo_tipo: CicloTipo,
    ciclo_valor: str,
    ajuste: CicloAjusteDireccion | None,
) -> CicloAjusteDireccion | None:
    """Aplica la misma regla de ajuste hábil que el alta según tipo y valor de ciclo."""
    if ciclo_tipo == CicloTipo.REGLA:
        val = ciclo_valor.lower()
        if val in ("ultimo_dia_habil", "primer_dia_habil") or val.startswith("dia_habil_"):
            return None
        return ajuste or CicloAjusteDireccion.ANTERIOR
    return ajuste


def vista_previa(
    body: CobrosVistaPreviaRequest,
    hoy: date | None = None,
) -> CobrosVistaPreviaResponse:
    """Devuelve cómo quedaría el mes con la configuración elegida, sin escribir nada."""
    _validar_forma_request(body.cobros, body.mes)

    if body.mes == "el_que_mas_paga":
        return CobrosVistaPreviaResponse(texto=TEXTO_MES_EL_QUE_MAS_PAGA)

    from app.services.dashboard_service import get_ciclo_de_siempre

    ref_hoy = hoy or hoy_argentina()

    if body.mes == "cuando_cobro":
        tipo_c, valor_c, ajuste_c = ciclo_desde_cobros(body.cobros, body.mes)
        ciclo_tipo = CicloTipo(tipo_c)
        ciclo_valor = valor_c
        ajuste_enum = CicloAjusteDireccion(ajuste_c) if ajuste_c else None
        ciclo_ajuste = _ajuste_de_ciclo(ciclo_tipo, ciclo_valor, ajuste_enum)
        ref_u = SimpleNamespace(
            ciclo_tipo=ciclo_tipo,
            ciclo_valor=ciclo_valor,
            ciclo_ajuste_direccion=ciclo_ajuste,
        )
        inicio, fin = get_ciclo_de_siempre(ref_u, ref_hoy)
        return CobrosVistaPreviaResponse(
            texto=texto_vista_previa_mes(inicio, fin, cuando_cobro=True)
        )

    if body.ciclo_tipo is None and body.ciclo_valor is None:
        ciclo_tipo = CicloTipo.DIA_FIJO
        ciclo_valor = "1"
        ciclo_ajuste = None
    else:
        if body.ciclo_tipo is None or body.ciclo_valor is None:
            raise HTTPException(status_code=400, detail="Elegí cómo empieza tu mes.")
        ciclo_tipo = body.ciclo_tipo
        if ciclo_tipo == CicloTipo.DIA_FIJO:
            try:
                dia = int(body.ciclo_valor)
                if not (1 <= dia <= 31):
                    raise ValueError()
            except ValueError:
                raise HTTPException(
                    status_code=400, detail="El día tiene que ser del 1 al 31."
                )
            ciclo_valor = str(dia)
        else:
            if body.ciclo_valor not in TEXTOS_REGLAS_NOMBRE:
                raise HTTPException(status_code=400, detail="Elegí cómo empieza tu mes.")
            ciclo_valor = body.ciclo_valor
        ciclo_ajuste = _ajuste_de_ciclo(
            ciclo_tipo, ciclo_valor, body.ciclo_ajuste_direccion
        )

    ref_u = SimpleNamespace(
        ciclo_tipo=ciclo_tipo,
        ciclo_valor=ciclo_valor,
        ciclo_ajuste_direccion=ciclo_ajuste,
    )
    inicio, fin = get_ciclo_de_siempre(ref_u, ref_hoy)
    return CobrosVistaPreviaResponse(
        texto=texto_vista_previa_mes(inicio, fin, cuando_cobro=False)
    )


def agregar_cobro(
    db: Session,
    usuario: Usuario,
    body: CobroDichoIn,
    hoy: date | None = None,
    commit: bool = True,
) -> CobrosResponse:
    """Agrega un cobro dicho sin modificar los existentes; tope de 10 activos dichos."""
    regla, ajuste, desde_d, hasta_d, dia_sem = _validar_datos_cobro(
        body.forma,
        body.regla,
        body.ajuste,
        body.desde_dia,
        body.hasta_dia,
        body.dia_semana,
    )
    if body.arranca_mes and not puede_arrancar(body.forma):
        raise HTTPException(
            status_code=400,
            detail="Con ese cobro no puede arrancar tu mes. Elegí otro.",
        )

    ref_hoy = hoy or hoy_argentina()
    _, filas, _, _, _ = _preparar_escritura(db, usuario, ref_hoy)
    modo_antes = usuario.mes_modo
    arrancaba_antes = arranque_elegido(filas)

    activos_dichos = sum(1 for f in filas if f.estado == "activo" and f.fecha_dicha)
    if activos_dichos >= 10:
        raise HTTPException(
            status_code=400,
            detail="Ya tenés 10 cobros. Sacá uno para agregar otro.",
        )

    ahora = ahora_para_usuario(filas)
    if body.arranca_mes:
        for f in filas:
            if f.arranca_mes:
                f.arranca_mes = False
        db.flush()
        usuario.mes_modo = "cobro"

    db.add(
        CobroPersona(
            usuario_id=usuario.id,
            nombre=body.nombre,
            forma=body.forma,
            regla=regla,
            ajuste=ajuste,
            desde_dia=desde_d,
            hasta_dia=hasta_d,
            dia_semana=dia_sem,
            moneda=body.moneda,
            arranca_mes=body.arranca_mes,
            estado="activo",
            fecha_dicha=True,
            creado_en=ahora,
            actualizado_en=ahora,
        )
    )
    db.flush()
    return _finalizar_respuesta(
        db,
        usuario,
        ref_hoy,
        commit,
        modo_antes=modo_antes,
        arrancaba_antes=arrancaba_antes,
    )


def guardar_forma(
    db: Session,
    usuario: Usuario,
    body: CobrosFormaRequest,
    hoy: date | None = None,
    commit: bool = True,
) -> CobrosResponse:
    """Reemplaza los cobros activos del usuario y actualiza mes_modo (sin tocar ciclo)."""
    normalizados, nuevo_mes_modo, arranca_idx = _validar_forma_request(
        body.cobros, body.mes
    )

    bloquear_usuario(db, usuario)
    db.refresh(usuario, attribute_names=["mes_modo"])
    filas_previas = cargar_filas_usuario(db, usuario.id)
    modo_antes = usuario.mes_modo
    arrancaba_antes = arranque_elegido(filas_previas)
    ahora = ahora_para_usuario(filas_previas)

    activos_ids = [f.id for f in filas_previas if f.estado == "activo"]
    db.execute(
        update(CobroPersona)
        .where(CobroPersona.usuario_id == usuario.id)
        .values(arranca_mes=False)
        .execution_options(synchronize_session="fetch")
    )
    if activos_ids:
        db.execute(
            update(CobroPersona)
            .where(
                CobroPersona.usuario_id == usuario.id,
                CobroPersona.junto_con_id.in_(activos_ids),
            )
            .values(junto_con_id=None)
            .execution_options(synchronize_session="fetch")
        )
        db.execute(
            delete(CobroPersona)
            .where(
                CobroPersona.usuario_id == usuario.id,
                CobroPersona.id.in_(activos_ids),
            )
            .execution_options(synchronize_session="fetch")
        )
    db.flush()

    for idx, (item, (regla, ajuste, desde_d, hasta_d, dia_sem)) in enumerate(normalizados):
        db.add(
            CobroPersona(
                usuario_id=usuario.id,
                nombre=item.nombre,
                forma=item.forma,
                regla=regla,
                ajuste=ajuste,
                desde_dia=desde_d,
                hasta_dia=hasta_d,
                dia_semana=dia_sem,
                moneda=item.moneda,
                arranca_mes=(idx == arranca_idx),
                estado="activo",
                fecha_dicha=True,
                creado_en=ahora,
                actualizado_en=ahora,
            )
        )

    usuario.mes_modo = nuevo_mes_modo
    db.flush()
    ref_hoy = hoy or hoy_argentina()
    return _finalizar_respuesta(
        db, usuario, ref_hoy, commit, modo_antes=modo_antes, arrancaba_antes=arrancaba_antes
    )


def editar_cobro(
    db: Session,
    usuario: Usuario,
    cobro_id: UUID,
    body: CobroPatchRequest,
    hoy: date | None = None,
    commit: bool = True,
) -> CobrosResponse:
    """Edita un cobro (crea su fila si era aprendido) y devuelve el listado actualizado."""
    ref_hoy = hoy or hoy_argentina()
    datos_ing, filas, lista_ap, repartos, sueltos_por_id = _preparar_escritura(
        db, usuario, ref_hoy
    )
    modo_antes = usuario.mes_modo
    arrancaba_antes = arranque_elegido(filas)

    fila = next((f for f in filas if f.id == cobro_id), None)
    ap_origen = None if fila is not None else sueltos_por_id.get(cobro_id)
    if fila is None and ap_origen is None:
        # Un cobro que dejó de entrar ya no está en la lista, pero la pregunta de S4 puede terminarlo
        sueltos_por_id = sueltos_por_id | {
            id_de_aprendido(usuario.id, ap.clave): ap
            for ap in aprendidos_dormidos(filas, repartos, lista_ap, datos_ing, ref_hoy)
        }
        ap_origen = sueltos_por_id.get(cobro_id)
    if fila is None and ap_origen is None:
        raise HTTPException(status_code=404, detail="Ese cobro ya no existe.")

    campos = body.model_fields_set
    principal = (
        next((f for f in filas if f.id == fila.junto_con_id), None)
        if fila is not None and fila.junto_con_id is not None
        else None
    )
    forma_actual = (
        fila.forma if fila is not None else campos_desde_aprendido(ap_origen)[0]
    )
    arranca_actual = bool(fila.arranca_mes) if fila is not None else False

    datos_norm: tuple[str, str | None, str | None, int | None, int | None, int | None] | None = None
    if campos & _CAMPOS_FECHA:
        nueva_forma = (
            body.forma if "forma" in campos and body.forma is not None else forma_actual
        )
        regla, ajuste, desde_d, hasta_d, dia_sem = _validar_datos_cobro(
            nueva_forma,
            body.regla if "regla" in campos else None,
            body.ajuste if "ajuste" in campos else None,
            body.desde_dia if "desde_dia" in campos else None,
            body.hasta_dia if "hasta_dia" in campos else None,
            body.dia_semana if "dia_semana" in campos else None,
        )
        if principal is None:
            quiere_arranca = (
                body.arranca_mes
                if "arranca_mes" in campos and body.arranca_mes is not None
                else arranca_actual
            )
            if quiere_arranca and not puede_arrancar(nueva_forma):
                raise HTTPException(
                    status_code=400,
                    detail="Con ese cobro no puede arrancar tu mes. Elegí otro.",
                )
        datos_norm = (nueva_forma, regla, ajuste, desde_d, hasta_d, dia_sem)

    if "arranca_mes" in campos and body.arranca_mes is True:
        forma_arr = (
            principal.forma
            if principal is not None
            else (datos_norm[0] if datos_norm is not None else forma_actual)
        )
        if not puede_arrancar(forma_arr):
            raise HTTPException(
                status_code=400,
                detail="Con ese cobro no puede arrancar tu mes. Elegí otro.",
            )

    ahora = ahora_para_usuario(filas)
    if fila is None and ap_origen is not None:
        fila = _crear_fila_desde_aprendido(
            db, usuario.id, ap_origen, cobro_id=cobro_id, ahora=ahora
        )
        filas.append(fila)

    assert fila is not None
    cambia_fecha_o_estado = bool(campos & _CAMPOS_FECHA) or (
        "estado" in campos and body.estado is not None
    )

    # 2.4: guardar fuente detectada y materializar otros turnos sueltos de esa misma fuente.
    if cambia_fecha_o_estado:
        if fila.categoria_id is None and fila.subcategoria_id is None:
            par_rep = repartos[fila.moneda].par_por_id.get(str(fila.id))
            if par_rep is not None:
                fila.categoria_id = UUID(par_rep[0]) if par_rep[0] else None
                fila.subcategoria_id = UUID(par_rep[1]) if par_rep[1] else None
        par_eff = (
            (id_texto(fila.categoria_id), id_texto(fila.subcategoria_id))
            if (fila.categoria_id is not None or fila.subcategoria_id is not None)
            else None
        )
        if par_eff is not None:
            existentes = {f.id for f in filas}
            for id_otro, ap_otro in sueltos_por_id.items():
                if id_otro in existentes:
                    continue
                if ap_otro.moneda == fila.moneda and ap_otro.par == par_eff:
                    nueva_otra = _crear_fila_desde_aprendido(
                        db, usuario.id, ap_otro, cobro_id=id_otro, ahora=ahora
                    )
                    filas.append(nueva_otra)
                    existentes.add(id_otro)

    toco_cambiado_en = False
    dia_antes: str | None = None
    if datos_norm is not None:
        nueva_forma, regla, ajuste, desde_d, hasta_d, dia_sem = datos_norm
        prev_tupla = (
            fila.forma,
            fila.regla,
            fila.ajuste,
            fila.desde_dia,
            fila.hasta_dia,
            fila.dia_semana,
            bool(fila.fecha_dicha),
        )
        nueva_tupla = (nueva_forma, regla, ajuste, desde_d, hasta_d, dia_sem, True)
        if nueva_tupla != prev_tupla:
            fila.forma = nueva_forma
            fila.regla = regla
            fila.ajuste = ajuste
            fila.desde_dia = desde_d
            fila.hasta_dia = hasta_d
            fila.dia_semana = dia_sem
            fila.fecha_dicha = True
            toco_cambiado_en = True

    if "nombre" in campos:
        fila.nombre = body.nombre

    if "arranca_mes" in campos and body.arranca_mes is True:
        objetivo_arr = principal if principal is not None else fila
        for f in filas:
            if f.id != objetivo_arr.id and f.arranca_mes:
                f.arranca_mes = False
        db.flush()

    if "estado" in campos and body.estado is not None:
        if (
            body.estado == "activo"
            and fila.arranca_mes
            and not ("arranca_mes" in campos and body.arranca_mes is True)
        ):
            if any(
                f.id != fila.id and f.arranca_mes and f.estado == "activo"
                for f in filas
            ):
                fila.arranca_mes = False
            else:
                usuario.mes_modo = "cobro"
        if fila.estado != body.estado:
            if body.estado == "activo":
                grupo = [fila, *(f for f in filas if f.junto_con_id == fila.id)]
                _borrar_ya_no_recien_contestado(db, usuario.id, grupo)
            fila.estado = body.estado
            toco_cambiado_en = True
        for pt in filas:
            if pt.junto_con_id == fila.id and pt.estado != body.estado:
                pt.estado = body.estado
                pt.actualizado_en = ahora

    if "arranca_mes" in campos and body.arranca_mes is not None:
        if principal is not None:
            # 2.7: arranca_mes True en una parte va al principal; False no cambia nada.
            if body.arranca_mes:
                principal.arranca_mes = True
                usuario.mes_modo = "cobro"
        elif body.arranca_mes:
            fila.arranca_mes = True
            usuario.mes_modo = "cobro"
        elif fila.arranca_mes:
            fila.arranca_mes = False
            usuario.mes_modo = "fijo"
            if body.mes_dia is not None:
                from app.services.mes_persona_service import dia_guardado

                dia_antes = dia_guardado(usuario)
                usuario.ciclo_tipo = CicloTipo.DIA_FIJO
                usuario.ciclo_valor = str(body.mes_dia)
                usuario.ciclo_ajuste_direccion = None

    if toco_cambiado_en:
        fila.actualizado_en = ahora
    db.flush()
    return _finalizar_respuesta(
        db,
        usuario,
        ref_hoy,
        commit,
        modo_antes=modo_antes,
        arrancaba_antes=arrancaba_antes,
        dia_antes=dia_antes,
    )


def juntar_cobros(
    db: Session,
    usuario: Usuario,
    ids: Sequence[UUID],
    hoy: date | None = None,
    commit: bool = True,
) -> CobrosResponse:
    """Junta de 2 a 10 cobros bajo el primero como principal."""
    unicos = list(dict.fromkeys(ids))
    if len(unicos) < 2 or len(unicos) > 10:
        raise HTTPException(status_code=400, detail="Elegí dos cobros para juntar.")

    ref_hoy = hoy or hoy_argentina()
    _, filas, _, _, sueltos_por_id = _preparar_escritura(db, usuario, ref_hoy)
    modo_antes = usuario.mes_modo
    arrancaba_antes = arranque_elegido(filas)
    filas_por_id = {f.id: f for f in filas}

    monedas: set[str] = set()
    for cid in unicos:
        if cid in filas_por_id:
            monedas.add(filas_por_id[cid].moneda)
        elif cid in sueltos_por_id:
            monedas.add(sueltos_por_id[cid].moneda)
        else:
            raise HTTPException(status_code=404, detail="Ese cobro ya no existe.")
    if len(monedas) > 1:
        raise HTTPException(
            status_code=400,
            detail="Solo se pueden juntar cobros en la misma moneda.",
        )

    id_princ = unicos[0]
    forma_princ = (
        filas_por_id[id_princ].forma
        if id_princ in filas_por_id
        else campos_desde_aprendido(sueltos_por_id[id_princ])[0]
    )
    princ_arranca = (
        bool(filas_por_id[id_princ].arranca_mes) if id_princ in filas_por_id else False
    )
    alguno_arranca = any(
        bool(filas_por_id[cid].arranca_mes)
        for cid in unicos[1:]
        if cid in filas_por_id
    )
    if alguno_arranca and not princ_arranca and not puede_arrancar(forma_princ):
        raise HTTPException(
            status_code=400,
            detail="Con ese cobro no puede arrancar tu mes. Elegí otro.",
        )

    ahora = ahora_para_usuario(filas)
    seleccionadas: list[CobroPersona] = []
    for cid in unicos:
        fila = filas_por_id.get(cid)
        if fila is None:
            fila = _crear_fila_desde_aprendido(
                db, usuario.id, sueltos_por_id[cid], cobro_id=cid, ahora=ahora
            )
            filas.append(fila)
            filas_por_id[cid] = fila
        seleccionadas.append(fila)

    principal, otros = seleccionadas[0], seleccionadas[1:]
    otros_ids = {o.id for o in otros}
    principal.junto_con_id = None
    for f in filas:
        if f.id != principal.id and f.junto_con_id in otros_ids:
            f.junto_con_id = principal.id
    for otro in otros:
        otro.junto_con_id = principal.id
        otro.arranca_mes = False
    db.flush()

    if alguno_arranca and not principal.arranca_mes:
        principal.arranca_mes = True
        db.flush()

    return _finalizar_respuesta(
        db, usuario, ref_hoy, commit, modo_antes=modo_antes, arrancaba_antes=arrancaba_antes
    )


def separar_cobro(
    db: Session,
    usuario: Usuario,
    cobro_id: UUID,
    hoy: date | None = None,
    commit: bool = True,
) -> CobrosResponse:
    """Suelta todas las partes agrupadas en el cobro indicado."""
    ref_hoy = hoy or hoy_argentina()
    bloquear_usuario(db, usuario)
    db.refresh(usuario, attribute_names=["mes_modo"])
    filas = cargar_filas_usuario(db, usuario.id)
    modo_antes = usuario.mes_modo
    arrancaba_antes = arranque_elegido(filas)
    fila = next((f for f in filas if f.id == cobro_id), None)

    if fila is None:
        datos_ing = cargar_ingresos_800(db, usuario.id, ref_hoy)
        completar_nombres_catalogo(db, filas, datos_ing)
        lista_ap = aprendidos_desde_datos(db, usuario, ref_hoy, datos_ing, commit=False)
        repartos = repartir_por_monedas(filas, datos_ing, ref_hoy)
        _, sueltos_por_id = armar_items(
            usuario.id, filas, lista_ap, datos_ing, repartos, ref_hoy, id_de_aprendido
        )
        if cobro_id in sueltos_por_id:
            raise HTTPException(
                status_code=400, detail="Ese cobro no está junto con otro."
            )
        raise HTTPException(status_code=404, detail="Ese cobro ya no existe.")

    partes = [f for f in filas if f.junto_con_id == fila.id]
    if not partes and fila.junto_con_id is None:
        raise HTTPException(
            status_code=400, detail="Ese cobro no está junto con otro."
        )

    for parte in partes:
        parte.junto_con_id = None
    if fila.junto_con_id is not None:
        fila.junto_con_id = None
    db.flush()
    return _finalizar_respuesta(
        db, usuario, ref_hoy, commit, modo_antes=modo_antes, arrancaba_antes=arrancaba_antes
    )
