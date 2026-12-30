# Reglas del backend: plataforma, base, pruebas y operación (detalle)

Copia textual de lo que decía CLAUDE.md hasta el 15/12/2026, ordenada por tema (paso fase_ahorro_c_back). Se lee solo cuando el paso toca este tema. Si algo de acá choca con CLAUDE.md, manda CLAUDE.md. Un plan con fecha nombrado acá es viejo: el plan vigente es claude/PLAN_VIGENTE.md del Project.

# Argentum backend

## Cómo responderle a Sebastián (regla n.º 1, 26/10/2026)
Sin explicaciones y sin vueltas. Solo: indicaciones, prompts, pushear o no, comandos completos y decisiones de negocio, siempre en pasos simples. Nada de causas técnicas, diagnósticos ni hallazgos.

## Estructura vigente (actualizada el 21/10/2026)

Esta sección manda: si otra parte de este archivo dice algo distinto, vale lo que dice acá.
Plan vigente (único): Project de Claude.ai, claude/PLAN_VIGENTE_12-11.md (versión 4). Ante una contradicción entre este archivo y el plan, vale el plan.

### Base de datos
- Las migraciones se aplican a mano a producción antes del push; Railway corre "alembic upgrade head" al deployar.
- `cobros_persona` y `patrones_persona` (S2, migración `b5d7f9a1c3e6`): `cobros_persona` guarda lo que la persona declaró o corrigió sobre sus cobros (con RLS y borrado en `eliminar_usuario`). `patrones_persona` guarda lo aprendido por tema y clave (con RLS y borrado en `eliminar_usuario`, escrito solo por `patrones_persona_service`): se puede borrar entera y se rehace sola desde los movimientos sin perder nada ni frenar el alta de ingresos.
- `inicios_mes` (S3, migración `c6e8a0b2d4f7`): guarda cada comienzo de mes de quien elige que su mes arranque cuando cobra (`origen` `'cobro'`, `'siempre'` o `'persona'`, `transaccion_id` opcional, con RLS y borrado en `eliminar_usuario`).
- `respuestas_cobro` (S4, migración `d7f9b1c3e5a8`): guarda preguntas y respuestas sobre cobros (`tipo` `'cobro'`, `'cambio_monto'`, `'cambio_fecha'` o `'ofrecer_modo'`, única `(usuario_id, tipo, clave)`, con RLS y borrado en `eliminar_usuario`), además del interruptor `configuracion_notificaciones.preguntas_cobro_activo` y el tipo `PREGUNTA_COBRO`.
- `usuarios.ciclo_anterior` (S6, migración `e8a0c2d4f6b9`): el día de siempre que tenía la persona antes de elegir "cuando cobro" (`"tipo|valor|ajuste"`), para que sus meses viejos no se muevan. Vacío para quien nunca lo eligió. Apagar todo sin volver atrás la base: `MES_SIGUE_COBRO=false`.

### PC, copia local y producción (fase_v3_entorno_local)
- **Modo PC (app/core/entorno.py)**: Fuera de Railway, Settings rechaza bases que no sean locales salvo ARGENTUM_PRODUCCION_CONFIRMADA=1; apaga envíos reales (WhatsApp, Resend, SMTP) y tareas automáticas (ENABLE_SCHEDULER=False); fija ES_MODO_PC=True.
- **Secretos y producción**: La URL de producción vive en D:\Argentum\secretos\produccion.env (separar_produccion.py); solo scripts/local/produccion.py la lee.
- **Acceso a producción**: Solo con scripts/local/con_produccion.py [--solo-lectura] <cmd>, interactivo desde terminal con confirmación explícita y registro en registro_produccion.log.
- **Opciones de conexión**: opciones_conexion aplica -csearch_path=public y, con ARGENTUM_PRODUCCION_SOLO_LECTURA=1, -cdefault_transaction_read_only=on.
- **Refresco y migraciones**: refrescar_base_local.py vuelca a D:\Argentum\base_local\dumps\ y corre alembic upgrade head en la copia local. Las migraciones pendientes en producción las aplica el usuario con con_produccion.py antes del push.
- **Base local en D**: scripts/local/rutas.py centraliza base_local_dir (D:\Argentum\base_local), pgsql_dir, data_dir, log_pg, pg_local_env y dumps_dir.

