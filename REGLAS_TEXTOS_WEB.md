REGLAS DE LOS TEXTOS DE NOTIFICACIONES DE LA WEB — ARGENTUM
Vigentes desde el paso fase_notif_web1 (decisiones 1A, 2A y 3A de Sebastián, 16/11/2026); los errores del servidor, desde fase_notif_web2; el mail de contacto y "nuestro" en primera persona, desde fase_notif_web3.

Valen para todo texto que la web muestra sola, sin que la persona lo esté leyendo en una pantalla: los cartelitos (sileo: success, error, info, warning, action) y los avisos de la campanita (centro de notificaciones), incluido el cartelito que aparece cuando llega un aviso. Un texto nuevo o cambiado que no las cumple no se puede subir: lo frenan las pruebas automáticas (sección G). Si una regla choca con un caso nuevo, se cambia este archivo primero y después el código. Los textos de WhatsApp siguen REGLAS_TEXTOS_WHATSAPP.md; un texto que sale por los dos lados cumple los dos archivos.

Fuentes: Material Design, snackbars (mensajes breves sobre lo que se acaba de hacer, de uno o dos renglones); Nielsen, heurística 4 (consistencia: lo mismo se llama igual en todos lados) y heurística 2 (las palabras de la persona); Nielsen Norman Group, guía de mensajes de error (claro, preciso, sin culpar y con qué hacer); lectura en forma de F y frases cortas (Nielsen Norman Group; GOV.UK); avisos repetidos que se dejan de ver (Vance, Anderson y otros, Brigham Young University); memoria de trabajo de unas 4 cosas (Cowan 2001).


A. LAS 8 REGLAS

1. Lo importante, primero. El primer renglón dice qué pasó (y el monto, si hay). En la campanita ese renglón es el título: va en negrita y es lo único que se ve en el cartelito que aparece cuando llega el aviso.
2. Corto. Primer renglón de 90 caracteres o menos (el mismo límite que WhatsApp). Un cartelito es un solo renglón (title), sin description. Un aviso de la campanita tiene 7 renglones como mucho.
3. Hecho = qué cosa y cómo quedó, con punto: "Meta creada.", "Transacción eliminada.", "Billetera Galicia archivada.". Nunca "con éxito", "exitosamente", "correctamente" ni "Listo" al principio: el tilde verde ya dice que salió bien.
4. Error = qué no se pudo y qué hacer: "No se pudo eliminar la meta. Probá de nuevo.". Siempre "No se pudo" (o "No se pudieron" si la cosa va en plural), nunca "Error al", "No pudimos" ni "Intentá de nuevo". Si hay otra salida mejor que probar de nuevo, se dice esa: "No se puede eliminar una tarjeta con transacciones. Archivala.".
5. Faltan datos = qué completar, en positivo: "Ingresá un monto mayor a 0.", "Elegí una categoría.". Nunca "Seleccioná", "Debe", "válido", "inválido", "requerido", "excede".
6. Las palabras de la pantalla (decisión 1A): la cosa se llama como en el menú, el título o el botón de la pantalla donde está la persona (Billeteras → "billetera"; Transacciones → "transacción"; botón Eliminar → "eliminada"; Presupuestos, Metas, Suscripciones, Tarjetas, Informes). Los nombres de los campos, como en el formulario. Un aviso de la campanita usa la palabra de la pantalla a la que lleva al tocarlo.
7. Habla la app, no una persona: impersonal ("Se cambió...", "No se pudo...", "Te va a llegar un código..."). Nunca primera persona, ni singular ni plural ("anoté", "guardé", "voy a", "pudimos", "enviamos", "te mandamos", "vamos a", "nuestro", "nuestra", "nuestros", "nuestras", "nosotros": nunca "de nuestro lado"). Siempre "vos" (nunca "tú": tienes, puedes, quieres, dime, escribe, envía, elige, ingresa, intenta, verifica).
8. Mismo formato en toda la web (sección C).


