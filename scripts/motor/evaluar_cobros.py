"""
scripts/motor/evaluar_cobros.py — Evalúa las 50 personas sintéticas con el motor real.

Corre contra SQLite en memoria (sin tocar ninguna base real) y compara los días mal y
los que prometen de más contra la línea base 16db7a2. No forma parte de pytest porque
tarda algo más de un minuto.

Uso desde la raíz del repo:
    python scripts/motor/evaluar_cobros.py [--procesos N] [--salida archivo.json] [--persona 05]
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import sqlite3
from statistics import median
import sys
from typing import Any
import uuid

RAIZ_REPO = Path(__file__).resolve().parents[2]
if str(RAIZ_REPO) not in sys.path:
    sys.path.insert(0, str(RAIZ_REPO))

os.environ.setdefault("DATABASE_URL", "postgresql://localhost:5433/argentum_local")
os.environ.setdefault("SECRET_KEY", "evaluar-cobros-local")
os.environ.setdefault("ENABLE_SCHEDULER", "false")
os.environ["INICIALIZAR_BASE_AL_ARRANCAR"] = "false"

INICIO_CARGA = date(2025, 11, 1)
INICIO_EVALUACION = date(2026, 8, 15)
FIN_EVALUACION = date(2026, 12, 31)
INICIO_CICLOS_MEDIANA = date(2026, 2, 15)
FECHA_ALTA = date(2026, 10, 1)
DOLAR_PRUEBA = Decimal("1000.00")
GASTO_SUPER = Decimal("60000")

# Línea base 16db7a2 (columna "hoy mal"): codigo -> (dias_mal, de_mas).
# Totales esperados: tanda 1 = 420, tanda 2 = 380, tanda 3 = 211 (total 1.011; 160 de más).
ESPERADO_16DB7A2: dict[str, tuple[int, int]] = {
    "01": (0, 0),
    "02": (0, 0),
    "03": (0, 0),
    "04": (0, 0),
    "05": (35, 0),
    "06": (0, 0),
    "07": (0, 0),
    "08": (39, 0),
    "09": (19, 12),
    "10": (122, 0),
    "11": (54, 0),
    "12": (0, 0),
    "13": (0, 0),
    "14": (21, 0),
    "15": (0, 0),
    "16": (0, 0),
    "17": (0, 0),
    "18": (0, 0),
    "19": (50, 1),
    "20": (25, 8),
    "21": (55, 6),
    "22": (0, 0),
    "31": (8, 8),
    "32": (0, 0),
    "33": (23, 0),
    "34": (15, 0),
    "35": (78, 3),
    "36": (0, 0),
    "37": (45, 0),
    "38": (87, 28),
    "39": (1, 0),
    "40": (24, 0),
    "41": (0, 0),
    "42": (99, 0),
    "50": (2, 0),
    "51": (0, 0),
    "52": (0, 0),
    "53": (0, 0),
    "54": (0, 0),
    "55": (0, 0),
    "56": (0, 0),
    "60": (0, 0),
    "61": (0, 0),
    "62": (8, 8),
    "63": (0, 0),
    "64": (32, 32),
    "65": (14, 14),
    "66": (8, 8),
    "67": (27, 0),
    "68": (120, 32),
}

_WORKER_CONFIGURADO = False


def _configurar_worker() -> None:
    """Prepara compatibilidad SQLite, feriados en caché y cotización fija una vez por proceso."""
    global _WORKER_CONFIGURADO
    if _WORKER_CONFIGURADO:
        return

    from sqlalchemy.dialects.postgresql import JSONB
    from sqlalchemy.ext.compiler import compiles
    import sqlalchemy.types as sa_types

    from app.services import dashboard_service, dias_habiles_service
    from tests.personas_cobro import FERIADOS

    tiene_jsonb_sqlite = hasattr(JSONB, "_compiler_dispatcher") and "sqlite" in getattr(
        JSONB._compiler_dispatcher, "specs", {}
    )
    if not tiene_jsonb_sqlite:
        compiles(JSONB, "sqlite")(lambda tipo, compilador, **kwargs: "TEXT")

    bind_original = sa_types.Uuid.bind_processor

    def _bind_seguro(self: Any, dialect: Any) -> Any:
        procesador = bind_original(self, dialect)
        if procesador is None:
            return None

        def _procesar(valor: Any) -> Any:
            if isinstance(valor, str):
                try:
                    valor = uuid.UUID(valor)
                except ValueError:
                    # Se ignora: si el texto no es un UUID se entrega sin transformar.
                    pass
            return procesador(valor)

        return _procesar

    sa_types.Uuid.bind_processor = _bind_seguro
    sqlite3.register_adapter(uuid.UUID, lambda valor: valor.hex)

    dias_habiles_service._obtener_feriados_db_sync = lambda anio: []
    dias_habiles_service._feriados_cache.update(
        {
            anio: [fecha for fecha in FERIADOS if fecha.year == anio]
            for anio in range(2025, 2028)
        }
    )
    dashboard_service.get_cotizacion_usuario = lambda _usuario: {
        "tipo": "oficial",
        "compra": float(DOLAR_PRUEBA),
        "venta": float(DOLAR_PRUEBA),
    }

    _WORKER_CONFIGURADO = True


def _fijar_hoy_directo(fecha: date) -> None:
    """Fija hoy_argentina y ahora_argentina en los módulos app.* ya importados sin pytest."""
    from app.utils import fecha as fecha_mod
    from app.utils.fecha import TZ_ARGENTINA

    instante_fijo = datetime.combine(fecha, time(12, 0), tzinfo=TZ_ARGENTINA)

    def _hoy_fijo() -> date:
        return fecha

    def _ahora_fijo() -> datetime:
        return instante_fijo

    fecha_mod.hoy_argentina = _hoy_fijo
    fecha_mod.ahora_argentina = _ahora_fijo

    for nombre_modulo, modulo in list(sys.modules.items()):
        if not nombre_modulo.startswith("app.") or modulo is None:
            continue
        if hasattr(modulo, "hoy_argentina"):
            setattr(modulo, "hoy_argentina", _hoy_fijo)
        if hasattr(modulo, "ahora_argentina"):
            setattr(modulo, "ahora_argentina", _ahora_fijo)

    modulo_tx = sys.modules.get("app.services.transaccion_service")
    if modulo_tx is not None and hasattr(modulo_tx, "_hoy_argentina"):
        setattr(modulo_tx, "_hoy_argentina", _hoy_fijo)


def _crear_sesion_sqlite() -> tuple[Any, Any]:
    """Crea una base SQLite en memoria con tablas, catálogo de categorías y cotizaciones."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    import app.models
    from app.core.database import Base
    from app.models.cotizacion_dolar import CotizacionDolar
    from scripts.seed_categorias import seed_categorias

    _ = app.models
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    sesion = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    with redirect_stdout(io.StringIO()):
        seed_categorias(sesion)

    for tipo_dolar in ("oficial", "blue", "mep", "tarjeta"):
        for desplazamiento in range(180):
            fecha_cot = FIN_EVALUACION - timedelta(days=desplazamiento)
            sesion.add(
                CotizacionDolar(
                    fecha=fecha_cot,
                    tipo=tipo_dolar,
                    compra=DOLAR_PRUEBA,
                    venta=DOLAR_PRUEBA,
                    promedio=DOLAR_PRUEBA,
                )
            )
    sesion.commit()
    return engine, sesion