### Ya no existen (no los busques ni los vuelvas a crear)
- analisis_financiero_service.py, el handlers.py de WhatsApp, el módulo de transacciones recurrentes, la columna es_recurrente, la rama de transacción pendiente de IA en WhatsApp.
- El cálculo de gasto inusual (se rehace en la Fase 7). Siguen sin uso el tipo de notificación GASTO_INUSUAL y los campos gasto_inusual_* de la configuración.

### Pruebas
- Tests que cuidan reglas (nunca se les agregan excepciones): test_atomicidad_operaciones, test_cobros_suscripciones_aislados, test_formato_montos, test_whatsapp_motor_unico, test_verificacion_texto_ia, test_permitirse_whatsapp, test_herramienta_paso, test_ajustes_saldo, test_whatsapp_webhook_http.
- Después de separar_produccion.py, el .env apunta a la copia local. Producción va solo con scripts/local/con_produccion.py y las migraciones nuevas se aplican solo en la copia local. Suite, foto, personas y verificador se corren sobre la copia local con scripts/local/con_base_local.py <comando> o con scripts/local/verificar_todo.py. Cada paso de trabajo empieza y termina con scripts/local/paso.py inicio|cierre <paso>.
- Carpeta de auditorías (crudos, copias, fotos): D:\Argentum\auditorias, desde el paso fase_a_rutas (la ruta sale de scripts/local/rutas.py y de la variable ARGENTUM_AUDITORIAS_DIR). Nunca C:\...\GitHub\auditorias.
- CI (.github/workflows/ci.yml): carga el esquema real de producción en a3d4e5f6a7b8
  (scripts/ci/esquema_a3d4e5f6a7b8.sql, sin datos; scripts/ci/cargar_esquema.py solo corre
  contra argentum_ci o argentum_ci_prueba en localhost), hace stamp a3d4e5f6a7b8, upgrade
  head, downgrade -1, upgrade head y corre pytest con tests/pg (ARGENTUM_PG_TESTS_CI=1).
  Desde fase_j4a_reglas_unicas la CI corre alembic check después de upgrade head: todo
  cambio de modelo va con su migración.
- Pruebas de saldo en PostgreSQL: tests/pg (corren con con_base_local.py o en la CI; usan la base aparte argentum_pruebas_saldo del mismo servidor y nunca argentum_local ni argentum_ci). Importar tests/pg/conftest.py con una URL de PostgreSQL que no sea la local ni la de la CI da RuntimeError: nunca se importan tests desde scripts propios. TD.7 es el generador de invariantes con oráculo (ARGENTUM_INVARIANTES_COMPLETO=1 para la corrida larga).
- Suite de WhatsApp: scripts/regresion/suite_regresion_whatsapp.py (escenarios en scripts/regresion/suite/). Las grabaciones de la IA en scripts/regresion/grabaciones_ia/ nunca se editan a mano. Comparación de salidas: scripts/regresion/comparar_salidas.py. Paridad web/WhatsApp: scripts/regresion/paridad_web_whatsapp.py.
- Foto del motor: scripts/motor/foto_motor.py. Personas: scripts/motor/evaluar_personas.py. Verificador: scripts/testingadmin/verificar_testingadmin.py.
- Ningún archivo de más de 1.300 líneas. Nunca se juntan líneas para cumplirlo: si un archivo se pasa, se parte en archivos.

### Protección de las pruebas (fase_h1_libre_fin_mes)
- pytest solo corre contra SQLite, la copia local (localhost:5433/argentum_local) o la CI (localhost:5432/argentum_ci con ARGENTUM_PG_TESTS_CI=1), nunca con ARGENTUM_PRODUCCION_CONFIRMADA ni en Railway; en las pruebas no se inicializa la base ni se precargan feriados (INICIALIZAR_BASE_AL_ARRANCAR=false) y el scheduler está apagado.

