# Reglas del backend: WhatsApp y textos (detalle)

Copia textual de lo que decía CLAUDE.md hasta el 15/12/2026, ordenada por tema (paso fase_ahorro_c_back). Se lee solo cuando el paso toca este tema. Si algo de acá choca con CLAUDE.md, manda CLAUDE.md. Un plan con fecha nombrado acá es viejo: el plan vigente es claude/PLAN_VIGENTE.md del Project.

### WhatsApp
- Saludar con una operación a medias no la cierra: el bot la nombra y la respuesta a la pregunta la sigue completando hasta que vence (fase_6_mantenimiento, 16/12/2026).
- app/routers/whatsapp_ia.py es solo el orquestador. Las etapas están en app/routers/whatsapp/: etapa_entrada, etapa_handlers, etapa_ia, etapa_resolucion, etapa_despacho.
- Manejadores: handlers_confirmaciones, handlers_transferencias, handlers_deshacer, handlers_suscripciones, handlers_menus, handlers_permitirse. Otros módulos: contexto, registro, propuestas, transferencias, metas, deshacer_corregir, confirmaciones, verificacion_texto_ia, marcas, parsers, detectors, db_lookups, enriquecedores, gastos, constantes.
- Todo movimiento se graba con transaccion_service.crear_transaccion(commit=False). Los mensajes salen solo por whatsapp_service.enviar_whatsapp.
- El texto que escribe la IA entra marcado como TextoIA y se verifica antes de mandarlo (verificar_texto_ia): si trae un número que no está en el mensaje del usuario, se reemplaza por un texto fijo.
- Lectura de comprobantes en PDF (fase4c2b1, fase_lectura_documentos): descarga con control de tamaño de metadatos (máximo 10 MB, sin segunda llamada si excede), extracción de texto con pypdf (máximo 6 páginas, mínimo 100 caracteres sin espacios, límite 20.000 caracteres, descifrado con clave vacía). Si viene sin texto (escaneado), se renderizan hasta 3 páginas a JPEG con pypdfium2 (2000 px) y se leen con el lector de fotos (sin verificación contra texto). Con texto, la extracción con Structured Outputs se verifica contra montos (coma o punto decimal, enteros con signo de moneda y total menos saldo anterior) y fechas (dd/mm/aaaa, dd/mm/aa, aaaa-mm-dd y meses en español), aceptando también resultados solo con omitidos o rendimientos.
- Lectura de fotos y archivos de imagen (fase_lectura_documentos): las fotos y los documentos image/* o con extensión de imagen (máximo 10 MB) pasan por imagen_documento.preparar_imagen (giro EXIF, fondo blanco, 2400 px y JPEG). La extracción detecta resumen de tarjeta (RESUMEN_TARJETA), préstamo otorgado (PRESTAMO: contesta cómo anotarlo), total no visible (SIN_TOTAL), la moneda escrita manda (moneda_escrita o el texto del PDF) y, con "$" a secas, la del país (omitiendo otra_moneda), miles de tres decimales, saldo anterior en facturas de servicio (se resta solo si el total lo incluye), día y mes cambiados en el vencimiento, estado de la operación ("Exitosa" vale como "Aprobado"), foto cabeza abajo (la gira y la lee una vez más) y contraparte/sentido en transferencias según el nombre del usuario.
- "¿Me lo puedo permitir?" usa tools_service.calcular_puede_permitirse, la misma función que la web.
- Gasto en dólares desde una billetera en pesos (fase_f2a_wpp_dolares_espejos, app/routers/whatsapp/dolares_desde_pesos.py): un gasto solo (no lote, no crédito) en dólares que sale de una billetera en pesos (la nombrada, o la principal o la única en pesos si no hay billeteras en dólares) se propone en pesos con dolar_service.sugerir_pesos_para_usd, la misma cuenta que la web (oficial del día del gasto + percepción). Antes de confirmar, el usuario puede mandar otro monto en pesos. Se guarda en pesos con monto_original y moneda_original en dólares. En un lote sigue el aviso de que no se pudo.

### Suscripciones
- Catálogo en app/core/catalogo_suscripciones.py y su .json (idéntico al del frontend). Un cobro automático se reconoce por suscripcion_id.

### Memoria por comercio y duplicados
- En WhatsApp, la categoría se busca primero en la memoria por comercio del usuario (app/services/memoria_comercio_service.py, tabla memoria_comercios), después en marcas y al final en la IA. La memoria solo se guarda cuando el usuario responde que sí a "¿Siempre así?", y los movimientos anteriores solo cambian si el usuario lo confirma. Por WhatsApp, la pregunta llega después de confirmar una corrección de categoría.
- Los duplicados se buscan con app/services/duplicados_service.py: mismo monto y medio de pago, fechas a 10 días o menos y, si pasan más de 3 días, misma descripción.

### Facturas pendientes y marcado automático
- Las facturas ingresadas por foto o PDF viven en la tabla `facturas` (app/services/factura_service.py). Al registrar un egreso (que no sea cuota hija), se busca una factura pendiente con mismo monto, moneda, en ventana de fechas (llegada a vencimiento + 10 días) y coincidencia de subcategoría, categoría (distinta de "Otros") o clave de comercio. Si hay exactamente una candidata, se marca pagada automáticamente vinculando transaccion_id. Al eliminar la transacción, la factura vuelve a pendiente.
- Flujo WhatsApp para facturas con vencimiento (fase4c2b2b): Al recibir foto o PDF de factura con vencimiento, la propuesta pregunta '¿Ya la pagaste?'. Con 'sí' se anota el gasto del primer vencimiento y las cuotas restantes se guardan como facturas pendientes en la web. Con 'no' se anotan como facturas pendientes sin crear movimientos. Vencimientos en PDFs no provistos por la IA se extraen determinísticamente del texto si están en ventana válida.

### WhatsApp: costo por mensaje (desde el 01/10/2026)
- Meta cobra cada mensaje que manda el bot dentro de la ventana de 24 horas (1.000 entregados gratis por número por mes, sin acumular). Cada mensaje que llega produce como máximo un mensaje saliente (fase_c_wpp, 22/10/2026): el orquestador abre whatsapp_service.buzon_de_respuesta y todo lo que se manda con enviar_whatsapp a ese número sale junto en un solo mensaje (partes unidas con una línea en blanco). Un aviso extra se agrega con buzon_actual().agregar_aviso (una línea de 90 caracteres o menos, al final; el recordatorio del resumen impago va así, desde recordatorio_impago_wpp.agregar_recordatorio_impago). Nunca mandar avisos como mensaje aparte ni llamar a Meta fuera de whatsapp_service._post_meta.
- Reintentos: solo ante errores de conexión (ConnectError, ConnectTimeout, PoolTimeout); nunca ante timeout de lectura ni 5xx. Cada saliente queda en la tabla mensajes_salientes_wpp (sin texto ni teléfono en claro) con lo que Meta dice que cobró (eventos de estado, pricing.type); tope de 150 salientes por teléfono por día, salvo alertas de seguridad. El Monitor WPP|AI del admin lo muestra en la tarjeta "Mensajes del bot". El aviso de ráfaga y los textos de tope de la IA salen una sola vez por ventana (rate_limit_service.avisar_una_vez).
- En la suite, run_isolated parchea whatsapp_service._enviar_registrado (no enviar_whatsapp) y controla "Envíos por mensaje entrante: máximo 1". comparar_salidas.py --unir-mensajes compara las respuestas unidas.

### Textos del bot de WhatsApp
- Todo mensaje sigue REGLAS_TEXTOS_WHATSAPP.md; todo texto nuevo se escribe primero ahí.
- Controles: reglas_texto_wpp.py, plugin_reglas_texto.py, test_reglas_texto_estatico.py y suite.

Textos de la web (cartelitos y campanita): siguen REGLAS_TEXTOS_WEB.md. Un texto nuevo se
escribe primero en ese archivo. Lo controlan app/core/reglas_texto_web.py y
tests/test_reglas_texto_web*.py en backend, y reglasTextoWeb.ts y textosCartelitos.test.ts.

### Cola de WhatsApp (fase_j3a_cola_sse)
- La fila de `mensajes_whatsapp_procesados` es la cola durable del webhook (estados `pendiente`, `procesando`, `listo`, `fallo`, `interrumpido`, `vencido`); `payload` guarda el mensaje solo hasta terminar y luego queda en `NULL`.
- El webhook procesa en el grupo propio de 8 hilos (`cola_wpp_service.POOL_WPP`); lo que ya empezó (`procesando`) nunca se repite.
- La tarea `rescatar_mensajes_wpp` (cada 2 minutos) procesa los `pendiente` con más de 60 segundos y menos de 1 hora de atraso.
- El SSE (`/notificaciones/sse`) consulta novedades en un hilo aparte con `_leer_novedades_sse` usando cursores de `created_at`; `eventos_actualizacion` se purga a partir de 1 día en `_job_limpiar_tokens`.
- **Compras con tarjeta** (28/12/2026):
  - Monto: si el que entendió la IA está escrito en el mensaje (y no es el de contado), manda ese; "2 remeras por 40000 en 3 cuotas" son $40.000 (`parsers._interpretar_cuotas`). "4 cubiertas a 100000 cada una en 6 cuotas" son $400.000: ahí "cada una" es cada cubierta. El día, la hora y las medidas no son cantidades ("el 10 compré zapatillas a 50000 cada una en 3 cuotas" son $50.000); si la IA entendió otro total, se pregunta. Se leen montos con más de un punto ("1.200.000").
  - Fecha: la propuesta dice la fecha si no es hoy, y si no se puede usar (futura o más de 60 días) lo avisa en la primera línea (`propuestas.fecha_y_aviso_propuesta`), también en cuotas sin tarjeta.
  - Varios gastos en un mensaje: si la tarjeta nombrada puede ser más de una se pregunta cuál, igual que con un solo gasto; nunca se anotan desde una cuenta por la duda (`lote_tarjeta_wpp.py`). Si solo algunos dicen con qué tarjeta, se respeta lo que separó la IA. Una lista con algún gasto con tarjeta siempre se confirma antes de anotar.
  - "Tarjeta" y "crédito" solo son forma de pago cuando se dicen así (`tarjetas_texto_wpp.py`): la tarjeta SUBE, el crédito del celu, "se me acreditó", la cuota de un crédito, una tarjeta de regalo o prepaga, la de otra persona o "sin tarjeta" no preguntan nada. "Con la visa para el cumple", "con la tarjeta que siempre uso" o "con las tarjetas" sí son un pago.
  - A "¿Con qué tarjeta fue?" se puede contestar débito, efectivo, una cuenta o "con ninguna", en un gasto o en una lista (`respuesta_tarjeta_wpp.py`). Ahí un banco solo ("la santander") es la tarjeta de ese banco.
  - "¿Son el total o cada cuota?" no pierde la tarjeta nombrada; si puede ser más de una, después pregunta cuál.
  - Propuesta sin confirmar: "no, fue con la amex" cambia la tarjeta (con el monto y la fecha si vienen) y "no, fue con efectivo" la pasa a esa cuenta (`correccion_tarjeta_wpp.py`). También si empieza con "sí, pero…", "dale" o "compré con…": si nombra una tarjeta nunca va a la cuenta del mismo banco. "No era con la amex" pregunta con cuál, sin ofrecer la Amex.
  - Un número de cuotas o de pagos nunca es el monto (`cuotas_texto_wpp.py`): "eran 6 cuotas" cambia las cuotas de la propuesta; si ya está anotada, dice que la borre y la mande de nuevo.
- **Corregir lo último anotado** (8.19, 28/12/2026; `deshacer_corregir.py` y `correccion_compra_wpp.py`):
  - "Era 28/12" es una fecha: los números de una fecha nunca se leen como monto. Con dos fechas vale la que no se niega ("no era el 28/12, era el 27/12").
  - La fecha solo se cambia si el mensaje habla de lo último anotado: si nombra otra cosa ("el resumen era el 28/12") o un vencimiento ("la luz era de 25000 y vence el 28/12"), no es una corrección y sigue como mensaje nuevo. Las palabras de más no molestan ("no boludo, fue el 26/12 a la salida del laburo"), y se puede aceptar corrigiendo ("sí, pero fue ayer", "dale, pero fue el 26/12"), esté anotado o sin confirmar.
  - Una compra con tarjeta o en cuotas se corrige entera (monto y fecha por `cuotas_service.actualizar_grupo`) y queda igual que si se hubiera anotado bien. Lo que no se puede se avisa antes de preguntar.
