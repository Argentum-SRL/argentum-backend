# Reglas del backend: motor y números (detalle)

Copia textual de lo que decía CLAUDE.md hasta el 15/12/2026, ordenada por tema (paso fase_ahorro_c_back). Se lee solo cuando el paso toca este tema. Si algo de acá choca con CLAUDE.md, manda CLAUDE.md. Un plan con fecha nombrado acá es viejo: el plan vigente es claude/PLAN_VIGENTE.md del Project.

### Reglas del motor
- Qué es gasto y qué es ingreso lo decide solo app/services/definiciones_service.py. Ningún otro archivo filtra gastos o ingresos por su cuenta.
- El saldo oficial de una billetera es conciliacion_service.calcular_saldo_teorico (incluye rendimientos y ajustes de saldo). Un movimiento mueve el saldo solo si está confirmado, no es de crédito y su fecha es hoy o anterior (transaccion_service._afecta_saldo).
- Los ajustes de "Actualizar saldo" (solo web) viven en la tabla ajustes_saldo (app/services/ajuste_saldo_service.py): mueven el saldo y nunca son gasto ni ingreso. Cada control queda guardado, aunque no haya diferencia, y su historia mide la cobertura.
- Las billeteras de inversión (es_inversion) quedan fuera de todo número: lo cargado en ellas no es gasto ni ingreso.
- Las cuentas las hace siempre el sistema; la IA solo entiende y redacta.
- Puerta única del saldo (Bloque D, 22/10/2026): solo app/services/saldo_billetera_service.py escribe saldo_actual, saldo_inicial, fecha_saldo y fecha_ultimo_control (lo controla tests/test_saldo_puerta_estatica.py). Para mover saldo: aplicar_impacto_saldo(billetera, impacto, fecha) (bloquea la fila solo) o las funciones con nombre registrar_control_en_saldo, revertir_control_en_saldo y aplicar_rendimiento_en_saldo. Si una operación toca dos billeteras, primero bloquear_billeteras(db, [ids], usuario_id) con las dos juntas (orden fijo por id; hace flush antes de leer porque la sesión tiene autoflush=False).
- Foto del saldo (D-H3): fecha de la foto = la mayor entre la fecha del saldo (si tiene punto de partida) y el último "Actualizar saldo" (billeteras.fecha_ultimo_control). Lo anterior a la foto va a saldo_inicial; lo demás, a saldo_actual. Con un control cargado la fecha del saldo ya no se mueve (422). Un rendimiento con fecha futura da 400. Una cuota hija sin crédito que movió el saldo cuenta en el teórico y su cuota cuenta como pagada.
- Vigilancia: el job vigilar_deriva_saldos (05:30, app/services/deriva_saldo_service.py) avisa por mail al admin cuántas billeteras tienen saldo guardado distinto del teórico, sin datos de usuarios.
- Deuda que sigue (Bloque E): PeriodoPresupuesto.monto_usado y Meta.monto_actual son acumulados aparte del cálculo y no coinciden siempre con él (las compras con crédito no tocan monto_usado). Código nuevo: leer lo usado de un presupuesto con calcular_gasto_en_periodo.
- "Hoy" se calcula con app/utils/fecha.py (hoy_argentina). Todo monto que ve el usuario pasa por app/utils/formato.py (formatear_monto).