### Lista de movimientos y usuario demo (fase_lista_movimientos_demo)
- **Lista de movimientos pasada**: La lista principal (`listar_movimientos`), el detalle de billetera y "Últimos movimientos" del dashboard muestran únicamente eventos pasados (`fecha <= ref_hoy`). Los eventos con fecha futura se separan en el bloque `proximos` (primeros 50 en orden cronológico ascendente) y `proximos_total` para la cuenta total sin paginar.
- **Sin chips ni carteles en filas**: Se eliminaron todos los carteles/chips ("Por confirmar", "Pendiente IA", "Cuota N/M", débito automático, etiqueta redundante). Cada fila muestra a lo sumo 2 íconos pequeños junto al monto según la función unificada `iconos_movimiento`: `reintegro`, `suscripcion`, `credito`, `paso_cuenta`, `devolucion_gasto`, `devolucion_compra`, `cuota`.
- **Títulos consistentes sin prefijos redundantes**: Títulos calculados por `titulo_movimiento`: las transferencias internas reflejan la contraparte según el contexto de la billetera ("Hacia X" / "Desde X"), los aportes/retiros a metas indican "Aporte a meta" / "Retiro de meta" sin prefijos duplicados, y los reintegros muestran el detalle limpio.
- **Usuario Demo (`scripts.demo`)**: Creación determinística del usuario `demo.argentum@argentum.com` (Lucía Demo, diseñadora en CABA) con datos completos desde el 25/05/2026 hasta el 21/08/2027 a través de las funciones de servicio reales de la aplicación. Desde T9 (7.1) incluye deudas (`scripts/demo/deudas_demo.py`; detalle en deudas.md).
- **Comandos del script**: Soporta `--crear` (con contraseña por `DEMO_PASSWORD` o interactiva), `--ponerse-al-dia` (idempotente para vencimientos ocurridos) y `--borrar` (requiere confirmación explícita con el email exacto).
- **Aislamiento y visualización**: La cuenta `testingadmin` es exclusivamente para auditoría interna y tests del motor, nunca para demostraciones ni visualización pública de producto. Todas las operaciones del usuario demo están estrictamente aisladas de otras cuentas.

### Costos y jobs (fase_j1_costos_jobs)
- **Topes del mes (`app/services/costos_service.py`, `app/core/config.py`)**: Topes mensuales estimados de OpenAI (`IA_PRESUPUESTO_MENSUAL_USD` = 10.0 USD) y Meta (`META_TOPE_MENSUAL_ARS` = 5000 ARS, `WHATSAPP_TARIFA_SERVICIO_ARS` = 37.68 ARS). Al 50%, 80% y 100% envía un email a los administradores (`destinatarios_reporte`). En OpenAI, al 100% el bot de WhatsApp deja de usar la IA hasta el 1° del mes siguiente respondiendo `TEXTO_MES_SIN_IA` mientras la web sigue activa. En Meta el tope es solo un aviso y nunca corta WhatsApp. La función `exento_tope_mensual` queda preparada para el plan pago (hoy siempre `False`).
- **Regla de jobs (R1, R2 y R3)**: Un job que falla nunca debe esconder su error atrapando todo en un except silencioso:
  - R1: El except exterior de cada job conserva el registro y alerta, pero suma `raise` al final para que APScheduler anote "error" y el vigilante alerte.
  - R2: Los jobs que recorren personas o presupuestos continúan con los siguientes si uno falla, pero al final lanzan `RuntimeError(f"{NOMBRE}: {fallados} de {total} con error")`.
  - R3: En `_job_actualizar_ipc`, si datos.gob.ar no responde o devuelve dato estimado, lanza `RuntimeError`.
- **IP real y anonimización (`app/core/ip_cliente.py`)**: Se utiliza `ip_cliente(request)` para leer el encabezado `X-Real-IP` inyectado por Railway en su borde (o `request.client.host` en PC/tests). Nunca se usa `request.client` directo. La clave de slowapi se genera con `clave_limite(request)` mediante un HMAC-SHA256 truncado a 32 caracteres, asegurando que la tabla `rate_limits` nunca guarde direcciones IP en claro.

