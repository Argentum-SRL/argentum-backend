# Reglas del backend: Análisis, consejos y presupuestos (detalle)

Copia textual de lo que decía CLAUDE.md hasta el 15/12/2026, ordenada por tema (paso fase_ahorro_c_back). Se lee solo cuando el paso toca este tema. Si algo de acá choca con CLAUDE.md, manda CLAUDE.md. Un plan con fecha nombrado acá es viejo: el plan vigente es claude/PLAN_VIGENTE.md del Project.

### Patrones repetidos y decisiones de usuario
- La página "Lo que se repite" se apoya en app/services/patrones_service.py y la tabla `decisiones_patrones` (app/models/decision_patron.py). Agrupa gastos en fijos, costumbre y día a día (usando app/utils/patrones.py) e ingresos habituales (app/services/ingreso_habitual_service.py). El usuario puede confirmar, descartar o mover ítems entre cajas sin alterar las transacciones originales.

### Categorías (fase_categorias)
- **Árbol y catálogo**: 20 categorías activas (15 egreso, 5 ingreso), 68 subcategorías visibles y 2 de sistema (Banco > Tarjeta de crédito e Impuestos). Centralizado en app/core/catalogo_categorias.py (fuente única de verdad con ALIAS_NOMBRES y divisiones IPC).
- **Semilla con guardas**: scripts/seed_categorias.py inicializa el catálogo; si detecta categorías viejas sin migración previa (a5f6a7b8c9d0) aborta con log de advertencia. Categorías activas fuera de catálogo solo se archivan si ninguna fila en las 6 tablas las utiliza.
- **Rescate y vocabulario**: app/core/vocabulario_categorias.py rescata determinísticamente categorías/subcategorías por vocabulario local ante "Otros" de la IA.
- **WhatsApp y Personas**: aviso_personas_wpp agrega recordatorio contextual en una línea (<90 caracteres) ante Pagos a personas ("decime «era el súper»") o Cobros de personas ("decime «era un regalo»").
- **Otros = subcategoría vacía**: la subcategoría NULL se muestra como "Otros".
- **Regla de integridad**: cada vez que una subcategoría cambia de categoría, todas las filas que la usan en las 6 tablas cambian de categoría en la misma transacción.

### Medición de uso y Descargar mis datos (fase_g1_uso_datos)
- `eventos_uso`: tabla propia para registrar solo cuatro eventos de la web (visita, permitirse, calculadora_cuotas, descargar_datos), como máximo uno por usuario, evento y día. El uso por WhatsApp no lleva eventos y sale directamente de conversaciones_wpp y transacciones.
- Reporte semanal (`reporte_uso_service`): se ejecuta cada lunes a las 09:07 con lock advisory; calcula altas, activación en 24 horas, retención a 7 y 30 días, costo de IA y de WhatsApp Meta por usuario activo, uso de funciones y transacciones que caen en Otros. Sin datos personales salvo descripciones de usuarios con `permiso_lectura_mensajes_en` activo. Se envía a `REPORTE_USO_EMAILS` o `ADMIN_ALERT_EMAIL`.
- Purga de datos: el job semanal purga eventos de `eventos_uso` con más de 400 días de antigüedad (`dia < hoy - 400`).
- `GET /usuarios/me/exportar`: descarga de portabilidad ("Descargar mis datos") con rate limit de 3/minuto. Devuelve un ZIP con nueve planillas CSV delimitadas por ";" con BOM (utf-8-sig), coma decimal, números negativos con signo "-" y fin de línea CRLF.