### Punto de partida del saldo y tipos de números (fase_saldo_punto_partida)
- **Punto de partida**: El saldo inicial es una foto fechada (`fecha_saldo`), no un movimiento ni un ingreso. Una billetera con saldo inicial 0 se crea sin punto de partida (`tiene_punto_partida=False`): todo movimiento suma o resta sin importar su fecha. Con saldo > 0 (`tiene_punto_partida=True`), rige la fecha de saldo (`fecha_saldo_efectiva`): movimientos con fecha igual o posterior impactan en `saldo_actual`; movimientos anteriores no mueven `saldo_actual` y solo descuentan de `saldo_inicial`. Desde el paso VA (D-FS, 09/12/2026) el usuario no elige ni mueve la fecha del saldo: el punto de partida es el día del alta (un plazo fijo conserva su fecha de constitución) y para alinear con el banco está "Actualizar saldo". Ya no existen fecha_saldo_service, mover_fecha_saldo ni las rutas /billeteras/{id}/fecha-saldo; las billeteras viejas conservan su fecha.
- **Tres tipos de números**:
  1. *Historia*: Lo que realmente ocurrió (movimientos registrados). El saldo inicial nunca es ingreso, sueldo ni ahorro ni entra en ingreso habitual, gasto típico, tasa de ahorro, patrones, presupuestos ni balance del ciclo.
  2. *Plata de hoy*: Dinero disponible ahora (`saldo_actual`), calculado como foto inicial más movimientos desde la fecha de saldo (o todos si no tiene punto de partida), más rendimientos y ajustes.
  3. *Proyecciones*: Flujo futuro a partir del saldo actual considerando compromisos futuros y pagos programados.
- **Avisos de saldo en WhatsApp**:
  - Máximo una sola línea por mensaje del bot (< 90 caracteres).
  - Dato primero: avisa únicamente si hay movimientos confirmados con fecha anterior a la fecha de saldo de billeteras con punto de partida (nunca con crédito ni billeteras sin punto de partida).
  - Textos concisos y directos: "Ojo: es anterior a tu saldo de «...» (dd/mm) y no lo modifica."

### Servicios del motor (app/services/)
- definiciones_service, ingreso_habitual_service, compromisos_service, conciliacion_service, datos_motor_service, perfil_financiero_service, resumen_tarjeta_service, pago_resumen_service, tarjeta_service.

### Escrituras
- transaccion_service (crear_transaccion, actualizar, eliminar, confirmar_transaccion_ia), transferencia_service, meta_service, pago_resumen_service, cuotas_service, rendimiento_billetera_service, ajuste_saldo_service.
- Toda operación que escribe recibe commit: bool = True. Con commit=False hace flush y nunca commit. Una operación que llama a otra le pasa commit=False. Los recálculos derivados (perfil) van después del commit y no pueden deshacer la operación.
- Idempotencia (Bloque D, 24/10/2026): las 7 rutas que mueven plata (POST /transacciones, /transferencias, /tarjetas/{id}/pagar, /goals/{id}/movimientos, /grupos-cuotas/{id}/prepagar, /billeteras/{id}/rendimiento y /billeteras/{id}/ajustes) llaman a idempotencia_service.ejecutar con su servicio en commit=False. Si el pedido trae Idempotency-Key, la misma clave con la misma ruta y el mismo cuerpo devuelve la respuesta guardada sin volver a operar; con otra ruta u otro cuerpo da 422. La fila de claves_idempotencia va en la misma transacción que la operación (si falla, no queda nada) y se borra a las 24 horas (job limpiar_tokens). Sin encabezado todo funciona como antes. Una ruta nueva que mueva plata sigue el mismo patrón.

### Dashboard y Disponible libre (fase_dash_ciclo)
- Las cards del dashboard web muestran lo que pasa en el ciclo actual del usuario (del inicio al fin del ciclo). "Disponible libre" resta exactamente los compromisos impagos de "Próximos pagos" sin recortar (app/services/pagos_proximos_service.py). El disponible es uno solo: pagos_proximos_service.calcular_disponible_libre. contexto_financiero_service._calcular_saldo_disponible_sync lo envuelve para WhatsApp, el contexto de la IA, tools y "¿Me lo puedo permitir?". dashboard_service.calcular_saldo_disponible_ciclo_actual no tiene llamadas (código muerto, se borra en el Bloque E).
- El pago de un resumen cubre solo su moneda (si es un pago pesificado de dólares con pesos, cubre dólares y deja pendiente lo de pesos).
- Una suscripción con tarjeta cuenta en próximos pagos y en el disponible libre solo si el resumen en que cae su próximo cobro vence dentro del ciclo.