### Cuentas y claves (fase_j2_auth)
- **Registro sin revelar cuentas (Decisión 2A, `app/routers/auth.py`, `src/pages/auth/register/RegisterPage.tsx`)**: `POST /auth/register` devuelve siempre 201 con `AuthResponse(usuario=None, requiere_verificacion_email=True, requiere_verificacion_telefono=False)`. Si ya existía una cuenta activa o inactiva, se envía el correo `template_cuenta_existente` ("Ya tenés una cuenta en Argentum") sin crear otra ni revelar la existencia al solicitante. Si la cuenta existía pero en estado `PENDIENTE_VERIFICACION` con email no verificado, se actualizan nombre, apellido y contraseña, enviando un código nuevo de activación. El frontend navega directamente a `/auth/verificar-email` pasando `emailParaVerificar(email)`.
- **Login sin revelar existencia de cuentas (`app/routers/auth.py`)**: Devuelve un 401 unificado (`BODY_401`: "El email o la contraseña no son correctos. Revisalos e intentá de nuevo.") ante email inexistente, contraseña errónea o cuentas creadas con Google sin contraseña, utilizando `_hash_relleno()` para igualar los tiempos de cómputo y evitar ataques de enumeración y timing. El control de cuenta bloqueada (429) y el 401 de `EMAIL_NO_VERIFICADO` se evalúan únicamente tras comprobar que la contraseña provista es correcta.
- **PyJWT como único motor de tokens (`app/core/auth.py`, `app/services/auth_service.py`)**: Eliminado `python-jose` en todo el backend y reemplazado por `PyJWT[crypto]==2.13.0`. `decodificar_access_token` centraliza la lectura y verificación de access tokens en la aplicación.
- **Tokens fuera de URLs (`app/services/auth_service.py`, `app/routers/notificaciones.py`)**: Eliminado el fallback al endpoint `tokeninfo` de Google; la validación de Google ID tokens se realiza estrictamente offline mediante firmas criptográficas RS256 con claves públicas JWKS (respetando `_REFETCH_MIN_SEGUNDOS = 300`). El endpoint SSE `/notificaciones/sse` autentica de forma exclusiva mediante la cookie httpOnly `access_token` (`autenticar_sse`), eliminando tokens de query parameters o headers.
- **Separación de claves criptográficas (`app/core/config.py`, `app/core/claves.py`)**: `SECRET_KEY` queda reservada exclusivamente para la firma y verificación de tokens JWT. `HMAC_SECRET_KEY` se emplea para resúmenes HMAC (refresh tokens, códigos de verificación y recuperación, anonimización de IP y números de WhatsApp). La transición que aceptaba resúmenes generados con `SECRET_KEY` se sacó en fase_4_seguridad (16/12/2026): `claves_hmac_verificacion` devuelve solo la clave HMAC vigente.
- **Impacto de rotación de claves**:
  - Rotar `SECRET_KEY`: invalida los access tokens vigentes cerrando todas las sesiones activas en un máximo de 15 minutos (tiempo de vida del token).
  - Rotar `HMAC_SECRET_KEY` (sin período de transición): invalida inmediatamente todos los refresh tokens y códigos de verificación/recuperación vigentes, y reinicia los contadores de rate limiting por IP y del límite diario de WhatsApp por número.
- **Medidas previas consolidadas**: Códigos de verificación y recupero generados con `secrets.randbelow` y almacenados como HMAC-SHA256 (`test_12`); `create_engine` con `hide_parameters=True` (`test_14`); rate limit estricto de 10 peticiones/minuto en `/auth/google`; logs de Google sin email ni nombre del usuario (`test_15`); cookie de refresh token limitada al path `/auth`.

### Panel de admin (fase_j3b_panel_admin)
- Costos (1A): `costos_service` es la única fuente del costo mensual por usuario (`CostoUsuarioMes`, `costo_mes_por_usuario`, `expresion_costo_mes_ars`, `costo_mes_total_ars`: IA en USD al dólar oficial vendedor + Meta a `WHATSAPP_TARIFA_SERVICIO_ARS`).
- Reautenticación (2B): `reautenticacion_service` exige contraseña actual o credencial Google (`iat <= 5 min`, bloqueo 429 tras 5 fallas en 15 min) antes de cambiar rol admin o eliminar cuenta.
- Registro (3A): `admin_registro_service` persiste cada acción en `acciones_admin` (`GET /v1/admin/registro`), con purga anual en `_job_limpiar_tokens`.
- Uso y limpieza (4A): `admin_uso_service` separa web vs WhatsApp derivando `EVENTOS_WHATSAPP` desde `uso_service.EVENTOS`; se eliminó el reseteo de onboarding.
- Estados de uso y movimientos (fase_j3b2_panel_admin): `admin_uso_service.estado_visible` y `expresion_estado_visible` clasifican en orden `suspendida`, `sin_verificar`, `sin_empezar` (`not onboarding_completo`), `nuevo` (`<= 7` días desde registro), `activo` (`<= 7` días desde último uso), `poco_uso` (`<= 30` días) y `en_desuso`. `movimientos_mes` cuenta transacciones cargadas (`MANUAL`, `IA_WPP`, `IA_PDF`), sin `es_cuota_hija` ni `tipo_espejo`, desde `inicio_mes_ar`.
- Costo real de OpenAI (`openai_costos_service`): consulta `/v1/organization/costs` agrupado por proyecto con `OPENAI_ADMIN_KEY` y `OPENAI_PROJECT_ID` en Railway (cache 15 min; nunca se loguean). Sin clave, todo sigue estimado y el admin lo informa; el total del mes combina días cerrados reales + hoy estimado (`costo_ia_mes_usd`). Las pruebas de la PC usan otro proyecto de OpenAI.
- Plan pago futuro: cuando se sume un plan pago, basta extender `costos_service` e incorporarlo en la ficha de usuario y en el orden de costos sin reescribir endpoints ni registro.