### Excel de presupuestos (fase_excel_presupuestos2)
- **Ruta y alcance**: `GET /presupuestos/exportar-excel` con rate limit de 3/minuto. Parámetro `alcance` ("12" para últimos 12 meses o "todo" para historial completo hasta 120 ciclos). Devuelve un libro `.xlsx` con Content-Disposition `attachment; filename="Argentum_presupuestos_<inicio>_<fin>.xlsx"`.
- **Ciclo con datos**: Un ciclo candidato entra al Excel únicamente si tiene al menos una transacción que cumpla `condicion_gasto` o `condicion_ingreso` dentro de las fechas del ciclo (hasta `hoy`). Si ningún ciclo tiene datos devuelve 404 con detail exacto.
- **Nombre y orden de hojas**: Hoja 1 "Comparativo" (color de pestaña 1F3864, hoja activa), Hoja 2 "Anual" (color 2E75B6), seguidas por una hoja por cada ciclo con datos del más viejo al más nuevo, y Hoja final "Cómo leerlo" (color 595959). El nombre de cada hoja de ciclo corresponde al mes que más días abarca el ciclo (en empate, el mes de la fecha de fin; desambiguación con " (2)", " (3)").
- **Diseño limpio y sin artefactos**: Sin `freeze_panes`, sin `auto_filter` y sin cuadrículas explícitas de bordes finos en todas las celdas. Tipografía uniforme Calibri, bordes sutiles solo para jerarquía (separadores, totales), anchos de columna automáticos con holgura.
- **Hoja de ciclo rediseñada**:
  - Ya NO existe la regla X-6 (se eliminó la hoja y sección "Otros presupuestos").
  - "Tus presupuestos": un presupuesto por fila, sin repetir nombre, ordenados cronológicamente por inicio y nombre. Columnas: Presupuesto, Período, Asignado, Gastado, Te queda y % usado.
  - "En qué gastaste": categorías ordenadas de mayor a menor gasto con comparativo contra mes anterior (Mes anterior, Este mes, % del total con `=IF($B$T=0,"",B{r}/$B$T)`, Variación con flecha ▲/▼/—).
  - Subcategorías indentadas con tres espacios bajo cada categoría que tenga desglose.
  - Sección USD separada al pie si existen gastos en dólares.
- **Comparativo**: Incluye tabla "Presupuestos de cobro a cobro" antes del desglose de categorías, con semáforo de escala de color según % de uso y columna de conteo `Meses que te pasaste` con `=COUNTIF(... , ">1")`.
- **Separación de monedas**: Montos en ARS y USD van estrictamente en tablas y bloques separados en todas las hojas.
- **Solo lectura**: La generación del Excel nunca escribe en la base de datos, nunca crea ni renueva períodos de presupuesto y nunca ejecuta commit ni flush.
- **Estructura modular (< 1.300 líneas)**: Servicio dividido en 4 archivos para respetar el límite de líneas:
  - `app/services/presupuestos_excel_datos.py`: Dataclasses inmutables y extracción de datos desde BD.
  - `app/services/presupuestos_excel_libro.py`: Orquestador principal del libro openpyxl, paleta de colores y estilos compartidos.
  - `app/services/presupuestos_excel_hojas.py`: Generación de hojas Comparativo, Anual y Cómo leerlo.
  - `app/services/presupuestos_excel_hoja_ciclo.py`: Generación detallada de cada hoja de ciclo.
- **Métricas de uso**: La descarga registra el evento `"descargar_presupuestos"` en `eventos_uso`, reportado en `reporte_uso_service`.