### Presupuestos y metas (fase_ea_presupuestos)
- **Fuente única del usado**: `presupuesto_service.uso_periodo` y `presupuesto_service.uso_actual` son los únicos lectores del gasto de un presupuesto (usando `calcular_gasto_en_periodo(..., hoy=...)`). `UsoPeriodo` expone `calculado`, `mostrado` (recortado a 0 si el período tiene más reintegros que gastos, D-P8), `supera_limite` y `porcentaje`.
- **Columnas sin uso**: `periodos_presupuesto.monto_usado` y `superado` quedan sin lecturas ni escrituras (se eliminarán al reconciliar modelos). Nadie lee `monto_usado_actual`.
- **Un solo camino de aviso**: `verificar_alertas_presupuesto(db, presupuesto, periodo, usado, commit=True, enviar_whatsapp_ya=True)` centraliza las notificaciones de umbral 1 (`PRESUPUESTO_LIMITE`) y 100% (`PRESUPUESTO_AGOTADO`) con grupo `presupuestos/{id}/{periodo.id}/{tipo}`, tanto al registrar egresos (las compras con crédito en 1 pago avisan cuando vence su cuota o al pagar el resumen antes) como en `_job_notificaciones_presupuestos` (`enviar_whatsapp_ya=False`).
- **Período único**: restricción única `uq_periodos_presupuesto_presupuesto_inicio` sobre `(presupuesto_id, fecha_inicio)` (migración `a6b7c8d9e0f2`). Toda creación de período pasa por `asegurar_periodo` con `on_conflict_do_nothing`.
- **Metas**: `meta_service.recalcular_acumulado(db, meta)` es el único punto que escribe `Meta.monto_actual` como suma redondeada movimiento por movimiento (`ROUND_HALF_UP`) y actualiza el estado (`ACTIVA`/`COMPLETADA`, respetando `PAUSADA`). Toda meta nueva arranca en 0.

