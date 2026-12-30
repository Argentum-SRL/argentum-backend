# -*- coding: utf-8 -*-
"""Pruebas K5 Parte S: conversión de textos a mensajes interactivos de WhatsApp."""
from __future__ import annotations

from app.routers.whatsapp.aviso_personas_wpp import TEXTO_PREGUNTA_COBRO
from app.services import salientes_wpp_service, whatsapp_service
from app.services.whatsapp_service import ResultadoMeta
from app.services.wpp_interactivos import SI_NO, armar_interactivo


def test_sb1_tres_cuentas_cortas_son_botones_exactos():
    """SB.1: hasta 3 opciones de <= 20 caracteres salen como botones con dict exacto."""
    texto = "¿De qué cuenta salió?\n1. Galicia\n2. Efectivo\n3. Mercado Pago"
    esperado = {
        "type": "button",
        "body": {"text": "¿De qué cuenta salió?"},
        "action": {
            "buttons": [
                {"type": "reply", "reply": {"id": "k5|op|1", "title": "Galicia"}},
                {"type": "reply", "reply": {"id": "k5|op|2", "title": "Efectivo"}},
                {"type": "reply", "reply": {"id": "k5|op|3", "title": "Mercado Pago"}},
            ]
        },
    }
    assert armar_interactivo(texto) == esperado


def test_sb2_listas_cuentas_tarjetas_y_mixto():
    """SB.2: 4 cuentas, 4 tarjetas y pregunta cuenta/tarjeta larga salen como listas."""
    txt_cuentas = (
        "¿De qué cuenta salió?\n"
        "1. Galicia\n"
        "2. Efectivo\n"
        "3. Mercado Pago\n"
        "4. Santander"
    )
    res_c = armar_interactivo(txt_cuentas)
    assert res_c == {
        "type": "list",
        "body": {"text": "¿De qué cuenta salió?"},
        "action": {
            "button": "Elegir cuenta",
            "sections": [
                {
                    "title": "Tus cuentas",
                    "rows": [
                        {"id": "k5|op|1", "title": "Galicia"},
                        {"id": "k5|op|2", "title": "Efectivo"},
                        {"id": "k5|op|3", "title": "Mercado Pago"},
                        {"id": "k5|op|4", "title": "Santander"},
                    ],
                }
            ],
        },
    }

    txt_tarj = (
        "¿Con qué tarjeta fue?\n"
        "1. Visa Galicia •••• 1506\n"
        "2. Master Galicia •••• 2231\n"
        "3. Amex Galicia •••• 2745\n"
        "4. Visa BBVA •••• 9901"
    )
    res_t = armar_interactivo(txt_tarj)
    assert res_t is not None
    assert res_t["type"] == "list"
    assert res_t["body"]["text"] == "¿Con qué tarjeta fue?"
    assert res_t["action"]["button"] == "Elegir tarjeta"
    assert res_t["action"]["sections"][0]["title"] == "Tus tarjetas"
    assert len(res_t["action"]["sections"][0]["rows"]) == 4

    txt_mix = (
        "¿Fue con la cuenta o con la tarjeta?\n"
        "1. Cuenta Galicia\n"
        "2. Tarjeta Visa Galicia •••• 1506"
    )
    res_m = armar_interactivo(txt_mix)
    assert res_m is not None
    assert res_m["type"] == "list"
    assert res_m["action"]["button"] == "Elegir"
    assert res_m["action"]["sections"][0]["title"] == "Opciones"


