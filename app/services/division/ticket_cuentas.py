"""
Cuentas puras para limpiar renglones, verificar qué está sumado en el total del ticket,
aplicar promos por artículo y armar consumos y extras (7.14 D4).
Sin acceso a base de datos, sin IA y sin routers; todo en Decimal.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional

from app.core.division import FORMA_HABITUAL, TipoExtra
from app.core.ticket import RenglonLeido
from app.services.division.calculo import CENTAVO, CERO

CONSUMOS_MAXIMOS = 100
EXTRAS_MAXIMOS = 10

_MAPA_EXTRA: dict[str, TipoExtra] = {
    "propina": TipoExtra.PROPINA,
    "cubierto": TipoExtra.CUBIERTO,
    "envio": TipoExtra.ENVIO,
    "impuesto": TipoExtra.OTRO,
    "recargo": TipoExtra.OTRO,
}

@dataclass(frozen=True)
class RenglonLimpio:
    """Renglón normalizado conservando su índice 1-based original y su importe antes de promos."""

    indice: int
    descripcion: str
    cantidad: Optional[Decimal]
    precio_unitario: Optional[Decimal]
    importe: Optional[Decimal]
    importe_original: Optional[Decimal]
    monto_sugerido: Optional[Decimal]
    tipo: str
    descuento_de: Optional[int]
    de_banco: bool


@dataclass(frozen=True)
class ResultadoLimpieza:
    consumos: list[RenglonLimpio]
    extras: list[RenglonLimpio]
    desc_comunes: list[RenglonLimpio]
    desc_banco: list[RenglonLimpio]
    rec_banco: list[RenglonLimpio]
    otros_sin_importe: int
    sin_costo: int


def redondear_centavos(valor: Decimal) -> Decimal:
    """Redondea a centavos con ROUND_HALF_UP."""
    return Decimal(valor).quantize(CENTAVO, rounding=ROUND_HALF_UP)


def unidades_de_cantidad(cantidad: Optional[Decimal]) -> Optional[int]:
    """Devuelve cantidad entera si está entre 2 y 999; pesos o 1 quedan en None."""
    if cantidad is None:
        return None
    entero = int(cantidad)
    if cantidad == entero and 2 <= entero <= 999:
        return entero
    return None


def _como_descuento(
    idx: int, desc: str, monto: Decimal, r: RenglonLeido
) -> RenglonLimpio:
    """Convierte un importe negativo o descuento en un RenglonLimpio de descuento positivo."""
    monto_pos = abs(monto)
    return RenglonLimpio(
        idx, desc, None, None, monto_pos, monto_pos, None,
        "descuento", r.descuento_de, r.de_banco,
    )


def limpiar_renglones(renglones: tuple[RenglonLeido, ...]) -> ResultadoLimpieza:
    """
    Normaliza los renglones leídos:
    - Consumo negativo pasa a descuento positivo; descuento negativo pasa a positivo.
    - Consumo en 0 no se incluye y suma a sin_costo; otros en 0 se ignoran.
    - Consumo sin importe pero con cantidad y precio_unitario calcula monto_sugerido.
    """
    consumos: list[RenglonLimpio] = []
    extras: list[RenglonLimpio] = []
    desc_comunes: list[RenglonLimpio] = []
    desc_banco: list[RenglonLimpio] = []
    rec_banco: list[RenglonLimpio] = []
    otros_sin_importe = 0
    sin_costo = 0

    for idx, r in enumerate(renglones, start=1):
        desc = " ".join((r.descripcion or "").split())[:120]
        cant = r.cantidad if (r.cantidad is not None and r.cantidad > CERO) else None
        precio = (
            redondear_centavos(r.precio_unitario)
            if (r.precio_unitario is not None and r.precio_unitario > CERO)
            else None
        )
        imp = redondear_centavos(r.importe) if r.importe is not None else None

        if r.tipo == "consumo":
            if imp is not None and imp < CERO:
                (desc_banco if r.de_banco else desc_comunes).append(
                    _como_descuento(idx, desc, imp, r)
                )
            elif imp == CERO:
                sin_costo += 1
            else:
                sug: Optional[Decimal] = None
                if imp is None and cant is not None and precio is not None:
                    calc = redondear_centavos(cant * precio)
                    if calc > CERO:
                        sug = calc
                consumos.append(
                    RenglonLimpio(idx, desc, cant, precio, imp, imp, sug, "consumo", None, False)
                )
        elif r.tipo == "descuento":
            if imp is None:
                otros_sin_importe += 1
            elif imp != CERO:
                (desc_banco if r.de_banco else desc_comunes).append(
                    _como_descuento(idx, desc, imp, r)
                )
        elif r.tipo in _MAPA_EXTRA:
            if imp is None:
                otros_sin_importe += 1
            elif imp < CERO and r.tipo == "recargo":
                (desc_banco if r.de_banco else desc_comunes).append(
                    _como_descuento(idx, desc, imp, r)
                )
            elif imp > CERO:
                item_extra = RenglonLimpio(
                    idx, desc, cant, precio, imp, imp, None, r.tipo, None, r.de_banco
                )
                (rec_banco if r.tipo == "recargo" and r.de_banco else extras).append(item_extra)

    return ResultadoLimpieza(
        consumos, extras, desc_comunes, desc_banco, rec_banco, otros_sin_importe, sin_costo
    )


def aplicar_producto_a_consumos(consumos: list[RenglonLimpio]) -> list[RenglonLimpio]:
    """Reemplaza el importe de cada consumo que tenga cantidad y precio_unitario por su producto."""
    salida: list[RenglonLimpio] = []
    for c in consumos:
        if c.importe is not None and c.cantidad is not None and c.precio_unitario is not None:
            prod = redondear_centavos(c.cantidad * c.precio_unitario)
            if prod > CERO:
                salida.append(replace(c, importe=prod, importe_original=prod))
                continue
        salida.append(c)
    return salida


def aplicar_promos(
    consumos: list[RenglonLimpio],
    desc_comunes: list[RenglonLimpio],
) -> tuple[list[RenglonLimpio], list[dict[str, Any]], int]:
    """
    Aplica descuentos comunes con descuento_de al consumo correspondiente si alcanza el monto.
    Los que quedan sin aplicar van a la lista de descuentos generales.
    """
    actuales = list(consumos)
    por_indice = {c.indice: i for i, c in enumerate(actuales)}
    eliminados: set[int] = set()
    generales: list[dict[str, Any]] = []
    sin_costo = 0

    for d in desc_comunes:
        monto_d = d.importe or CERO
        pos = por_indice.get(d.descuento_de) if d.descuento_de is not None else None
        if pos is not None and pos not in eliminados:
            objetivo = actuales[pos]
            if objetivo.importe is not None and objetivo.importe >= monto_d:
                nuevo_monto = redondear_centavos(objetivo.importe - monto_d)
                if nuevo_monto == CERO:
                    eliminados.add(pos)
                    sin_costo += 1
                else:
                    actuales[pos] = replace(objetivo, importe=nuevo_monto)
                continue
        generales.append(
            {
                "descripcion": d.descripcion or "Descuento",
                "monto": redondear_centavos(monto_d),
            }
        )

    restantes = [c for i, c in enumerate(actuales) if i not in eliminados]
    return restantes, generales, sin_costo


def armar_extras(
    extras_limpios: list[RenglonLimpio],
    quitar_imp: bool,
    quitar_prop: bool,
) -> list[dict[str, Any]]:
    """Convierte los extras conservados al formato de borrador, con tope de EXTRAS_MAXIMOS."""
    salida: list[dict[str, Any]] = []
    for e in extras_limpios:
        if quitar_imp and e.tipo == "impuesto":
            continue
        if quitar_prop and e.tipo == "propina":
            continue
        tipo_extra = _MAPA_EXTRA[e.tipo]
        salida.append(
            {
                "tipo": tipo_extra.value,
                "monto": redondear_centavos(e.importe or CERO),
                "forma": FORMA_HABITUAL[tipo_extra].value,
                "descripcion": e.descripcion or None,
            }
        )

    if len(salida) > EXTRAS_MAXIMOS:
        suma_resto = sum((e["monto"] for e in salida[EXTRAS_MAXIMOS - 1 :]), CERO)
        salida = salida[: EXTRAS_MAXIMOS - 1] + [
            {
                "tipo": TipoExtra.OTRO.value,
                "monto": redondear_centavos(suma_resto),
                "forma": FORMA_HABITUAL[TipoExtra.OTRO].value,
                "descripcion": "Otros",
            }
        ]
    return salida


def armar_consumos(
    consumos: list[RenglonLimpio],
    total_gasto: Optional[Decimal],
    suma_extras: Decimal,
    suma_desc_gen: Decimal,
    otros_sin_importe: int,
    cierra: bool,
    tolerancia: Decimal,
    en_texto: Optional[frozenset[Decimal]],
) -> list[dict[str, Any]]:
    """
    Arma la lista final de consumos del borrador:
    - Completa monto_sugerido si falta un solo importe y no tenía sugerido.
    - Marca revisar ('no_se_lee', 'no_cierra', 'no_figura' o None).
    - Agrupa el excedente de CONSUMOS_MAXIMOS en 'Otros consumos'.
    """
    sin_importe_idxs = [i for i, c in enumerate(consumos) if c.importe is None]
    faltante_unico: Optional[Decimal] = None
    if (
        len(sin_importe_idxs) == 1
        and otros_sin_importe == 0
        and total_gasto is not None
        and consumos[sin_importe_idxs[0]].monto_sugerido is None
    ):
        conocidos = sum((c.importe or CERO for c in consumos), CERO)
        resto = redondear_centavos(total_gasto - conocidos - suma_extras + suma_desc_gen)
        if resto > CERO:
            faltante_unico = resto

    salida: list[dict[str, Any]] = []
    for i, c in enumerate(consumos):
        sugerido = c.monto_sugerido
        if i in sin_importe_idxs and sugerido is None and faltante_unico is not None:
            sugerido = faltante_unico

        revisar: Optional[str] = None
        if c.importe is None:
            revisar = "no_se_lee"
        elif not cierra:
            ref = c.importe_original if c.importe_original is not None else c.importe
            if c.cantidad is not None and c.precio_unitario is not None:
                esperado = redondear_centavos(c.cantidad * c.precio_unitario)
                if abs(esperado - ref) > tolerancia:
                    revisar = "no_cierra"
            if revisar is None and en_texto is not None and ref not in en_texto:
                revisar = "no_figura"

        salida.append(
            {
                "descripcion": c.descripcion or "Consumo",
                "monto": c.importe,
                "monto_sugerido": sugerido,
                "unidades": unidades_de_cantidad(c.cantidad),
                "precio_unitario": c.precio_unitario,
                "revisar": revisar,
            }
        )

    if len(salida) > CONSUMOS_MAXIMOS:
        primeros = salida[: CONSUMOS_MAXIMOS - 1]
        resto = salida[CONSUMOS_MAXIMOS - 1 :]
        hay_sin_monto = any(c["monto"] is None for c in resto)
        conocidos_resto = [c["monto"] for c in resto if c["monto"] is not None]
        monto_resto = (
            redondear_centavos(sum(conocidos_resto, CERO)) if conocidos_resto else None
        )
        salida = primeros + [
            {
                "descripcion": "Otros consumos",
                "monto": monto_resto,
                "monto_sugerido": None,
                "unidades": None,
                "precio_unitario": None,
                "revisar": "no_se_lee" if hay_sin_monto else None,
            }
        ]
    return salida
