"""
Lector puro (sin base ni IA) de mensajes sobre cobros por WhatsApp (sueldos S5).

Compara el mensaje entero (fullmatch) contra patrones cerrados después de limpiar muletillas
y corregir errores de tipeo puntuales. Ante cualquier duda devuelve None y el mensaje sigue
su camino de siempre.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import re

from app.routers.whatsapp.cobros_vocab_wpp import (
    LARGO_MAXIMO,
    RX_CONCEPTO,
    RX_DIA_TOK,
    FormaLeida,
    PedidoCobro,
    concepto_en,
    dia_num,
    frase_forma,
    leer_dos_formas,
    leer_forma,
    limpiar,
    nombre_concepto,
)
from app.routers.whatsapp.deudas_texto_wpp import _RX_MONTO, _monto_y_moneda
from app.routers.whatsapp.transferencias_texto import extraer_fecha

__all__ = [
    "FormaLeida",
    "PedidoCobro",
    "concepto_dicho",
    "dia_dicho",
    "es_monto_corto",
    "frase_forma",
    "leer_cobro",
    "leer_dos_formas",
    "leer_forma",
    "leer_monto_dudoso",
    "leer_monto_suelto",
    "leer_respuesta_ya_cobraste",
    "lugar_dicho",
]

_NO_UNIDADES_PRECIO: frozenset[str] = frozenset({
    "mes", "meses", "quincena", "quincenas", "semana", "semanas",
    "ano", "anos", "lunes", "martes", "miercoles", "jueves", "viernes",
    "sabado", "sabados", "domingo", "domingos", "primero", "ultimo",
    "primer", "cliente", "clientes", "persona", "personas", "habil",
})

_RELLENO_MONTO_SUELTO: frozenset[str] = frozenset({
    "si", "ya", "bueno", "che", "hola", "fueron", "eran", "son", "es",
    "cobre", "me", "pagaron", "depositaron", "acreditaron", "dieron",
    "entro", "cayo", "unos", "unas", "casi", "mas", "o", "menos", "como",
    "aprox", "aproximadamente", "alrededor", "de", "del", "en", "total",
    "el", "la", "mi", "sueldo", "salario", "quincena", "jubi", "jubilacion",
    "pension", "asignacion", "alquiler", "aguinaldo", "honorarios", "beca",
    "plan", "mano", "efectivo", "neto", "netos", "limpios", "pesos",
    "dolares", "exacto", "exactos",
})

_VERBOS_PROHIBIDOS_MONTO: frozenset[str] = frozenset({
    "gaste", "pague", "compre", "cargue", "fui", "cuotas", "prestamo",
    "tarjeta", "kiosco", "nafta", "super", "supermercado", "almuerzo",
    "cena", "verduleria", "farmacia", "alquileres",
})

_RX_LUGAR = (
    r"(?:en|a|al|por) (?:(?:la |mi )?cuenta (?:de |del )?|(?:el |la ))?"
    r"(?P<lugar>[a-z0-9]+(?: [a-z0-9]+){0,4})"
)

_RX_AD_DEUDAS = (
    r"^(?:pedi|saque|tome|use|hice|me dieron|me acreditaron|me depositaron)"
    r" (?:un |el )?adelanto(?: de sueldo| del sueldo)?"
)


def concepto_dicho(texto: str) -> str | None:
    """El cobro que nombra el mensaje ("300 mil de aguinaldo" -> "Aguinaldo"), o None."""
    return concepto_en(limpiar(texto, quitar_muletillas=False))


_RX_DIA_DICHO = re.compile(
    r"(?:(?:si|ya|dale|bueno|fue|fueron|me|lo|la|cobre|pagaron|depositaron|acreditaron|entro|cayo) )*"
    rf"(?:el (?:dia )?|dia )(?P<d>{RX_DIA_TOK})(?: de este mes| este mes)?(?: (?:lo |me )?(?:cobre|pagaron|depositaron))?"
)


def dia_dicho(texto: str, hoy: date) -> tuple[bool, date | None]:
    """
    (True, fecha) si contesta solo un día: "el 5", "si, el 5", "cobré el 5", "el lunes 7". La fecha
    va si ese día de este mes ya pasó, o si fue el mes pasado hace dos semanas o menos.
    """
    if not texto or len(texto.strip()) > LARGO_MAXIMO:
        return False, None
    s = limpiar(texto, quitar_muletillas=False)
    fecha, sin_fecha = extraer_fecha(s, hoy)
    if fecha is not None:
        es_dia = re.fullmatch(r"(?:(?:si|ya) )?\d{1,2}", sin_fecha) is not None
        return es_dia, (fecha if es_dia and fecha <= hoy else None)
    m = _RX_DIA_DICHO.fullmatch(s)
    dia = dia_num(m.group("d")) if m else None
    if dia is None:
        return False, None
    if dia <= hoy.day:
        return True, hoy.replace(day=dia)
    ultimo_anterior = hoy.replace(day=1) - timedelta(days=1)
    if dia <= ultimo_anterior.day and (hoy - ultimo_anterior.replace(day=dia)).days <= 14:
        return True, ultimo_anterior.replace(day=dia)
    return True, None


def leer_monto_suelto(
    texto: str, hoy: date
) -> tuple[Decimal, str | None, date | None] | None:
    """
    Lee un monto suelto con relleno opcional, fecha y cuenta al final. Un número de una o dos
    cifras solo ("2", "el 10", "$10") es una opción o un día, nunca un monto.
    """
    if es_monto_corto(texto, hoy, cifras=2):
        return None
    return _leer_suelto(texto, hoy)


def leer_monto_dudoso(
    texto: str, hoy: date
) -> tuple[Decimal, str | None, date | None] | None:
    """
    Lee un monto pelado de 3 o 4 cifras menor a 10.000 (sin '$', sin 'mil', 'lucas', 'k' ni
    moneda; puede llevar punto de miles o decimales) para confirmarlo antes de anotar.
    """
    leido = _leer_suelto(texto, hoy)
    if leido is None:
        return None
    val, mon, _fecha = leido
    if mon is not None or not (Decimal("100") <= val < Decimal("10000")):
        return None
    dicho = _extraer_texto_monto(texto, hoy) or ""
    if not re.fullmatch(r"(?:\d{3,4}(?:[.,]\d{1,2})?|\d\.\d{3}(?:,\d{1,2})?)", dicho):
        return None
    return leido


def es_monto_corto(texto: str, hoy: date, cifras: int) -> bool:
    """True si el monto suelto es un número de hasta `cifras` cifras, sin "mil" ni moneda."""
    if _leer_suelto(texto, hoy) is None:
        return False
    dicho = _extraer_texto_monto(texto, hoy) or ""
    signo = r"\$?\s*" if cifras <= 2 else ""
    return re.fullmatch(rf"{signo}\d{{1,{cifras}}}(?:[.,]\d{{1,2}})?", dicho) is not None


def _leer_suelto(
    texto: str, hoy: date
) -> tuple[Decimal, str | None, date | None] | None:
    if not texto or len(texto.strip()) > LARGO_MAXIMO:
        return None
    s = limpiar(texto, quitar_muletillas=False)
    if not s or any(p in _VERBOS_PROHIBIDOS_MONTO for p in s.split()):
        return None

    fecha, sin_fecha = extraer_fecha(s, hoy)
    m = re.search(_RX_MONTO, sin_fecha)
    if not m:
        return None
    val, mon = _monto_y_moneda(m.group(0))
    if val is None or val <= Decimal("0"):
        return None

    antes = sin_fecha[:m.start()].strip()
    despues = sin_fecha[m.end():].strip()

    if antes and not all(t in _RELLENO_MONTO_SUELTO for t in antes.split()):
        return None

    if despues:
        m_cta = re.search(rf"(?:^| ){_RX_LUGAR}$", despues)
        resto_desp = despues[:m_cta.start()].strip() if m_cta else despues
        if m_cta and any(p in _VERBOS_PROHIBIDOS_MONTO for p in m_cta.group("lugar").split()):
            return None
        if resto_desp and not all(t in _RELLENO_MONTO_SUELTO for t in resto_desp.split()):
            return None

    return val, mon, fecha


def lugar_dicho(texto: str, hoy: date) -> str | None:
    """Lo que nombra un monto suelto al final ("850 mil en galicia" -> "galicia"), o None."""
    _, sin_fecha = extraer_fecha(limpiar(texto, quitar_muletillas=False), hoy)
    m = re.search(_RX_MONTO, sin_fecha)
    if not m:
        return None
    m_cta = re.search(rf"(?:^| ){_RX_LUGAR}$", sin_fecha[m.end():].strip())
    if not m_cta:
        return None
    lugar = m_cta.group("lugar")
    return None if all(t in _RELLENO_MONTO_SUELTO for t in lugar.split()) else lugar


def _extraer_texto_monto(texto: str, hoy: date) -> str | None:
    s = limpiar(texto, quitar_muletillas=False)
    _, sin_fecha = extraer_fecha(s, hoy)
    m = re.search(_RX_MONTO, sin_fecha)
    return m.group(0).strip() if m else None


def leer_respuesta_ya_cobraste(texto: str, hoy: date) -> PedidoCobro | None:
    """Interpreta una respuesta al aviso '¿Ya cobraste?'."""
    if not texto or len(texto.strip()) > LARGO_MAXIMO:
        return None
    s = limpiar(texto, quitar_muletillas=False)
    if not s:
        return None

    es_dia, fecha_dia = dia_dicho(texto, hoy)
    if es_dia:
        return PedidoCobro(accion="si", fecha=fecha_dia)

    if re.match(
        r"^(?:ya )?(?:cobre|me pagaron|me depositaron|me acreditaron)\b", s
    ) and re.search(_RX_MONTO, s) and not re.search(
        r"\b(?:mitad|parte|a cuenta|media)\b", s
    ):
        return None

    if re.fullmatch(
        r"(?:este mes|esta semana|esta quincena) no(?: cobro| cobre| hay mas)?|no este mes",
        s,
    ):
        return PedidoCobro(accion="no_este_mes")

    if re.fullmatch(
        r"(?:no+|nop|nope|todavia no|aun no|no todavia|no aun|"
        r"nada todavia|todavia nada|aun nada|nada aun|no todavia no)",
        s,
    ):
        return PedidoCobro(accion="todavia_no")

    ped = leer_cobro(texto, hoy)
    if ped is not None and ped.accion in ("todavia_no", "no_este_mes", "parte"):
        return ped

    sin_si = re.sub(r"^(?:si|ya|dale) ", "", s).strip()
    fecha_p, sin_f = extraer_fecha(sin_si, hoy)
    m_p = re.fullmatch(
        rf"(?:la mitad|una parte|parte|media quincena|a cuenta)"
        rf"(?: (?:de |del )?(?:el |la |mi )?(?P<conc>{RX_CONCEPTO}))?"
        rf"(?: (?P<m>{_RX_MONTO}))?",
        sin_f,
    )
    if m_p:
        val, mon, raw_m = None, None, None
        if m_p.group("m"):
            raw_m = m_p.group("m").strip()
            val, mon = _monto_y_moneda(raw_m)
            if val is None or val <= Decimal("0"):
                return None
        return PedidoCobro(
            accion="parte",
            monto=val,
            moneda=mon,
            fecha=fecha_p,
            concepto=nombre_concepto(m_p.group("conc")),
            texto_monto=raw_m,
        )

    fecha_si, sin_f_si = extraer_fecha(s, hoy)
    if (
        (not sin_f_si and fecha_si is not None)
        or re.fullmatch(
            r"(?:si|ya|dale|si ya|si ya cobre|ya cobre|cobre|"
            r"si cobre|ya me pagaron|me pagaron|si me pagaron|"
            r"ya me depositaron|me depositaron|si me depositaron|"
            r"ya me acreditaron|me acreditaron)",
            sin_f_si,
        )
    ):
        # "el 10/12" cuando todavía no llegó: no sirve como fecha del cobro
        pasada = fecha_si if fecha_si is None or fecha_si <= hoy else None
        return PedidoCobro(accion="si", fecha=pasada)

    concepto = concepto_dicho(texto)
    if es_monto_corto(texto, hoy, cifras=3):
        # "2" solo no contesta el aviso; "900" o "fueron 10" sí, pero falta saber cuánto
        if re.fullmatch(r"\$?\d{1,2}", s):
            return None
        _v, _m, fecha_c = _leer_suelto(texto, hoy)
        return PedidoCobro(accion="si", concepto=concepto, fecha=fecha_c)

    suelto = leer_monto_suelto(texto, hoy)
    if suelto is not None:
        val, mon, fecha_m = suelto
        return PedidoCobro(
            accion="si",
            concepto=concepto,
            monto=val,
            moneda=mon,
            fecha=fecha_m,
            texto_monto=_extraer_texto_monto(texto, hoy),
        )
    return None


def _leer_cuando(limpio: str, tiene_pregunta: bool) -> PedidoCobro | None:
    if not _es_cuando(limpio, tiene_pregunta):
        # "¿todavía no me pagaron?" es una pregunta: se contesta, no se guarda nada
        if not tiene_pregunta or _leer_todavia_no(limpio) is None:
            return None
    return PedidoCobro(accion="cuando", concepto=concepto_en(limpio))


def _es_cuando(limpio: str, tiene_pregunta: bool) -> bool:
    s = re.sub(
        r"^(?:sabes|me decis|decime|me podes decir|podes decirme|cual es|cuando es) (?!mi cobro)",
        "",
        limpio,
    ).strip()

    if re.fullmatch(
        rf"(?:para )?cuando (?:cobro|cobre|voy a cobrar|vuelvo a cobrar|me pagan|me depositan|"
        rf"me acreditan|me van a pagar|me pagarian|cobraria|cobramos|pagan|depositan|"
        rf"me toca cobrar|me toca el cobro|me cae|me entra)"
        rf"(?: (?:el |la |los |mis? )?(?:proxim[oa] )?{RX_CONCEPTO})?|"
        r"en cuantos dias (?:cobro|me pagan|me depositan)|"
        r"(?:(?:que |mi |la )?(?:dia|fecha) de cobro|(?:mi |el )?proximo cobro|que fecha cobro)|"
        rf"cuando (?:me )?(?:entra|cae|llega|viene) (?:el |la |mi ){RX_CONCEPTO}|"
        rf"que dia (?:cobro|me pagan|me depositan|me acreditan|me toca cobrar|"
        rf"(?:me )?(?:entra|cae) (?:el |la |mi ){RX_CONCEPTO})"
        rf"(?: (?:el |la |mi )?{RX_CONCEPTO})?|"
        r"cuando (?:es|seria) (?:mi |el )?(?:proximo )?cobro|"
        rf"(?:cuanto (?:me )?falta|cuantos dias (?:me )?(?:faltan|quedan)|(?:me )?falta mucho) para "
        rf"(?:cobrar|que cobre|que me paguen|que me depositen|el cobro|"
        rf"(?:el |la |mi ){RX_CONCEPTO})|"
        r"cuanto (?:me )?queda (?:hasta que cobre|hasta cobrar|para cobrar|para que cobre|hasta el cobro)",
        s,
    ):
        return True

    return tiene_pregunta and re.fullmatch(
        rf"(?:ya )?(?:cobre|me pagaron|me depositaron|me acreditaron)"
        rf"(?: (?:el |la |mi ){RX_CONCEPTO})?|"
        rf"(?:ya )?(?:me )?(?:entro|cayo) (?:el |la |mi ){RX_CONCEPTO}",
        s,
    ) is not None


def _leer_varios(limpio: str) -> PedidoCobro | None:
    m = re.match(
        r"^(?:tengo (?P<c1>dos|2|tres|3|mas de un|varios) "
        r"(?:trabajos?|laburos?|empleos?|cobros?|sueldos?)|"
        r"cobro (?:de |en )?(?P<c2>dos|2|tres|3|varios) (?:lados|lugares|sueldos|trabajos|laburos)|"
        r"(?:trabajo|laburo) en (?P<c3>dos|2|tres|3|varios) (?:lugares|lados))(?P<cola> .+)?$",
        limpio,
    )
    if not m:
        if re.fullmatch(
            rf"(?:cobro|tengo) (?:el |la |mi |un |una )?{RX_CONCEPTO} y (?:el |la |mi |un |una )?"
            rf"{RX_CONCEPTO}|tengo un (?:trabajo|laburo) y (?:una changa|changas)",
            limpio,
        ):
            return PedidoCobro(accion="varios", cuantos=2)
        return None
    raw_c = m.group("c1") or m.group("c2") or m.group("c3")
    cuantos = 3 if raw_c in ("tres", "3") else 2
    cola = (m.group("cola") or "").strip()
    if not cola:
        return PedidoCobro(accion="varios", cuantos=cuantos)
    formas = leer_dos_formas(cola)
    return PedidoCobro(accion="varios", cuantos=cuantos, formas=formas) if formas else None


def _leer_termino(limpio: str) -> PedidoCobro | None:
    if re.fullmatch(r"(?:me )?cambie de (?:trabajo|laburo|empleo)|me jubile", limpio):
        return PedidoCobro(accion="termino", cambio=True)

    if re.fullmatch(
        r"(?:me quede sin (?:trabajo|laburo|empleo)|"
        r"perdi (?:el |mi )(?:trabajo|laburo|empleo)|"
        r"me (?:echaron|despidieron|rajaron)(?: del (?:trabajo|laburo|empleo))?|"
        r"renuncie(?: al (?:trabajo|laburo|empleo))?|"
        r"deje (?:el |mi )(?:trabajo|laburo|empleo)|"
        r"(?:ya )?no (?:trabajo|laburo) mas(?: ahi)?|"
        r"ya no (?:trabajo|laburo)(?: ahi)?|"
        r"(?:ya )?no cobro mas(?: ahi)?|"
        r"ya no cobro(?: ahi)?|"
        r"deje de cobrar(?: ahi)?|(?:ya )?no me pagan mas(?: ahi)?|ya no me pagan(?: ahi)?|"
        r"(?:se me )?termino (?:el |mi )(?:trabajo|laburo|empleo|contrato))",
        limpio,
    ):
        return PedidoCobro(accion="termino")

    m = re.fullmatch(
        rf"(?:(?:ya )?no cobro(?: mas)?|deje de cobrar) (?:el |la |mi )(?P<conc>{RX_CONCEPTO})",
        limpio,
    )
    if m:
        return PedidoCobro(accion="termino", concepto=nombre_concepto(m.group("conc")))
    return None


def _leer_todavia_no(limpio: str) -> PedidoCobro | None:
    if re.fullmatch(
        r"este mes no (?:cobro|cobre|voy a cobrar|me pagan|me pagaron|me van a pagar|"
        r"me depositan|me depositaron)|"
        r"no (?:cobro|cobre|voy a cobrar) este mes",
        limpio,
    ):
        return PedidoCobro(accion="no_este_mes")

    if re.fullmatch(
        rf"(?:(?:todavia|aun|hoy) )?no (?:cobre|me pagaron|me depositaron|me acreditaron)(?: todavia| aun)?"
        rf"(?: (?:el |la |los |mis? |este ){RX_CONCEPTO})?(?: todavia| aun| nada)?|"
        r"(?:todavia|aun) no cobro|no cobro (?:todavia|aun)|sigo sin cobrar|"
        rf"(?:(?:todavia|aun) )?no (?:me )?(?:entro|cayo|llego) (?:el |la |mi ){RX_CONCEPTO}"
        r"(?: todavia| aun)?|"
        rf"me deben (?:(?:el |la |los |mis? )?{RX_CONCEPTO}|(?:dos|2|tres|3) (?:quincenas|meses)|un mes)|"
        r"se (?:atrasaron|retrasaron|demoraron|atraso|retraso|demoro)"
        r"(?: con (?:el pago|el sueldo|la quincena|el cobro)|"
        r" (?:el sueldo|la quincena|el pago|el cobro))?|"
        r"(?:estan|vienen) (?:atrasados|retrasados)(?: con (?:el pago|el sueldo|la quincena|el cobro))?|"
        r"(?:cobro|me pagan|me depositan|me van a pagar) (?:recien )?(?:manana|la semana que viene|mas adelante|el mes que viene|"
        r"otro dia|despues)",
        limpio,
    ):
        return PedidoCobro(accion="todavia_no", concepto=concepto_en(limpio))
    return None


_RX_ARRANCAR = r"(?:me |vuelva a |siempre )?(?:arranque|arranca|arrancar|empiece|empieza|empezar|comience|comienza)"
_RX_AL_COBRAR = (
    r"(?:cuando (?:cobro|cobre|cobra|me pagan|me paguen)|desde que (?:cobro|cobre)|"
    r"el dia (?:que|en que) (?:cobro|cobre|me pagan))"
)


def _leer_arranque(limpio: str) -> PedidoCobro | None:
    if re.fullmatch(
        rf"(?:quiero (?:que )?)?(?:mi mes |el mes )?{_RX_ARRANCAR} (?:el mes |mi mes )?{_RX_AL_COBRAR}|"
        rf"(?:arranca|empeza|conta) (?:mi mes|el mes) {_RX_AL_COBRAR}",
        limpio,
    ):
        return PedidoCobro(accion="arranca_cobro")

    if re.fullmatch(
        rf"(?:quiero (?:que )?)?(?:mi mes |el mes )?no {_RX_ARRANCAR} {_RX_AL_COBRAR}|"
        rf"(?:quiero (?:que )?)?(?:mi mes |el mes )?{_RX_ARRANCAR} siempre el mismo dia",
        limpio,
    ):
        return PedidoCobro(accion="arranca_siempre", dia=None)

    m = re.fullmatch(
        rf"(?:(?:quiero (?:que )?)?(?:mi mes |el mes )?{_RX_ARRANCAR}|"
        rf"(?:arranca|empeza|conta) (?:mi mes|el mes))(?: siempre)? el (?:dia )?"
        rf"(?P<d>{RX_DIA_TOK})(?: de cada mes)?",
        limpio,
    )
    if m:
        d = dia_num(m.group("d"))
        if d is not None:
            return PedidoCobro(accion="arranca_siempre", dia=d)
    return None


def _leer_precio(limpio: str, tiene_pregunta: bool) -> PedidoCobro | None:
    if tiene_pregunta:
        m_q = re.fullmatch(
            rf"(?:ya )?(?:cobre|me pagaron|me depositaron|me acreditaron) "
            rf"(?P<m>{_RX_MONTO})(?: (?:de |del |por )?(?:el |la |mi )?{RX_CONCEPTO})?",
            limpio,
        )
        if m_q:
            raw_m = m_q.group("m").strip()
            val, mon = _monto_y_moneda(raw_m)
            if val is not None and val > Decimal("0"):
                return PedidoCobro(accion="precio", monto=val, moneda=mon, texto_monto=raw_m)

    m_p = re.fullmatch(
        rf"cobro (?P<m>{_RX_MONTO}) (?:por (?:el |la |un |una )?|cada |el |la )"
        r"(?P<u>[a-z]{3,20})(?: (?:de|del|a|al|en) (?:el |la |un |una )?"
        r"(?!ayer|hoy|anoche|recien)[a-z]{3,20})?",
        limpio,
    )
    if m_p and m_p.group("u") not in _NO_UNIDADES_PRECIO:
        raw_m = m_p.group("m").strip()
        val, mon = _monto_y_moneda(raw_m)
        if val is not None and val > Decimal("0"):
            return PedidoCobro(accion="precio", monto=val, moneda=mon, texto_monto=raw_m)
    return None


def _leer_adelanto(limpio: str, hoy: date) -> PedidoCobro | None:
    if re.search(
        r"\bvale (?:de compra|del super|de super|de descuento|de coto|de carrefour|"
        r"de dia|de jumbo|de farmacia|de comida|de nafta|para )\b|\bvale para\b",
        limpio,
    ):
        return None

    fecha, sin_f = extraer_fecha(limpio, hoy)
    m = re.fullmatch(
        r"(?:le )?(?P<v>me dieron|pedi|saque|tome|use|hice|me acreditaron|me depositaron|"
        r"cobre|me pagaron|me pasaron) (?:un |el )?(?P<tipo>vale|adelanto)"
        rf"(?: de sueldo| del sueldo)?(?: (?:de |por )?(?P<m>{_RX_MONTO}))?"
        r"(?: en (?:el|mi) (?:trabajo|laburo)| a(?:l| mi) jefe| a(?:l| mi) patron)?",
        sin_f,
    )
    if not m:
        m_o = re.fullmatch(
            rf"(?:me dieron|me pagaron|cobre) (?P<m>{_RX_MONTO}) de (?P<tipo>vale|adelanto)"
            r"(?: de sueldo| del sueldo)?",
            sin_f,
        )
        if m_o:
            raw_o = m_o.group("m").strip()
            val_o, mon_o = _monto_y_moneda(raw_o)
            if val_o is not None and val_o > Decimal("0"):
                return PedidoCobro(
                    accion="adelanto", concepto=m_o.group("tipo"), monto=val_o, moneda=mon_o,
                    fecha=fecha, texto_monto=raw_o,
                )
        if re.fullmatch(r"me adelantaron (?:(?:una )?parte )?(?:el |del |de )?sueldo", sin_f):
            return PedidoCobro(accion="adelanto", concepto="adelanto", fecha=fecha)
        return None

    tipo = m.group("tipo")
    raw_m = m.group("m").strip() if m.group("m") else None
    val, mon = (None, None)
    if raw_m:
        if tipo == "adelanto" and re.match(_RX_AD_DEUDAS, sin_f):
            return None
        val, mon = _monto_y_moneda(raw_m)
        if val is None or val <= Decimal("0"):
            return None
    return PedidoCobro(
        accion="adelanto", concepto=tipo, monto=val, moneda=mon,
        fecha=fecha, texto_monto=raw_m,
    )


def _leer_parte(limpio: str, hoy: date) -> PedidoCobro | None:
    fecha, sin_f = extraer_fecha(limpio, hoy)
    rx_v = r"(?:me pagaron|me dieron|me depositaron|me acreditaron|me tiraron|cobre)"
    rx_p = r"(?:(?:solo )?(?:la mitad|una parte)|el 50%|(?:algo|plata) a cuenta|a cuenta|media quincena|medio sueldo|medio mes)"
    rx_c = rf"(?: (?:de |del )?(?:el |la |mi )?(?P<conc>{RX_CONCEPTO}))?"
    rx_resto = (
        r"(?: (?:y )?(?:el resto|la otra mitad|lo que falta|lo demas)"
        r"(?: (?:me lo |me la |me )?(?:pagan|dan|depositan))?"
        r"(?: (?:despues|mas adelante|otro dia|manana|la (?:semana|quincena) que viene|"
        r"el mes que viene|el (?:lunes|martes|miercoles|jueves|viernes|sabado)))?)?"
    )

    for pat in (
        rf"{rx_v} {rx_p}{rx_c}(?: (?P<m>{_RX_MONTO}))?",
        rf"{rx_v} (?P<m>{_RX_MONTO}) {rx_p}{rx_c}",
    ):
        m = re.fullmatch(rf"{pat}{rx_resto}", sin_f)
        if not m:
            continue
        raw_m = m.group("m").strip() if m.group("m") else None
        val, mon = (None, None)
        if raw_m:
            val, mon = _monto_y_moneda(raw_m)
            if val is None or val <= Decimal("0"):
                return None
        return PedidoCobro(
            accion="parte", monto=val, moneda=mon, fecha=fecha,
            concepto=nombre_concepto(m.group("conc")), texto_monto=raw_m,
        )
    return None


def _leer_monto_falta(limpio: str, hoy: date) -> PedidoCobro | None:
    fecha, sin_f = extraer_fecha(limpio, hoy)
    if re.fullmatch(
        r"(?:ya )?(?:me pagaron|me dieron|me depositaron|me acreditaron|cobre) "
        rf"(?:el resto|la otra mitad|la otra parte|lo que faltaba)(?: del? (?:el |la |mi )?{RX_CONCEPTO})?",
        sin_f,
    ):
        return PedidoCobro(accion="monto_falta", fecha=fecha, resto=True)
    m = re.fullmatch(
        rf"(?:ya )?(?:cobre|me pagaron|me depositaron|me acreditaron)"
        rf"(?: (?:el |la |mi )(?P<c1>{RX_CONCEPTO}))?(?: en mano| en efectivo)?|"
        rf"(?:ya )?me (?:cayo|entro|dieron) (?:el |la |mi )(?P<c2>{RX_CONCEPTO})"
        r"(?: en mano| en efectivo)?|"
        rf"(?:ya )?(?:me )?(?:cayo|entro|llego) (?:el |la |mi )(?P<c3>{RX_CONCEPTO})",
        re.sub(r"^recien | (?:recien|anoche|por suerte|por fin|al fin|hace un rato)$", "", sin_f),
    )
    if not m:
        return None
    return PedidoCobro(
        accion="monto_falta", fecha=fecha,
        concepto=nombre_concepto(m.group("c1") or m.group("c2") or m.group("c3")),
    )


def leer_cobro(texto: str, hoy: date) -> PedidoCobro | None:
    """Interpreta un mensaje de cobros en orden estricto; None si no corresponde."""
    if not texto or len(texto.strip()) > LARGO_MAXIMO:
        return None
    tiene_pregunta = "?" in texto or "¿" in texto
    s = limpiar(texto)
    if not s:
        return None

    for fn in (
        lambda: _leer_cuando(s, tiene_pregunta),
        lambda: _leer_varios(s),
        lambda: _leer_termino(s),
        lambda: _leer_todavia_no(s),
        lambda: None if tiene_pregunta else _leer_arranque(s),
        lambda: _leer_precio(s, tiene_pregunta),
        lambda: _leer_adelanto(s, hoy),
        lambda: _leer_parte(s, hoy),
        lambda: _leer_monto_falta(s, hoy),
    ):
        res = fn()
        if res is not None:
            return res

    forma = leer_forma(texto, suelta=False)
    if forma is not None:
        return PedidoCobro(accion="forma", forma=forma, concepto=forma.nombre)
    return None