### Reglas únicas (fase_eb_reglas)
- **Pesificación con el vendedor del día del pago**: `pesificacion_service.cotizacion_pesificacion(db, fecha_pago, vencimiento)` usa el dólar oficial vendedor de `fecha_pago` (o hoy) topeado en `vencimiento`; la usan `pagar_resumen_tarjeta`, `simular_pesificacion` y `calcular_resumen_actual`.
- **Monto de cuota**: `app/utils/cuotas.py` (`monto_efectivo_cuota` y `monto_efectivo_cuota_sql`) es el único lector del monto de una cuota en `app/` (fuera de modelos, esquemas e importación).
- **Redondeo de cuotas**: `total_financiado` y `monto_base` se redondean a centavos con `ROUND_HALF_UP`, ajustando la diferencia en la última cuota.
- **Dashboard con una sola lista de pagos**: `get_dashboard_resumen` arma `proximos_pagos_completos` una sola vez y toma `disponible_real` del resultado de `calcular_disponible_libre`. Se eliminó `calcular_saldo_disponible_ciclo_actual`.
- **Excepts sin tragar en silencio**: en los servicios de plata, todo `except` lanza, registra con `logger` o lleva comentario `# Se ignora:`.
- **Gastos hormiga y calculadora**: `_gastos_hormiga` en `notificacion_scheduler_service` excluye espejos de reintegro (`reintegro_de_id` nulo) del conteo manteniendo el total neto; `calcular_conveniencia_cuotas` usa `tna_a_mensual` (`app/utils/tasas.py`) y aplica el umbral del 1% y el signo del saldo final invertido cuando hay billetera de inversión.
- **Pago parcial del resumen**: el pago cancela primero los saldos de resúmenes anteriores, que conservan lo que les falta; el saldo nuevo es solo lo impago de las compras del resumen pagado. Cada pago baja la deuda exactamente en su monto. Si las devoluciones superan a las compras, la diferencia también baja los saldos anteriores. Una compra cargada tarde en un resumen pagado en parte se suma a lo que se paga.
- **Pesos y dólares de un resumen, siempre por separado** (28/12/2026): `tarjeta_service.obtener_detalle_resumen_vencimiento` da los montos en `por_moneda` y nunca los suma. Los avisos (vence hoy, sin pagar, web y WhatsApp) dicen los dos con `formatear_montos` ("$50.000 y US$200"). Pagar una moneda, entera o en parte, corta los avisos de esa moneda; el aviso sigue por la otra hasta que se pague. "Lo que viene" (`calcular_presion_futura`) junta por tarjeta y por moneda de la compra. Editar una compra con tarjeta en dólares no exige que la cuenta de la tarjeta sea en dólares, igual que al crearla.
- **Borrar un pago del resumen**: vuelve a la deuda justo ese pago; los pagos posteriores que dependían de él se deshacen y se vuelven a aplicar por su monto, del resumen más viejo al más nuevo (deshacer_pago_resumen y reaplicar_pagos).
- **Borrar o cancelar una compra que ya entró en un pago del resumen**: si ese pago cubrió solo una parte (dejó un saldo) o la compra se lleva un reintegro que el pago ya había descontado, se deshacen ese pago y los que dependían de él y se vuelven a aplicar sin la compra (`pago_resumen_compra_service`). La deuda queda en lo comprado menos lo pagado y la cuenta no se mueve. Con el resumen pagado entero la deuda no cambia: lo que sobra del pago no se usa en otro resumen.
- **Editar un pago del resumen**: si cambia el monto, el pago y los que dependían de él se deshacen y se vuelven a aplicar; si el total nuevo supera lo que se debía, lo demás queda como diferencia vinculada (`pago_origen_id`, cargos del banco si no se elige) igual que al cargar; si baja, la diferencia se achica o se borra; la diferencia queda en el pago que se edita, no en los posteriores. Es solo lo que sobra por esa suba: lo que ya sobraba, en ese pago o en otro (por ejemplo, porque se borró una compra ya pagada), no se suma, y si todavía se debe algo que esos pagos cubren, se aplica ahí. `monto_total_pago` es el total con la diferencia y `monto` solo es el del movimiento. La descripción, la categoría y la cuenta no tocan la deuda (`pago_resumen_editar_service`).
- **Aviso de presupuesto al pagar, editar o borrar un pago**: lo que un pago hace contar antes de vencer (compras en un pago y cuotas) avisa una sola vez, con el pago ya como queda (`avisar_compras_adelantadas`). Aplicar o rehacer pagos nunca avisa: `ver_pago` y las cuentas de `repartir_monto` se deshacen, pero un WhatsApp ya mandado no.
- **Editar un pago en dólares hecho con pesos**: mientras sigue en pesos, cambiar `monto_original` rehace la deuda en dólares, actualiza `cotizacion_aplicada` (4 decimales) y reemplaza los dólares en la descripción si no cambió (cambiar solo los pesos actualiza la cotización sin tocar la deuda ni la percepción); pasarlo a `moneda_original` limpia los campos de conversión, rehace la deuda contra el `monto_original` viejo y borra la percepción vinculada. En ambos casos nunca crea diferencia y si los dólares superan lo que se debía devuelve 400.

### Cuotas y tasas (fase_ec1_cuotas_tna)
- `grupos_cuotas.tasa_interes` es TNA en % (migración `e7f8a9b0c1d2`). La conversión a mensual se hace únicamente con `tna_a_mensual` (`app/utils/tasas.py`).
- La cuenta de cuotas (valor de cuota, total financiado, última cuota y amortización francesa) se realiza exclusivamente en `calcular_plan_cuotas` (`app/utils/cuotas.py`).
- Endpoint GET `/grupos-cuotas/simular` para la simulación unificada de cuotas requerida por el front.

