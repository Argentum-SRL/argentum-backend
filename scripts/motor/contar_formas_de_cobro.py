"""
scripts/motor/contar_formas_de_cobro.py — Conteo anónimo de formas de cobro en la base local.

Solo lectura y solo contra la copia local (localhost/127.0.0.1:5433/argentum_local*).
Imprime únicamente totales agregados; nunca emails, nombres, ids ni montos. Todo grupo de
menos de 3 usuarios se agrupa en "otros".

Uso:
    venv\\Scripts\\python.exe scripts\\local\\con_base_local.py python scripts\\motor\\contar_formas_de_cobro.py
"""
from __future__ import annotations

from collections import Counter
from datetime import date
from decimal import Decimal
import os
from pathlib import Path
import sys
from urllib.parse import urlparse

MINIMO_GRUPO = 3
MINIMO_MESES_INGRESO = 4


def _es_base_local_permitida(url: str) -> bool:
    """Verifica que DATABASE_URL apunte a localhost/127.0.0.1, puerto 5433 y argentum_local*."""
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    puerto = parsed.port
    base = (parsed.path or "").lstrip("/")
    base_ok = base == "argentum_local" or base.startswith("argentum_local_")
    return host in ("localhost", "127.0.0.1") and puerto == 5433 and base_ok


def _agrupar_chicos(conteo: Counter[str], minimo: int = MINIMO_GRUPO) -> list[tuple[str, int]]:
    """Junta en 'otros' cualquier categoría con menos de `minimo` usuarios."""
    grandes: list[tuple[str, int]] = []
    total_otros = 0
    for etiqueta, cantidad in conteo.items():
        if etiqueta == "otros" or cantidad < minimo:
            total_otros += cantidad
        else:
            grandes.append((etiqueta, cantidad))
    grandes.sort(key=lambda item: (-item[1], item[0]))
    if total_otros > 0:
        grandes.append(("otros", total_otros))
    return grandes


def _iterar_meses(inicio: tuple[int, int], fin: tuple[int, int]) -> list[tuple[int, int]]:
    """Lista todos los pares (año, mes) desde `inicio` hasta `fin`, inclusive."""
    resultado: list[tuple[int, int]] = []
    anio, mes = inicio
    while (anio, mes) <= fin:
        resultado.append((anio, mes))
        if mes == 12:
            anio += 1
            mes = 1
        else:
            mes += 1
    return resultado


def _mes_anterior(fecha: date) -> tuple[int, int]:
    """Devuelve el último mes calendario cerrado respecto a `fecha`."""
    if fecha.month == 1:
        return fecha.year - 1, 12
    return fecha.year, fecha.month - 1


