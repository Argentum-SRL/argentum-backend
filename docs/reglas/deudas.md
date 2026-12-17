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

### Carpetas e imports
- Modelos en app/models/deuda.py; servicios en el paquete app/services/deudas/ (un módulo chico por responsabilidad, 400 líneas como mucho); router app/routers/deudas.py; esquemas app/schemas/deudas.py; WhatsApp en app/routers/whatsapp/deudas_wpp.py; tests en tests/deudas/ (nombres test_deudas_*).
- Dirección única routers → services → models. Imports absolutos desde app. Fuera del paquete, de sus routers y de su archivo de WhatsApp, solo se importa la puerta pública (from app.services.deudas import resumen_deudas y sus tipos). Lo controla tests/deudas/test_deudas_arquitectura_estatico.py.
- Borrar una cuenta borra deudas, movimientos_deuda y los vínculos de sus transacciones (usuario_service.eliminar_usuario; tests/test_admin_eliminar_cuenta.py).