B. PALABRAS PROHIBIDAS

"con éxito", "exitosamente", "correctamente", "Por favor", "realizar", "gestionar", "procesar", "operación", "válido", "inválido", "Error al", "debe/debés/deben", "requerido", "exceder", "ha sido/han sido", "intentá", tuteo, primera persona (regla 7, también "nuestro/a/os/as" y "nosotros"), "la web", siglas (REM, TNA, CFT, ARS, USD; "US$" sí, es como se ve un monto en dólares). "Listo" no puede ser la primera palabra. La tasa se dice "tasa ... por año" (nunca TNA).


C. FORMATO

1. Cada renglón que no es de una lista termina en ".", "?", "!" o ":".
2. Sin marcas: nunca "*" ni "_" (la negrita del título la pone la web). Sin comillas de ningún tipo: los nombres (de billeteras, metas, comercios, presupuestos, suscripciones) van sin comillas.
3. Listas: renglones que empiezan con "- " (la web los muestra como lista de verdad). Nunca "• ", "* " ni "1) " al principio de un renglón. Las tarjetas sí llevan "••••" en el nombre ("Visa Galicia •••• 1506").
4. Montos con formatear_monto (backend) o formatMonto (front). Sin centavos (redondeo al peso), salvo cuotas y facturas, que muestran el monto exacto.
5. Fechas: "hoy", "mañana", "ayer" o "d/mm" con el día sin cero y el mes con dos dígitos ("4/12", "22/11", "9/10"). Nunca el año, nunca "04/12", nunca "anteayer" ni "el 9 de octubre".
6. Tarjetas como en el menú de tarjetas: nombre_tarjeta_wpp(tarjeta) del backend ("Visa Galicia •••• 1506").
7. Sin raya larga (—, –), sin plurales con paréntesis ("movimiento(s)": se elige singular o plural según el número), sin emojis, sin texto sin rellenar (None, null, undefined, nan, llaves).
8. Sin links escritos: lo que se toca es el aviso entero (deep_link) o un botón del cartelito. Un mail de contacto sí se escribe tal cual, porque no es un link: "Tu cuenta está suspendida. Si creés que es un error, escribí a srlargentum@gmail.com." (el control saca los mails antes de buscar links).


D. AVISOS DE LA CAMPANITA: TEXTOS EXACTOS

Cada renglón va separado por un salto de línea ("\n"). {fecha} es "d/mm". Montos de C4. Todos los textos se arman en un solo archivo nuevo del backend, app/services/textos_avisos_web.py (funciones puras), y los servicios lo llaman.

N1 Cambio de contraseña (MENSAJE_CAMBIO_CONTRASENA, deep_link /app/perfil):
  Se cambió la contraseña de tu cuenta.
  Si no fuiste vos, cambiala ya.
N2 Cambio de email (deep_link /app/perfil):
  Se cambió el email de tu cuenta.
  Si no fuiste vos, cambiá tu contraseña ya.
N3 Billetera sin saldo (los 4 lugares de SALDO_CERO): Tu billetera {nombre} se quedó sin saldo.
N4 Meta cumplida:
  ¡Completaste tu meta {nombre}!
  Juntaste {monto objetivo}.
N5 Factura: a 3 días: La factura de {descripcion} de {monto exacto} vence el {fecha}.   El día: La factura de {descripcion} de {monto exacto} vence hoy.
N6 Resumen de tarjeta por vencer: El resumen de tu {tarjeta} cierra el {fecha cierre} y vence el {fecha vencimiento}.
   El día (7.1 T5): El resumen de tu {tarjeta} vence hoy: {monto}.
   Con consumos en las dos monedas, {monto} dice las dos, primero los pesos: $50.000 y US$200. Solo en dólares: US$200. Nunca se suman. Vale también para N16.
   Si además queda saldo vencido de resúmenes anteriores (8.26 e), termina con " y te quedan {montos} vencidos." en vez de ".".
