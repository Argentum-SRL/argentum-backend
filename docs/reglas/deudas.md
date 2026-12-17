# Reglas del backend: deudas (bloque 7.1)

Se lee solo cuando el paso toca deudas. Si algo de acá choca con CLAUDE.md, manda CLAUDE.md. Las reglas de producto (principios P1-P8, contexto argentino y reglas del dominio) están en claude/BASE_CONOCIMIENTO_FINANZAS.md del Project y ningún paso puede contradecirlas. El plan de pasos (T0-T9) está en claude/PLAN_VIGENTE.md.

### Rama
- Todo 7.1 va en la rama deudas de los dos repos, creada desde main el 16/12/2026. A main solo al cierre (T9) con la aprobación de Sebastián. Las migraciones quedan en la rama hasta T9.

### Datos (T0, migración d7b3e9f1a5c8)
- deudas: una deuda que la persona debe (sentido debes) o que le deben (te_deben), con una persona (tipo persona) o una entidad (prestamo, adelanto_sueldo, descubierto). Te deben solo con personas. Puede no tener cuenta (billetera_id nulo). Préstamo y adelanto guardan lo recibido (capital), la cantidad de cuotas, la TNA (estimada, deducida o sin_costo en origen_tasa), la cuota real si se conoce (cuota_informada) y el primer vencimiento. Una persona puede tener fecha_acordada para devolver.
- Un solo saldo por persona: una sola deuda activa por persona, lado y moneda (índice único uq_deudas_persona_activa sobre clave_persona; la clave sale de app/services/deudas/nombres.clave_de_persona).
- movimientos_deuda: alta (nace o crece), pago (baja; con su costo si tiene) y perdon. monto_capital y monto_costo siempre positivos; el costo solo en pagos.
- transacciones.movimiento_deuda_id y transacciones.rol_deuda van juntos (CHECK). Roles: pedido y cobrado son ingreso; devuelto, prestado y costo son egreso; perdon puede ser cualquiera de los dos (CHECK).

### Gasto, ingreso y naturaleza (definiciones_service)
- pedido, devuelto, prestado y cobrado son la parte de la deuda: mueven saldo pero no son gasto ni ingreso (Naturaleza PEDIDO_PRESTADO, DEVOLUCION_DEUDA, PRESTADO y COBRO_DEUDA; condición cond_no_es_parte_de_deuda en condicion_gasto y condicion_ingreso). costo y perdon sí cuentan: el costo va como gasto en Banco > Intereses; lo perdonado, como gasto (o ingreso si te lo perdonan).
- Etiquetas del historial: Te prestaron, Devolviste, Prestaste y Te devolvieron, con su aclaración de que no es gasto ni ingreso.

### Cuentas (app/services/deudas/calculo.py, sin base)
- Préstamo: sistema francés; la cuota pura sale de app/utils/cuotas.calcular_plan_cuotas y la tasa mensual de app/utils/tasas.tna_a_mensual. Sobre el interés de cada cuota va 21% de IVA. Costo = interés + IVA; devolución = el resto. La última cuota cierra el saldo.
- Con la cuota real (primer débito o la que diga la persona) se deduce la TNA por bisección (tna_desde_cuota); si la cuota no pasa de lo recibido, la tasa es 0; si es imposible, None y sigue la estimada.
- Adelanto de sueldo: un solo pago el día del cobro, interés simple por los días + IVA.
- Un pago real se separa con separar_pago: la devolución es la del plan (o todo lo pagado si es menos); el resto es costo.
- Situación en la Central de Deudores por días de atraso: 1 hasta 31, 2 hasta 90, 3 hasta 180, 4 hasta 365, 5 más.

### Tasas (app/services/deudas/tasas.py)
- El job diario de tasas guarda del BCRA (Estadísticas monetarias v4.0) la tasa de préstamos personales (variable 14) y la de adelantos en cuenta corriente (variable 13), fuente bcra_credito. tasa_estimada usa la mediana de los últimos 20 días con dato dentro de 45 días; préstamo y adelanto usan préstamos personales; el descubierto, adelantos. Persona: 0. Sin dato: None (nunca se inventa una tasa). Todo lo que sale de una tasa estimada se muestra "estimado".