### Consejos (fase_i1_consejos)
- **Tablas y modelos**: `consejos_emitidos`, `consejos_silenciados` y columna `usuarios.prioridades_consejos` (migración `e3f4a5b6c7d8`). Modelos `ConsejoEmitido` y `ConsejoSilenciado` en `app/models/consejo.py`.
- **Reglas puras**: `app/services/consejos_reglas.py` con constantes, dataclasses inmutables y evaluación de 7 consejos de texto fijo calculados por el sistema (C1 hormiga, C2 plata quieta, C3 colchón, C4 comisiones, C5 pico, C14 sin rubro, C15 sin ingresos), ordenamiento por prioridades y elección única (máximo 1/día, 2/semana, espera 30/60 días, vence a los 7 días).
- **Recolección solo lectura**: `app/services/consejos_datos.py::recolectar` obtiene datos con `calcular_fin_de_mes`, ciclos cerrados, transacciones y cotizaciones sin commit, flush ni red.
- **Servicio y ciclo de vida**: `app/services/consejos_service.py` gestiona `consejo_activo`, `emitir_si_corresponde`, `responder` (sirvio, no_sirve, no_avisar), `marcar_vencidos` y `medir_pendientes` (tras 2 ciclos cerrados).
- **Job diario**: `_job_consejos_diarios` a las 08:40 ART (`job_id="consejos_diarios"`), registrado en `JOBS_CATALOGO` y `JOBS_MANUALES_PERMITIDOS`. La emisión corre exclusivamente por el job.
- **API**: `GET /consejos/actual` (solo lectura de lo guardado), `POST /consejos/{id}/respuesta` y `PUT /usuarios/me/prioridades-consejos` (hasta 3 prioridades de 1 a 8). `UsuarioResponse` expone `prioridades_consejos`. Ningún consejo sale por WhatsApp.

### Presupuestos inteligentes (fase_i2a_presupuestos)
- **Funciones puras y constantes (`app/services/presupuesto_sugerencias_reglas.py`)**: `SUBCATEGORIAS_FIJAS` (18 subcategorías fijas no proyectables), `proyectar_ritmo` (proyección lineal a fin de período con corte a partir del 30% transcurrido y sólo si no superó el límite), `linea_ritmo` y `sugerir_limite` (escalón mensual de aumento de pago único o superación en los últimos 3 períodos consecutivos).
- **Lecturas compartidas (`app/services/gasto_filas.py`)**: `filas_gasto`, `ciclos_cerrados` e `indices_ipc` extraídas para uso común entre consejos y presupuestos sin commit, flush ni llamadas de red.
- **Consultas de ritmo y sugerencia (`app/services/presupuesto_sugerencias.py`)**: `ritmo_presupuesto`, `sugerencia_limite`, `ritmos_activos`, `categorias_con_presupuesto`, `ids_categorias_egreso` y `rubro_sin_presupuesto`.
- **Integración con motor de consejos (`app/services/consejos_reglas.py`)**: Consejos C6 (`ritmo`) y C7 (`sin_presupuesto`) incorporados a `evaluar_todos` y `medir_pendientes`, junto con `elegir_rubro_sin_presupuesto` (mediana de 3 ciclos >= 5% del gasto típico).
- **Actualización de presupuestos (`app/services/presupuesto_service.py`)**: `calcular_gasto_en_periodo` soporta `condicion_extra`, extracción de `condiciones_categorias` y `contar_compras_en_periodo`. En `renovar_presupuestos` se eliminó la notificación obsoleta de sugerencia.
- **API (`app/routers/presupuestos.py`, `app/schemas/presupuesto.py`)**: `PresupuestoResponse` incluye `ritmo_texto` y `sugerencia_limite`. Endpoint `GET /presupuestos/sugerencia-rubro` para detectar rubros frecuentes sin presupuesto asignado.

### Consejos C8 a C13 (fase_i2b_consejos)
- **Funciones puras y estructuras (`app/services/consejos_extra.py`)**: Dataclasses `SaldoArrastradoDato`, `ResumenUsdDato`, `IngresoDato`, `MetaDato`, `DatosExtra`. Seis nuevos consejos calculados por el sistema: C8 carga (cuotas que pesan), C9 extra (aguinaldo, bono o ingreso grande), C10 meta (atrasada y sin fecha), C11 subió (servicio con aumento superior a inflación), C12 arrastre (saldo financiado impago) y C13 dólares (ahorro de percepción abonando con dólares propios). Orquestador puro `evaluar_candidatos`.
- **Recolección en solo lectura (`app/services/consejos_extra_datos.py`)**: `recolectar_extra` obtiene saldos arrastrados activos, resúmenes en moneda extranjera, dólares propios disponibles, cuotas futuras, ingresos habituales y metas sin commit, flush ni llamadas de red.
- **Consejo cumplido (`app/services/consejos_service.py`, `app/routers/consejos.py`)**: `consejo_cumplido` detecta automáticamente si el usuario realizó la sugerencia (creó el presupuesto, aportó a la meta, asignó fecha, saldó la tarjeta, registró el ingreso o aumentó inversiones). `resolver_cumplidos` marca respuesta "resuelto" en `emitir_si_corresponde` y `GET /consejos/actual`, haciendo desaparecer la tarjeta sin recalcular consejos. Acciones en front 'aportar_meta' y 'poner_fecha_meta' navegan a metas.

