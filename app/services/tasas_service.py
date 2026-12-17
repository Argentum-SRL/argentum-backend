"""
Servicio para actualización y consulta de tasas de entidades financieras públicas (ArgentinaDatos
y, para plazos fijos, el BCRA) y cálculo del rendimiento devengado por saldo diario.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import logging
import re
from typing import Any, Optional
import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.entidades import ENTIDADES, entidad_de_billetera
from app.core.entidades_plazo_fijo import (
    clave_plazo_fijo,
    entidad_por_codigo_bcra,
    entidad_por_nombre_argentinadatos,
)
from app.models.tasa_entidad import TasaEntidad
from app.utils.fecha import TZ_ARGENTINA

logger = logging.getLogger(__name__)

URL_FCI_OTROS = "https://api.argentinadatos.com/v1/finanzas/fci/otros/ultimo"
URL_FCI_MM_ULTIMO = "https://api.argentinadatos.com/v1/finanzas/fci/mercadoDinero/ultimo"
URL_FCI_MM_PENULTIMO = "https://api.argentinadatos.com/v1/finanzas/fci/mercadoDinero/penultimo"
URL_PF_ARGENTINADATOS = "https://api.argentinadatos.com/v1/finanzas/tasas/plazoFijo"
URL_PF_BCRA = "https://api.bcra.gob.ar/transparencia/v1.0/PlazosFijos"

FUENTE_PF_ARGENTINADATOS = "argentinadatos_pf"
FUENTE_PF_BCRA = "bcra_pf"

# Deudas (7.1 T0): tasas promedio del sistema que publica el BCRA (Estadísticas monetarias
# v4.0), en TNA %. Préstamos personales: promedio ponderado por monto de lo otorgado cada día.
URL_BCRA_ESTADISTICAS = "https://api.bcra.gob.ar/estadisticas/v4.0/monetarias"
FUENTE_CREDITO_BCRA = "bcra_credito"
CLAVE_PRESTAMOS_PERSONALES = "prestamos_personales"
CLAVE_ADELANTOS_CUENTA_CORRIENTE = "adelantos_cuenta_corriente"
VARIABLES_CREDITO_BCRA = {
    CLAVE_PRESTAMOS_PERSONALES: 14,
    CLAVE_ADELANTOS_CUENTA_CORRIENTE: 13,
}
# Últimos datos diarios que se guardan en cada corrida (alcanza para la mediana de 20).
LIMITE_DATOS_CREDITO = 30
# Una tasa de plazo fijo se propone si el dato tiene hasta 30 días (el BCRA actualiza su
# régimen de transparencia cuando cada banco cambia la tasa, no todos los días).
DIAS_VIGENCIA_PF = 30
# Plazo de referencia para pasar la TEA del BCRA a TNA: el plazo fijo más común (30 días).
DIAS_PF_REFERENCIA = 30
# Lo que no es un plazo fijo tradicional en pesos (UVA, dólares, precancelable).
_RX_NO_TRADICIONAL = re.compile(
    r"\b(?:uva|cer|usd|u\$s)\b|unidades de valor|dolar|moneda extranjera|precancelable"
)


@dataclass
class TasaEfectiva:
    tna: Optional[Decimal] = None
    origen: Optional[str] = None  # "manual", "automatica", "plazo_fijo" o None
    clave: Optional[str] = None
    fecha_dato: Optional[date] = None
    vieja: bool = False
    tope: Optional[Decimal] = None
    entidad_id: Optional[str] = None
    # VF: el tope sale de la fila de la tasa (no de la cuenta ni del catálogo) y cambia por día
    tope_de_fila: bool = False


@dataclass(frozen=True)
class TasaPlazoFijo:
    entidad_id: str
    tna: Decimal
    fecha_dato: date
    fuente: str


def _fetch_url_con_reintento(url: str, cliente: httpx.Client) -> Optional[list[dict]]:
    """Consulta una URL con timeout de 20s y 1 reintento. Devuelve la lista JSON o None."""
    for intento in range(2):
        try:
            resp = cliente.get(url, timeout=20.0)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                return data
            return None
        except Exception as e:
            if intento == 0:
                logger.warning("Reintentando consulta a %s tras error: %s", url, e)
                continue
            logger.warning("Fallo definitivo al consultar %s: %s", url, e)
            return None
    return None


def actualizar_tasas(
    db: Session,
    cliente: Optional[httpx.Client] = None,
    commit: bool = True,
) -> dict:
    """
    Descarga y persiste las tasas públicas diarias de ArgentinaDatos:
    1. Cuentas remuneradas (fci/otros/ultimo).
    2. Fondos money market del catálogo (mercadoDinero/ultimo y /penultimo).
    3. Plazos fijos por entidad (ArgentinaDatos y BCRA Transparencia).
    4. Préstamos personales y adelantos en cuenta corriente del BCRA (deudas, 7.1 T0).
    Aplica upsert select + update/insert por (fuente, clave, fecha_dato).
    """
    cliente_creado = False
    if cliente is None:
        cliente = httpx.Client(timeout=20.0)
        cliente_creado = True

    try:
        ahora_utc = datetime.now(timezone.utc)
        fallos = 0
        total_urls = 3

        # 1. Cuentas remuneradas
        data_otros = _fetch_url_con_reintento(URL_FCI_OTROS, cliente)
        if data_otros is None:
            fallos += 1

        # 2. Money market último y penúltimo
        data_mm_u = _fetch_url_con_reintento(URL_FCI_MM_ULTIMO, cliente)
        if data_mm_u is None:
            fallos += 1

        data_mm_p = _fetch_url_con_reintento(URL_FCI_MM_PENULTIMO, cliente)
        if data_mm_p is None:
            fallos += 1

        if fallos == total_urls:
            raise RuntimeError("No se pudo obtener datos de ninguna URL de ArgentinaDatos.")

        res_cuentas = {"nuevas": 0, "actualizadas": 0}
        res_fci = {"nuevas": 0, "actualizadas": 0}

        # Procesar cuentas remuneradas
        if data_otros is not None:
            for item in data_otros:
                fondo = item.get("fondo")
                tna_raw = item.get("tna")
                fecha_raw = item.get("fecha")
                if not fondo or tna_raw is None or not fecha_raw:
                    continue

                try:
                    fecha_dato = date.fromisoformat(str(fecha_raw))
                    tna_val = (Decimal(str(tna_raw)) * Decimal("100")).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                except Exception:
                    continue

                tope_raw = item.get("tope")
                if tope_raw is not None:
                    tope_dec = Decimal(str(tope_raw))
                    tope = None if tope_dec == Decimal("0") else tope_dec
                else:
                    tope = None

                cond_raw = item.get("condicionesCorto") or item.get("condiciones")
                condiciones = str(cond_raw)[:300] if cond_raw else None

                # Upsert
                fuente = "argentinadatos_cuentas"
                clave = str(fondo)
                stmt = select(TasaEntidad).where(
                    TasaEntidad.fuente == fuente,
                    TasaEntidad.clave == clave,
                    TasaEntidad.fecha_dato == fecha_dato,
                )
                existente = db.execute(stmt).scalar_one_or_none()
                if existente:
                    existente.tna = tna_val
                    existente.tope = tope
                    existente.condiciones = condiciones
                    existente.fecha_consulta = ahora_utc
                    res_cuentas["actualizadas"] += 1
                else:
                    nueva_fila = TasaEntidad(
                        fuente=fuente,
                        clave=clave,
                        tna=tna_val,
                        tope=tope,
                        condiciones=condiciones,
                        fecha_dato=fecha_dato,
                        vcp=None,
                        vcp_anterior=None,
                        fecha_dato_anterior=None,
                        fecha_consulta=ahora_utc,
                    )
                    db.add(nueva_fila)
                    res_cuentas["nuevas"] += 1

        # Procesar fondos FCI Money Market del catálogo
        if data_mm_u is not None and data_mm_p is not None:
            mm_u_map = {item.get("fondo"): item for item in data_mm_u if item.get("fondo")}
            mm_p_map = {item.get("fondo"): item for item in data_mm_p if item.get("fondo")}

            # Obtener fondos FCI configurados en el catálogo
            fondos_fci = set()
            for ent_info in ENTIDADES.values():
                fuente_info = ent_info.get("fuente")
                if fuente_info and isinstance(fuente_info, dict):
                    for opt in fuente_info.get("opciones", []):
                        if opt.get("fuente") == "argentinadatos_fci":
                            fondo_nombre = opt.get("clave")
                            if fondo_nombre:
                                fondos_fci.add(fondo_nombre)

            for fondo in fondos_fci:
                item_u = mm_u_map.get(fondo)
                item_p = mm_p_map.get(fondo)
                if not item_u or not item_p:
                    continue

                try:
                    fecha_u = date.fromisoformat(str(item_u.get("fecha")))
                    fecha_p = date.fromisoformat(str(item_p.get("fecha")))
                    vcp_u = Decimal(str(item_u.get("vcp")))
                    vcp_p = Decimal(str(item_p.get("vcp")))
                except Exception:
                    continue

                dias = (fecha_u - fecha_p).days
                if dias <= 0 or vcp_p <= Decimal("0"):
                    continue

                tna_fci = (
                    ((vcp_u - vcp_p) / vcp_p) / Decimal(str(dias)) * Decimal("365") * Decimal("100")
                ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

                fuente = "argentinadatos_fci"
                clave = fondo
                stmt = select(TasaEntidad).where(
                    TasaEntidad.fuente == fuente,
                    TasaEntidad.clave == clave,
                    TasaEntidad.fecha_dato == fecha_u,
                )
                existente = db.execute(stmt).scalar_one_or_none()
                if existente:
                    existente.tna = tna_fci
                    existente.tope = None
                    existente.condiciones = None
                    existente.vcp = vcp_u
                    existente.vcp_anterior = vcp_p
                    existente.fecha_dato_anterior = fecha_p
                    existente.fecha_consulta = ahora_utc
                    res_fci["actualizadas"] += 1
                else:
                    nueva_fila = TasaEntidad(
                        fuente=fuente,
                        clave=clave,
                        tna=tna_fci,
                        tope=None,
                        condiciones=None,
                        fecha_dato=fecha_u,
                        vcp=vcp_u,
                        vcp_anterior=vcp_p,
                        fecha_dato_anterior=fecha_p,
                        fecha_consulta=ahora_utc,
                    )
                    db.add(nueva_fila)
                    res_fci["nuevas"] += 1

        res_pf = _actualizar_plazos_fijos(db, cliente, ahora_utc)
        res_credito = _actualizar_tasas_credito(db, cliente, ahora_utc)

        if commit:
            db.commit()
        else:
            db.flush()

        return {
            "argentinadatos_cuentas": res_cuentas,
            "argentinadatos_fci": res_fci,
            "plazo_fijo": res_pf,
            "credito": res_credito,
        }
    finally:
        if cliente_creado:
            cliente.close()


def tna_desde_tea(tea: Decimal, dias: int = DIAS_PF_REFERENCIA) -> Decimal:
    """
    Pasa una TEA (en porcentaje) a la TNA de un plazo fijo de `dias` días:
    TNA = ((1 + TEA)^(dias / 365) − 1) × 365 / dias, en porcentaje con 4 decimales.
    Ejemplo: TEA 19,86% a 30 días → TNA 18,25%.
    """
    factor = (Decimal("1") + Decimal(str(tea)) / Decimal("100")) ** (
        Decimal(dias) / Decimal("365")
    )
    tna = (factor - Decimal("1")) * Decimal("365") / Decimal(dias) * Decimal("100")
    return tna.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _fetch_json(url: str, cliente: httpx.Client) -> Any:
    """Consulta una URL con timeout de 20s y 1 reintento. Devuelve el JSON o None."""
    for intento in range(2):
        try:
            resp = cliente.get(url, timeout=20.0)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            if intento == 0:
                logger.warning("Reintentando consulta a %s tras error: %s", url, e)
                continue
            logger.warning("Fallo definitivo al consultar %s: %s", url, e)
    return None


def _guardar_tasa_pf(
    db: Session, fuente: str, ent_id: str, tna: Decimal, fecha_dato: date,
    condiciones: Optional[str], ahora_utc: datetime, res: dict,
) -> None:
    """Upsert de la tasa de plazo fijo de una entidad por (fuente, clave, fecha_dato)."""
    clave = clave_plazo_fijo(ent_id)
    existente = db.execute(
        select(TasaEntidad).where(
            TasaEntidad.fuente == fuente,
            TasaEntidad.clave == clave,
            TasaEntidad.fecha_dato == fecha_dato,
        )
    ).scalar_one_or_none()
    if existente:
        existente.tna = tna
        existente.condiciones = condiciones
        existente.fecha_consulta = ahora_utc
        res["actualizadas"] += 1
        return
    db.add(TasaEntidad(
        fuente=fuente, clave=clave, tna=tna, tope=None, condiciones=condiciones,
        fecha_dato=fecha_dato, vcp=None, vcp_anterior=None, fecha_dato_anterior=None,
        fecha_consulta=ahora_utc,
    ))
    res["nuevas"] += 1


def _es_pf_tradicional_en_pesos(fila: dict) -> bool:
    """True si la fila del BCRA es un plazo fijo tradicional en pesos (no UVA ni dólares)."""
    texto = " ".join(
        str(fila.get(k) or "") for k in ("nombreCompleto", "nombreCorto", "denominacion")
    )
    texto = texto.lower().replace("ó", "o")
    return _RX_NO_TRADICIONAL.search(texto) is None


def _actualizar_plazos_fijos(
    db: Session, cliente: httpx.Client, ahora_utc: datetime
) -> dict:
    """
    Guarda la tasa de plazo fijo en pesos de cada entidad del catálogo (VE, D-TNA):
    1. ArgentinaDatos (tasas/plazoFijo): TNA para clientes (si es 0, la de no clientes);
       la fecha del dato es la de la consulta.
    2. BCRA (Transparencia, PlazosFijos): TEA mínima publicada; por entidad se toma la más
       alta de sus plazos fijos tradicionales en pesos y se pasa a TNA a 30 días.
    Si una fuente no responde, se sigue con la otra. Nunca levanta excepción.
    """
    res = {"nuevas": 0, "actualizadas": 0}
    hoy_dato = ahora_utc.astimezone(TZ_ARGENTINA).date()

    data_ad = _fetch_json(URL_PF_ARGENTINADATOS, cliente)
    if isinstance(data_ad, list):
        for item in data_ad:
            if not isinstance(item, dict):
                continue
            ent_id = entidad_por_nombre_argentinadatos(item.get("entidad"))
            if not ent_id:
                continue
            try:
                tna_raw = item.get("tnaClientes") or item.get("tnaNoClientes")
                if not tna_raw:
                    continue
                tna = (Decimal(str(tna_raw)) * Decimal("100")).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_UP
                )
            except Exception:
                continue
            if tna <= Decimal("0"):
                continue
            cond_raw = item.get("condicionesCorto") or item.get("condiciones")
            condiciones = str(cond_raw)[:300] if cond_raw else None
            _guardar_tasa_pf(db, FUENTE_PF_ARGENTINADATOS, ent_id, tna, hoy_dato,
                             condiciones, ahora_utc, res)

    data_bcra = _fetch_json(URL_PF_BCRA, cliente)
    filas = data_bcra.get("results") if isinstance(data_bcra, dict) else None
    if isinstance(filas, list):
        mejores: dict[str, tuple[Decimal, date]] = {}
        for fila in filas:
            if not isinstance(fila, dict) or not _es_pf_tradicional_en_pesos(fila):
                continue
            ent_id = entidad_por_codigo_bcra(fila.get("codigoEntidad"))
            if not ent_id:
                continue
            try:
                tea = Decimal(str(fila.get("tasaEfectivaAnualMinima")))
                fecha = date.fromisoformat(str(fila.get("fechaInformacion"))[:10])
            except Exception:
                continue
            if tea <= Decimal("0"):
                continue
            previo = mejores.get(ent_id)
            if previo is None or tea > previo[0] or (tea == previo[0] and fecha > previo[1]):
                mejores[ent_id] = (tea, fecha)
        for ent_id, (tea, fecha) in mejores.items():
            _guardar_tasa_pf(db, FUENTE_PF_BCRA, ent_id, tna_desde_tea(tea), fecha,
                             None, ahora_utc, res)
    return res


def _actualizar_tasas_credito(
    db: Session, cliente: httpx.Client, ahora_utc: datetime
) -> dict:
    """
    Guarda las tasas de préstamos personales (variable 14) y de adelantos en cuenta corriente
    (variable 13) del BCRA, una fila por día con dato (clave, fecha_dato), para estimar el
    costo de las deudas (7.1). Si el BCRA no responde, no guarda nada. Nunca levanta excepción.
    """
    res = {"nuevas": 0, "actualizadas": 0}
    for clave, variable in VARIABLES_CREDITO_BCRA.items():
        data = _fetch_json(
            f"{URL_BCRA_ESTADISTICAS}/{variable}?limit={LIMITE_DATOS_CREDITO}", cliente
        )
        resultados = data.get("results") if isinstance(data, dict) else None
        if not isinstance(resultados, list):
            continue
        for resultado in resultados:
            detalle = resultado.get("detalle") if isinstance(resultado, dict) else None
            if not isinstance(detalle, list):
                continue
            for item in detalle:
                if not isinstance(item, dict):
                    continue
                try:
                    fecha_dato = date.fromisoformat(str(item.get("fecha"))[:10])
                    tna = Decimal(str(item.get("valor"))).quantize(
                        Decimal("0.0001"), rounding=ROUND_HALF_UP
                    )
                except Exception:
                    continue
                if tna <= Decimal("0") or tna >= Decimal("10000"):
                    continue
                existente = db.execute(
                    select(TasaEntidad).where(
                        TasaEntidad.fuente == FUENTE_CREDITO_BCRA,
                        TasaEntidad.clave == clave,
                        TasaEntidad.fecha_dato == fecha_dato,
                    )
                ).scalar_one_or_none()
                if existente:
                    existente.tna = tna
                    existente.fecha_consulta = ahora_utc
                    res["actualizadas"] += 1
                    continue
                db.add(TasaEntidad(
                    fuente=FUENTE_CREDITO_BCRA, clave=clave, tna=tna, tope=None,
                    condiciones=None, fecha_dato=fecha_dato, vcp=None, vcp_anterior=None,
                    fecha_dato_anterior=None, fecha_consulta=ahora_utc,
                ))
                db.flush()
                res["nuevas"] += 1
    return res


def tasa_plazo_fijo(db: Session, entidad_id: Optional[str], hoy: date) -> Optional[TasaPlazoFijo]:
    """
    Tasa de plazo fijo en pesos que se propone para una entidad (VE, D-TNA): la más reciente
    de las dos fuentes con hasta 30 días; si las dos tienen la misma fecha, la de
    ArgentinaDatos. Sin dato vigente, None. Solo lee la base (nunca llama afuera).
    """
    if not entidad_id:
        return None
    desde = hoy - timedelta(days=DIAS_VIGENCIA_PF)
    filas = db.execute(
        select(TasaEntidad).where(
            TasaEntidad.clave == clave_plazo_fijo(entidad_id),
            TasaEntidad.fuente.in_([FUENTE_PF_ARGENTINADATOS, FUENTE_PF_BCRA]),
            TasaEntidad.fecha_dato >= desde,
            TasaEntidad.fecha_dato <= hoy,
        )
    ).scalars().all()
    if not filas:
        return None
    mejor = max(
        filas,
        key=lambda f: (f.fecha_dato, f.fuente == FUENTE_PF_ARGENTINADATOS),
    )
    return TasaPlazoFijo(
        entidad_id=entidad_id, tna=mejor.tna, fecha_dato=mejor.fecha_dato, fuente=mejor.fuente
    )


def ultimas_tasas(db: Session, claves: list[str] | set[str]) -> dict[str, TasaEntidad]:
    """
    Retorna la fila de TasaEntidad más reciente (por fecha_dato) para cada clave solicitada.
    """
    if not claves:
        return {}
    claves_list = list(claves)
    stmt = (
        select(TasaEntidad)
        .where(TasaEntidad.clave.in_(claves_list))
        .order_by(TasaEntidad.clave, TasaEntidad.fecha_dato.desc(), TasaEntidad.fecha_consulta.desc())
    )
    filas = db.execute(stmt).scalars().all()
    resultado = {}
    for f in filas:
        if f.clave not in resultado:
            resultado[f.clave] = f
    return resultado


def tasa_efectiva(
    billetera: Any,
    tasas_por_clave: dict[str, TasaEntidad],
    saldo: Decimal,
    hoy: date,
) -> TasaEfectiva:
    """
    Determina la tasa efectiva aplicable a una billetera (función pura).
    Orden de precedencia:
    1. Efectivo: todo None.
    2. Plazo fijo (pf_monto no nulo): origen='plazo_fijo', tna propia, sin tope ni catálogo.
    3. Tasa manual (tna no nula): origen='manual', tna manual y tope_tasa propio si existe.
    4. Cuenta en dólares (moneda USD): sin tasa de catálogo (todo None salvo entidad_id).
    5. Catálogo: nivel_tasa si está entre las opciones; si no, la base. Si tope_tasa no es
       nulo pisa el tope de la opción y de la fila, incluso si está vieja o falta la fila.
       Si la tasa tiene más de 7 días de antigüedad: tna=None, vieja=True.
    """
    if getattr(billetera, "es_efectivo", False):
        return TasaEfectiva(
            tna=None,
            origen=None,
            clave=None,
            fecha_dato=None,
            vieja=False,
            tope=None,
            entidad_id=None,
        )

    ent_id = entidad_de_billetera(billetera)

    # 2. Plazo fijo: usa su propia tasa sin catálogo ni tope_tasa
    if getattr(billetera, "pf_monto", None) is not None:
        return TasaEfectiva(
            tna=getattr(billetera, "tna", None),
            origen="plazo_fijo",
            clave=None,
            fecha_dato=None,
            vieja=False,
            tope=None,
            entidad_id=ent_id,
        )

    tope_propio = getattr(billetera, "tope_tasa", None)

    # 3. Tasa manual establecida (respeta tope_tasa propio si existe)
    tna_manual = getattr(billetera, "tna", None)
    if tna_manual is not None:
        return TasaEfectiva(
            tna=tna_manual,
            origen="manual",
            clave=None,
            fecha_dato=None,
            vieja=False,
            tope=tope_propio,
            entidad_id=ent_id,
        )

    # 4. Cuenta en dólares: no toma tasas del catálogo (son en pesos)
    moneda_raw = getattr(billetera, "moneda", None)
    if moneda_raw is not None:
        moneda_val = (
            moneda_raw.value
            if hasattr(moneda_raw, "value")
            else str(moneda_raw)
        )
        if str(moneda_val).upper() == "USD":
            return TasaEfectiva(
                tna=None,
                origen=None,
                clave=None,
                fecha_dato=None,
                vieja=False,
                tope=None,
                entidad_id=ent_id,
            )

    # 5. Tasa automática según catálogo
    if not ent_id or ent_id not in ENTIDADES:
        return TasaEfectiva(
            tna=None,
            origen=None,
            clave=None,
            fecha_dato=None,
            vieja=False,
            tope=None,
            entidad_id=ent_id,
        )

    info_ent = ENTIDADES[ent_id]
    fuente_info = info_ent.get("fuente")
    if not fuente_info or not isinstance(fuente_info, dict):
        return TasaEfectiva(
            tna=None,
            origen=None,
            clave=None,
            fecha_dato=None,
            vieja=False,
            tope=None,
            entidad_id=ent_id,
        )

    base = fuente_info.get("base")
    opciones = fuente_info.get("opciones", [])
    opciones_validas = [opt["clave"] for opt in opciones]
    nivel_billetera = getattr(billetera, "nivel_tasa", None)

    if nivel_billetera and nivel_billetera in opciones_validas:
        clave_elegida = nivel_billetera
    else:
        clave_elegida = base

    if not clave_elegida:
        return TasaEfectiva(
            tna=None,
            origen=None,
            clave=None,
            fecha_dato=None,
            vieja=False,
            tope=None,
            entidad_id=ent_id,
        )

    opt_elegida = next((o for o in opciones if o["clave"] == clave_elegida), None)
    tope_fijo = opt_elegida.get("tope") if opt_elegida else None

    fila = tasas_por_clave.get(clave_elegida)
    if not fila:
        if tope_propio is not None:
            tope_inicial = tope_propio
        elif tope_fijo is not None:
            tope_inicial = Decimal(str(tope_fijo))
        else:
            tope_inicial = None
        return TasaEfectiva(
            tna=None,
            origen=None,
            clave=clave_elegida,
            fecha_dato=None,
            vieja=False,
            tope=tope_inicial,
            entidad_id=ent_id,
        )

    if tope_propio is not None:
        tope = tope_propio
    elif tope_fijo is not None:
        tope = Decimal(str(tope_fijo))
    else:
        tope = fila.tope

    tope_de_fila = tope_propio is None and tope_fijo is None
    es_vieja = (hoy - fila.fecha_dato).days > 7
    if es_vieja:
        return TasaEfectiva(
            tna=None,
            origen="automatica",
            clave=clave_elegida,
            fecha_dato=fila.fecha_dato,
            vieja=True,
            tope=tope,
            entidad_id=ent_id,
            tope_de_fila=tope_de_fila,
        )

    return TasaEfectiva(
        tna=fila.tna,
        origen="automatica",
        clave=clave_elegida,
        fecha_dato=fila.fecha_dato,
        vieja=False,
        tope=tope,
        entidad_id=ent_id,
        tope_de_fila=tope_de_fila,
    )


def tasas_por_dia(
    db: Session, clave: str, desde: date, hasta: date
) -> dict[date, TasaEntidad]:
    """
    Fila de tasa que valía cada día d de [desde, hasta] (VF, tasa de cada día): la de
    fecha_dato más reciente que no pasa de d (si hay dos del mismo día, la última consultada).
    Los días anteriores al primer dato guardado usan ese primer dato. Sin datos: {}.
    Solo lee la base.
    """
    if desde > hasta:
        return {}
    previa = db.execute(
        select(TasaEntidad)
        .where(TasaEntidad.clave == clave, TasaEntidad.fecha_dato <= desde)
        .order_by(TasaEntidad.fecha_dato.desc(), TasaEntidad.fecha_consulta.desc())
        .limit(1)
    ).scalars().first()
    siguientes = db.execute(
        select(TasaEntidad)
        .where(
            TasaEntidad.clave == clave,
            TasaEntidad.fecha_dato > desde,
            TasaEntidad.fecha_dato <= hasta,
        )
        .order_by(TasaEntidad.fecha_dato, TasaEntidad.fecha_consulta)
    ).scalars().all()
    filas = ([previa] if previa is not None else []) + list(siguientes)
    if not filas:
        return {}
    resultado: dict[date, TasaEntidad] = {}
    i = 0
    vigente = filas[0]
    d = desde
    while d <= hasta:
        while i < len(filas) and filas[i].fecha_dato <= d:
            vigente = filas[i]
            i += 1
        resultado[d] = vigente
        d += timedelta(days=1)
    return resultado


def saldos_diarios(
    saldo_hoy: Decimal,
    netos_por_dia: dict[date, Decimal],
    desde: date,
    hoy: date,
) -> dict[date, Decimal]:
    """
    Calcula el saldo al cierre de cada día d en [desde, hoy − 1], caminando hacia atrás.
    Regla: saldo(d − 1) = saldo(d) − neto(d), con saldo(hoy) = saldo_hoy
    y neto = entradas − salidas + ajustes del día.
    """
    if desde >= hoy:
        return {}

    # Caminamos hacia atrás desde hoy
    saldos_al_cierre: dict[date, Decimal] = {}
    saldo_referencia = saldo_hoy

    # d_cursor representa el día del que conocemos o calculamos el saldo antes de sus movimientos
    # Para el cierre de hoy - 1, necesitamos saldo_hoy - neto(hoy)
    d = hoy
    while d > desde:
        neto_d = netos_por_dia.get(d, Decimal("0.00"))
        saldo_cierre_anterior = saldo_referencia - neto_d
        saldos_al_cierre[d - timedelta(days=1)] = saldo_cierre_anterior
        saldo_referencia = saldo_cierre_anterior
        d -= timedelta(days=1)

    return saldos_al_cierre


def rendimiento_por_saldos(
    saldos: dict[date, Decimal],
    tna: Decimal | dict[date, Decimal],
    tope: Optional[Decimal] | dict[date, Optional[Decimal]] = None,
) -> Decimal:
    """
    Rendimiento devengado con capitalización diaria (VF, decisión D-REN): las cuentas
    remuneradas acreditan el interés todos los días y ese interés también rinde.
    Cada día d, en orden: base = saldo_d + interés ya devengado y todavía sin confirmar,
    con tope si lo hay (el tope es sobre toda la plata de la cuenta); el día suma
    max(0, min(base, tope)) × tna_d / 100 / 365. tna y tope pueden ser un valor para
    todos los días o uno por día (la tasa de cada día); un día sin tasa no rinde.
    Redondea a 0.01 (ROUND_HALF_UP) solo al final.
    """
    if not saldos:
        return Decimal("0.00")

    acumulador = Decimal("0")

    for d in sorted(saldos.keys()):
        tna_d = tna.get(d) if isinstance(tna, dict) else tna
        if tna_d is None or tna_d <= Decimal("0"):
            continue
        tope_d = tope.get(d) if isinstance(tope, dict) else tope
        base_remunerable = saldos[d] + acumulador
        if tope_d is not None:
            base_remunerable = min(base_remunerable, tope_d)
        if base_remunerable > Decimal("0"):
            acumulador += base_remunerable * tna_d / Decimal("100") / Decimal("365")

    return acumulador.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