N7 Cuota sin tarjeta por vencer: La cuota {n} de {total} de {descripcion} vence el {fecha}: {monto exacto}.
   Desde V6, si la compra es sin tarjeta (Mercado Crédito y parecidos): La cuota {n} de {total} de {descripcion} sale de {cuenta} el {fecha}: {monto exacto}. (deep_link /app/transacciones?tab=cuotas)
   El día (7.1 T5): "hoy" en vez de "el {fecha}".
   N6 y N7 salen los días antes que elige la persona en Perfil (2 si no eligió) y el día.
N8 Suscripción, el día del cobro: Hoy se cobra {nombre}: {monto}.
N9 Suscripción, aviso antes: {nombre} se cobra el {fecha}: {monto}.   Con 1 día de anticipación: Mañana se cobra {nombre}: {monto}.
N10 Inactividad (deep_link /app/transacciones):
  Hace {dias} días que no cargás nada.
  Cargá tus gastos para ver en qué se va tu plata.
N11 Resumen de la semana:
  Una moneda: Esta semana entraron {ingresos} y gastaste {gastos}.
              Lo que más pesó: {categoría}.        (solo si hay categoría)
  Pesos y dólares: Tu resumen de la semana.
                   - En pesos: entraron {ingresos} y gastaste {gastos}.
                   - En dólares: entraron {ingresos} y gastaste {gastos}.
                   Lo que más pesó: {categoría}.   (solo si hay categoría)
N12 Fin del mes (RESUMEN_CICLO; reemplaza en la web el texto de formatear_resumen_ciclo):
  Una moneda, primer renglón según lo que quedó: Terminó tu mes: te sobraron {balance}.  /  Terminó tu mes: gastaste {lo que falta, sin signo} más de lo que entró.  /  Terminó tu mes: gastaste lo mismo que entró.
              Entraron {ingresos} y gastaste {gastos}.
  Pesos y dólares: Terminó tu mes.
                   - En pesos: entraron {ingresos} y gastaste {gastos}.
                   - En dólares: entraron {ingresos} y gastaste {gastos}.
  Después, en los dos casos: Lo que más pesó: {categoría} ({monto}).   (solo si hay categoría)
                             Gastos chicos que se repiten:             (solo si hay; como mucho 2)
                             - {categoría}: {monto} en {n} compras      ("en 1 compra")
N13 Presupuesto superado (también sale por WhatsApp si falla la plantilla: cumple los dos archivos de reglas): Te pasaste del presupuesto {nombre}: gastaste {gastado} de {límite}.
N14 Presupuesto cerca del límite (ídem): Ya usaste el {p}% del presupuesto {nombre}: {gastado} de {límite}.
N15 Reintegro pendiente: ¿Te llegó el reintegro de {monto} de {descripcion}?   (queda igual)
N16 Resumen sin pagar:
  El resumen de tu {tarjeta} venció el {fecha}: {monto}.
  ¿Ya lo pagaste?
  Si ya se pagó una de las dos monedas, {monto} es solo lo de la otra.
N17 Cobros de suscripción que faltaban: Se anotaron {n} cobros de {nombre} que faltaban.   Con 1: Se anotó 1 cobro de {nombre} que faltaba.
N18 Aviso de fin de mes (PROYECCION_NEGATIVA, texto_aviso_fin_de_mes, compartido con WhatsApp; desde el 28/12/2026):
  Pesos: Ojo: el {fecha} te faltarían {monto} para cubrir lo que vence.
  Dólares: Ojo: el {fecha} te faltarían {monto} para cubrir lo que vence en dólares.
  {fecha} es el día del peor faltante (d/mm); 90 caracteres como máximo.