def _evaluar_persona_worker(
    tarea: tuple[int, str, str, str, list[tuple[Any, ...]], list[tuple[date, Decimal, str]]],
) -> dict[str, Any]:
    """Evalúa una persona día por día en su propia base SQLite en memoria."""
    tanda, nombre, tipo_ciclo, valor_ciclo, cobros_anotados, cobros_reales = tarea
    _configurar_worker()

    from app.models.billetera import Billetera, EstadoBilletera, TipoCuenta
    from app.models.categoria import Categoria
    from app.models.subcategoria import Subcategoria
    from app.models.transaccion import (
        EstadoVerificacionTransaccion,
        MetodoPago,
        OrigenTransaccion,
        TipoTransaccion,
        Transaccion,
    )
    from app.models.usuario import (
        AuthProvider,
        CicloTipo,
        EstadoUsuario,
        Moneda,
        RolUsuario,
        Usuario,
    )
    from app.services import fin_de_mes_service
    from app.services.dashboard_service import get_ciclo_fechas
    from app.services.ingreso_habitual_service import obtener_ingreso_habitual
    from app.utils.fecha import TZ_ARGENTINA

    creacion = datetime(2026, 10, 1, 12, 0, tzinfo=TZ_ARGENTINA)
    engine, db = _crear_sesion_sqlite()
    try:
        codigo = nombre[:2]
        usuario = Usuario(
            id=uuid.uuid4(),
            email=f"eval_{codigo}_{uuid.uuid4().hex[:6]}@test.com",
            nombre=f"Persona {codigo}",
            auth_provider=AuthProvider.EMAIL,
            rol=RolUsuario.USUARIO,
            estado=EstadoUsuario.ACTIVO,
            moneda_principal=Moneda.ARS,
            moneda_secundaria_activa=True,
            ciclo_tipo=CicloTipo(tipo_ciclo),
            ciclo_valor=valor_ciclo,
            fecha_registro=creacion,
        )
        if tipo_ciclo == "dia_fijo" and valor_ciclo == "5" and "adelanta" in nombre:
            usuario.ciclo_ajuste_direccion = None
        db.add(usuario)
        db.flush()

        billetera = Billetera(
            id=uuid.uuid4(),
            usuario_id=usuario.id,
            nombre="Banco",
            moneda=Moneda.ARS,
            saldo_inicial=Decimal("0"),
            saldo_actual=Decimal("0"),
            fecha_saldo=FECHA_ALTA,
            tiene_punto_partida=False,
            estado=EstadoBilletera.ACTIVA,
            entidad_id="galicia",
            tipo_cuenta=TipoCuenta.DIA_A_DIA,
            proposito_apartado=None,
            es_inversion=False,
            es_efectivo=False,
            es_principal=True,
            fecha_creacion=creacion,
        )
        db.add(billetera)
        db.commit()

        cache_subcategorias: dict[tuple[TipoTransaccion, str], tuple[Any, Any]] = {}

        def _agregar_tx(
            tipo: TipoTransaccion,
            monto: Decimal,
            fecha_tx: date,
            nombre_sub: str,
        ) -> None:
            clave_sub = (tipo, nombre_sub)
            if clave_sub not in cache_subcategorias:
                subcat = (
                    db.query(Subcategoria)
                    .join(Categoria, Categoria.id == Subcategoria.categoria_id)
                    .filter(
                        Subcategoria.nombre == nombre_sub,
                        Categoria.tipo == tipo.value.lower(),
                    )
                    .first()
                    or db.query(Subcategoria).filter(Subcategoria.nombre == nombre_sub).first()
                )
                cache_subcategorias[clave_sub] = (subcat.categoria_id, subcat.id)
            cat_id, sub_id = cache_subcategorias[clave_sub]
            db.add(
                Transaccion(
                    id=uuid.uuid4(),
                    usuario_id=usuario.id,
                    tipo=tipo,
                    monto=monto,
                    moneda=Moneda.ARS,
                    fecha=fecha_tx,
                    descripcion=nombre_sub,
                    categoria_id=cat_id,
                    subcategoria_id=sub_id,
                    metodo_pago=MetodoPago.TRANSFERENCIA,
                    billetera_id=billetera.id,
                    origen=OrigenTransaccion.MANUAL,
                    estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
                )
            )

        # Mediana de los últimos 6 ciclos para fijar la tolerancia del 10%.
        totales_ciclos: list[Decimal] = []
        cursor_ciclo = INICIO_CICLOS_MEDIANA
        while cursor_ciclo <= FIN_EVALUACION:
            inicio_c, fin_c = get_ciclo_fechas(usuario, cursor_ciclo)
            total_c = sum(
                (monto for fecha_c, monto, _ in cobros_reales if inicio_c <= fecha_c <= fin_c),
                Decimal("0"),
            )
            totales_ciclos.append(total_c)
            cursor_ciclo = fin_c + timedelta(days=1)

        ultimos_seis = totales_ciclos[-6:]
        tipico = median(ultimos_seis) if ultimos_seis else Decimal("1")
        if tipico == Decimal("0"):
            tipico = Decimal("1")
        tolerancia = tipico * Decimal("0.1")

        fecha_actual = INICIO_CARGA
        indice_cobro = 0
        dias_mal = 0
        de_mas = 0
        con_techo = 0

        while fecha_actual <= FIN_EVALUACION:
            while indice_cobro < len(cobros_anotados):
                cobro = cobros_anotados[indice_cobro]
                fecha_carga = cobro[3] if len(cobro) == 4 else cobro[0]
                if fecha_carga > fecha_actual:
                    break
                _agregar_tx(TipoTransaccion.INGRESO, cobro[1], cobro[0], cobro[2])
                indice_cobro += 1

            if fecha_actual.weekday() in (1, 5):
                _agregar_tx(TipoTransaccion.EGRESO, GASTO_SUPER, fecha_actual, "Supermercado")

            db.commit()

            if fecha_actual >= INICIO_EVALUACION:
                _fijar_hoy_directo(fecha_actual)
                resultado = fin_de_mes_service.calcular_fin_de_mes(db, usuario, hoy=fecha_actual)
                falta_real = sum(
                    (
                        monto
                        for fecha_c, monto, _ in cobros_reales
                        if fecha_actual < fecha_c <= resultado.fin_ciclo
                    ),
                    Decimal("0"),
                )
                esperado = resultado.ingreso_esperado
                posible_raw = getattr(resultado, "ingreso_posible", None)
                posible = (
                    esperado
                    if posible_raw is None
                    else max(posible_raw, esperado)
                )

                if abs(esperado - falta_real) > tolerancia:
                    dias_mal += 1
                if (esperado - falta_real) > tolerancia:
                    de_mas += 1
                if falta_real < esperado - tolerancia or falta_real > posible + tolerancia:
                    con_techo += 1

            fecha_actual += timedelta(days=1)

        _fijar_hoy_directo(FIN_EVALUACION)
        habitual = obtener_ingreso_habitual(db, usuario, hoy=FIN_EVALUACION, moneda="ARS")

        return {
            "tanda": tanda,
            "codigo": codigo,
            "nombre": nombre,
            "dias_mal": dias_mal,
            "de_mas": de_mas,
            "con_techo": con_techo,
            "ingreso_habitual": {
                "tipo": habitual.tipo,
                "monto": float(habitual.monto) if habitual.monto is not None else None,
                "motivo": habitual.motivo_sin_datos,
                "fuentes": [
                    {
                        "subcategoria": fuente.subcategoria_nombre,
                        "tipo": fuente.tipo,
                        "monto": float(fuente.monto),
                        "orden_desdoble": fuente.orden_desdoble,
                    }
                    for fuente in habitual.fuentes
                ],
            },
        }
    finally:
        db.close()
        engine.dispose()