def main() -> int:
    """Ejecuta el conteo de solo lectura sobre la base local."""
    url_base = os.environ.get("DATABASE_URL", "")
    if not _es_base_local_permitida(url_base):
        print("FRENO: falta con_base_local.py")
        return 2

    raiz_repo = Path(__file__).resolve().parents[2]
    if str(raiz_repo) not in sys.path:
        sys.path.insert(0, str(raiz_repo))

    from sqlalchemy import text

    from app.core.database import SessionLocal
    from app.models.transaccion import Transaccion
    from app.models.usuario import Usuario
    from app.services.definiciones_service import condicion_ingreso
    from app.utils.fecha import hoy_argentina

    hoy = hoy_argentina()
    ultimo_mes_cerrado = _mes_anterior(hoy)

    db = SessionLocal()
    try:
        db.execute(text("SET TRANSACTION READ ONLY"))

        usuarios = db.query(Usuario.id, Usuario.ciclo_tipo, Usuario.ciclo_valor).all()
        conteo_ciclos: Counter[str] = Counter()

        usuarios_con_4_meses = 0
        total_meses_con_0 = 0
        total_meses_con_1 = 0
        total_meses_con_2_o_mas = 0
        conteo_patrones: Counter[str] = Counter()

        for usuario_id, ciclo_tipo, ciclo_valor in usuarios:
            if ciclo_tipo is None or not ciclo_valor:
                clave_ciclo = "sin_configurar"
            else:
                tipo_txt = ciclo_tipo.value if hasattr(ciclo_tipo, "value") else str(ciclo_tipo)
                clave_ciclo = f"{tipo_txt}:{ciclo_valor}"
            conteo_ciclos[clave_ciclo] += 1

            cond = condicion_ingreso(usuario_id=usuario_id, hoy=hoy)
            filas = (
                db.query(
                    Transaccion.fecha,
                    Transaccion.monto,
                    Transaccion.categoria_id,
                    Transaccion.subcategoria_id,
                )
                .filter(cond)
                .all()
            )

            ingresos_cerrados: list[tuple[tuple[int, int], Decimal, tuple[str | None, str | None]]] = []
            meses_con_ingreso: set[tuple[int, int]] = set()
            for fecha_tx, monto_tx, cat_id, subcat_id in filas:
                clave_mes = (fecha_tx.year, fecha_tx.month)
                if clave_mes > ultimo_mes_cerrado:
                    continue
                monto_dec = (
                    monto_tx if isinstance(monto_tx, Decimal) else Decimal(str(monto_tx or 0))
                )
                clave_fuente = (
                    str(cat_id) if cat_id is not None else None,
                    str(subcat_id) if subcat_id is not None else None,
                )
                ingresos_cerrados.append((clave_mes, monto_dec, clave_fuente))
                meses_con_ingreso.add(clave_mes)

            if len(meses_con_ingreso) < MINIMO_MESES_INGRESO:
                continue

            usuarios_con_4_meses += 1

            totales_por_fuente: dict[tuple[str | None, str | None], Decimal] = {}
            for _, monto_dec, clave_fuente in ingresos_cerrados:
                totales_por_fuente[clave_fuente] = (
                    totales_por_fuente.get(clave_fuente, Decimal("0")) + monto_dec
                )
            fuente_mayor = max(totales_por_fuente, key=lambda fuente: totales_por_fuente[fuente])

            cobros_por_mes: Counter[tuple[int, int]] = Counter()
            for clave_mes, _, clave_fuente in ingresos_cerrados:
                if clave_fuente == fuente_mayor:
                    cobros_por_mes[clave_mes] += 1

            primer_mes_fuente = min(cobros_por_mes)
            meses_evaluados = _iterar_meses(primer_mes_fuente, ultimo_mes_cerrado)

            meses_0 = 0
            meses_1 = 0
            meses_2_mas = 0
            for clave_mes in meses_evaluados:
                cantidad_cobros = cobros_por_mes.get(clave_mes, 0)
                if cantidad_cobros == 0:
                    meses_0 += 1
                elif cantidad_cobros == 1:
                    meses_1 += 1
                else:
                    meses_2_mas += 1

            total_meses_con_0 += meses_0
            total_meses_con_1 += meses_1
            total_meses_con_2_o_mas += meses_2_mas

            if meses_0 == 0 and meses_2_mas == 0:
                conteo_patrones["siempre_1_cobro"] += 1
            elif meses_0 > 0 and meses_2_mas == 0:
                conteo_patrones["con_meses_en_0"] += 1
            elif meses_0 == 0 and meses_2_mas > 0:
                conteo_patrones["con_meses_de_2_o_mas"] += 1
            else:
                conteo_patrones["con_0_y_2_o_mas"] += 1

        print(f"Total de usuarios: {len(usuarios)}")
        print("Usuarios por ciclo_tipo y ciclo_valor (grupos < 3 en 'otros'):")
        for etiqueta, cantidad in _agrupar_chicos(conteo_ciclos):
            print(f"  {etiqueta}: {cantidad}")

        print()
        print(f"Usuarios con {MINIMO_MESES_INGRESO} o más meses cerrados de ingresos: {usuarios_con_4_meses}")
        if usuarios_con_4_meses >= MINIMO_GRUPO:
            total_meses = total_meses_con_0 + total_meses_con_1 + total_meses_con_2_o_mas
            print(f"Meses cerrados analizados (fuente mayor): {total_meses}")
            print(f"  con 0 cobros: {total_meses_con_0}")
            print(f"  con 1 cobro: {total_meses_con_1}")
            print(f"  con 2 o más cobros: {total_meses_con_2_o_mas}")
            print("Patrones de usuarios (grupos < 3 en 'otros'):")
            for etiqueta, cantidad in _agrupar_chicos(conteo_patrones):
                print(f"  {etiqueta}: {cantidad}")
        else:
            print("Menos de 3 usuarios con 4 o más meses de ingresos: no se detalla.")

        return 0
    finally:
        db.rollback()
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
