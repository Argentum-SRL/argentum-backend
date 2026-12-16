"""Planificador puro de contenedores y cuentas para la migración y la puerta única.

No importa modelos de SQLAlchemy ni servicios: trabaja solo con diccionarios y
el catálogo de entidades (app.core.entidades).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from app.core.entidades import ENTIDADES, entidad_de_billetera


def _valor_str(valor: Any) -> str:
    """Normaliza un valor (string o enum) a texto plano."""
    if hasattr(valor, "value"):
        return str(valor.value)
    return str(valor)


def _clave_fecha(fecha: Any) -> datetime:
    """Devuelve un datetime en UTC para ordenar fechas de forma determinística."""
    if isinstance(fecha, datetime):
        if fecha.tzinfo is None:
            return fecha.replace(tzinfo=timezone.utc)
        return fecha.astimezone(timezone.utc)
    return datetime.max.replace(tzinfo=timezone.utc)


def _orden_moneda(moneda: Any) -> tuple[int, str]:
    """Pesos antes que dólares; cualquier otra moneda después, por código."""
    cod = _valor_str(moneda).upper()
    if cod == "ARS":
        return (0, cod)
    if cod == "USD":
        return (1, cod)
    return (2, cod)


def _entidad_cuenta(cuenta: dict[str, Any]) -> str | None:
    """Resuelve la entidad efectiva de una cuenta usando entidad_de_billetera."""
    proxy = SimpleNamespace(
        entidad_id=cuenta.get("entidad_id"),
        nombre=cuenta.get("nombre"),
    )
    return entidad_de_billetera(proxy)


def elegir_principales(cuentas: list[dict[str, Any]]) -> dict[Any, bool]:
    """Elige qué cuenta es principal_de_moneda para cada moneda del contenedor.

    Por cada moneda:
    - Las candidatas son las cuentas activas de tipo "dia_a_dia".
    - Sin candidatas: ninguna es principal.
    - Si exactamente una candidata ya es principal_de_moneda, queda esa.
    - Si no (ninguna o varias): gana la que tiene es_principal (si hay varias,
      la de fecha_creacion más vieja); si ninguna tiene es_principal, la de
      fecha_creacion más vieja (empate: id como texto).
    """
    resultado: dict[Any, bool] = {c["id"]: False for c in cuentas}
    por_moneda: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in cuentas:
        por_moneda[_valor_str(c["moneda"]).upper()].append(c)

    for grupo in por_moneda.values():
        candidatas = [
            c
            for c in grupo
            if _valor_str(c["estado"]) == "activa"
            and _valor_str(c["tipo_cuenta"]) == "dia_a_dia"
        ]
        if not candidatas:
            continue

        ya_principales = [c for c in candidatas if bool(c.get("principal_de_moneda"))]
        if len(ya_principales) == 1:
            ganadora = ya_principales[0]
        else:
            con_es_principal = [c for c in candidatas if bool(c.get("es_principal"))]
            pool = con_es_principal if con_es_principal else candidatas
            ganadora = min(
                pool,
                key=lambda c: (_clave_fecha(c.get("fecha_creacion")), str(c["id"])),
            )
        resultado[ganadora["id"]] = True

    return resultado


def _armar_contenedor(
    usuario_id: Any,
    nombre: str,
    entidad_id: str | None,
    es_efectivo: bool,
    origen: str,
    aviso_union_pendiente: bool,
    grupo: list[dict[str, Any]],
) -> dict[str, Any]:
    """Construye la estructura de un contenedor y sus cuentas ordenadas."""
    cuentas_ordenadas = sorted(
        grupo,
        key=lambda c: (
            _orden_moneda(c["moneda"]),
            _clave_fecha(c.get("fecha_creacion")),
            str(c["id"]),
        ),
    )

    preparadas: list[dict[str, Any]] = []
    for c in cuentas_ordenadas:
        tipo = "inversion" if bool(c.get("es_inversion")) else "dia_a_dia"
        preparadas.append(
            {
                "id": c["id"],
                "moneda": c["moneda"],
                "estado": c["estado"],
                "tipo_cuenta": tipo,
                "es_principal": bool(c.get("es_principal")),
                "principal_de_moneda": False,
                "fecha_creacion": c.get("fecha_creacion"),
            }
        )

    principales = elegir_principales(preparadas)
    mas_vieja = min(
        grupo,
        key=lambda c: (_clave_fecha(c.get("fecha_creacion")), str(c["id"])),
    )
    min_id_str = min(str(c["id"]) for c in grupo)

    cuentas_salida = [
        {
            "id": p["id"],
            "orden_en_contenedor": idx,
            "tipo_cuenta": p["tipo_cuenta"],
            "principal_de_moneda": principales[p["id"]],
        }
        for idx, p in enumerate(preparadas)
    ]

    return {
        "usuario_id": usuario_id,
        "nombre": nombre,
        "entidad_id": entidad_id,
        "es_efectivo": es_efectivo,
        "orden": 0,
        "origen": origen,
        "aviso_union_pendiente": aviso_union_pendiente,
        "fecha_creacion": mas_vieja.get("fecha_creacion"),
        "cuentas": cuentas_salida,
        "_clave_orden": (_clave_fecha(mas_vieja.get("fecha_creacion")), min_id_str),
    }


def planificar_contenedores(cuentas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Agrupa las cuentas por persona en contenedores según las reglas D-4 y D-6."""
    por_usuario: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for c in cuentas:
        por_usuario[c["usuario_id"]].append(c)

    salida: list[dict[str, Any]] = []

    for usuario_id in sorted(por_usuario.keys(), key=lambda u: str(u)):
        lista = por_usuario[usuario_id]
        efectivo: list[dict[str, Any]] = []
        por_entidad: dict[str, list[dict[str, Any]]] = defaultdict(list)
        sin_entidad: list[dict[str, Any]] = []

        for c in lista:
            if bool(c.get("es_efectivo")):
                efectivo.append(c)
                continue
            ent = _entidad_cuenta(c)
            if ent is not None:
                por_entidad[ent].append(c)
            else:
                sin_entidad.append(c)

        contenedores_usr: list[dict[str, Any]] = []

        # a) Todas las de efectivo van a un único contenedor "Efectivo"
        if efectivo:
            origen_ef = "union_automatica" if len(efectivo) >= 2 else "migracion"
            contenedores_usr.append(
                _armar_contenedor(
                    usuario_id=usuario_id,
                    nombre="Efectivo",
                    entidad_id=None,
                    es_efectivo=True,
                    origen=origen_ef,
                    aviso_union_pendiente=False,
                    grupo=efectivo,
                )
            )

        # b) No efectivo con entidad: agrupar por entidad efectiva
        for ent_id, grupo in por_entidad.items():
            if len(grupo) >= 2:
                nombre_cont = str(ENTIDADES[ent_id]["nombre"])
                origen_cont = "union_automatica"
                aviso_cont = True
            else:
                nombre_cont = str(grupo[0]["nombre"])
                origen_cont = "migracion"
                aviso_cont = False
            contenedores_usr.append(
                _armar_contenedor(
                    usuario_id=usuario_id,
                    nombre=nombre_cont,
                    entidad_id=ent_id,
                    es_efectivo=False,
                    origen=origen_cont,
                    aviso_union_pendiente=aviso_cont,
                    grupo=grupo,
                )
            )

        # c) Sin entidad: un contenedor individual por cuenta
        for c in sin_entidad:
            contenedores_usr.append(
                _armar_contenedor(
                    usuario_id=usuario_id,
                    nombre=str(c["nombre"]),
                    entidad_id=None,
                    es_efectivo=False,
                    origen="migracion",
                    aviso_union_pendiente=False,
                    grupo=[c],
                )
            )

        # d) Ordenar contenedores por fecha más vieja (empate: id más chico)
        contenedores_usr.sort(key=lambda cont: cont["_clave_orden"])
        for idx, cont in enumerate(contenedores_usr):
            cont.pop("_clave_orden", None)
            cont["orden"] = idx
            salida.append(cont)

    return salida
