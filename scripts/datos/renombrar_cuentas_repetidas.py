# -*- coding: utf-8 -*-
"""
scripts/datos/renombrar_cuentas_repetidas.py

Paso V8 (decisión 2A de Sebastián, 15/12/2026): los nombres de las cuentas son únicos dentro
de cada billetera desde VD (09/12/2026), pero hay cuentas anteriores con el mismo nombre en
la misma billetera. Este script les cambia el nombre a las repetidas, sin tocar ningún saldo:
- se queda con su nombre la primera (activa antes que archivada, la principal antes, la más
  vieja antes);
- a las otras, si son de otra moneda que la primera, se les suma la moneda
  ("Galicia" en dólares pasa a "Galicia dólares");
- si son de la misma moneda (o ese nombre ya está tomado), se les suma un número
  ("Galicia 2", "Galicia 3", ...).
La comparación es la misma que usa la app (contenedores_service.cuenta_con_nombre: sin
mayúsculas ni tildes).

Modos:
  (sin argumentos) simula: solo lectura, imprime cantidades (ningún nombre ni id).
  --aplicar: guarda un respaldo JSON (id, nombre de antes y de después) y cambia los nombres
             en una sola transacción.
  --revertir <archivo.json>: vuelve a poner el nombre de antes en las cuentas del respaldo.
Correr en la PC solo con scripts/local/con_base_local.py; en producción solo con
scripts/local/con_produccion.py (lo corre Sebastián).
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

_BACKEND_ROOT = str(Path(__file__).resolve().parent.parent.parent)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.models.billetera import Billetera  # noqa: E402
from app.utils.texto import normalizar_texto  # noqa: E402

RESPALDO_DIR = Path(r"D:\Argentum\auditorias\backups\renombrar_cuentas_repetidas")
LARGO_MAXIMO = 100  # Billetera.nombre es String(100)
PALABRA_MONEDA = {"ARS": "pesos", "USD": "dólares"}
# Si el nombre ya habla de una moneda, sumarle otra confunde: va con número.
PALABRAS_DE_MONEDA = {"pesos", "peso", "ars", "dolares", "dolar", "usd", "u$s", "us$"}


def _val(x: Any) -> str:
    """Valor de texto de un enum o cadena."""
    return x.value if hasattr(x, "value") else str(x)


def _fecha(c: Any) -> datetime:
    """Fecha de creación comparable (las que no tienen van al final)."""
    f = getattr(c, "fecha_creacion", None)
    if f is None:
        return datetime.max.replace(tzinfo=timezone.utc)
    return f if f.tzinfo is not None else f.replace(tzinfo=timezone.utc)


def _orden(c: Any) -> tuple:
    """La que conserva el nombre va primero: activa, principal, más vieja, id."""
    return (
        _val(c.estado) != "activa",
        not bool(getattr(c, "es_principal", False)),
        _fecha(c),
        str(c.id),
    )


def _habla_de_moneda(nombre: str) -> bool:
    """True si alguna palabra del nombre ya es una moneda."""
    return any(p in PALABRAS_DE_MONEDA for p in normalizar_texto(nombre).split())


def _con_numero(base: str, usados: set[str]) -> str:
    """'base 2', 'base 3', ... el primero libre (recorta la base si no entra en 100)."""
    n = 2
    while True:
        sufijo = f" {n}"
        nombre = base[: LARGO_MAXIMO - len(sufijo)].rstrip() + sufijo
        if normalizar_texto(nombre) not in usados:
            return nombre
        n += 1


def propuestas(cuentas: Iterable[Any]) -> list[tuple[Any, str, str]]:
    """
    Cambios de nombre para dejar los nombres únicos dentro de cada billetera.
    Devuelve (cuenta, nombre_nuevo, motivo) con motivo "moneda" o "numero". No escribe nada.
    """
    por_contenedor: dict[Any, list[Any]] = defaultdict(list)
    for c in cuentas:
        if c.contenedor_id is not None:
            por_contenedor[c.contenedor_id].append(c)

    cambios: list[tuple[Any, str, str]] = []
    for contenedor_id in sorted(por_contenedor, key=str):
        lista = por_contenedor[contenedor_id]
        usados = {normalizar_texto(c.nombre) for c in lista}
        grupos: dict[str, list[Any]] = defaultdict(list)
        for c in lista:
            grupos[normalizar_texto(c.nombre)].append(c)
        for clave in sorted(grupos):
            grupo = sorted(grupos[clave], key=_orden)
            if len(grupo) < 2:
                continue
            primera = grupo[0]
            for c in grupo[1:]:
                base = (c.nombre or "").strip()
                moneda = _val(c.moneda)
                nuevo = None
                motivo = "numero"
                if moneda != _val(primera.moneda) and not _habla_de_moneda(base):
                    candidato = f"{base} {PALABRA_MONEDA.get(moneda, moneda)}"
                    if len(candidato) <= LARGO_MAXIMO and normalizar_texto(candidato) not in usados:
                        nuevo = candidato
                        motivo = "moneda"
                if nuevo is None:
                    nuevo = _con_numero(base, usados)
                usados.add(normalizar_texto(nuevo))
                cambios.append((c, nuevo, motivo))
    return cambios


def contar_repetidos(cuentas: Iterable[Any]) -> int:
    """Cuántos nombres están repetidos dentro de una billetera (igual que contar_datos_vd)."""
    vistos: dict[tuple, int] = defaultdict(int)
    for c in cuentas:
        if c.contenedor_id is not None:
            vistos[(c.contenedor_id, normalizar_texto(c.nombre))] += 1
    return sum(1 for n in vistos.values() if n > 1)


def _todas(db: Session) -> list[Billetera]:
    return list(db.execute(select(Billetera)).scalars().all())


def simular(db: Session) -> dict[str, int]:
    """Solo lectura: cuántos repetidos hay y qué cambiaría (solo cantidades)."""
    cuentas = _todas(db)
    cambios = propuestas(cuentas)
    res = {
        "cuentas": len(cuentas),
        "repetidos": contar_repetidos(cuentas),
        "cambios": len(cambios),
        "con_moneda": sum(1 for _, _, m in cambios if m == "moneda"),
        "con_numero": sum(1 for _, _, m in cambios if m == "numero"),
    }
    return res


def aplicar(db: Session, respaldo_dir: Path, commit: bool = True) -> tuple[dict[str, int], Path | None]:
    """Cambia los nombres en una sola transacción; antes guarda el respaldo JSON."""
    cuentas = _todas(db)
    cambios = propuestas(cuentas)
    archivo = None
    if cambios:
        respaldo_dir.mkdir(parents=True, exist_ok=True)
        marca = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        archivo = respaldo_dir / f"renombrar_cuentas_repetidas_{marca}.json"
        filas = [{"id": str(c.id), "antes": c.nombre, "despues": n} for c, n, _ in cambios]
        archivo.write_text(json.dumps(filas, ensure_ascii=False, indent=1), encoding="utf-8")
        for c, nuevo, _ in cambios:
            c.nombre = nuevo
        if commit:
            db.commit()
        else:
            db.flush()
    despues = _todas(db)
    res = {
        "cambios": len(cambios),
        "con_moneda": sum(1 for _, _, m in cambios if m == "moneda"),
        "con_numero": sum(1 for _, _, m in cambios if m == "numero"),
        "repetidos_despues": contar_repetidos(despues),
    }
    return res, archivo


def revertir(db: Session, archivo: Path, commit: bool = True) -> int:
    """Vuelve al nombre de antes las cuentas del respaldo que todavía tienen el nombre nuevo."""
    filas = json.loads(Path(archivo).read_text(encoding="utf-8"))
    vueltas = 0
    for f in filas:
        c = db.execute(select(Billetera).where(Billetera.id == f["id"])).scalar_one_or_none()
        if c is not None and c.nombre == f["despues"]:
            c.nombre = f["antes"]
            vueltas += 1
    if commit:
        db.commit()
    else:
        db.flush()
    return vueltas


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Renombra cuentas repetidas dentro de una billetera (V8).")
    grupo = parser.add_mutually_exclusive_group()
    grupo.add_argument("--aplicar", action="store_true")
    grupo.add_argument("--revertir", metavar="ARCHIVO")
    args = parser.parse_args()

    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        if args.revertir:
            print(f"Cuentas vueltas a su nombre: {revertir(db, Path(args.revertir))}")
            return 0
        if args.aplicar:
            res, archivo = aplicar(db, RESPALDO_DIR)
            print(f"Cambios: {res['cambios']} (con moneda: {res['con_moneda']}, con número: {res['con_numero']})")
            print(f"Repetidos después: {res['repetidos_despues']}")
            print(f"Respaldo: {archivo if archivo else 'no hizo falta'}")
            print("RESULTADO: OK" if res["repetidos_despues"] == 0 else "RESULTADO: QUEDAN REPETIDOS")
            return 0 if res["repetidos_despues"] == 0 else 1
        res = simular(db)
        db.rollback()
        print(f"Cuentas: {res['cuentas']} | nombres repetidos dentro de una billetera: {res['repetidos']}")
        print(f"Cambiaría: {res['cambios']} (con moneda: {res['con_moneda']}, con número: {res['con_numero']})")
        print("SIMULACIÓN: no se cambió nada")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