### Resumen único (P5)
- app.services.deudas.resumen_deudas es la única fuente de números de deudas: saldo según lo anotado (altas menos pagos y perdón con fecha de hoy o antes; puede quedar negativo y no se corrige), cuotas pagas, atrasadas, días de atraso, situación del BCRA (solo deudas con entidades), lo que falta pagar, totales por moneda (sin convertir; un saldo negativo no resta) y los pagos y cobros de los próximos 30 días con los atrasados. Lo que te deben no se suma a ningún número de plata disponible (P4).
- API de solo lectura: GET /deudas/resumen y GET /deudas/cuota-estimada (préstamo en pesos con la tasa promedio del BCRA).

### Debés (T1)
- Préstamo de banco o billetera (app/services/deudas/altas.py): alcanza con lo recibido y la cantidad de cuotas (P2). Sin primera cuota, vence al mes de recibirlo (hasta un año). Con la cuota real la tasa se deduce (deducida o sin_costo); si no, tasa del BCRA en pesos (estimada); en dólares o sin dato, sin tasa y estimado. entidad_id del catálogo por el nombre o por la cuenta.
- Lo recibido entra a la cuenta como transacción rol pedido (no es ingreso). Sin cuenta, la deuda se anota y no mueve ningún saldo.
- Cuotas que salen solas (programa.py), como las cuotas sin tarjeta: al dar de alta se anota un pago por cada cuota del plan con nota "Débito automático" y, si hay cuenta, dos transacciones: devuelto (no es gasto) y costo (gasto en Banco > Intereses). Con fecha de hoy o anterior mueven el saldo ya; las futuras, con el job de las 00:05 (saldo_programado_service, sin cambios). P1: si la persona no anota nada, la cuota igual queda registrada.
- Atraso: "cuota no pagada" borra el pago de una cuota vencida (devuelve el saldo) y queda atrasada con sus días y la situación del BCRA (resumen). Pagar una cuota atrasada (o la de un préstamo sin cuenta) se anota a mano; lo pagado de más que el plan es costo.
- Cuota real (edicion.informar_cuota_real): deduce la tasa y rearma el plan; los débitos automáticos futuros se vuelven a anotar y los que ya salieron quedan con el monto nuevo (se mueve la diferencia de saldo). Los pagos a mano no cambian de monto, solo se separan de nuevo.
- Persona (Debés): sin interés, un solo saldo por persona y moneda (si ya le debía, crece la misma deuda), fecha para devolver opcional. Devoluciones parciales sin tope: con saldo 0 o negativo queda saldada (P1); si se borra una devolución y vuelve a faltar plata, se reabre (si no hay otra activa con esa persona).
- Adelanto de sueldo: un solo pago el próximo día de cobro (el día en que empieza el mes de la persona, dashboard_service.get_ciclo_fechas, o el que diga, dentro de 3 meses), interés simple por los días + IVA, estimado.
- Cancelar antes: se borran los débitos automáticos posteriores y se paga lo que falta devolver (con monto mayor, la diferencia es costo; con menor, se cierra igual). Borrar la cancelación reabre y vuelve a anotar las cuotas que faltan vencer.
- Borrar un movimiento o la deuda devuelve el saldo que movieron sus transacciones. El único alta no se borra (se elimina la deuda).
- Una transacción de una deuda no cambia monto, fecha, cuenta ni tipo ni se borra desde Transacciones (transaccion_service, TEXTO_DEUDA_EDITAR y TEXTO_DEUDA_ELIMINAR): se hace desde Deudas. Descripción y categoría sí.
- API: POST /deudas/prestamos, /deudas/personas y /deudas/adelantos; GET y PATCH /deudas/{id} (detalle con plan de cuotas: paga, programada, atrasada o pendiente); POST /deudas/{id}/cuota-real, /pagos, /cuotas/{n}/no-pagada y /cancelar; DELETE /deudas/{id}/movimientos/{mov} y /deudas/{id}. Altas, pagos y cancelar aceptan Idempotency-Key. Los servicios frenan con ErrorDeuda (errores.py, textos según REGLAS_TEXTOS_WEB) y el router lo pasa a la respuesta.
- Un préstamo o adelanto con todas las cuotas pagas y nada por devolver ya terminó: no aparece en el resumen (resumen.terminada).