### Avisos del Bloque I (fase_i3_avisos)
- **Aviso de fin de mes (Decisión 6A, `app/services/aviso_fin_de_mes_service.py`)**: Si el disponible libre proyectado no cubre los compromisos que vencen en el ciclo, la persona recibe un aviso por ciclo y por moneda (`PROYECCION_NEGATIVA`). Se entrega en la campana web y como última línea en WhatsApp (`app/routers/whatsapp/aviso_fin_de_mes_wpp.py`), evaluado con los datos de hoy. El job diario `_job_consejos_diarios` ejecuta `avisar_fin_de_mes`.
- **Condición de aviso con saldo y compromisos**: El aviso de fin de mes sale solo si la persona tiene saldo cargado (billetera activa no de inversión con punto de partida o control de saldo) y tiene compromisos que vencen en el ciclo en esa moneda.
- **D11 en "¿Me lo puedo permitir?" (`app/services/permitirse_textos.py`, `CanAffordResult`)**: Si el resultado es "justo" o "ahorros", suma la línea "Si no es urgente, esperá 24 horas y volvé a fijarte." tanto en web como en WhatsApp.
- **Línea de consejos en el reporte semanal (`app/services/reporte_uso_service.py`)**: Mide consejos mostrados, respuestas recibidas, vencidos y medidos (con mejora) sin datos personales.
- **Hormiga única (`app/services/consejos_reglas.py`, `notificacion_scheduler_service.py`)**: El resumen de cierre de ciclo utiliza `grupos_hormiga` unificando la regla de detección con el consejo C1 (20 compras o más, mediana 90 días, >=4 compras por subcategoría, <=50% de la mediana 90d, >=5% del gasto).

### Análisis (fase_n_analisis y fase_n2_analisis)
- Ciclos: solo los del usuario, con analisis_ciclos_service.generar_ventana_ciclos sobre dashboard_service.get_ciclo_fechas. Ningún otro lugar de Análisis arma ciclos.
- Sumas: las mismas que el inicio (definiciones_service.condicion_gasto y condicion_ingreso); los reintegros y devoluciones restan. Cada ciclo da igual que calcular_balance_ciclo.
- Ciclo en curso: se compara contra los mismos días del ciclo anterior; promedios y porcentaje de lo que te quedó, solo con ciclos completos; porcentaje null sin ingresos o por debajo de −100 %.
- Dólares: cada movimiento se pasa con el dólar oficial vendedor de su fecha (dolar_service.obtener_cotizaciones_por_fechas); sin cotización no se suma y se avisa. Nunca un valor fijo.
- Informes guardados: tabla informes_personalizados con migración (b6c7d8e9f0a1); todo se filtra por usuario_id.
- Archivos: analisis_ciclos_service, analisis_resumen_service, analisis_insights_service, analisis_comparativa_service, analisis_proyeccion_service, analisis_informes_service y analisis_excel_service. Sin re-exports ni imports adentro de funciones.

### Textos sin tecnicismos (12/11/2026)
- Ningún texto que ve el usuario usa jerga técnica ni financiera (KPI, delta, REM, drill-down, tasa, etc.): todo en palabras simples. En Análisis lo controlan tests/test_analisis_n.py (TN16) y src/pages/app/analisis/sinTecnicismos.test.ts del front.
