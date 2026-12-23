# Reglas del backend: división de gastos (bloque 7.14)

Se lee solo cuando el paso toca la división de gastos. Si algo de acá choca con CLAUDE.md, manda CLAUDE.md. Las reglas de producto están en la sección H de claude/BASE_CONOCIMIENTO_FINANZAS.md del Project y el plan de pasos (D0-D9) en claude/PLAN_VIGENTE.md, 7.14.

### Rama
- 7.14 se hace en la rama division de los dos repos, desde main (22/12/2026). Va a main solo en D9, con la aprobación de Sebastián. Hasta ahí, sus migraciones viven solo en la rama y en la copia local.

### Qué hay (D0-D1)
- D0: las tablas, el motor puro y la calculadora rápida (POST /division/calcular), que no guarda nada.
- D1: grupos, personas, gastos con todas las formas de dividir, edición/borrado/restauración, pases hechos, saldos por moneda, pases mínimos pendientes e historial (solo backend, sin crear transacciones, deudas ni avisos).
- Todavía no hay pantalla, links compartidos ni anotar en las finanzas propias: llegan en D2 (anotar lo mío y borrar grupo), D3 (links e invitados), D4 (foto del ticket), D5 (WhatsApp) y D6 (front).

### Grupos, gastos, pases e historial (D1)
- Acceso (`acceso.py`): puerta única (`grupo_para_ver` y `grupo_para_cambiar`). En D1 entra solo el dueño (`dueno_id == usuario_id`); grupo inexistente o ajeno devuelven el mismo 404 (`NO_EXISTE_GRUPO`). Gastos, personas y pases se buscan siempre por `id` y `grupo_id`.
- Versiones y bloqueo: `grupo_para_cambiar` hace `SELECT ... FOR UPDATE` con `populate_existing=True` sobre el grupo antes de leer nada más. `grupo.version` sube con cambios de grupo o personas (no con gastos ni pases); `gasto.version` sube con cambios, borrado o restauración del gasto. Versión vieja → 409 (`GRUPO_CAMBIO` / `GASTO_CAMBIO`). Grupo archivado → 409 (`GRUPO_CERRADO`) en escrituras, lecturas abiertas; se puede archivar con saldos sin saldar (P1).
- Turno: al crear un gasto es la cantidad de gastos previos del grupo contando los eliminados; al editar se conserva. El motor recibe siempre las personas en el orden del grupo `(fecha_creacion, id)`.
- Qué cuenta en los saldos (`liquidacion.py`): solo gastos con estado `firme` y `borrado_en` vacío, y pases sin borrar con estado distinto de `rechazado` (los `avisado` y `confirmado` cuentan). Tres consultas con `SUM` y `GROUP BY` (pagadores, partes, pases) que pasan por `saldos()` y `pases_minimos()` del motor. Monedas separadas: ARS primero, USD después.
- Personas que se van (`participantes.py`): el dueño no se puede sacar (`DUENO_SIGUE`). Si no tiene referencias en ningún gasto (aun eliminado), pase, invitación ni evento, se borra la fila; si tiene, queda `activo = False` y sus gastos siguen contando. Volver a sumarla con la misma clave la reactiva con el mismo `id`.
- Historial (`eventos.py`, `textos.py`): solo `anotar()` crea `EventoDivision`, con `fecha_creacion` estrictamente creciente por grupo; nunca se edita ni se borra. Los textos se arman al leer con `formatear_monto` y tope de 90 caracteres recortando con `…`.
- Sin borrar grupo en D1: llega en D2 con el tratamiento de lo ya anotado en finanzas propias.
- Archivos nuevos: `app/schemas/division_grupos.py` y los módulos internos `acceso.py`, `eventos.py`, `grupos.py`, `participantes.py`, `gastos.py`, `reparto_gasto.py`, `pases_hechos.py`, `liquidacion.py`, `lectura.py` y `textos.py` en `app/services/division/` (tope 400 líneas cada uno; `__all__` sin cambios).

