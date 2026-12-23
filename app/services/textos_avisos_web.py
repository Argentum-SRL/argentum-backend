"""Textos exactos de los avisos de la campanita web (familias N1 a N30)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Mapping, Sequence, Union

from app.core.reglas_texto_web import fecha_dm
from app.models.usuario import Moneda
from app.utils.formato import formatear_monto

Monto = Union[Decimal, float, int]


def texto_cambio_contrasena() -> str:
    """N1: Cambio de contraseña."""
    return (
        "Se cambió la contraseña de tu cuenta.\n"
        "Si no fuiste vos, cambiala ya."
    )


def texto_cambio_email() -> str:
    """N2: Cambio de email."""
    return (
        "Se cambió el email de tu cuenta.\n"
        "Si no fuiste vos, cambiá tu contraseña ya."
    )


def texto_billetera_sin_saldo(nombre: str) -> str:
    """N3: Billetera sin saldo (SALDO_CERO)."""
    return f"Tu billetera {nombre} se quedó sin saldo."


def texto_meta_cumplida(
    nombre: str,
    monto_objetivo: Monto,
    moneda: Union[Moneda, str] = Moneda.ARS,
) -> str:
    """N4: Meta cumplida."""
    monto_fmt = formatear_monto(monto_objetivo, moneda, con_decimales=False)
    return (
        f"¡Completaste tu meta {nombre}!\n"
        f"Juntaste {monto_fmt}."
    )


def texto_factura_vence(
    descripcion: str,
    monto: Monto,
    moneda: Union[Moneda, str],
    fecha_vencimiento: date,
    hoy: date,
) -> str:
    """N5: Factura por vencer (3 días antes o el mismo día)."""
    monto_fmt = formatear_monto(monto, moneda)
    if fecha_vencimiento == hoy:
        return f"La factura de {descripcion} de {monto_fmt} vence hoy."
    return (
        f"La factura de {descripcion} de {monto_fmt} "
        f"vence el {fecha_dm(fecha_vencimiento)}."
    )


def texto_resumen_tarjeta_vence(
    tarjeta_nombre: str,
    fecha_cierre: date,
    fecha_vencimiento: date,
) -> str:
    """N6: Resumen de tarjeta por vencer."""
    return (
        f"El resumen de tu {tarjeta_nombre} "
        f"cierra el {fecha_dm(fecha_cierre)} "
        f"y vence el {fecha_dm(fecha_vencimiento)}."
    )


def texto_resumen_tarjeta_vence_hoy(
    tarjeta_nombre: str,
    monto: Monto,
    moneda: Union[Moneda, str] = Moneda.ARS,
) -> str:
    """N6, el día del vencimiento (7.1 T5): con lo que hay que pagar."""
    monto_fmt = formatear_monto(monto, moneda, con_decimales=False)
    return f"El resumen de tu {tarjeta_nombre} vence hoy: {monto_fmt}."


def texto_cuota_sin_tarjeta_vence(
    numero: int | str,
    total: int | str,
    descripcion: str,
    fecha_vencimiento: date,
    monto: Monto,
    moneda: Union[Moneda, str] = Moneda.ARS,
    cuenta: str | None = None,
    hoy: date | None = None,
) -> str:
    """
    N7: Cuota sin tarjeta por vencer. V6: con la cuenta de la que sale, la nombra.
    7.1 T5: el día del vencimiento dice "hoy" en vez de la fecha.
    """
    monto_fmt = formatear_monto(monto, moneda)
    cuando = "hoy" if hoy is not None and fecha_vencimiento == hoy else f"el {fecha_dm(fecha_vencimiento)}"
    if cuenta:
        return (
            f"La cuota {numero} de {total} de {descripcion} sale de {cuenta} "
            f"{cuando}: {monto_fmt}."
        )
    return (
        f"La cuota {numero} de {total} de {descripcion} "
        f"vence {cuando}: {monto_fmt}."
    )


def _cuando_vence(fecha: date, hoy: date) -> str:
    """"hoy", "mañana" o "el d/mm" (REGLAS_TEXTOS_WEB C5)."""
    if fecha == hoy:
        return "hoy"
    if (fecha - hoy).days == 1:
        return "mañana"
    return f"el {fecha_dm(fecha)}"


def _titulo_con_nombre(armar: Any, nombre: str) -> str:
    """Arma el título y, si pasa de 90 caracteres, recorta el nombre con "…"."""
    titulo = armar(nombre)
    if len(titulo) <= 90:
        return titulo
    sobra = len(titulo) - 90
    corto = nombre[: max(len(nombre) - sobra - 1, 6)].rstrip() + "…"
    return armar(corto)


def texto_recordatorio_deuda(
    tipo: str,
    sentido: str,
    nombre: str,
    monto: Monto,
    moneda: Union[Moneda, str],
    fecha: date,
    hoy: date,
    numero_cuota: int | None = None,
    cantidad_cuotas: int | None = None,
    es_estimado: bool = False,
    cuenta: str | None = None,
) -> str:
    """
    N20 (7.1 T5): recordatorio de una deuda o un cobro, días antes y el día. Cuotas de préstamos con
    el monto exacto; adelanto y personas, sin centavos; "(estimado)" si sale de una tasa estimada.
    Si lo que debés sale de una cuenta, segundo renglón con la cuenta.
    A la otra persona nunca se le escribe: el aviso es solo para quien usa la app.
    """
    cuando = _cuando_vence(fecha, hoy)
    if sentido == "te_deben":
        monto_fmt = formatear_monto(monto, moneda, con_decimales=False)
        return _titulo_con_nombre(lambda n: f"{n} quedó en devolverte {cuando}: {monto_fmt}.", nombre)
    if tipo == "persona":
        monto_fmt = formatear_monto(monto, moneda, con_decimales=False)
        titulo = _titulo_con_nombre(lambda n: f"Quedaste en devolverle a {n} {cuando}: {monto_fmt}.", nombre)
    else:
        estimado = " (estimado)" if es_estimado else ""
        monto_fmt = formatear_monto(monto, moneda) + estimado
        if tipo == "adelanto_sueldo":
            monto_fmt = formatear_monto(monto, moneda, con_decimales=False) + estimado
            titulo = _titulo_con_nombre(
                lambda n: f"Tu adelanto de sueldo de {n} se descuenta {cuando}: {monto_fmt}.", nombre
            )
        elif numero_cuota is not None and cantidad_cuotas:
            titulo = _titulo_con_nombre(
                lambda n: (
                    f"La cuota {numero_cuota} de {cantidad_cuotas} de tu préstamo de {n} "
                    f"vence {cuando}: {monto_fmt}."
                ),
                nombre,
            )
        else:
            titulo = _titulo_con_nombre(lambda n: f"Lo de {n} vence {cuando}: {monto_fmt}.", nombre)
    if cuenta:
        return "\n".join([titulo, f"Sale de {cuenta}."])
    return titulo


def texto_suscripcion_hoy(
    nombre: str,
    monto: Monto,
    moneda: Union[Moneda, str] = Moneda.ARS,
) -> str:
    """N8: Suscripción que se cobra hoy."""
    monto_fmt = formatear_monto(monto, moneda, con_decimales=False)
    return f"Hoy se cobra {nombre}: {monto_fmt}."


def texto_suscripcion_proxima(
    nombre: str,
    monto: Monto,
    moneda: Union[Moneda, str],
    fecha_cobro: date,
    hoy: date,
) -> str:
    """N9: Suscripción próxima a cobrar."""
    monto_fmt = formatear_monto(monto, moneda, con_decimales=False)
    if (fecha_cobro - hoy).days == 1:
        return f"Mañana se cobra {nombre}: {monto_fmt}."
    return (
        f"{nombre} se cobra el {fecha_dm(fecha_cobro)}: {monto_fmt}."
    )


def texto_inactividad(dias: int) -> str:
    """N10: Recordatorio por inactividad."""
    return (
        f"Hace {dias} días que no cargás nada.\n"
        "Cargá tus gastos para ver en qué se va tu plata."
    )


def _hay_movimiento(ingresos: Monto | None, gastos: Monto | None) -> bool:
    return (ingresos is not None and Decimal(str(ingresos)) > 0) or (
        gastos is not None and Decimal(str(gastos)) > 0
    )


def texto_resumen_semanal(
    ingresos_ars: Monto | None = None,
    gastos_ars: Monto | None = None,
    ingresos_usd: Monto | None = None,
    gastos_usd: Monto | None = None,
    categoria_top: str | None = None,
) -> str:
    """N11: Resumen semanal en una o dos monedas."""
    hay_ars = _hay_movimiento(ingresos_ars, gastos_ars)
    hay_usd = _hay_movimiento(ingresos_usd, gastos_usd)
    lineas: list[str] = []

    if hay_ars and hay_usd:
        ing_ars = formatear_monto(ingresos_ars, Moneda.ARS, con_decimales=False)
        gas_ars = formatear_monto(gastos_ars, Moneda.ARS, con_decimales=False)
        ing_usd = formatear_monto(ingresos_usd, Moneda.USD, con_decimales=False)
        gas_usd = formatear_monto(gastos_usd, Moneda.USD, con_decimales=False)
        lineas.append("Tu resumen de la semana.")
        lineas.append(f"- En pesos: entraron {ing_ars} y gastaste {gas_ars}.")
        lineas.append(f"- En dólares: entraron {ing_usd} y gastaste {gas_usd}.")
    else:
        mon = Moneda.USD if hay_usd else Moneda.ARS
        ing = ingresos_usd if hay_usd else (ingresos_ars or 0)
        gas = gastos_usd if hay_usd else (gastos_ars or 0)
        ing_fmt = formatear_monto(ing, mon, con_decimales=False)
        gas_fmt = formatear_monto(gas, mon, con_decimales=False)
        lineas.append(f"Esta semana entraron {ing_fmt} y gastaste {gas_fmt}.")

    if categoria_top:
        lineas.append(f"Lo que más pesó: {categoria_top}.")

    return "\n".join(lineas)


def texto_resumen_ciclo(
    ingresos_ars: Monto | None = None,
    gastos_ars: Monto | None = None,
    ingresos_usd: Monto | None = None,
    gastos_usd: Monto | None = None,
    categoria_top: str | None = None,
    monto_categoria_top: Monto | None = None,
    gastos_hormiga: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """N12: Fin del mes (RESUMEN_CICLO) en una o dos monedas."""
    hay_ars = _hay_movimiento(ingresos_ars, gastos_ars)
    hay_usd = _hay_movimiento(ingresos_usd, gastos_usd)
    moneda_top = Moneda.USD if (hay_usd and not hay_ars) else Moneda.ARS
    lineas: list[str] = []

    if hay_ars and hay_usd:
        ing_ars = formatear_monto(ingresos_ars, Moneda.ARS, con_decimales=False)
        gas_ars = formatear_monto(gastos_ars, Moneda.ARS, con_decimales=False)
        ing_usd = formatear_monto(ingresos_usd, Moneda.USD, con_decimales=False)
        gas_usd = formatear_monto(gastos_usd, Moneda.USD, con_decimales=False)
        lineas.append("Terminó tu mes.")
        lineas.append(f"- En pesos: entraron {ing_ars} y gastaste {gas_ars}.")
        lineas.append(f"- En dólares: entraron {ing_usd} y gastaste {gas_usd}.")
    else:
        mon = Moneda.USD if hay_usd else Moneda.ARS
        ing_dec = Decimal(str((ingresos_usd if hay_usd else ingresos_ars) or 0))
        gas_dec = Decimal(str((gastos_usd if hay_usd else gastos_ars) or 0))
        bal_dec = ing_dec - gas_dec
        if bal_dec > 0:
            bal_fmt = formatear_monto(bal_dec, mon, con_decimales=False)
            lineas.append(f"Terminó tu mes: te sobraron {bal_fmt}.")
        elif bal_dec < 0:
            falta_fmt = formatear_monto(abs(bal_dec), mon, con_decimales=False)
            lineas.append(
                f"Terminó tu mes: gastaste {falta_fmt} más de lo que entró."
            )
        else:
            lineas.append("Terminó tu mes: gastaste lo mismo que entró.")
        ing_fmt = formatear_monto(ing_dec, mon, con_decimales=False)
        gas_fmt = formatear_monto(gas_dec, mon, con_decimales=False)
        lineas.append(f"Entraron {ing_fmt} y gastaste {gas_fmt}.")

    if categoria_top and monto_categoria_top is not None:
        cat_fmt = formatear_monto(
            monto_categoria_top,
            moneda_top,
            con_decimales=False,
        )
        lineas.append(f"Lo que más pesó: {categoria_top} ({cat_fmt}).")

    if gastos_hormiga:
        lineas.append("Gastos chicos que se repiten:")
        for g in list(gastos_hormiga)[:2]:
            cat = g["categoria"]
            cant = int(g["cantidad"])
            total_fmt = formatear_monto(g["total"], moneda_top, con_decimales=False)
            if cant == 1:
                lineas.append(f"- {cat}: {total_fmt} en 1 compra")
            else:
                lineas.append(f"- {cat}: {total_fmt} en {cant} compras")

    return "\n".join(lineas)


def texto_presupuesto_superado(
    nombre: str,
    gastado: Monto,
    limite: Monto,
    moneda: Union[Moneda, str] = Moneda.ARS,
) -> str:
    """N13: Presupuesto superado (web y respaldo WhatsApp)."""
    gastado_fmt = formatear_monto(gastado, moneda, con_decimales=False)
    limite_fmt = formatear_monto(limite, moneda, con_decimales=False)
    return (
        f"Te pasaste del presupuesto {nombre}: "
        f"gastaste {gastado_fmt} de {limite_fmt}."
    )


def texto_presupuesto_limite(
    porcentaje: int,
    nombre: str,
    gastado: Monto,
    limite: Monto,
    moneda: Union[Moneda, str] = Moneda.ARS,
) -> str:
    """N14: Presupuesto cerca del límite (web y respaldo WhatsApp)."""
    gastado_fmt = formatear_monto(gastado, moneda, con_decimales=False)
    limite_fmt = formatear_monto(limite, moneda, con_decimales=False)
    return (
        f"Ya usaste el {int(porcentaje)}% del presupuesto {nombre}: "
        f"{gastado_fmt} de {limite_fmt}."
    )


def texto_reintegro_pendiente(
    monto: Monto,
    moneda: Union[Moneda, str],
    descripcion: str,
) -> str:
    """N15: Reintegro pendiente a los 30 días."""
    monto_fmt = formatear_monto(monto, moneda, con_decimales=False)
    return f"¿Te llegó el reintegro de {monto_fmt} de {descripcion}?"


def texto_resumen_impago(
    tarjeta_nombre: str,
    fecha_vencimiento: date,
    monto: Monto,
    moneda: Union[Moneda, str] = Moneda.ARS,
) -> str:
    """N16: Resumen de tarjeta impago."""
    monto_fmt = formatear_monto(monto, moneda, con_decimales=False)
    return (
        f"El resumen de tu {tarjeta_nombre} "
        f"venció el {fecha_dm(fecha_vencimiento)}: {monto_fmt}.\n"
        "¿Ya lo pagaste?"
    )


def texto_cobros_suscripcion_faltaban(cantidad: int, nombre: str) -> str:
    """N17: Cobros de suscripción que faltaban."""
    if cantidad == 1:
        return f"Se anotó 1 cobro de {nombre} que faltaba."
    return f"Se anotaron {cantidad} cobros de {nombre} que faltaban."



# N19 (V6, decisiones 16A, 1A y 2A): avisos de una cuenta. Los montos y porcentajes llegan
# ya formateados desde avisos_cuentas_service. El detalle de la cuenta usa los cuatro
# primeros; la campana, texto_aviso_cuenta (el primer renglón nombra la cuenta).


def texto_cuenta_no_rinde(monto: str) -> str:
    return f"{monto} de esta cuenta no rinden nada."


def texto_cuenta_tope(exceso: str, tope: str) -> str:
    return f"{exceso} están por encima del tope de {tope} y no rinden."


def texto_cuenta_inflacion(rinde: str, inflacion: str, perdida: str) -> str:
    return (
        f"Rinde {rinde}% por mes y la inflación esperada es {inflacion}%: "
        f"pierde unos {perdida} por mes."
    )


def texto_cuenta_mantenimiento(por_mes: str, anual: str) -> str:
    return (
        f"Te cobra unos {por_mes} por mes de comisiones ({anual} al año).\n"
        "La caja de ahorro en pesos es gratis por norma del Banco Central: "
        "pedila en tu banco."
    )


def texto_aviso_cuenta(tipo: str, cuenta: str, a: str, b: str = "", c: str = "") -> str:
    """
    N19: aviso del mes de una cuenta. Piezas según el tipo: no_rinde (monto), tope (exceso),
    inflacion (rinde, inflación, pérdida) y mantenimiento (por mes, por año).
    """
    if tipo == "no_rinde":
        return f"{a} de {cuenta} no rinden nada."
    if tipo == "tope":
        return f"{a} de {cuenta} están por encima del tope y no rinden."
    if tipo == "inflacion":
        return f"{cuenta} rinde menos que la inflación.\n" + texto_cuenta_inflacion(a, b, c)
    return f"{cuenta} te cobra comisiones todos los meses.\n" + texto_cuenta_mantenimiento(a, b)


# N21 a N30 (7.14 D3 parte 2): avisos de grupos compartidos de división de gastos.


def _recortar_division(
    plantilla: str,
    fijos: Mapping[str, str],
    orden_recorte: Sequence[tuple[str, str]],
) -> str:
    """Rellena la plantilla; si pasa de 90 caracteres recorta en el orden dado (gasto, grupo...)."""
    actuales = {k: v for k, v in orden_recorte}
    texto = plantilla.format(**fijos, **actuales)
    if len(texto) <= 90:
        return texto
    for piso in (6, 1):
        for clave, original in orden_recorte:
            exceso = len(texto) - 90
            if exceso <= 0:
                return texto
            actual = actuales[clave]
            largo_base = len(actual) - (1 if actual.endswith("…") else 0)
            if largo_base <= piso:
                continue
            objetivo = max(piso, largo_base - exceso - (0 if actual.endswith("…") else 1))
            base = original[:objetivo].rstrip() or original[:objetivo]
            actuales[clave] = base + "…"
            texto = plantilla.format(**fijos, **actuales)
    return texto


def texto_division_falta_pago(gasto: str, grupo: str) -> str:
    """N21: alguien quedó en falta_pago por un cambio de otro."""
    return _recortar_division(
        "Cambió {gasto} en {grupo}. Elegí de nuevo con qué pagaste.",
        {},
        (("gasto", gasto), ("grupo", grupo)),
    )


def texto_division_pase_avisado(
    persona: str, monto: Monto, moneda: Union[Moneda, str], grupo: str
) -> str:
    """N22: a quien recibe un pase avisado."""
    monto_fmt = formatear_monto(monto, moneda)
    return _recortar_division(
        "{persona} anotó que te pasó {monto} en {grupo}. ¿Te llegó?",
        {"monto": monto_fmt},
        (("grupo", grupo), ("persona", persona)),
    )


def texto_division_pase_rechazado(
    persona: str, monto: Monto, moneda: Union[Moneda, str], grupo: str
) -> str:
    """N23: a quien pagó un pase rechazado."""
    monto_fmt = formatear_monto(monto, moneda)
    return _recortar_division(
        "{persona} dijo que no le llegó tu pase de {monto} en {grupo}.",
        {"monto": monto_fmt},
        (("grupo", grupo), ("persona", persona)),
    )


def texto_division_gasto_en_duda(persona: str, gasto: str, grupo: str) -> str:
    """N24: a quien cargó el gasto y al dueño, por una duda."""
    return _recortar_division(
        "{persona} dijo que {gasto} no fue así en {grupo}.",
        {},
        (("gasto", gasto), ("grupo", grupo), ("persona", persona)),
    )


def texto_division_gasto_pendiente(persona: str, gasto: str, grupo: str) -> str:
    """N25: al dueño, por un gasto pendiente de aprobación."""
    return _recortar_division(
        "{persona} cargó {gasto} en {grupo}. Falta que lo apruebes.",
        {},
        (("gasto", gasto), ("grupo", grupo), ("persona", persona)),
    )


def texto_division_persona_entro(persona: str, grupo: str) -> str:
    """N26: al dueño, cuando alguien entra al grupo."""
    return _recortar_division(
        "{persona} se sumó a {grupo}.",
        {},
        (("grupo", grupo), ("persona", persona)),
    )


def texto_division_persona_sacada(grupo: str) -> str:
    """N27: a quien sacaron del grupo."""
    return _recortar_division(
        "Ya no estás en {grupo}. Lo que tenías anotado en tus cuentas queda igual.",
        {},
        (("grupo", grupo),),
    )


def texto_division_novedades(grupo: str, cantidad: int) -> str:
    """N28: novedades agrupadas de un grupo (1 o varias)."""
    if cantidad == 1:
        return _recortar_division("Hay 1 novedad en {grupo}.", {}, (("grupo", grupo),))
    return _recortar_division(
        "Hay {n} novedades en {grupo}.", {"n": str(cantidad)}, (("grupo", grupo),)
    )


def texto_division_grupo_pasado(persona: str, grupo: str) -> str:
    """N29: a quien le pasaron el grupo."""
    return _recortar_division(
        "{persona} te pasó el grupo {grupo}. Ahora lo manejás vos.",
        {},
        (("grupo", grupo), ("persona", persona)),
    )


def texto_division_grupo_borrado(persona: str, grupo: str) -> str:
    """N30: a los demás con cuenta cuando se borra el grupo."""
    return _recortar_division(
        "{persona} borró {grupo}. Lo que tenías anotado en tus cuentas queda igual.",
        {},
        (("grupo", grupo), ("persona", persona)),
    )