### Reintegros (fase5c, 21/10/2026)
- Un reintegro recibido es una transacción espejo: EGRESO con monto NEGATIVO, misma categoría, subcategoría, billetera, medio de pago y tarjeta que la compra, fecha = día en que llegó la plata, reintegro_de_id = la compra (app/services/reintegro_service.py). Sin crédito mueve el saldo con aplicar_impacto_saldo; con crédito crea padre, grupo de 1 cuota y cuota hija negativa en el primer resumen sin pago confirmado desde esa fecha.
- Al cambiar la categoría o la subcategoría de la compra, el reintegro y la parte que devolvió otro la siguen, en débito, en un pago y en cuotas (`llevar_categoria_a_reintegros`). El que tiene otra categoría que la compra se cambió a mano y no se toca. Cambiar una cuota suelta de varias no los mueve.
- Pendiente = reintegro_esperado sin espejo: no suma en ningún número. Aviso web a los 30 días (notificar_reintegros_pendientes, dentro de _job_vencimientos_tarjetas).
- El reintegro cuenta en el mes en que llega (como YNAB): si llega en otro período que la compra, ese período puede quedar con usado negativo en un presupuesto.
- Los espejos no cuentan para patrones ni para el clasificador. Desde fase_f1_devoluciones cada espejo es su propia fila en el historial y en Últimos movimientos, y la compra muestra su monto completo. tipo_espejo separa "reintegro" (reintegro o devolución de la compra, por el mismo medio de pago; en cuotas, crédito en un pago y las cuotas siguen) de "parte" (¿Qué es esta plata? → Me devolvieron parte de un gasto: la plata que entró pasa a ser un espejo del gasto en la billetera donde entró). Borrar la compra borra sus espejos "reintegro" y devuelve los "parte" a ingreso. Por WhatsApp, deshacer una compra con espejos lo avisa en la propuesta y borra todo con eliminar_transaccion; un espejo no se corrige por WhatsApp; en las consultas de gastos los espejos restan pero no cuentan como movimientos. Por WhatsApp (fase_f2b_wpp_reintegros, app/routers/whatsapp/reintegro_wpp.py), «me devolvieron 25000 del súper» o «me llegó el reintegro del súper» busca la compra en pesos por descripción o subcategoría con los filtros de gastos_para_vincular: con una sola la registra directo con registrar_o_actualizar_reintegro; con varias pregunta cuál con una lista numerada; sin monto usa el reintegro esperado; una compra con reintegro ya recibido no se ofrece. «Borrá eso» la deja como estaba (pendiente si estaba pendiente).
- Si un reintegro con tarjeta ya entró en un resumen pagado, la compra recuerda el pago (`reintegro_pago_id`), dónde quedó (`reintegro_resumen`: `'pagado'` o `'siguiente'`) y en qué vencimiento estaba (`reintegro_vencimiento`, que puede ser anterior al del pago si ese pago cubrió un resumen atrasado): quitarlo, pasarlo a pendiente o cambiarlo lo mantiene en ese resumen pagado salvo que la persona elija pasarlo al siguiente (y puede volverlo).

### ¿Qué es esta plata? y Pasó por mi cuenta (fase_f1_devoluciones)
- `que_es_plata_service` centraliza la gestión de devoluciones vinculadas a gastos (`gastos_para_vincular`, `responder`, `revertir_parte`).
- Dos rutas en `/transacciones`: `GET /gastos-para-vincular` y `POST /{transaccion_id}/que-es-esta-plata` (con idempotencia).
- La subcategoría "Pasó por mi cuenta" (en categorías "Otros" de egreso y de ingreso) no es gasto ni ingreso y la excluye exclusivamente `definiciones_service`.
- Por WhatsApp, cuando un mensaje registra un solo cobro en Cobros de personas, el aviso de una línea es «¿Qué era? 1) Me pagaron 2) Me devolvieron parte de un gasto 3) Solo pasó por mi cuenta» y la respuesta (app/routers/whatsapp/que_es_plata_wpp.py, paso 2.05 de etapa_handlers) llama a que_es_plata_service.responder; el 2 lista hasta 5 gastos de gastos_para_vincular.