### El reparto (app/services/division/calculo.py, sin base)
- El total es todo lo que se pagó. Primero se separan los extras (propina, cubierto, envío, otro) y el resto se divide según el modo: iguales (por peso, con un ajuste de más o de menos por persona), partes, porcentaje, montos (los vacíos se reparten lo que falta) o items (cada consumo entre quienes lo consumieron; sin nadie, entre todos).
- Peso de una persona: 1; una pareja, 2; un chico, 0,5. Vale en partes iguales, en los consumos y en los extras por igual.
- Extras: por igual o según lo que le tocó a cada uno. De costumbre, la propina va según el consumo, y el cubierto y el envío, por igual (FORMA_HABITUAL en app/core/division.py).
- Si los consumos no suman el total (impuestos, un descuento, algo que nadie anotó), la diferencia se reparte según lo consumido y se informa en diferencia: nunca frena (P1).
- Invitado (no_paga): su parte la ponen los demás, por igual.
- Porcentajes: tienen que sumar 100, con 0,1 de tolerancia (tres veces 33,3).
- Todo se calcula con fracciones exactas (Fraction) y se redondea una sola vez, al final, por restos mayores: la suma da siempre el total, nadie queda a un centavo o más de su parte exacta y a quien le toca 0 le queda 0. Los empates van desde "turno" en adelante: en un grupo cambia de gasto a gasto para que el centavo no le toque siempre a la misma persona.

### Saldos y pases (app/services/division/pases.py, sin base)
- Saldo: lo que puso menos lo que le tocaba, más lo que ya pasó y menos lo que le pasaron. Positivo: tiene que recibir. Suman cero. Cada moneda aparte (decisión 2A); juntar_en_pesos pasa los dólares a pesos con una cotización sin perder un centavo.
- Pases: la menor cantidad posible. Primero se juntan los que se compensan de a dos (nunca empeora el resultado); si quedan 12 personas o menos, se buscan los subgrupos que se compensan solos (exacto); si quedan más, del saldo más grande al más chico. Nunca más de uno menos que las personas con saldo, y siempre el mismo resultado. Los pases que faltan no se guardan: se calculan.
- La IA nunca calcula: solo entiende el texto o la foto (D4 y D5).

### Calculadora (app/services/division/calculadora.py)
- Recibe nombres (los mismos sin tilde ni mayúsculas son la misma persona), cuánto puso cada uno y la forma de dividir. Si no viene el total, es lo que puso cada uno; si nadie puso, la cuenta (o los consumos o los montos) más los extras. cuenta es lo que dio la cuenta sin propina ni extras. La propina por porcentaje se calcula sobre lo consumido. Sin nadie que haya puesto, contesta solo cuánto le toca a cada uno.
- Errores: ErrorDivision con textos en errores.py (REGLAS_TEXTOS_WEB); el router los pasa a la respuesta. Topes: 50 personas, 100 consumos y 10 extras (esquema).

### Datos (migración a9c1e3f5b7d2, 10 tablas nuevas con RLS; no toca ninguna otra)
- grupos_division (dueño con cuenta, moneda principal, aprueba_dueno apagado por defecto), participantes_division (nombre y clave_persona, sin repetir en el grupo; usuario_id solo si usa Argentum; un pozo por grupo; activo falso si se fue), gastos_division (total, modo, turno, estado firme, en_duda o pendiente, versión y borrado que se puede deshacer), pagadores_gasto_division, items_gasto_division (consumos y extras), consumos_item_division, partes_gasto_division (lo que se cargó y lo que dio el motor), pases_division (avisado, confirmado o rechazado), invitaciones_division (solo el HMAC del link, nunca el link) y eventos_division (historial: no se edita ni se borra).
- Los estados, roles y modos se guardan como texto con CHECK; los modos, tipos y formas salen de app/core/division.py.
- Los vínculos con las finanzas de cada persona (su transacción, su deuda) no están acá: llegan en D2.

### Borrar una cuenta (cuenta.desvincular_usuario, lo llama usuario_service.eliminar_usuario)
- En los grupos de otros queda su nombre, sin vínculo y sin alias para cobrar. Sus grupos pasan a la persona con cuenta que sigue y está hace más tiempo; si no hay, se borran enteros. Una tabla nueva que cuelgue de un grupo se suma a borrar_grupos y a tests/division/ayuda_division.py.

### Carpetas e imports
- Valores compartidos en app/core/division.py; modelos en app/models/division.py; servicios en app/services/division/ (400 líneas por módulo como mucho); router app/routers/division.py; esquemas app/schemas/division.py; tests en tests/division/. Fuera del paquete y de su router solo se importa la puerta pública (__all__). El motor (calculo.py y pases.py) no importa base, modelos ni fechas y no usa float ni round. Lo controla tests/division/test_division_arquitectura_estatico.py.

### Tests
- test_division_casos_reales.py (casos de la vida real con el resultado sacado a mano), test_division_propiedades.py (miles de casos al azar con semilla fija y un oráculo aparte para la menor cantidad de pases), test_division_calculo.py, test_division_pases.py, test_division_api.py, test_division_modelo.py y test_division_migracion.py. Un caso nuevo se suma a CASOS.