### Te deben (T2)
- Prestar (app/services/deudas/te_deben.py): sale de la cuenta como transacción rol prestado (no es gasto) y queda Te deben. Un solo saldo por persona y moneda: si ya te debía, crece la misma deuda; la fecha para devolver, si viene, reemplaza a la anterior. Sin cuenta, se anota y no mueve saldo.
- Gasto compartido (repartir_gasto): un gasto común pagado desde una billetera (naturaleza egreso, confirmado, sin deuda, sin reintegros; no tarjeta, cuotas, resumen, meta ni suscripción). El gasto baja a tu parte con transaccion_service.actualizar_transaccion (saldo y presupuesto como cualquier cambio) y la parte de cada persona sale de la misma cuenta, el mismo día, como prestado ("Parte de {persona}: {gasto}"), con alta en su deuda (nota "Gasto compartido: {gasto}"). La cuenta queda igual que con el gasto entero. Sin montos, partes iguales entre las personas y vos (los centavos que sobran van a tu parte); con montos, tu parte es lo que queda y tiene que ser mayor a 0 (si pagaste todo por otra persona, es un préstamo). Hasta 20 personas, sin repetir. La API acepta un gasto ya anotado (transaccion_id) o uno nuevo (gasto, que se anota con crear_transaccion en el mismo commit).
- Cobro desde "¿Qué es esta plata?" (cobros.py, opción "Me devolvió plata que me debía"): una plata que entró (ingreso común o parte de un gasto, que primero vuelve a ingreso) pasa a ser la devolución de la persona elegida (deuda_id) o de ese nombre: movimiento de pago y la transacción queda con rol cobrado y sin categoría (no es ingreso). La cuenta no cambia. Si con ese nombre no había nada anotado, se anota lo prestado (nota "Lo prestado no estaba anotado") y queda saldada (P1). De más no se frena. Deshacer: vuelve a ser ingreso en Otros > Cobros de personas y la deuda vuelve a como estaba (si solo tenía lo de ese cobro, se borra).
- que_es_plata_service: la plata de una deuda no se cambia ahí (TEXTO_PLATA_DE_DEUDA) y ningún movimiento de una deuda se ofrece ni se acepta como gasto para vincular.
- Perdonar (perdon.py, solo personas, los dos lados): lo que falta a la fecha pasa a gasto (Te deben) o a ingreso (Debés) en Otros > Regalos, o Ayuda familiar si es de la familia. No mueve plata: con cuenta se anotan dos transacciones del mismo monto, rol perdon (gasto o ingreso) y el cierre de la parte (cobrado o devuelto). Sin cuenta, solo el movimiento. La deuda queda perdonada; borrar el perdón la vuelve a abrir (pagos.actualizar_estado).
- La devolución anotada desde Deudas (POST /deudas/{id}/pagos) sirve para los dos lados: en Te deben entra a la cuenta como cobrado ("Te devolvió {persona}").
- API: POST /deudas/te-deben, /deudas/gastos-compartidos, /deudas/cobros, /deudas/cobros/{transaccion_id}/deshacer y /deudas/{id}/perdonar. Te deben no suma a ninguna plata disponible ni a proyecciones (P4); se integra con Inicio, Análisis (línea propia con signo) y el resto en T4.

### Carpetas e imports
- Modelos en app/models/deuda.py; servicios en el paquete app/services/deudas/ (un módulo chico por responsabilidad, 400 líneas como mucho); router app/routers/deudas.py; esquemas app/schemas/deudas.py; WhatsApp en app/routers/whatsapp/deudas_wpp.py; tests en tests/deudas/ (nombres test_deudas_*).
- Dirección única routers → services → models. Imports absolutos desde app. Fuera del paquete, de sus routers y de su archivo de WhatsApp, solo se importa la puerta pública (from app.services.deudas import resumen_deudas y sus tipos). Lo controla tests/deudas/test_deudas_arquitectura_estatico.py.
- Borrar una cuenta borra deudas, movimientos_deuda y los vínculos de sus transacciones (usuario_service.eliminar_usuario; tests/test_admin_eliminar_cuenta.py).