N19 Aviso del mes de una cuenta (AVISO_CUENTA, V6, decisiones 16A, 1A y 2A; como mucho uno por mes, el de más plata; deep_link /app/billeteras/{id de la cuenta}):
  No rinde: {monto} de {cuenta} no rinden nada.
  Tope: {monto} de {cuenta} están por encima del tope y no rinden.
  Inflación: {cuenta} rinde menos que la inflación.
             Rinde {r}% por mes y la inflación esperada es {i}%: pierde unos {monto} por mes.
  Comisiones: {cuenta} te cobra comisiones todos los meses.
              Te cobra unos {monto} por mes de comisiones ({monto anual} al año).
              La caja de ahorro en pesos es gratis por norma del Banco Central: pedila en tu banco.
  Los textos del detalle de la cuenta son los mismos sin el renglón con la cuenta: texto_cuenta_no_rinde, texto_cuenta_tope, texto_cuenta_inflacion y texto_cuenta_mantenimiento (textos_avisos_web.py, como texto_aviso_cuenta).

N20 Recordatorio de una deuda o un cobro (CUOTA_VENCE, 7.1 T5; los días antes que elige la persona y el día; deep_link /app/deudas; {cuándo} es "hoy", "mañana" o "el {fecha}"; si el título pasa de 90 caracteres se recorta el nombre con "…"):
  Cuota de un préstamo: La cuota {n} de {total} de tu préstamo de {nombre} vence {cuándo}: {monto exacto}.
  Adelanto de sueldo: Tu adelanto de sueldo de {nombre} se descuenta {cuándo}: {monto}.
  Con tasa estimada, después del monto: " (estimado)".
  Lo que quedaste en devolverle a una persona: Quedaste en devolverle a {nombre} {cuándo}: {monto}.
  Si sale de una cuenta, segundo renglón: Sale de {cuenta}.
  Lo que una persona quedó en devolverte: {nombre} quedó en devolverte {cuándo}: {monto}.
  A la otra persona nunca se le escribe.

N21 Débito automático de la tarjeta (CUOTA_VENCE, 28/12/2026; el día del vencimiento, si la persona lo prendió; deep_link a la billetera de la tarjeta; {monto} en la moneda en que salió la plata; con dos cuentas, "{cuenta} y {cuenta}"):
  Se anotó el pago de tu {tarjeta}: {monto}.
  Salió de {cuenta}. Si no fue así, borralo.
  Pago mínimo: Se anotó el pago mínimo de tu {tarjeta}: {monto} (estimado).
  Dólares pagados con pesos: Se anotó el pago de tu {tarjeta}: {monto} (estimado).
  En los dos estimados, segundo renglón: Salió de {cuenta}. Si te cobraron otro monto, corregilo.

N22 a N31 Avisos de grupos compartidos de división de gastos (GRUPO_DIVISION, 7.14 D3 parte 2; solo campanita: nunca WhatsApp ni email; deep_link /grupos/{grupo_id}; si el texto pasa de 90 caracteres se recorta el nombre del gasto y después el del grupo con "…"):
  N22 Falta elegir pago por cambio de otro: Cambió {gasto} en {grupo}. Elegí de nuevo con qué pagaste.
  N23 Pase avisado a quien recibe: {persona} anotó que te pasó {monto} en {grupo}. ¿Te llegó?
  N24 Pase rechazado a quien pagó: {persona} dijo que no le llegó tu pase de {monto} en {grupo}.
  N25 Gasto en duda a quien lo cargó y al dueño: {persona} dijo que {gasto} no fue así en {grupo}.
  N26 Gasto pendiente al dueño: {persona} cargó {gasto} en {grupo}. Falta que lo apruebes.
  N27 Alguien se sumó al dueño: {persona} se sumó a {grupo}.
  N28 A quien sacaron: Ya no estás en {grupo}. Lo que tenías anotado en tus cuentas queda igual.
  N29 Novedades agrupadas sin leer (cambia de número en el mismo aviso): Hay 1 novedad en {grupo}.  /  Hay {n} novedades en {grupo}.
  N30 A quien le pasaron el grupo: {persona} te pasó el grupo {grupo}. Ahora lo manejás vos.
  N31 Al borrar el grupo a los demás con cuenta: {persona} borró {grupo}. Lo que tenías anotado en tus cuentas queda igual.

