"""
app/services/fin_de_mes_service.py — Cálculo del disponible libre y proyección a fin de mes.

Deudas (7.1 T4): lo que debés con fecha entra en lo que vence (pagos_proximos_service, tipo
"deuda"); por eso el costo de las cuotas y el perdón no cuentan en el gasto del día a día.

Respaldo:
Rango por cuantiles empíricos de la propia historia, sin modelo, porque con 3 a 12 datos los
métodos simples rinden igual o mejor (Makridakis y otros 2020, M4); riesgo como frecuencia
natural (Gigerenzer y Hoffrage 1995); margen por cobertura con el subregistro medido por los
controles de saldo (diario de gastos del BLS).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.usuario import Moneda, Usuario
from app.services.cobros_esperados_service import (
    cobros_pendientes,
    cobros_pendientes_y_tapados,
    techo_de_cobros,
)
from app.services.cobros_persona_datos_service import arranque_elegido, cargar_filas_usuario
from app.services.conciliacion_service import calcular_saldo_teorico
from app.services.contrato_numero_service import ContratoNumero, cobertura_usuario
from app.services.dashboard_service import (
    cobro_que_espera,
    fin_para_lo_que_viene,
    get_ciclo_fechas,
)
from app.services.definiciones_service import cond_plata_para_gastar
from app.services.frescura_service import Frescura, calcular_frescura
from app.services.gasto_cotidiano_service import gasto_cotidiano
from app.services.ingreso_habitual_service import obtener_ingreso_habitual
from app.services.mes_que_viene_service import cobro_que_abre
from app.services.pagos_proximos_service import calcular_disponible_libre
from app.utils.fecha import hoy_argentina


# ==============================================================================
# ESTRUCTURAS DE DATOS
# ==============================================================================

@dataclass(frozen=True)
class ResultadoRango:
    """Resultado del cálculo empírico del rango y riesgo a fin de mes."""
    estado: str
    rango_bajo: Optional[Decimal]
    rango_alto: Optional[Decimal]
    ciclos: int
    veces_no_alcanza: Optional[int]
    factor_cobertura: Decimal
    finales: tuple[Decimal, ...] = ()
    gasto_restante_bajo: Optional[Decimal] = None
    gasto_restante_alto: Optional[Decimal] = None

    @property
    def rango(self) -> tuple[Decimal, Decimal] | None:
        if self.rango_bajo is not None and self.rango_alto is not None:
            return (self.rango_bajo, self.rango_alto)
        return None

    @property
    def veces(self) -> Optional[int]:
        return self.veces_no_alcanza

    @property
    def factor(self) -> Decimal:
        return self.factor_cobertura

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, tuple):
            return self.rango == other
        if isinstance(other, ResultadoRango):
            return (
                self.estado == other.estado
                and self.rango_bajo == other.rango_bajo
                and self.rango_alto == other.rango_alto
                and self.ciclos == other.ciclos
                and self.veces_no_alcanza == other.veces_no_alcanza
                and self.factor_cobertura == other.factor_cobertura
            )
        return False


@dataclass(frozen=True)
class ResultadoFinDeMes:
    """Resultado consolidado del disponible libre y proyección a fin de mes."""
    hoy: date
    inicio_ciclo: date
    fin_ciclo: date
    limite: date
    proximo_ingreso: Optional[date]
    hasta_ingreso: bool
    cobra_en_ciclo: bool
    estado: str
    libre_ars: Decimal
    libre_hasta_cobro: Optional[Decimal]
    ingreso_esperado: Decimal
    libre_usd: Decimal
    compromisos_ars: List[Dict[str, Any]]
    compromisos_usd: List[Dict[str, Any]]
    rango: ResultadoRango
    cobertura: Optional[int]
    saldo_inicio: Decimal
    movimiento: Decimal
    saldo_hoy: Decimal
    frescura: Frescura
    contrato: ContratoNumero
    total_compromisos_ars: Decimal = Decimal("0")
    gasto_cotidiano_actual: Decimal = Decimal("0")
    ritmo_diario_actual: Optional[Decimal] = None
    ritmo_diario_habitual: Optional[Decimal] = None
    dias_transcurridos: int = 1
    dias_totales: int = 30
    dias_restantes: int = 0
    cobros_en_ciclo: int = 1
    cobro_atrasado: bool = False
    a_precios_de_hoy: bool = False
    ingreso_posible: Decimal = Decimal("0")
    ingreso_sin_fecha: bool = False
    cobros_ars: tuple[tuple[date, Decimal], ...] = ()
    cobros_usd: tuple[tuple[date, Decimal], ...] = ()
    cobro_estimado: bool = False
    proximo_cobro_rango: Optional[tuple[int, int]] = None
    esperando_cobro: bool = False
    cobro_sin_sumar: Optional[date] = None

    @property
    def mostrar_tarjeta(self) -> bool:
        return self.estado == "completo"

    @property
    def fecha_limite(self) -> date:
        return self.limite

    @property
    def rango_bajo(self) -> Optional[Decimal]:
        return self.rango.rango_bajo

    @property
    def rango_alto(self) -> Optional[Decimal]:
        return self.rango.rango_alto

    @property
    def ciclos(self) -> int:
        return self.rango.ciclos

    @property
    def veces_no_alcanzo(self) -> Optional[int]:
        return self.rango.veces_no_alcanza

    @property
    def veces(self) -> Optional[int]:
        return self.rango.veces_no_alcanza

    @property
    def factor_cobertura(self) -> Decimal:
        return self.rango.factor_cobertura

    @property
    def datos_viejos(self) -> bool:
        return self.frescura.datos_viejos

    @property
    def dias_sin_cargar(self) -> Optional[int]:
        return self.frescura.dias_sin_cargar


# ==============================================================================
# FUNCIONES PURAS (H-A)
# ==============================================================================

def cobra_en_ciclo(proximo_ingreso: date | None, fin_ciclo: date) -> bool:
    """Indica si el próximo ingreso habitual cae dentro del ciclo actual."""
    return proximo_ingreso is not None and proximo_ingreso <= fin_ciclo


def ingresos_en_ciclo(cobros: list[tuple[date, Decimal]], hoy: date, fin_ciclo: date) -> Decimal:
    """Suma los montos de cobros regulares con hoy < fecha <= fin_ciclo."""
    return sum((monto for fecha, monto in cobros if hoy < fecha <= fin_ciclo), Decimal("0"))


def fecha_limite(hoy: date, fin_ciclo: date, proximo_ingreso: date | None) -> tuple[date, bool]:
    """
    Determina la fecha límite del horizonte y si es hasta el próximo ingreso.
    Si proximo_ingreso es None: (fin_ciclo, False).
    Si no: tope = proximo_ingreso − 1 día; si tope <= fin_ciclo: (max(tope, hoy), True); si no: (fin_ciclo, False).
    """
    if proximo_ingreso is None:
        return (fin_ciclo, False)
    tope = proximo_ingreso - timedelta(days=1)
    if tope <= fin_ciclo:
        return (max(tope, hoy), True)
    return (fin_ciclo, False)


def redondear_mil(valor: Decimal) -> Decimal:
    """Redondea un valor Decimal al múltiplo de 1.000 más cercano con ROUND_HALF_UP."""
    return (valor / Decimal("1000")).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * Decimal("1000")


def percentil(valores_ordenados: list[Decimal], p: Decimal) -> Decimal:
    """
    Interpolación lineal (tipo 7 de Hyndman y Fan 1996, el de numpy):
    h = (n − 1) × p;
    base = parte entera de h;
    resultado = v[base] + (h − base) × (v[base+1] − v[base]) (si base es el último, v[base]).
    """
    n = len(valores_ordenados)
    if n == 0:
        return Decimal("0")
    if n == 1:
        return valores_ordenados[0]
    p_dec = Decimal(str(p))
    h = Decimal(n - 1) * p_dec
    base = int(h)
    if base >= n - 1:
        return valores_ordenados[-1]
    diff = valores_ordenados[base + 1] - valores_ordenados[base]
    return valores_ordenados[base] + (h - Decimal(base)) * diff


def rango_fin_de_mes(
    libre: Decimal,
    dias_restantes: int,
    ciclos: list[tuple[Decimal, int]],
    cobertura: int | None,
    ingreso_deducible: bool,
    datos_viejos: bool,
    extra_alto: Decimal = Decimal("0"),
) -> ResultadoRango:
    """
    Calcula el rango empírico de saldo a fin de mes y el riesgo como frecuencia de insuficiencia.
    """
    # Factor de cobertura
    if cobertura is None or cobertura >= 100:
        factor_cobertura = Decimal("1")
    else:
        factor_cobertura = Decimal("100") / Decimal(str(max(cobertura, 50)))

    # Determinación del estado por orden estricto de prioridad
    if datos_viejos:
        estado = "datos_viejos"
    elif not ingreso_deducible:
        estado = "sin_ingreso"
    elif len(ciclos) < 3:
        estado = "solo_seguro"
    else:
        estado = "completo"

    if estado != "completo":
        return ResultadoRango(
            estado=estado,
            rango_bajo=None,
            rango_alto=None,
            ciclos=len(ciclos),
            veces_no_alcanza=None,
            factor_cobertura=factor_cobertura,
        )

    # Cálculo para estado "completo"
    dias_rest_dec = Decimal(str(dias_restantes))
    finales: list[Decimal] = []
    restantes: list[Decimal] = []
    for gasto, dias_del_ciclo in ciclos:
        if dias_del_ciclo <= 0:
            continue
        gasto_dec = Decimal(str(gasto))
        dias_ciclo_dec = Decimal(str(dias_del_ciclo))
        restante = (gasto_dec * dias_rest_dec / dias_ciclo_dec * factor_cobertura).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        restantes.append(restante)
        final = libre - restante
        finales.append(final)

    finales_orden = tuple(Decimal(f) for f in finales)
    finales.sort()
    restantes.sort()
    if not finales:
        return ResultadoRango(
            estado=estado,
            rango_bajo=None,
            rango_alto=None,
            ciclos=len(ciclos),
            veces_no_alcanza=None,
            factor_cobertura=factor_cobertura,
            finales=(),
            gasto_restante_bajo=None,
            gasto_restante_alto=None,
        )

    if len(ciclos) < 10:
        rango_bajo = redondear_mil(finales[0])
        rango_alto = redondear_mil(finales[-1] + extra_alto)
        gasto_restante_bajo = max(Decimal("0"), redondear_mil(restantes[0]))
        gasto_restante_alto = max(Decimal("0"), redondear_mil(restantes[-1]))
    else:
        rango_bajo = redondear_mil(percentil(finales, Decimal("0.10")))
        rango_alto = redondear_mil(percentil(finales, Decimal("0.90")) + extra_alto)
        gasto_restante_bajo = max(Decimal("0"), redondear_mil(percentil(restantes, Decimal("0.10"))))
        gasto_restante_alto = max(Decimal("0"), redondear_mil(percentil(restantes, Decimal("0.90"))))

    veces_no_alcanza = sum(1 for f in finales if f < Decimal("0"))

    return ResultadoRango(
        estado=estado,
        rango_bajo=rango_bajo,
        rango_alto=rango_alto,
        ciclos=len(ciclos),
        veces_no_alcanza=veces_no_alcanza,
        factor_cobertura=factor_cobertura,
        finales=finales_orden,
        gasto_restante_bajo=gasto_restante_bajo,
        gasto_restante_alto=gasto_restante_alto,
    )


# ==============================================================================
# FUNCIÓN PRINCIPAL DE SERVICIO (H-B)
# ==============================================================================

def calcular_fin_de_mes(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
    fecha_ref: date | None = None,
) -> ResultadoFinDeMes:
    """
    Calcula los números de decisión para el disponible libre y fin de mes.
    Solo lectura.
    """
    ref = hoy if hoy is not None else fecha_ref
    ref_final = ref if ref is not None else hoy_argentina()
    fecha_ref = ref_final

    # 1. Fechas del ciclo actual
    inicio_ciclo, _ = get_ciclo_fechas(usuario, fecha_ref)
    fin_ciclo = fin_para_lo_que_viene(usuario, fecha_ref)

    # 2. Ingreso habitual y deducción del próximo cobro
    res_ingreso = obtener_ingreso_habitual(db, usuario, hoy=fecha_ref, moneda="ARS")

    hay_habitual = res_ingreso.monto is not None

    hasta = max(fin_ciclo, fecha_ref + timedelta(days=62))
    pendientes, tapados = cobros_pendientes_y_tapados(
        db, usuario, res_ingreso, fecha_ref, hasta, con_estimados=True
    )
    ingreso_deducible = hay_habitual or bool(pendientes)

    # A quien arranca el mes al cobrar, el cobro que abre el mes que viene no le cuenta en este (S7)
    abre = cobro_que_abre(db, usuario, "ARS", fecha_ref, fin_ciclo, pendientes)
    pendientes_ciclo = [
        p
        for p in pendientes
        if p.fecha <= fin_ciclo and not (abre is not None and abre.es_del_mes_que_viene(p))
    ]
    proximo = next(iter(pendientes_ciclo or pendientes), None)
    proximo_ingreso = proximo.fecha if proximo is not None else None
    proximo_cobro_rango = proximo.rango_dias if proximo is not None else None
    cobro_esperado = cobro_que_espera(usuario)

    # 3. Fecha límite y cobra en ciclo
    limite, hasta_ingreso = fecha_limite(fecha_ref, fin_ciclo, proximo_ingreso)
    en_ciclo = bool(pendientes_ciclo)
    atrasado = proximo_ingreso is not None and proximo_ingreso < fecha_ref
    # Lo espera pero ya no lo suma (si lo terminó, no hay ningún cobro que esperar)
    sin_sumar = None
    if cobro_esperado is not None and not en_ciclo:
        if arranque_elegido(cargar_filas_usuario(db, usuario.id)) is not None:
            sin_sumar = cobro_esperado

    # 4. Disponible libre
    disponible = calcular_disponible_libre(db, usuario, fecha_fin_ciclo=fin_ciclo, hoy=fecha_ref)
    libre_ars = Decimal(str(disponible["ars"]["saldo_disponible"]))
    libre_usd = Decimal(str(disponible["usd"]["saldo_disponible"]))
    # Lo que se descontó de la plata que hay (schemas/dashboard.SaldoDisponibleMoneda)
    total_compromisos_ars = Decimal(str(disponible["ars"]["saldo_total"])) - libre_ars

    if cobra_en_ciclo(proximo_ingreso, fin_ciclo) and not atrasado:
        disp_cobro = calcular_disponible_libre(db, usuario, fecha_fin_ciclo=limite, hoy=fecha_ref)
        libre_hasta_cobro = Decimal(str(disp_cobro["ars"]["saldo_disponible"]))
    else:
        libre_hasta_cobro = None

    cobros_en_ciclo = len(pendientes_ciclo)
    cobro_estimado = bool(pendientes_ciclo) and any(p.estimado for p in pendientes_ciclo)
    pendientes_hoy_o_antes = sum(
        (p.monto for p in pendientes_ciclo if p.fecha <= fecha_ref),
        Decimal("0"),
    )
    ingreso_esperado = (
        ingresos_en_ciclo([(p.fecha, p.monto) for p in pendientes_ciclo], fecha_ref, fin_ciclo)
        + pendientes_hoy_o_antes
        if ingreso_deducible
        else Decimal("0")
    )
    # Lo que ya entró por otro lado (otra categoría, "Actualizar saldo" o dólares) no puede volver a entrar
    ya_entro = sum((c.monto for c in tapados if c.fecha <= fin_ciclo), Decimal("0"))
    techo = techo_de_cobros(db, usuario, fecha_ref, fin_ciclo) - ya_entro
    hay_techo = max(ingreso_esperado, techo) > Decimal("0")
    if abre is not None and techo > ingreso_esperado:
        # Ni suma al número alto el sueldo del mes que viene: solo lo que entra aparte de ese cobro
        sin_el_que_abre = techo_de_cobros(
            db, usuario, fecha_ref, fin_ciclo, sin_pares=abre.arranque.pares, sin_dias=abre.dias
        )
        entro_de_este = sum(
            (
                c.monto
                for c in tapados
                if c.fecha <= fin_ciclo and not abre.es_del_mes_que_viene(c)
            ),
            Decimal("0"),
        )
        techo = min(techo, sin_el_que_abre + abre.falta - entro_de_este)
    ingreso_posible = max(ingreso_esperado, techo)
    # El aviso "te faltan" va día por día: ahí el cobro cuenta desde que entra, abra o no el mes
    cobros_ars = tuple(
        (p.fecha + timedelta(days=p.atraso), p.monto)
        for p in pendientes
        if fecha_ref <= p.fecha <= fin_ciclo
    )
    cobros_usd: tuple[tuple[date, Decimal], ...] = ()
    if libre_usd < Decimal("0"):
        res_ingreso_usd = obtener_ingreso_habitual(db, usuario, hoy=fecha_ref, moneda="USD")
        pendientes_usd = cobros_pendientes(
            db,
            usuario,
            res_ingreso_usd,
            fecha_ref,
            fin_ciclo,
            moneda="USD",
            con_estimados=True,
        )
        cobros_usd = tuple(
            (p.fecha + timedelta(days=p.atraso), p.monto)
            for p in pendientes_usd
            if fecha_ref <= p.fecha <= fin_ciclo
        )

    # 5. Gasto del día a día de los ciclos anteriores (a precios de hoy) y del actual
    cotidiano = gasto_cotidiano(db, usuario, inicio_ciclo, fin_ciclo, fecha_ref)
    ciclos = list(cotidiano.ciclos)
    sin_facturas = list(cotidiano.sin_facturas)
    gasto_cotidiano_actual = cotidiano.actual

    # 6. Cobertura, frescura y rango
    cobertura = cobertura_usuario(db, usuario.id, fecha_ref)
    frescura = calcular_frescura(db, usuario.id, hoy=fecha_ref)
    dias_totales = max((fin_ciclo - inicio_ciclo).days + 1, 1)
    dias_transcurridos = max(1, min((fecha_ref - inicio_ciclo).days + 1, dias_totales))
    dias_restantes = max((fin_ciclo - fecha_ref).days, 0)
    ingreso_sin_fecha = (
        not hay_habitual
        and not frescura.datos_viejos
        and (
            bool(pendientes)
            or (hay_techo and len(sin_facturas) >= 3)
        )
    )
    rango = rango_fin_de_mes(
        libre=libre_ars + ingreso_esperado,
        dias_restantes=dias_restantes,
        ciclos=sin_facturas,
        cobertura=cobertura,
        ingreso_deducible=ingreso_deducible or ingreso_sin_fecha,
        datos_viejos=frescura.datos_viejos,
        extra_alto=ingreso_posible - ingreso_esperado,
    )

    ritmo_diario_actual = (gasto_cotidiano_actual / Decimal(dias_transcurridos)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    ritmos_hist = sorted(
        (gasto_k / Decimal(dias_k) for gasto_k, dias_k in ciclos if dias_k > 0)
    )
    ritmo_diario_habitual = (
        percentil(ritmos_hist, Decimal("0.50")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        if ritmos_hist
        else None
    )

    # 7. Saldo del ciclo (ARS, billeteras activas no de inversión)
    saldo_hoy = Decimal(str(disponible["ars"]["saldo_total"]))

    billeteras_activas_ars = (
        db.query(Billetera)
        .filter(
            Billetera.usuario_id == usuario.id,
            Billetera.moneda == Moneda.ARS,
            Billetera.estado == EstadoBilletera.ACTIVA,
            cond_plata_para_gastar(),
        )
        .all()
    )

    movimiento = Decimal("0")
    for b in billeteras_activas_ars:
        saldo_hoy_b = calcular_saldo_teorico(db, b.id, hasta=fecha_ref)
        saldo_inicio_b = calcular_saldo_teorico(db, b.id, hasta=inicio_ciclo - timedelta(days=1))
        movimiento += Decimal(str(saldo_hoy_b)) - Decimal(str(saldo_inicio_b))

    saldo_inicio = saldo_hoy - movimiento

    # 8. Contrato de número
    supuestos = [
        "Suma solo la plata para gastar: cuentas del día a día y apartados de los que salen gastos.",
        f"Descuenta lo que vence hasta el {fin_ciclo:%d/%m}.",
    ]
    if en_ciclo:
        if cobro_estimado:
            if cobros_en_ciclo > 1:
                supuestos.append("Alguno de tus cobros es estimado: hay pocos anotados.")
            else:
                supuestos.append("Tu próximo cobro es estimado: hay pocos anotados.")
        else:
            supuestos.append("Tu próximo cobro sale de tus últimos 3 cobros.")

    contrato = ContratoNumero(
        valor=libre_ars,
        moneda="ARS",
        base_desde=inicio_ciclo,
        base_hasta=fin_ciclo,
        fecha_corte=fecha_ref,
        cobertura=cobertura,
        frescura=frescura,
        supuestos=tuple(supuestos),
    )

    # 9. Compromisos ordenados por fecha_cobro y nombre
    compromisos_ars = sorted(
        disponible["ars"].get("compromisos", []),
        key=lambda x: (str(x.get("fecha_cobro") or ""), str(x.get("nombre") or "")),
    )
    compromisos_usd = sorted(
        disponible["usd"].get("compromisos", []),
        key=lambda x: (str(x.get("fecha_cobro") or ""), str(x.get("nombre") or "")),
    )

    return ResultadoFinDeMes(
        hoy=fecha_ref,
        inicio_ciclo=inicio_ciclo,
        fin_ciclo=fin_ciclo,
        limite=limite,
        proximo_ingreso=proximo_ingreso,
        hasta_ingreso=hasta_ingreso,
        cobra_en_ciclo=en_ciclo,
        estado=rango.estado,
        libre_ars=libre_ars,
        libre_hasta_cobro=libre_hasta_cobro,
        ingreso_esperado=ingreso_esperado,
        libre_usd=libre_usd,
        compromisos_ars=compromisos_ars,
        compromisos_usd=compromisos_usd,
        rango=rango,
        cobertura=cobertura,
        saldo_inicio=saldo_inicio,
        movimiento=movimiento,
        saldo_hoy=saldo_hoy,
        frescura=frescura,
        contrato=contrato,
        total_compromisos_ars=total_compromisos_ars,
        gasto_cotidiano_actual=gasto_cotidiano_actual,
        ritmo_diario_actual=ritmo_diario_actual,
        ritmo_diario_habitual=ritmo_diario_habitual,
        dias_transcurridos=dias_transcurridos,
        dias_totales=dias_totales,
        dias_restantes=dias_restantes,
        cobros_en_ciclo=cobros_en_ciclo,
        cobro_atrasado=atrasado,
        a_precios_de_hoy=cotidiano.a_precios_de_hoy,
        ingreso_posible=ingreso_posible,
        ingreso_sin_fecha=ingreso_sin_fecha,
        cobros_ars=cobros_ars,
        cobros_usd=cobros_usd,
        cobro_estimado=cobro_estimado,
        proximo_cobro_rango=proximo_cobro_rango,
        esperando_cobro=cobro_esperado is not None,
        cobro_sin_sumar=sin_sumar,
    )