### ¿Cómo llegás a fin de mes? (fase_h2a_tarjeta_fin_de_mes)
- Un solo número de plata libre en el inicio (el Disponible libre); el rango se calcula al fin del ciclo sumando los cobros regulares que caen dentro del ciclo; la tarjeta aparece solo con estado "completo"; la línea "Hasta tu cobro..." solo si el cobro cae dentro del ciclo; la línea del saldo del ciclo va en la tarjeta de saldo; WhatsApp usa la misma función y sin rango contesta con el libre de hoy.
- **Cobros esperados (`app/services/cobros_esperados_service.py`)**: calcula qué cobros habituales en pesos faltan entrar mediante turnos por fuente, con tolerancia de 7 días (3 si cobra cada 7 días, 6 si cobra cada 14 días). Un cobro adelantado entra en su turno y ya cuenta como cobrado; un turno atrasado se sigue esperando hasta 7 días después y luego deja de sumarse (mientras está atrasado, `libre_hasta_cobro` queda en `None`). Soporta cobros mensuales, quincena (por días del mes o cada 14 días), semana y aguinaldo (30/6 y 18/12, o el día del año anterior si cayó en junio o diciembre). Lo cobrado parcialmente (< 70%) descuenta lo ya recibido y suma solo lo que falta. Quien cobra casi todos los días (5 o más fechas distintas cada 30 días) o sin fechas regulares (3 de cada 4 cobros tienen que caer cerca de su día: a 6 días o menos con un cobro por mes, 3 con dos, 2 con tres) no suma cobros esperados. El turno de un cobro mensual es el día del mes o, si queda tan cerca o más cerca de los cobros reales, el comienzo del ciclo: así quien cobra el primer, el cuarto o el último día hábil no suma un sueldo de más. Una fuente variable de un cobro por mes nunca espera más que lo que suele entrar por ciclo. En `fin_de_mes_textos.py`, con más de un cobro pendiente en el ciclo la tarjeta muestra los `{n}` cobros que faltan; con atraso, la tarjeta (si es uno) y WhatsApp aclaran que el cobro del `{dd/mm}` todavía no entró.
- **Gasto del día a día (`app/services/gasto_cotidiano_service.py`)**: única cuenta del gasto por ciclo (hasta 12 ciclos cerrados) para el rango, el ritmo de la tarjeta y ¿Me lo puedo permitir? de quien cobra en dólares: pesos, sin crédito, suscripciones, cuotas ni deudas. Cada día de un ciclo cerrado va a precios de hoy con `indices_ipc` y `deflactar_monto`; sin índice de ese mes queda como está. El ciclo en curso va como se cargó. Si la inflación cambió algo, la nota del ritmo dice ", a precios de hoy".
- "Ya descontando {monto} en pagos pendientes" es saldo_total menos saldo_disponible de calcular_disponible_libre, lo mismo que total_compromisos de la tarjeta de saldo.

### Pesificación y transferencias (fase_ec2_front_sin_cuentas)
- `calcular_montos_pesificacion` única en `pago_resumen_service.py`.
- `calcular_monto_destino` única en `transferencia_service.py` y `GET /transferencias/simular`.
- `GET /transacciones/sugerencia-pesos` devuelve `cotizacion_tarjeta` y `origen`. Vale el cambio del día en que se pagó (`fecha`), no el de hoy; al editar un movimiento sin cambiarle el día (`transaccion_id`), el de ese mismo movimiento (`origen: "movimiento"`): US$20 con $28.000, US$15 son $21.000. El de un día (`origen: "dia"`) es estimado y la pantalla lo dice.
- Todo redondeo financiero en centavos con ROUND_HALF_UP.

### Datos viejos, contrato de número y pregunta de saldo (fase_g2_saldo_confianza)
- Frescura de datos (`frescura_service`): mide si los datos están viejos usando los días con carga (transacciones manuales/WhatsApp, transferencias internas y ajustes de saldo) en una ventana de 180 días. Umbral adaptativo: mediana + 3 desvíos absolutos medianos (MAD, Leys et al. 2013), con piso de 7 días (menos de 5 intervalos devuelve 7). Condición de datos viejos: estricto (`dias_sin_cargar > umbral`). Los números nunca se ocultan ni se bloquean.
- WhatsApp: aviso breve de una línea al pie de la respuesta a `consultar_saldo` (`linea_frescura_wpp`), exactamente 90 caracteres o menos, sin signos de pregunta, solo si hay datos viejos.
- Contrato del Disponible libre (`contrato_numero_service`): declara valor, base (ciclo), fecha de corte, cobertura (mínima entre billeteras activas no de inversión) y supuestos desde una sola fuente (`contrato_disponible_libre`). Reutiliza el Disponible libre ya calculado por `get_dashboard_resumen` sin recalcularlo ni consultar próximos pagos.
- Pregunta de saldo (`pregunta_saldo_service`): selecciona una billetera activa no de inversión y **no de efectivo (`es_efectivo=False`, decisión permanente 01/12/2026: nunca se pregunta por billeteras de efectivo en el dashboard, solo por las otras)** con 30 días o más sin control (`(hoy - ref).days >= 30`), priorizando mayor uso en los últimos 90 días (mínimo 1 movimiento). "Saltear" pospone la pregunta por 30 días (`pregunta_saldo_pospuesta_hasta = hoy + 30`).