Los datos de las plantillas de Meta (datos_template) no cambian: las plantillas viven en Meta.


E. CARTELITOS

1. Cada texto viejo y su texto nuevo están en TABLA_CARTELITOS_WEB.txt (aprobada con este archivo). Un cartelito nuevo sigue las reglas A a C con las mismas formas de la tabla.
2. Todo error que viene del servidor pasa por getErrorMessage(error, '<texto propio>'), y el texto propio cumple estas reglas. Nunca se muestra error.response.data.detail ni un mensaje del servidor sin pasar por getErrorMessage. getErrorMessage muestra el texto del servidor solo si cumple estas reglas (problemasTextoWeb da []); si no, muestra el texto propio del lugar. ERROR_MAP (src/utils/errorMessages.ts) solo traduce los textos técnicos que el servidor no puede evitar (validaciones automáticas en inglés y errores HTTP genéricos), y sus traducciones cumplen estas reglas.
3. Cartelito de un aviso que llega: muestra solo el título (primer renglón) del aviso.
4. Cartelito con botón (action): el botón dice la acción con una palabra ("Deshacer").
5. Errores del servidor (backend): todo texto que el servidor manda como error a la web cumple estas reglas: el detail de HTTPException, el message de un error con el formato del proyecto ({"error": {"message": ...}}), los mensajes de los manejadores de errores de app/main.py, las constantes que se usan como detail y los mensajes de las excepciones que un router devuelve con str(e). Los textos de cada error están en TABLA_ERRORES_SERVIDOR.txt del backend.
6. Compra con tarjeta en un pago, en la lista de Transacciones y en Inicio (src/utils/cuentaTarjeta.ts): "Cuenta el {d/mm}" mientras no suma y "Compra del {d/mm}" cuando ya cuenta. Es una etiqueta corta al lado de la categoría: sin punto final. Si se compró en dólares y se pagó con pesos, el monto va en pesos y la etiqueta suma los dólares: "Compra del {d/mm} · {dólares}", o solo los dólares en una cuota. En el detalle de la compra: "Pagado con pesos: {pesos}", con "(estimado)" si no se cargó cuánto salió.
7. Tarjeta ¿Cómo llegás a fin de mes? (fin_de_mes_textos): cuando suele entrar algo más sin fecha fija (diferencia de $1.000 o más entre lo posible y lo esperado), la nota que explica el extremo alto dice: Suele entrarte algo más, hasta {monto redondeado al mil}. No lo cuento como seguro. Cuando hay cobros pendientes en el mes y alguno es estimado, la nota "Suma tu cobro habitual del ..." o "Suma los {n} cobros habituales que te faltan: ..." termina con "+{monto} (estimado)." (ej. "+$1.000.000 (estimado)." o "+$2.500.000 (estimado).") y el supuesto pasa a "Tu próximo cobro es estimado: hay pocos anotados." (con uno) o "Alguno de tus cobros es estimado: hay pocos anotados." (con más de uno). En la tarjeta de la web siempre se dice "mes" y nunca "ciclo": "Último día de tu mes", "Esperando tu cobro" (mientras espera el cobro), "Es con lo que llegarías al {dd/mm}, cuando termina tu mes.", "Es con lo que llegarías al {dd/mm} sin contar tu cobro del {dd/mm}, que todavía no entró." (mientras espera el cobro que arranca el mes y ya no lo suma), "Sin cambios en tu mes.", "{+/-monto} en tu mes (empezaste con {monto}).", "Como hoy termina tu mes, ya no resta gastos estimados.", "Todavía no registraste gastos cotidianos este mes.", "Llevás {monto} en gastos cotidianos este mes.". En linea_cobro: "Hasta tu próximo cobro (el {dd/mm}) te quedan {monto}." o, si el cobro se dijo entre dos días, "Hasta tu próximo cobro (entre el {desde} y el {hasta}) te quedan {monto}." (si es negativo: "te faltan {monto}."; si sale igual al libre de hoy, sin fecha o atrasado: null; no se repite en las notas de respaldo). Cuando el próximo cobro cae fuera del mes y se dijo entre dos días, la nota de respaldo dice "Tu próximo cobro suele llegar entre el {desde} y el {hasta}.".
   En las demás pantallas también se dice "mes" ("Este mes", "Mes anterior", "Balance del mes", "Sin movimientos en este mes", "Resumen de fin de mes") y nunca "ciclo". En Presupuestos, que pueden ser semanales o quincenales, se dice "período" ("Gastado en este período", "Empezar otro período", "Períodos anteriores"). Análisis, sus informes, el PDF y el Excel se cambian en un paso propio.