def test_sb3_corte_opciones_largas_con_description():
    """SB.3: opción de 30 chars corta con '…' + entero en description; 80 corta en 72."""
    op_30 = "Cuenta Corriente Banco Galicia"  # 30 caracteres
    assert len(op_30) == 30
    op_80 = (
        "Caja de Ahorro Especial en Pesos Argentinos del Banco Provincia de Buenos Aires "
    ).strip()
    op_80 = op_80 + " X"
    assert len(op_80) == 81

    texto = f"¿De qué cuenta salió?\n1. {op_30}\n2. {op_80}"
    res = armar_interactivo(texto)
    assert res is not None
    assert res["type"] == "list"
    filas = res["action"]["sections"][0]["rows"]

    assert filas[0]["title"].endswith("…")
    assert len(filas[0]["title"]) <= 24
    assert filas[0]["description"] == op_30

    assert filas[1]["title"].endswith("…")
    assert len(filas[1]["title"]) <= 24
    assert filas[1]["description"].endswith("…")
    assert len(filas[1]["description"]) <= 72


def test_sb4_preguntas_si_no_reales():
    """SB.4: cada comienzo de SI_NO con texto real de REGLAS D produce botones Sí y No."""
    ejemplos_por_comienzo: dict[str, str] = {
        "¿Lo anoto": (
            "$50.000 en Kiosco con la Visa Galicia •••• 1506, en un pago.\n"
            "Vence el 5/12. ¿Lo anoto?"
        ),
        "¿Las anoto": (
            "3 cuotas de $10.000 en Ropa con la Visa Galicia •••• 1506 ($30.000).\n"
            "La primera vence el 5/12. ¿Las anoto?"
        ),
        "¿Los anoto": "2 movimientos pendientes.\n¿Los anoto?",
        "¿Anoto ": "¿Anoto $5.000 en Kiosco desde Galicia?",
        "¿Aporto ": "¿Aporto $15.000 a tu meta Fondo de Emergencia desde Galicia?",
        "¿Borro ": "¿Borro $5.000 en Kiosco desde Galicia?",
        "¿Lo borro": "Tenés un gasto de $5.000 en Kiosco. ¿Lo borro?",
        "¿Lo cambio": "¿Lo cambio de $30.000 a $3.000?",
        "¿Cambio ": "¿Cambio Netflix de $9.000 a $12.000?",
        "¿Lo dejo en ": "¿Lo dejo en $3.000 en Kiosco desde Santander?",
        "¿Siempre que digas ": (
            "Listo, lo pasé a Supermercado.\n"
            "¿Siempre que digas _kiosco_ lo pongo ahí?"
        ),
        "¿Paso ": "¿Paso $20.000 de Galicia a Santander?",
        "¿Ya la pagaste": "Factura de Edenor: $45.000, vence el 9/12. ¿Ya la pagaste?",
        "¿Ya pagaste ": (
            "Factura de ABL en 2 cuotas de $10.000.\n"
            "¿Ya pagaste la primera?"
        ),
        "¿La doy de baja": "Tenés Netflix ($9.000 por mes). ¿La doy de baja?",
        "¿Doy de baja ": "¿Doy de baja Netflix ($9.000 por mes)?",
        "¿Querés sumar otra": "Ya tenés Netflix ($9.000 por mes). ¿Querés sumar otra?",
        "¿Creo ": "¿Creo la cuenta Brubank con $50.000?",
        "¿La creo": "Mercado Pago no tiene cuenta en dólares. ¿La creo?",
        "¿La plata que ya ": "¿La plata que ya juntaste para Viaje está en Galicia · Ahorro?",
        "¿Lo divido": "Cena: $60.000.\n¿Lo divido con Juan y Ana: $20.000 cada uno?",
        "¿Cobrás ": "Ahora tengo Sueldo: el 5 de cada mes.\n¿Cobrás entre el 1 y el 10?",
        "¿Ya no cobrás ": "¿Ya no cobrás esto: Sueldo, el 5 de cada mes?",
        "¿Ya cobraste?": (
            "Listo, anoté $5.000 en Kiosco desde Galicia.\n"
            "¿Ya cobraste? Si querés, contame: _cobré 850 mil ayer_."
        ),
        "¿Es un adelanto ": "¿Es un adelanto de sueldo de $50.000?",
        "¿Querés que arranque ": (
            "Ahora tu mes arranca el 15 de cada mes.\n"
            "¿Querés que arranque cuando cobrás?"
        ),
    }
    assert set(ejemplos_por_comienzo.keys()) == set(SI_NO)

    for comienzo, txt in ejemplos_por_comienzo.items():
        res = armar_interactivo(txt)
        assert res == {
            "type": "button",
            "body": {"text": txt},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": "k5|si", "title": "Sí"}},
                    {"type": "reply", "reply": {"id": "k5|no", "title": "No"}},
                ]
            },
        }, f"Falló para comienzo {comienzo!r}"

    # Ambigüedad suscripción vs gasto suelto (D18)
    txt_amb = "¿Spotify lo pagás todos los meses?"
    res_amb = armar_interactivo(txt_amb)
    assert res_amb is not None and res_amb["type"] == "button"
    assert [b["reply"]["id"] for b in res_amb["action"]["buttons"]] == ["k5|si", "k5|no"]

    # Lote con viñetas después de la pregunta
    txt_lote = (
        "¿Anoto estos 3 gastos desde Galicia?\n"
        "- $1.000 en Kiosco\n"
        "- $2.000 en Farmacia\n"
        "- $3.000 en Supermercado"
    )
    res_lote = armar_interactivo(txt_lote)
    assert res_lote is not None
    assert res_lote["type"] == "button"
    assert res_lote["body"]["text"] == txt_lote
    assert [b["reply"]["title"] for b in res_lote["action"]["buttons"]] == ["Sí", "No"]

    # Factura con línea "Sí: ..."
    txt_fac = (
        "Factura de Edenor: $45.000, vence el 9/12. ¿Ya la pagaste?\n"
        "Sí: la anoto como gasto de hoy desde Galicia."
    )
    res_fac = armar_interactivo(txt_fac)
    assert res_fac is not None
    assert res_fac["type"] == "button"
    assert res_fac["body"]["text"] == txt_fac


