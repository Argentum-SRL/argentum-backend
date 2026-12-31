# Argentum backend: núcleo (se lee siempre)

## Cómo responderle a Sebastián (regla n.º 1, 26/10/2026)
Sin explicaciones y sin vueltas. Solo: indicaciones, prompts, pushear o no, comandos completos y decisiones de negocio, siempre en pasos simples. Nada de causas técnicas, diagnósticos ni hallazgos.

## Cómo se usa este archivo (desde el 15/12/2026, fase_ahorro_c)
- Este archivo es lo único que se lee siempre. El detalle de cada tema está en docs/reglas/: se lee solo el archivo del tema que toca el paso.
- Si algo de docs/reglas/ choca con este archivo, manda este archivo. El plan vigente es claude/PLAN_VIGENTE.md del Project de Claude.ai; un plan con fecha nombrado en docs/reglas/ es viejo.
- Reglas fijas de cada paso de Antigravity: D:\Argentum\auditorias\REGLAS_ANTIGRAVITY.md (única copia).
- Una regla nueva se escribe en el archivo de docs/reglas/ de su tema. Acá entra solo si vale para todo el backend.

## Detalle por tema (docs/reglas/)
- motor.md: gasto e ingreso, naturaleza de cada movimiento, saldo y su puerta única, escrituras e idempotencia, dashboard y Disponible libre, presupuestos y metas, reglas únicas, cuotas y tasas de cuotas, reintegros, devoluciones, fin de mes, pesificación, datos viejos.
- whatsapp.md: bot por etapas, costo por mensaje, cola del webhook, textos del bot y de la web, memoria por comercio, duplicados, facturas, suscripciones.
- cuentas.md: varias cuentas dentro de una billetera, apartados, plazo fijo, tasas automáticas y rendimientos, cuotas sin tarjeta, validaciones y avisos de cuentas.
- analisis_consejos.md: Análisis, textos sin tecnicismos, consejos, presupuestos inteligentes, avisos, "Lo que se repite", categorías, Excel de presupuestos, medición de uso.
- plataforma.md: base de datos y migraciones, PC, copia local y producción, pruebas, jobs y costos, cuentas y claves, panel de admin, backups, cuenta demo, lo que ya no existe.
- deudas.md: deudas (7.1): préstamos, deudas con personas, adelanto, descubierto, naturaleza de pedir, prestar, devolver y cobrar, cuentas de cuotas y costo, tasas del BCRA, resumen único, altas, cuotas que salen solas, atrasos y cancelar (Debés, T1), prestar, gastos compartidos, cobros desde "¿Qué es esta plata?" y perdonar (Te deben, T2), descubierto y saldos negativos (T3), deudas en los números de la app (lo que vence, fin de mes, compromisos, ¿me lo puedo permitir?, "Lo que se repite", reintegros y metas sin freno por saldo, T4a), Análisis, proyección, presupuestos, consejos, peso de las cuotas, historial del perdón y exportaciones (T4b), recordatorios de lo que vence por la web y WhatsApp (T5), deudas por WhatsApp sin IA: altas, devoluciones y consultas (T6a), responder a un recordatorio, perdonar, préstamo, dividir un gasto, "¿Qué era?", descubierto y peso de las cuotas (T6b), deudas cerradas para la pantalla (T7a), plan para salir, ¿te falta plata?, atrasos explicados y valor de hoy (T8a), también por WhatsApp (T8b), deudas en la demo, las personas de prueba y la suite (T9) y reglas de carpetas e imports del módulo.
- division.md: división de gastos (7.14): grupos, calculadora rápida, motor del reparto y de los pases, tablas, borrar la cuenta y reglas de carpetas e imports del módulo (D0), grupos, gastos, pases hechos e historial (D1), anotar en mis cuentas, deuda del grupo, guardas y vistas (D2 parte 1), reintegro repartido, de quién puede ser una plata y borrar un grupo (D2 parte 2), elegir si anotar, perdonar, varios medios, parte de transferencia y descuentos/recargos (D2 elige), grupos compartidos con roles, tolerancia, dudas, aprobación y confirmación de pases (D3 parte 1), links, sumarse con cuenta, opciones del grupo, sumar a gastos anteriores, pasar el grupo, salir/liberar con congelado y avisos N22-N31 (D3 parte 2), invitados sin cuenta vía cookie HttpOnly por grupo, Turnstile, esquemas propios, idempotencia por sesión, cabeceras de privacidad y migración a cuenta (D3 parte 3), tarjetas y mes de cada persona (unión con cobros), y ticket por foto, consumos por unidades, lo que nadie marcó y marcar lo mío (D4).
- Textos: REGLAS_TEXTOS_WHATSAPP.md (bot) y REGLAS_TEXTOS_WEB.md (cartelitos y campanita). La copia de REGLAS_TEXTOS_WEB.md del frontend es idéntica: se cambia primero la del backend y se copia.