8. Cobros (cobros_dichos_service, cobros_persona_service, preguntas_cobro_service, analisis_comparativa_service y /cobros):
   - Fechas y formas: "El 5 de cada mes", "El 5 o el día hábil anterior", "El 5 o el día hábil siguiente", "Último día hábil", "Primer día hábil", "2.º día hábil" (hasta "10.º día hábil"), "Último viernes", "Entre el 1 y el 10", "El 5 y el 20", "Por quincena", "Todos los viernes" (sábados y domingos en plural), "Por semana", "Cada 14 días, los viernes", "Cada 14 días", "Por día o por trabajo", "Sin fecha fija", "Una vez por mes".
   - Detalle y monto: "Según lo que anotaste." en los aprendidos por la app; "Suele ser unos {monto redondeado}." (único lugar donde aparece un monto).
   - Modo del mes: "Tu mes arranca siempre el mismo día." (fijo); "Tu mes arranca cuando cobrás." (cobro elegido activo); "Tu mes va a arrancar con el cobro que más te pague, cuando haya dos meses anotados." (cobro sin elegir); "Elegí con qué cobro arranca tu mes." (elegido pero terminado).
   - Elegir cuándo arranca (pantalla "Cuándo arranca tu mes"): "Cuando cobro {nombre}", "Con el que más me paga" (solo si ya está elegido y falta saber cuál es), "Siempre el mismo día"; si el día es una regla, debajo "¿Qué día?" con la de hoy ("Último día hábil", "El 5 o el día hábil anterior") y "Otro día".
   - Vista previa (/cobros/vista-previa) y aviso al dejar de arrancar: "Tu mes iría del {d} de {mes} al próximo cobro." (cuando cobro); "Tu mes iría del {d1} al {d2} de {mes}." o "Tu mes iría del {d1} de {mes1} al {d2} de {mes2}." (siempre o null); "Tu mes va a arrancar con el cobro que más te pague, cuando haya dos meses anotados." (el que más paga); "Con eso tu mes va a arrancar siempre el 1 de cada mes." (aviso_deja_de_arrancar).
   - Comparativa de dos meses (duracion_texto): "{Mes A} duró {dA} días y {mes B}, {dB}." (dos meses cerrados con 4 días o más de diferencia); "Este mes ya lleva {dA} días y {mes B} duró {dB}." (mes actual con 4 días o más sobre el total del otro).
   - Ficha de admin (solo lectura, sin montos): "{Nombre}: {texto de cobro}" (y " (según lo que anotó)" al final si es aprendido).
   - Preguntas sobre cobros (S4, textos_avisos_web, tope 90 caracteres recortando el nombre con "…"):
     * Cobro pendiente: "¿Ya cobraste?" / "{Nombre}, esperado el {d/mm}."; si ya entró una parte: "¿Ya cobraste lo que faltaba?" / "{Nombre}: faltan {monto}.". Botones: "Sí, anotarlo", "Una parte", "Todavía no", "Este mes no cobro" ("Este mes no hay más" si ya entró una parte; "Esta semana ..." si cobra por semana, "Esta quincena ..." por quincena o cada 14 días), "Ya no lo cobro". Alta: "La última vez: {monto}.".
     * Varios pendientes tras actualizar saldo: "¿Cuáles te entraron?" / "Marcá los que ya cobraste.". Opciones: "{Nombre}, {d/mm}: {monto}". Botones: "Listo", "Ninguno".
     * Cambio de monto: "¿Es lo que vas a cobrar ahora o hubo algo extra?" / "{Nombre} del {d/mm}: {monto}.". Botones: "Es lo nuevo", "Hubo algo extra", "No sé".
     * Cambio de fecha: "Estás cobrando {texto de cobro}. ¿Lo cambio?". Botones: "Sí", "No", "No me lo preguntes más".
     * Ofrecer el modo: "Cobrás {texto de cobro}. ¿Querés que tu mes arranque cuando cobrás?" / "Este mes iría del {d/mm} al {d/mm}." o "Este mes iría del {d/mm} hasta que cobres.". Botones: "Sí", "Dejarlo como está".
   - Errores: "Elegí desde qué día y hasta qué día.", "El día tiene que ser del 1 al 31.", "Elegí qué día cobrás.", "Elegí con qué cobro arranca tu mes.", "Con ese cobro no puede arrancar tu mes. Elegí otro.", "Ya tenés 10 cobros. Sacá uno para agregar otro.", "Elegí dos cobros para juntar.", "Solo se pueden juntar cobros en la misma moneda.", "Ese cobro no está junto con otro.", "Ese cobro ya no existe.", "Esa pregunta ya no está.", "Elegí una de las opciones.", "Ese cobro ya está anotado.".