def test_sb5_preguntas_abiertas_y_mensajes_sin_pregunta_dan_none():
    """SB.5: preguntas abiertas, listados y confirmaciones van como texto (None)."""
    casos = [
        "¿A cuánto compraste o cuántos pesos pagaste?",
        "¿Cuántos pesos te cobraron?",
        "¿A qué otra cuenta lo pasaste?",
        "Tus metas:\n- Viaje: $10.000 de $50.000 (20%)",
        "Listo, anoté $5.000 en Kiosco desde Galicia.",
    ]
    for txt in casos:
        assert armar_interactivo(txt) is None, f"Debió devolver None para {txt!r}"


def test_sb6_que_era_tres_botones():
    """SB.6: registro con TEXTO_PREGUNTA_COBRO al final sale con 3 botones y cuerpo acortado."""
    texto = (
        "Listo, anoté un ingreso de $25.000 en Galicia (Cobros de personas).\n"
        f"{TEXTO_PREGUNTA_COBRO}"
    )
    res = armar_interactivo(texto)
    assert res == {
        "type": "button",
        "body": {
            "text": (
                "Listo, anoté un ingreso de $25.000 en Galicia (Cobros de personas).\n"
                "¿Qué era?"
            )
        },
        "action": {
            "buttons": [
                {"type": "reply", "reply": {"id": "k5|op|1", "title": "Me pagaron"}},
                {"type": "reply", "reply": {"id": "k5|op|2", "title": "Reintegro"}},
                {
                    "type": "reply",
                    "reply": {"id": "k5|op|3", "title": "Pasó por mi cuenta"},
                },
            ]
        },
    }