def _cargar_tareas(
    filtro_persona: str | None,
) -> list[tuple[int, str, str, str, list[tuple[Any, ...]], list[tuple[date, Decimal, str]]]]:
    """Construye la lista ordenada de tareas para las 50 personas sintéticas."""
    from tests.personas_cobro import P
    from tests.personas_cobro2 import P2
    from tests.personas_cobro3 import P3

    tanda_1 = P()
    tanda_2_anot, tanda_2_real = P2()
    tanda_3_anot, tanda_3_real = P3()

    tareas: list[
        tuple[int, str, str, str, list[tuple[Any, ...]], list[tuple[date, Decimal, str]]]
    ] = []

    for nombre, (tipo_c, valor_c, cobros) in tanda_1.items():
        tareas.append((1, nombre, tipo_c, valor_c, list(cobros), list(cobros)))
    for nombre, (tipo_c, valor_c, cobros) in tanda_2_anot.items():
        tareas.append((2, nombre, tipo_c, valor_c, list(cobros), list(tanda_2_real[nombre][2])))
    for nombre, (tipo_c, valor_c, cobros) in tanda_3_anot.items():
        tareas.append((3, nombre, tipo_c, valor_c, list(cobros), list(tanda_3_real[nombre][2])))

    if filtro_persona:
        prefijo = filtro_persona.strip()
        tareas = [
            tarea
            for tarea in tareas
            if tarea[1][:2] == prefijo or tarea[1].startswith(prefijo)
        ]

    return tareas