## Reglas que valen siempre
- Qué es gasto y qué es ingreso lo decide solo app/services/definiciones_service.py (también la naturaleza de cada movimiento y la puerta única de las billeteras de inversión). Ningún otro archivo filtra por su cuenta.
- Saldo: el oficial es conciliacion_service.calcular_saldo_teorico; solo app/services/saldo_billetera_service.py escribe saldo_actual, saldo_inicial, fecha_saldo y fecha_ultimo_control. Nunca se "arregla" un saldo a mano.
- Las billeteras de inversión quedan fuera de todo número. Las cuentas las hace siempre el sistema; la IA solo entiende y redacta, y todo número que escribe se verifica antes de mandarlo.
- "Hoy" sale de app/utils/fecha.py (hoy_argentina). Todo monto que ve el usuario pasa por app/utils/formato.py (formatear_monto). Redondeo de plata a centavos con ROUND_HALF_UP.
- Toda operación que escribe recibe commit: bool = True; con commit=False hace flush y nunca commit. Las rutas que mueven plata usan idempotencia_service (detalle en motor.md).
- WhatsApp: cada mensaje que llega produce como máximo un mensaje saliente; un aviso extra es una línea de 90 caracteres o menos al final de la misma respuesta. Todo texto del bot sigue REGLAS_TEXTOS_WHATSAPP.md y todo texto de la web, REGLAS_TEXTOS_WEB.md: un texto nuevo se escribe primero ahí.
- Ningún texto que ve el usuario usa jerga técnica ni financiera.
- Ningún archivo de más de 1.300 líneas; nunca se juntan líneas para cumplirlo: se parte en archivos.
- Todo cambio de modelo va con su migración (la CI corre alembic check). Las migraciones se aplican a mano a producción antes del push; Railway corre alembic upgrade head al deployar.
- El código de app\ nunca detecta que corre un test ni se comporta distinto durante un test. pyflakes de app\ en 0.
- Tests que cuidan reglas (nunca se tocan ni se les agregan excepciones): test_atomicidad_operaciones, test_cobros_suscripciones_aislados, test_formato_montos, test_whatsapp_motor_unico, test_verificacion_texto_ia, test_permitirse_whatsapp, test_herramienta_paso, test_ajustes_saldo, test_whatsapp_webhook_http.
- En la PC todo lo que lee o escribe la base va con scripts/local/con_base_local.py (copia local en D:\Argentum\base_local, puerto 5433). Producción solo con scripts/local/con_produccion.py, y lo corre Sebastián. Cada paso empieza y termina con scripts/local/paso.py inicio|cierre <paso>.
- Crudos, copias, fotos y archivos temporales van en D:\Argentum\auditorias, nunca dentro de la carpeta de los repos (C:\Users\sebas\OneDrive\Documentos\GitHub: OneDrive está desinstalado y quedó solo el nombre de la carpeta).
- Borrar una cuenta (usuario_service.eliminar_usuario, desde el panel de admin o desde el perfil) borra todo lo de esa persona, incluidas sus billeteras con varias cuentas (contenedores) y los vínculos de metas con cuentas (metas_cuentas). Toda tabla nueva con usuario_id, o colgada de billeteras, metas o tarjetas, se suma ahí y a tests/test_admin_eliminar_cuenta.py en el mismo paso.
- testingadmin es solo para pruebas del motor; para mostrar la app se usa la cuenta demo (demo.argentum@argentum.com).
- Deploy: backend en Railway; frontend en Cloudflare.

## Si trabajás directo en main (colaborador, desde el 16/12/2026)
Vale para Manuel y para cualquier herramienta de IA que use.
- Una vez por PC, desde la carpeta del repo: git config core.hooksPath .githooks. Activa el candado antes de cada push (scripts/ci/candado_push.py: pyflakes de app en 0, ningún .py de más de 1.300 líneas, ningún archivo de claves). La CI corre el mismo candado. En Mac o Linux, además: chmod +x .githooks/pre-push. Prohibidos git push --no-verify y git push --force.
- Antes de pushear: python -m pytest con los tests del tema que tocaste. La CI corre todo en cada push a main; si queda en rojo, se arregla antes de seguir con otra cosa.
- Todo cambio de comportamiento lleva su test. Los tests que cuidan reglas (lista de arriba) no se tocan.
- Migraciones: avisale a Sebastián antes de pushear una. Railway la aplica sola a producción al deployar.
- Ramas: main y, desde el 22/12/2026, division (bloque 7.14, pedido de Sebastián; va a main solo al cierre, con su aprobación). varias-cuentas (16/12/2026) y deudas (bloque 7.1, cerrada con T9) ya están enteras en main; las ramas viejas quedan como tags archivo/*. No crear ramas sin pedido de Sebastián.
- No tocar el .env, producción ni datos reales a mano.
- Antes de cambiar algo, leé el archivo de docs/reglas/ del tema.