def test_sb7_total_o_cada_cuota():
    """SB.7: pregunta de total o cada cuota produce 2 botones exactos."""
    texto = "¿Los $90.000 son el total o cada cuota?"
    res = armar_interactivo(texto)
    assert res == {
        "type": "button",
        "body": {"text": texto},
        "action": {
            "buttons": [
                {"type": "reply", "reply": {"id": "k5|total", "title": "El total"}},
                {"type": "reply", "reply": {"id": "k5|cuota", "title": "Cada cuota"}},
            ]
        },
    }


def test_sb8_limites_titulos_repetidos_y_linea_ojo():
    """SB.8: cuerpo > 1024 con botones, > 4096 con lista, títulos iguales -> None; Ojo OK."""
    prefijo_1025 = "A" * 1015 + "\n¿Lo anoto?"
    assert len(prefijo_1025) == 1026
    assert armar_interactivo(prefijo_1025) is None

    cuerpo_4097 = "B" * 4090 + "\n¿De qué cuenta salió?"
    texto_lista_larga = f"{cuerpo_4097}\n1. Galicia\n2. Santander\n3. BBVA\n4. Efectivo"
    assert len(cuerpo_4097) > 4096
    assert armar_interactivo(texto_lista_larga) is None

    # Dos opciones distintas que al cortarse en 23 chars quedan con el mismo título
    txt_dups = (
        "¿De qué cuenta salió?\n"
        "1. Cuenta Corriente Banco Uno\n"
        "2. Cuenta Corriente Banco Dos"
    )
    assert armar_interactivo(txt_dups) is None

    # Línea "Ojo:" al final después de "¿Lo anoto?"
    txt_ojo = (
        "¿Lo anoto?\n"
        "Ojo: es de antes del 10/11: cuenta en el mes, pero no cambia tu saldo."
    )
    res_ojo = armar_interactivo(txt_ojo)
    assert res_ojo is not None
    assert res_ojo["type"] == "button"
    assert res_ojo["body"]["text"] == txt_ojo
    assert [b["reply"]["id"] for b in res_ojo["action"]["buttons"]] == ["k5|si", "k5|no"]


def test_sb9_buzon_envia_interactivo_y_conserva_texto_original(monkeypatch):
    """SB.9: buzon_de_respuesta manda type interactive y _enviar_registrado recibe texto entero."""
    post_calls: list[dict] = []
    reg_calls: list[tuple[dict, str]] = []

    monkeypatch.setattr(salientes_wpp_service, "salientes_hoy", lambda h: 0)
    monkeypatch.setattr(salientes_wpp_service, "registrar_saliente", lambda **kw: None)

    def _fake_post(payload, **kwargs):
        post_calls.append(payload)
        return ResultadoMeta(ok=True, http_status=200, wamid_meta="wamid.sb9")

    monkeypatch.setattr(whatsapp_service, "_post_meta", _fake_post)

    orig_enviar_reg = whatsapp_service._enviar_registrado

    def _spy_enviar_reg(numero, payload, **kwargs):
        reg_calls.append((payload, kwargs["texto"]))
        return orig_enviar_reg(numero, payload, **kwargs)

    monkeypatch.setattr(whatsapp_service, "_enviar_registrado", _spy_enviar_reg)

    propuesta = "¿Anoto $5.000 en Kiosco desde Galicia?"
    with whatsapp_service.buzon_de_respuesta("5491100001111"):
        whatsapp_service.enviar_whatsapp("5491100001111", propuesta)

    assert len(post_calls) == 1
    assert post_calls[0]["type"] == "interactive"
    assert post_calls[0]["interactive"]["type"] == "button"
    assert len(reg_calls) == 1
    assert reg_calls[0][1] == propuesta

    # Menú con cuerpo recortado: _enviar_registrado recibe texto completo con las opciones
    post_calls.clear()
    reg_calls.clear()
    menu = "¿De qué cuenta salió?\n1. Galicia\n2. Efectivo\n3. Mercado Pago"
    with whatsapp_service.buzon_de_respuesta("5491100001111"):
        whatsapp_service.enviar_whatsapp("5491100001111", menu)

    assert len(post_calls) == 1
    assert post_calls[0]["type"] == "interactive"
    assert post_calls[0]["interactive"]["body"]["text"] == "¿De qué cuenta salió?"
    assert len(reg_calls) == 1
    assert reg_calls[0][1] == menu

    # Registro sin pregunta sale como texto
    post_calls.clear()
    reg_calls.clear()
    confirmacion = "Listo, anoté $5.000 en Kiosco desde Galicia."
    with whatsapp_service.buzon_de_respuesta("5491100001111"):
        whatsapp_service.enviar_whatsapp("5491100001111", confirmacion)

    assert len(post_calls) == 1
    assert post_calls[0]["type"] == "text"
    assert post_calls[0]["text"]["body"] == confirmacion
    assert reg_calls[0][1] == confirmacion