### Naturaleza, billeteras de inversión y reloj de prueba (fase_j4a_reglas_unicas)
- **Naturaleza única (`app/services/definiciones_service.py`)**: `Naturaleza` y
  `naturaleza(tx)` clasifican cualquier movimiento en orden estricto:
  1. `TransferenciaInterna` -> `TRANSFERENCIA`
  2. `es_padre_cuotas` -> `PADRE_CUOTAS`
  3. `es_cuota_hija` -> `CUOTA_HIJA`
  4. `reintegro_de_id` no vacío (`tipo_espejo == "parte"` -> `DEVOLUCION_PARTE`, si no
     `REINTEGRO`)
  5. `pago_origen_id` no vacío -> `CARGO_DE_PAGO`
  6. `pago_resumen_vencimiento` no vacío -> `PAGO_RESUMEN`
  7. `movimiento_meta_id` no vacío (`egreso` -> `APORTE_META`, `ingreso` -> `RETIRO_META`)
  8. `suscripcion_id` no vacío -> `COBRO_SUSCRIPCION`
  8b. `rol_deuda` de la parte de una deuda (7.1 T0) -> `PEDIDO_PRESTADO` (pedido),
     `DEVOLUCION_DEUDA` (devuelto), `PRESTADO` (prestado) o `COBRO_DEUDA` (cobrado); no son
     gasto ni ingreso. El costo y el perdón siguen al punto 9 y cuentan. Detalle en deudas.md.
  9. `tipo` `egreso` -> `EGRESO`; `ingreso` -> `INGRESO`.
- **Rasgos aparte**: `es_espejo(tx)` (`reintegro_de_id` no vacío) y
  `es_devolucion_parte(tx)` (`reintegro_de_id` no vacío y `tipo_espejo == "parte"`).
- **Billeteras de inversión (`definiciones_service.py`)**: puerta única mediante
  `es_billetera_de_inversion(b)`, `cond_billetera_inversion()`,
  `cond_billetera_operativa()` e `ids_billeteras_inversion(db, usuario_id)`.
- **Topes estáticos (`tests/test_j4a_estaticos.py`, solo pueden bajar)**:
  - TS.1 (MÉTODO C fuera de modelos, schemas y dueños): `FILA <= 9` (`TOPE_FILA = 9`),
    `SQL <= 63`.
  - TS.2 (`es_inversion` fuera de archivos exentos): `0`.
- **Reloj de prueba y guardián**: `tests/reloj.fijar_hoy(monkeypatch, fecha)` fija
  `hoy_argentina` y `ahora_argentina` en `app.*`; `ARGENTUM_HOY_PRUEBA=AAAA-MM-DD`
  permite detectar tests que dependen de la fecha real; el guardián en `tests/conftest.py`
  bloquea `SessionLocal` real en todos los tests fuera de `tests/pg`.