def main(argv: list[str] | None = None) -> int:
    """Punto de entrada CLI."""
    parser = argparse.ArgumentParser(
        description="Evalúa las 50 personas sintéticas contra la línea base 16db7a2."
    )
    parser.add_argument(
        "--procesos",
        type=int,
        default=4,
        help="Cantidad de procesos en paralelo (por defecto 4).",
    )
    parser.add_argument(
        "--salida",
        type=str,
        default=None,
        help="Archivo JSON opcional donde guardar el detalle por persona.",
    )
    parser.add_argument(
        "--persona",
        type=str,
        default=None,
        help="Código de persona a evaluar (por ejemplo 05).",
    )
    args = parser.parse_args(argv)

    tareas = _cargar_tareas(args.persona)
    if not tareas:
        print(f"No se encontró ninguna persona para: {args.persona}")
        return 1

    cantidad_procesos = max(1, min(args.procesos, len(tareas)))
    if cantidad_procesos == 1:
        resultados = [_evaluar_persona_worker(tarea) for tarea in tareas]
    else:
        with ProcessPoolExecutor(max_workers=cantidad_procesos) as executor:
            resultados = list(executor.map(_evaluar_persona_worker, tareas))

    totales_tanda = {1: 0, 2: 0, 3: 0}
    de_mas_tanda = {1: 0, 2: 0, 3: 0}
    techo_tanda = {1: 0, 2: 0, 3: 0}
    diferencias: list[str] = []
    empeoro = False

    for res in resultados:
        tanda = res["tanda"]
        totales_tanda[tanda] += res["dias_mal"]
        de_mas_tanda[tanda] += res["de_mas"]
        techo_tanda[tanda] += res["con_techo"]

        if res["dias_mal"] > 0:
            print(
                f"{res['nombre']:62} mal={res['dias_mal']:3} "
                f"(de más {res['de_mas']:2}) | con techo={res['con_techo']:3}"
            )

        esperado_mal, esperado_mas = ESPERADO_16DB7A2[res["codigo"]]
        if (res["dias_mal"], res["de_mas"]) != (esperado_mal, esperado_mas):
            diferencias.append(
                f"{res['codigo']} ({res['nombre']}): "
                f"dio ({res['dias_mal']}, {res['de_mas']}), "
                f"esperado ({esperado_mal}, {esperado_mas})"
            )
        if res["dias_mal"] > esperado_mal:
            empeoro = True

    total_mal = sum(totales_tanda.values())
    total_mas = sum(de_mas_tanda.values())
    total_techo = sum(techo_tanda.values())

    print(
        f"Tandas: T1={totales_tanda[1]} (de más {de_mas_tanda[1]}) | "
        f"T2={totales_tanda[2]} (de más {de_mas_tanda[2]}) | "
        f"T3={totales_tanda[3]} (de más {de_mas_tanda[3]})"
    )
    print(f"Total: mal={total_mal} (de más {total_mas}) | con techo={total_techo}")

    if diferencias:
        print("DIFERENCIAS:")
        for linea in diferencias:
            print(f"  {linea}")
    else:
        print("IGUAL")

    if args.salida:
        datos_salida = {
            res["codigo"]: {
                "nombre": res["nombre"],
                "dias_mal": res["dias_mal"],
                "de_mas": res["de_mas"],
                "con_techo": res["con_techo"],
                "ingreso_habitual": res["ingreso_habitual"],
            }
            for res in resultados
        }
        ruta_salida = Path(args.salida)
        ruta_salida.parent.mkdir(parents=True, exist_ok=True)
        ruta_salida.write_text(
            json.dumps(datos_salida, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    return 1 if empeoro else 0


if __name__ == "__main__":
    raise SystemExit(main())