### Restaurar un backup
1. Actions del repo privado `Argentum-SRL/argentum-backups` -> descargar el artifact del día.
2. `gpg --decrypt` con la contraseña que guarda Sebastián.
3. `pg_restore --no-owner --no-acl` en una base NUEVA, nunca sobre producción.
4. Comparar conteos tabla por tabla contra la base de referencia.
5. Recién entonces apuntar la app a la base restaurada.
- En la PC, la prueba de restauración (TJ.8) se corre con `venv\Scripts\python.exe scripts\local\con_base_local.py venv\Scripts\python.exe scripts\local\probar_restauracion.py`: restaura `argentum_prod.dump` en `argentum_restauracion_prueba`, compara tablas contra `argentum_local`, corre humo sobre `/salud` y borra la base temporal (última línea esperada: `RESTAURACIÓN: BIEN`).

### Cambio de email y pyflakes (fase_j4b_chicos_y_email)
- **Cambio de email por link (`app/services/cambio_email_service.py`)**: el email del usuario
  no cambia al pedirlo; se envía un link de un solo uso con vigencia de 60 minutos y espera de
  60 segundos entre solicitudes (`TIPO_CAMBIO_EMAIL = "cambio_email"`, una sola solicitud
  pendiente por persona). La respuesta es siempre la misma esté o no el email en otra cuenta
  (si ya existe, se avisa al titular sin crear token). El endpoint
  `GET /usuarios/email/confirmar-cambio` aplica el cambio y redirige a `/app/perfil` con el
  parámetro `email_cambio` que lee el frontend.
- **pyflakes de `app\` en 0**: `tests/test_j4b_pyflakes.py` (`TOPE_PYFLAKES = 0`) no deja
  subirlo.

### Cuenta demo y cuadre de saldos (fase_j4b3)
- **Cuadre exclusivo para la demo (`scripts/demo/cuadre_saldos_demo.py`)**:
  `cuadrar_saldos_demo(db, usuario_id, hoy, aplicar)` compara `saldo_actual` contra
  `conciliacion_service.calcular_saldo_teorico(db, id, hasta=hoy)` en todas las billeteras
  de la cuenta demo (incluye inversión y archivadas) y, con `aplicar=True`, alinea
  `saldo_actual` al teórico sin crear ni borrar movimientos ni hacer commit. Solo opera
  sobre `EMAIL_DEMO`.
- **Integración y CLI**: `_cargar_datos` lo ejecuta automáticamente con `aplicar=True` al
  final de `--ponerse-al-dia` (antes del commit) y agrega la tabla en `resumen["cuadre_saldos"]`.
  También puede correrse aparte con `python -m scripts.demo.cuadre_saldos_demo` (simulación
  por defecto; `--aplicar` exige escribir `"SI"`).
- **Control de pendientes**: devuelve `{"filas", "pendientes"}`; frena con aplicar=True si > 0.

### Importación de resúmenes (fase_lectura_resumenes)
- La importación de resúmenes marca dólares por columna, lee resúmenes largos por partes y nunca devuelve resultados a medias. La columna de cada importe sale del título PESOS / DOLARES más cercano hacia arriba que coincide con él (un cuadro de saldos no vale si contradice a otro título); si no se supo la de todos, no se le dice a la IA que lo que no dice USD está en pesos. Al partir el texto cada parte dice de quién son sus consumos ("Consumos de NOMBRE").

### Lo que solo decía AGENTS.md (hasta el 15/12/2026)
Antes de cambiar código, leé CLAUDE.md: sus reglas valen para cualquier herramienta.
Todo texto que el bot manda por WhatsApp sigue REGLAS_TEXTOS_WHATSAPP.md y lo controlan los tests (tests/plugin_reglas_texto.py).