### Compra con tarjeta en un pago (23/12/2026)
- Cuenta como gasto cuando vence el resumen, o el día que se paga si es antes (borrar ese pago la devuelve a su vencimiento).
- En la base son dos filas con un `GrupoCuotas` de 1 cuota: el padre (fecha de la compra) nunca cuenta; cuenta su cuota hija. Una compra sin confirmar no cuenta, tampoco cuando vence su cuota (en uno o en varios pagos).
- No es "cuota" ni gasto fijo en consejos, presupuestos ni Análisis (`cond_cuota_de_varias`).
- Lo que se repite se busca por el día de la compra (`es_gasto_por_compra`) y los ids de los padres se pasan a su cuota con `ids_con_su_cuota`.
- **Dónde se ve**: en Transacciones e Inicio siempre es una sola fila. Hasta que cuenta se ve el día de la compra, con "Cuenta el 10/01" (`cuenta_el`), y no suma en ningún total; cuando cuenta se ve ese día, con "Compra del 24/12" (`fecha_compra`). Lo arma `historial_service.listar_movimientos`; la planilla de movimientos de Análisis solo lleva lo que ya cuenta.
- **¿Me lo puedo permitir?**: una compra en un pago que vence en los meses que vienen es el gasto de siempre de ese mes, no una cuota más: solo se descuenta aparte lo que pasa del gasto de un mes común. Da lo mismo pagar con débito que con tarjeta en un pago. El mes común es el gasto variable, más los fijos de un admin y, para quien usa dólares seguido, su gasto en dólares; las suscripciones se comparan aparte contra las suscripciones del mes.
- **Cancelar o prepagar** deja la cuota en cero: una cuota en cero no cuenta, no se ve y no suma en la cantidad de gastos (`cuota_en_cero`). Si se cancela sin haber pagado ninguna cuota, se van también sus reintegros y la parte que pagó otro vuelve a ser un ingreso, igual que al borrar (`quitar_espejos_de_compra`). Cancelar no mueve plata: el reintegro que ya entró a una cuenta queda como ingreso (Otros); borrar la compra sí lo devuelve.
- **Presupuesto elegido** (`presupuesto_id` y `excluir_presupuestos`): la compra, su cuota y sus reintegros van siempre al mismo, se cambie desde donde se cambie, y suma cuando la compra cuenta. En varias cuotas, desde la compra cambian las que faltan pagar y desde una cuota cambia solo esa, igual que la categoría (`igualar_compra_y_cuotas`).
- **Cambiar la tarjeta** sin tocar la fecha no cambia el día de la compra; sin cuotas pagas, el vencimiento sale de ese día con la tarjeta nueva.
- **WhatsApp**: si en el período no hay gastos pero sí compras que cuentan más adelante, lo dice (`comprado_que_cuenta_despues`, textos en D13).
- Un reintegro o una devolución con fecha que todavía no llegó no resta en los totales.
- Al importar un resumen, la compra en un pago y la última cuota guardan su `import_hash`: importar dos veces el mismo resumen no duplica (lo importado antes del 24/12/2026 puede no tenerlo). Con dos compras iguales el mismo día entra la que falta, sin importar cuál se marcó (`codigos_libres`).
- Editar la descripción o la categoría cambia la compra y su cuota juntas (`cuotas_service.igualar_compra_y_cuotas`); borrar la cuota borra la compra completa (con sus reintegros).
- **Suscripciones en dólares en "¿Me lo puedo permitir?"** (8.17, 28/12/2026): se descuentan todos los meses igual que las de pesos (`permitirse_dolares.suscripciones_en_dolares`). Si se cobran en una cuenta o tarjeta en pesos valen lo mismo que al cobrarlas; si se cobran en dólares, el dólar oficial. Sin el valor del dólar se avisa, nunca se dejan afuera. Si cambió de precio o de moneda vale uno solo, el vigente (`compromisos_service.obtener_precio_vigente_memoria`).
- **Presupuesto y reintegro en cuotas** (8.21, 28/12/2026): prepagar conserva el presupuesto elegido (o quedar afuera de todos). Al cambiar la categoría o el presupuesto de una compra en varias cuotas, las pagas quedan donde estaban y lo que se devolvió junto con ellas también; lo demás sigue a la compra (`cuotas_service.espejos_que_siguen`). En un pago cambia todo junto, esté paga o no. La web cambia el presupuesto también desde el detalle de la compra en cuotas (`PATCH` del grupo con `presupuesto_id` y `excluir_presupuestos`).
- **Una compra con tarjeta nunca cuenta antes de su fecha** (8.22 b, 28/12/2026): si el pago del resumen tiene una fecha anterior a la compra, la cuota queda en el día de la compra (`pago_resumen_service._fechar_cuota_pagada`, única que fecha cuotas pagadas). Un reintegro sigue a su compra, no al día en que llegó. La descripción del pago usa los últimos 4 números solo si el nombre de la tarjeta termina en ellos; si no, el nombre entero (8.22 f).