F. CÓMO SE GUARDA Y SE MUESTRA UN AVISO

1. Backend: el aviso se guarda como texto plano, un renglón por línea, listas con "- ". limpiar_mensaje_web saca links renglón por renglón y nunca junta renglones.
2. Front: parsearAviso(mensaje) (src/utils/avisoNotificacion.ts) devuelve el título y los bloques (párrafos y listas). La campanita muestra el título en negrita, los párrafos debajo y las listas como lista, con los componentes y estilos de la propia campanita (misma letra, mismos colores, sin chips ni carteles nuevos). Los avisos viejos guardados con marcas de WhatsApp (*, _, "• ") se muestran sin las marcas.


G. EXCEPCIONES (las únicas)

1. Paneles de administración (src/pages/admin y AdminPage): pueden usar palabras técnicas de su pantalla ("scheduler", "monitor"), pero cumplen el resto.
2. Webhooks de WhatsApp y Meta (app/routers/whatsapp_ia.py y app/routers/whatsapp/): sus errores los recibe Meta, no la persona.
3. Plantillas de Meta: viven en Meta y se cambian aparte.


H. CÓMO SE CONTROLA (pruebas automáticas)

1. Backend: app/core/reglas_texto_web.py::problemas_texto_web(texto) -> list[str]. Front: src/utils/reglasTextoWeb.ts::problemasTextoWeb(texto). Dan los mismos códigos para los mismos textos (W1 a W13).
2. Backend: cada familia de D tiene un test que compara el texto exacto y que pasa problemas_texto_web; un test estático revisa todo texto que llega a crear_notificacion.
3. Front: un test de Vitest recorre todo src y revisa con problemasTextoWeb cada texto de cada cartelito (también los que salen de variables, constantes y funciones); si un cartelito no se puede resolver a textos fijos ni pasa por getErrorMessage o parsearAviso, el test falla.
4. Backend: tests/test_reglas_texto_web_errores.py revisa con problemas_texto_web todo texto de error del servidor de E5 (salvo G2).
5. Todo texto nuevo lleva un test que compara el texto exacto.