def test_sb10_reintento_texto_ante_400_y_sin_reintento_ante_500(monkeypatch):
    """SB.10: 400 en interactivo reintenta 1 vez como texto; 500 no reintenta."""
    monkeypatch.setattr(salientes_wpp_service, "salientes_hoy", lambda h: 0)
    monkeypatch.setattr(salientes_wpp_service, "registrar_saliente", lambda **kw: None)

    calls_400: list[dict] = []

    def _post_400_luego_200(payload, **kwargs):
        calls_400.append(payload)
        if len(calls_400) == 1:
            return ResultadoMeta(
                ok=False, http_status=400, codigo_error_meta=131009, motivo="rechazado_meta"
            )
        return ResultadoMeta(ok=True, http_status=200, wamid_meta="wamid.fallback")

    monkeypatch.setattr(whatsapp_service, "_post_meta", _post_400_luego_200)

    propuesta = "¿Anoto $5.000 en Kiosco desde Galicia?"
    with whatsapp_service.buzon_de_respuesta("5491100001111"):
        whatsapp_service.enviar_whatsapp("5491100001111", propuesta)

    assert len(calls_400) == 2
    assert calls_400[0]["type"] == "interactive"
    assert calls_400[1]["type"] == "text"
    assert calls_400[1]["text"]["body"] == propuesta

    # Ante 500 NO hay segunda llamada
    calls_500: list[dict] = []

    def _post_500(payload, **kwargs):
        calls_500.append(payload)
        return ResultadoMeta(ok=False, http_status=500, motivo="error_meta_5xx")

    monkeypatch.setattr(whatsapp_service, "_post_meta", _post_500)

    with whatsapp_service.buzon_de_respuesta("5491100001111"):
        whatsapp_service.enviar_whatsapp("5491100001111", propuesta)

    assert len(calls_500) == 1
    assert calls_500[0]["type"] == "interactive"


def test_sb11_texto_mayor_4096_se_parte_sin_interactivo(monkeypatch):
    """SB.11: texto de más de 4.096 caracteres con pregunta al final se parte todo como texto."""
    monkeypatch.setattr(salientes_wpp_service, "salientes_hoy", lambda h: 0)
    monkeypatch.setattr(salientes_wpp_service, "registrar_saliente", lambda **kw: None)

    post_calls: list[dict] = []

    def _fake_post(payload, **kwargs):
        post_calls.append(payload)
        return ResultadoMeta(ok=True, http_status=200, wamid_meta=f"wamid.p{len(post_calls)}")

    monkeypatch.setattr(whatsapp_service, "_post_meta", _fake_post)

    lineas = ["- $1.000 en Kiosco desde Galicia"] * 135
    texto_largo = "Resumen de movimientos del mes:\n" + "\n".join(lineas) + "\n¿Lo anoto?"
    assert len(texto_largo) > 4096

    with whatsapp_service.buzon_de_respuesta("5491100001111"):
        whatsapp_service.enviar_whatsapp("5491100001111", texto_largo)

    assert len(post_calls) >= 2
    assert all(p["type"] == "text" for p in post_calls)
