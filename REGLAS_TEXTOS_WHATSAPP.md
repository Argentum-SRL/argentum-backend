REGLAS DE LOS TEXTOS DEL BOT DE WHATSAPP — ARGENTUM
Vigentes desde el paso fase_textos_wpp (aprobadas por Sebastián el 16/11/2026).

Todo mensaje que el bot manda por WhatsApp cumple estas reglas, siempre y en todos los casos. Un texto nuevo o cambiado que no las cumple no se puede subir: lo frenan las pruebas automáticas (sección F). Si una regla choca con un caso nuevo, se cambia este archivo primero y después el código.

Fuentes de cada regla: lectura en forma de F y frases cortas (Nielsen Norman Group; GOV.UK: con frases de 14 palabras se entiende más del 90%, con 43 menos del 10%); avisos repetidos que se dejan de ver (Vance, Anderson y otros, estudios con resonancia, Universidad Brigham Young); memoria de trabajo de unas 4 cosas (Cowan 2001); hábito por sensación de logro inmediata (BJ Fogg, Tiny Habits); consistencia y palabras de la persona (reglas 2, 4 y 6 de Nielsen); preguntas cerradas y una por vez (guía de conversación de Google); errores con salida (guía de mensajes de error de Nielsen Norman Group); formato de WhatsApp (centro de ayuda de WhatsApp: _cursiva_, listas con "- " y "1. ").


A. LAS 8 REGLAS

1. Lo importante, primero. La primera línea dice qué pasó y con qué monto. Lo demás va abajo y solo si hace falta.
2. Nada repetido. Lo que es igual para todo el mensaje (la cuenta, la fecha, el aviso) se dice una sola vez. Como mucho un "Ojo:" por mensaje, que junta todo.
3. Corto. Una idea por línea, 90 caracteres como máximo por línea. Un registro es la confirmación y, como mucho, una línea más (más la lista si son varios). Con nombres largos (de cuentas, comercios o metas), el envío parte la línea en dos en el último ": ", ". " o ", " antes del carácter 90 (partir_lineas_wpp), con las mismas palabras; los textos de las pruebas, con los nombres de las pruebas, ya tienen que entrar sin partir.
4. Que se sienta logro. "Listo, anoté..." va primero y limpio; los avisos van después.
5. Las palabras de la persona (tabla B).
6. Una sola pregunta, que se contesta con sí o no (o con un número de una lista), y va al final del mensaje: después de la línea con la pregunta solo puede haber opciones de una lista ("- ", "1. ") o líneas que empiezan con "Sí:" o "No:". La pregunta dice la acción: "¿Lo anoto?", "¿Lo borro?", "¿Lo cambio?", "¿La doy de baja?".
7. Errores con salida: qué pasó, con palabras simples, y qué hacer ahora. Nunca solo "No pude procesar...".
8. Mismo formato en todo el bot (sección C).


B. PALABRAS

Se dice / no se dice nunca:
- "cuenta" / "billetera" (tampoco "billetera de inversión": "cuenta de inversión").
- "borrar", "borré", "lo borro" / "eliminar", "anular", "deshacer", "deshecha".
- "reintegro" / "devolución" (el verbo "te devolvieron" sí se puede).
- "anoté", "lo anoto", "guardé" / "registrado", "registrada", "registrados", "registrar".
- "gasto", "ingreso" ("movimientos" solo cuando en el mismo mensaje hay gastos e ingresos) / "egreso", "egresos".
- "este mes" (con las fechas si hace falta: "este mes (desde el 30/10)") / "ciclo", "período", "balance", "proyección".
- "pase" o "pasaste" para transferencias entre cuentas propias.
- "miargentum.com" / "la web", "la web de Argentum".
- Nunca: "Por favor", "gestionar", "realizar", "corresponde", "operación", "válido", "inválido", "importe", "percepción", "con éxito", "procesar", "Aviso:", siglas (REM, TNA, CFT, ARS, USD). "US$" sí (es como se ve un monto en dólares).
- Siempre "vos" (nunca "tú": tienes, puedes, quieres, dime, escribe, envía, elige, ingresa, intenta, verifica, debes).
- Siempre en singular cuando habla el bot ("anoté", "di de baja", "no encontré"); nunca "dimos", "encontramos", "anotamos", "contactanos".


C. FORMATO

1. Listas: cada opción en su renglón, empezando con "- " (viñetas) o con "1. ", "2. "... (numeradas). WhatsApp las muestra con sangría y separadas, como listas de verdad. Nunca "• ", "* " ni "1) " al principio de un renglón. Sin renglón vacío antes de la lista ni entre opciones. La única excepción es el aviso de una sola línea "¿Qué era? 1) Me pagaron 2) Me devolvieron parte de un gasto 3) Solo pasó por mi cuenta" (decisión del 27/10: tiene que ser una línea).
2. Ejemplos y palabras de la persona en cursiva de WhatsApp (guion bajo de los dos lados, pegado al texto): _gasté 5000 en el kiosco_, _borrá eso_, _kiosco_. Nunca comillas de ningún tipo («», "", ''). Los nombres de cuentas, comercios, metas y suscripciones van sin comillas ni cursiva.
3. Sin negritas: nunca un asterisco.
4. Montos con formatear_monto y sin centavos (redondeo al peso), salvo en los renglones que hablan de cuotas o de una factura, que muestran el monto exacto con centavos si los tiene.
5. Fechas: hoy no se dice; "ayer"; cualquier otra, "9/10" o "el 9/10". Nunca el año completo, nunca "anteayer" ni "el 9 de octubre". Los meses solos sí se nombran ("el resumen de diciembre").
6. Tarjetas: red, banco y terminación, como en el menú de tarjetas: "la Visa Galicia •••• 1506". Si falta el banco: "la Visa •••• 1506".
7. Sin raya larga (—, –), sin plurales con paréntesis ("movimiento(s)"), sin emojis, sin texto sin rellenar (None, nan, null, llaves).
8. Avisos: empiezan con "Ojo:", una línea de 90 caracteres o menos, al final del mensaje, uno solo por mensaje.
9. Link: cuando el mensaje manda a la web dice "miargentum.com" (sin vista previa).
10. Botones y listas (desde K5, 02/12/2026). El texto de cada mensaje no cambia: el envío lo convierte solo (app/services/wpp_interactivos.py) y lo que se guarda y compara la suite es el texto de siempre. Pregunta de sí o no: botones Sí y No. Pregunta con lista numerada: hasta 3 opciones de 20 caracteres o menos van como botones; si no, un botón Elegir cuenta, Elegir tarjeta o Elegir abre la lista (hasta 10 renglones de 24 caracteres; el nombre largo se corta con … y va completo abajo); con más de 10 cuentas o tarjetas, 9 y Otra. ¿Qué era?: botones Me pagaron, Reintegro y Pasó por mi cuenta (con la opción 4 de D24, la lista Elegir con esos tres y Me debían esa plata). ¿Tu banco te deja quedar en negativo?: botones Sí, No y No sé. ¿Los {monto} son el total o cada cuota?: botones El total y Cada cuota. Ayuda, saludo y No te entendí: botón Ver funciones con la lista de funciones. Tocar un botón es igual que escribir su respuesta, y escribir sigue andando. Botón de un mensaje anterior: Ese botón es de un mensaje anterior. Usá el del último mensaje.


D. TEXTOS EXACTOS POR FAMILIA

{x} es un dato. {fecha} es "", " (ayer)" o " (9/10)" según C5. {tarjeta} es como C6. Una línea por renglón. Si un texto de abajo choca con las reglas A a C, manda este texto y se avisa.

D1 Registro de un gasto (directo o al confirmar):
  Listo, anoté {monto} en {subcategoria} desde {cuenta}{fecha}.
  Si la cuenta queda en negativo, segunda línea: {cuenta} quedó en negativo.
  Si es de un banco, en pesos y nunca contestó, al final (7.1 T6b, D24): ¿Tu banco te deja quedar en negativo?
D2 Registro de un ingreso:
  Listo, anoté un ingreso de {monto} en {cuenta} ({subcategoria}).
  Con fecha: Listo, anoté un ingreso de {monto} en {cuenta} ({subcategoria}, {ayer o 9/10}).
D3 Varios en una misma cuenta:
  Listo, anoté {n} gastos desde {cuenta}:      (todos gastos)
  Listo, anoté {n} ingresos en {cuenta}:       (todos ingresos)
  Listo, anoté {n} movimientos en {cuenta}:    (mezclados)
  - {monto} en {subcategoria}                  (gasto, hoy)
  - {monto} en {subcategoria} · {ayer o 9/10}   (gasto con fecha)
  - {monto} en {subcategoria} (ingreso)        (ingreso dentro de una lista mezclada; con fecha: "(ingreso) · 9/10")
  Varias cuentas: Listo, anoté {n} gastos:  y cada renglón "- {monto} en {subcategoria} · {cuenta}" (más " · {fecha}" si tiene).
  Compra con tarjeta en una lista: "- {cuotas de D5 sin "Listo, anoté "} en {subcategoria} · {tarjeta sin "la "}".
  Nunca la línea "Registrados.".
D4 Ya anotado: sí después de un registro directo → Ya lo había anotado.  /  Ya confirmado antes → Ya estaba anotado.  /  Nada para confirmar → No tengo nada pendiente para confirmar.  /  Pasaron más de 30 minutos → Pasó mucho tiempo y lo descarté. Mandámelo de nuevo.  /  Cancelado → Listo, cancelado.  /  Duplicado que no se anota → Listo, no lo anoto.
D5 Tarjeta de crédito:
  Propuesta en cuotas: {n} cuotas de {cuota} en {subcategoria} con {tarjeta} ({total}).
                       La primera vence el {dd/mm}. ¿Las anoto?
  Propuesta en un pago: {total} en {subcategoria} con {tarjeta}, en un pago.
                        Vence el {dd/mm}. ¿Lo anoto?
  Anotado en cuotas: Listo, anoté {n} cuotas de {cuota} en {subcategoria} con {tarjeta}.
                     La primera entra en el resumen de {mes}.
  Anotado en un pago: Listo, anoté {total} en {subcategoria} con {tarjeta}, en un pago.
                      Entra en el resumen de {mes}.
  Con otra fecha que hoy, la propuesta la dice: "... con {tarjeta} ({total}, {ayer o 9/10})." en cuotas y "..., en un pago{fecha}." en un pago (igual en D5b).
  Si la fecha pedida no se puede usar, primera línea: el texto de D12 (Fecha futura o Más de 60 días).
  ¿Total o cuota?: ¿Los {monto} son el total o cada cuota?   (si no se entiende: Decime si es el total o cada cuota.)
  ¿Con qué tarjeta?: ¿Con qué tarjeta fue?  + lista numerada "1. Visa Galicia •••• 1506"
    Varios gastos en un mensaje: ¿Con qué tarjeta fueron los gastos?  Si falta en algunos: ¿Con qué tarjeta fueron los {monto} de {subcategoria}?  + la lista.
  Sin tarjetas: No tenés tarjetas de crédito cargadas.
                Agregala en miargentum.com o decime de qué cuenta salió y lo anoto como gasto.
  Pago del resumen: El pago del resumen se carga en miargentum.com, no por acá.
D5b Cuotas sin tarjeta (VG, D-CST: Mercado Crédito y parecidos; cada cuota sale sola de la cuenta):
  Propuesta en cuotas: {n} cuotas de {cuota} en {subcategoria} desde {cuenta} ({total}).
                       Sin tarjeta: la primera sale sola el {dd/mm}. ¿Las anoto?
  Propuesta en un pago: {total} en {subcategoria} desde {cuenta}, en un pago.
                        Sin tarjeta: sale solo el {dd/mm}. ¿Lo anoto?
  Anotado en cuotas: Listo, anoté {n} cuotas de {cuota} en {subcategoria} desde {cuenta}.
                     Sin tarjeta: cada cuota sale sola de esa cuenta; la primera, el {dd/mm}.
  Anotado en un pago: Listo, anoté {total} en {subcategoria} desde {cuenta}, en un pago.
                      Sin tarjeta: sale solo de esa cuenta el {dd/mm}.
  ¿De qué cuenta?: ¿De qué cuenta salen las cuotas?  + lista numerada de cuentas (sin inversión ni plazo fijo).
  ¿Total o cuota?: como en D5.  Sin monto: Decime cuánto salió y en cuántas cuotas.
  Sin cuentas: No tenés cuentas para pagar las cuotas. Creala en miargentum.com
  Cuándo: el mensaje dice Mercado Crédito, cuotas sin tarjeta o sin tarjeta; o habla de cuotas, no nombra
  una tarjeta y la persona no tiene tarjetas cargadas (antes contestaba Sin tarjetas). Mercado Crédito elige
  sola la cuenta de día a día de Mercado Pago. Nunca se anota directo: siempre se confirma.
D6 Propuestas (cuando hay que confirmar):
  Gasto: ¿Anoto {monto} en {subcategoria} desde {cuenta}{fecha}?
  Ingreso: ¿Anoto un ingreso de {monto} en {cuenta} ({subcategoria})?
  Varios: ¿Anoto estos {n} gastos desde {cuenta}?  + la lista de D3 (o "¿Anoto estos {n} gastos?" con la cuenta en cada renglón).
  Las líneas extra (ya tenías cargado, rendimientos, salteados) van ANTES de la pregunta.
  Dólares desde una cuenta en pesos: {usd} en {subcategoria} desde {cuenta}: son {pesos} (oficial {cotizacion} + {n}%).
                                     ¿Lo anoto? Si te cobraron otro monto en pesos, decime cuánto.
    Sin cotización: {usd} en {subcategoria} desde {cuenta}. ¿Cuántos pesos te cobraron?
D7 Preguntas de cuenta:
  ¿De qué cuenta salió?   /   ¿A qué cuenta entró?   /   ¿De qué cuenta salieron los gastos?   /   ¿A qué cuenta entraron los ingresos?
  Con monto: ¿De qué cuenta salieron los {monto} de {subcategoria}?
  + lista numerada sin renglón vacío: 1. Efectivo Pesos
  Número fuera de la lista: Ese número no está en la lista. Elegí del 1 al {n}.
  No encontrada: No encontré esa cuenta. Elegí una:  + la lista.  (tarjeta: No encontré esa tarjeta. Elegí una: + la lista.)
  Si no fue con tarjeta ("fue con débito", "con efectivo", "con ninguna"): la propuesta de siempre desde esa cuenta, o ¿De qué cuenta salió?
    Sin cuentas en esa moneda: No tenés cuentas en {pesos | dólares}. Creala en miargentum.com
  Otra moneda: {cuenta} es en {moneda de la cuenta} y el gasto es en {moneda del gasto}. Elegí otra:  + la lista.
  ¿Cuenta o tarjeta?: ¿Fue con la cuenta o con la tarjeta?  + "1. Cuenta {cuenta}" y "2. Tarjeta {tarjeta sin "la "}".
  Billetera sin esa moneda (5A, fase_vc4c): {billetera} no tiene cuenta en {pesos | dólares}.
                                            + "1. Crearla" y "2. Era otra de tus cuentas".
  Entidad sin cargar: No tenés {entidad} cargada.  + las mismas dos opciones.
  Sin ninguna cuenta en esa moneda: {billetera} no tiene cuenta en {pesos | dólares}. ¿La creo?
  (El gasto en dólares desde una billetera con solo pesos sigue con la pregunta de los pesos.)
D8 Duplicados:
  A las {hora} ya anotaste {monto} en {subcategoria}. ¿Lo anoto otra vez?
  Lista con dos iguales: Mandaste 2 veces {monto} en {subcategoria}. ¿Anoto los dos?
  Ya cobrada una suscripción: {suscripcion} ({monto}) ya se cobró solo este mes. ¿Lo anoto igual?
D9 Borrar:
  ¿Borro {monto} en {subcategoria} desde {cuenta}{fecha}?   /   ¿Borro el ingreso de {monto} en {cuenta}?
  ¿Borro {monto} en {subcategoria} con {tarjeta}?   /   ¿Borro la compra de {monto} en {n} cuotas con {tarjeta}?
  ¿Borro el pase de {monto} de {origen} a {destino}?   /   ¿Borro los {n} pases que anotaste recién?
  ¿Borro los {n} gastos que anotaste recién?   /   ¿Borro el aporte de {monto} a tu meta {meta}?
  ¿Borro el reintegro de {monto} de {compra}?
  Si borrar arrastra otra cosa, una línea ANTES de la pregunta: Si lo borro, también se borra su reintegro de {monto}.  /  Si lo borro, los {monto} que te devolvieron vuelven a ser un cobro.
  Hecho: Listo, lo borré.  /  Listo, borré los {n} gastos.  /  Listo, borré los {n} pases.  /  Listo, borré el reintegro.
  Si la compra ya estaba en un resumen pagado y sobra plata en ese pago, una línea al final (una sola vez aunque sean varios): Quedó de más en el pago del resumen: corregilo en miargentum.com
  Nada que borrar: No hay nada para borrar.
  Más de 30 minutos: Pasaron más de 30 minutos. Borralo en miargentum.com
  Nada anotado por acá: No anotaste nada por acá en los últimos 30 minutos. Borralo en miargentum.com
  Cuota de tarjeta: Las cuotas de tarjeta no se borran por acá. Borrala en miargentum.com
  Pago de resumen / aporte a meta / reintegro: {Los pagos de resumen | Los aportes a metas | Los reintegros} no se borran por acá. Hacelo en miargentum.com
  Cobro de suscripción: Los cobros de suscripciones se cambian en miargentum.com
  Error: Hubo un problema y no borré nada. Probá de nuevo en un rato.
D10 Corregir:
  Cambia un solo dato: ¿Lo cambio de {viejo} a {nuevo}?   (monto: "de $30.000 a $3.000"; cuenta: "de Galicia a Santander"; categoría: "de Kiosco a Supermercado"; fecha: "de hoy a ayer")
  Cambian varios: ¿Lo dejo en {monto} en {subcategoria} desde {cuenta}{fecha}?
  Hecho: Listo, quedó {monto} en {subcategoria} desde {cuenta}{fecha}.
  Hecho con categoría nueva + memoria: Listo, lo pasé a {subcategoria}.
                                       ¿Siempre que digas _{palabra}_ lo pongo ahí?
                                       (las dos líneas juntas, sin renglón vacío en el medio: van en la misma parte del mensaje)
  Memoria sí: Listo, lo voy a recordar.   Con anteriores: Listo, lo voy a recordar.
                                                        ¿Paso también {el gasto anterior | los {n} gastos anteriores} de _{palabra}_ a {subcategoria}?
  Hecho: Listo, pasé {1 gasto | {n} gastos} a {subcategoria}.   Memoria no: Listo, solo esta vez.   Anteriores no: Listo, quedan como estaban.
  No entendí qué cambiar: No entendí qué querés cambiar. Por ejemplo: _eran 3000_ o _fue con Santander_.
  Reintegro en el medio: Primero sacá el reintegro en miargentum.com y después cambiá la cuenta.
  Fecha que no se puede usar: Todavía no pasó esa fecha: queda como estaba.  /  Solo anoto hasta 60 días para atrás. Cambialo en miargentum.com
  Compra con tarjeta: igual, con "con {tarjeta}" en lugar de "desde {cuenta}": ¿Lo dejo en {monto} en {subcategoria} con {tarjeta}{fecha}?  /  Listo, quedó {monto} en {subcategoria} con {tarjeta}{fecha}.
  Cuotas ("eran 6 cuotas"): sin confirmar, la propuesta de nuevo con esas cuotas.
    Si no queda claro cuántas: ¿Cuántas cuotas fueron? Decime, por ejemplo: _eran 6 cuotas_.
    Ya anotada: Las cuotas no se cambian por acá. Borrala con _borralo_ y mandamela de nuevo.
    En una lista sin confirmar: Las cuotas no se cambian por acá. Mandame el gasto de nuevo, con las cuotas.
  Lo que no se puede cambiar en una compra con tarjeta o en cuotas se dice ANTES de preguntar:
    Pasarla a una cuenta: Esa compra es con tarjeta. Borrala con _borralo_ y mandamela de nuevo.
    Con cuotas pagas (monto, fecha o cuenta): Esa compra ya tiene cuotas pagas. Cambiala en miargentum.com
    Con reintegro (monto, fecha o cuenta): Primero sacá el reintegro en miargentum.com y después cambiá la compra.
    Sin tarjeta, con una fecha en la que ya habría salido una cuota: Con esa fecha ya salió una cuota. Borrala con _borralo_ y mandamela de nuevo.
D11 Transferencias entre cuentas (el modelo a seguir; quedan igual salvo lo que choca con B y C):
  Listo. Pasaste {monto} de {origen} a {destino}{fecha}.   (con comisión: ", con {monto} de comisión")
  Propuesta: ¿Paso {monto} de {origen} a {destino}{fecha}?   Con cuenta nueva: Creé {cuenta}. ¿Paso {monto} de {origen} a {destino}?
  Compra de dólares: Salen {pesos} de {cuenta en pesos} y entran {usd} a {cuenta en dólares} (a {cotizacion}).
                     ¿Anoto la compra?
  Venta: Salen {usd} de {cuenta en dólares} y entran {pesos} a {cuenta en pesos} (a {cotizacion}).
         ¿Anoto la venta?
  Hecho: Listo. Compraste {usd} por {pesos}.  /  Listo. Vendiste {usd} por {pesos}.
  Cotización: ¿A cuánto compraste o cuántos pesos pagaste?  /  ¿A cuánto vendiste o cuántos pesos recibiste?  /  ¿A cuánto compraste o cuántos dólares entraron en {cuenta}?  /  ¿A cuánto vendiste o cuántos pesos entraron en {cuenta}?
  Cotización rara: ¿{cotizacion} por dólar? Hoy el dólar está a {referencia}. Revisá el número y mandámelo de nuevo.
  Misma cuenta: Pusiste la misma cuenta de los dos lados. ¿A qué otra cuenta lo pasaste?
  Sin cuenta de efectivo: No tenés una cuenta de efectivo en {pesos | dólares}. Creala en miargentum.com
  Mezcla con gastos: Mandame aparte las transferencias, retiros de cajero y compras de dólares.
D12 Errores y límites:
  Error general: Hubo un problema y no anoté nada. Probá de nuevo en un rato.
  No entendí (una sola versión): No te entendí. Probá así: _gasté 5000 en el kiosco_ o _cuánta plata tengo_.
  Solo un número: Mandaste solo un número. Decime en qué, por ejemplo: _5000 kiosco_.
  Más de 10 en un mensaje: Mandame hasta 10 movimientos por mensaje.
  Fecha futura: Todavía no pasó esa fecha: va con fecha de hoy.
  Más de 60 días: Solo anoto hasta 60 días para atrás: va con fecha de hoy.
  ("va" sirve igual en una propuesta y en un registro directo.)
  Cuotas fuera de rango: Las cuotas tienen que ser entre 1 y 48.
  Muchos mensajes: Estás mandando muchos mensajes seguidos. Esperá un minuto y seguimos.
  Muchos audios o fotos: Estás mandando muchos audios o fotos seguidos. Esperá un minuto y seguimos.
  Tope del día (una sola versión para texto y audio): Por hoy llegué al máximo de mensajes. Mañana seguimos; mientras, cargá en miargentum.com
  Tope del día de fotos: Por hoy no leo más fotos ni archivos. Escribime el gasto, por ejemplo: _2500 súper_.
  Tope del mes: Este mes ya no puedo responder por acá. Cargá tus movimientos en miargentum.com
  Mensaje largo: El mensaje es muy largo (máximo 1.500 caracteres). Mandámelo más corto.
  Audio largo / pesado / ilegible: El audio es muy largo (máximo 2 minutos). Mandá uno más corto o escribime.  /  El audio es muy pesado (máximo 8 MB). Mandá uno más corto o escribime.  /  No pude escuchar el audio. Escribime el gasto.
  Foto pesada / ilegible: La foto es muy pesada (máximo 5 MB). Mandá una más liviana.  /  No pude leer la foto. Escribime los datos.
  Cuenta, tarjeta o moneda que no aparece: No encontré esa cuenta. Mandame el gasto de nuevo con el nombre de la cuenta.  (tarjeta: ... con el nombre de la tarjeta.  moneda: Esa cuenta es en otra moneda. Mandame el gasto de nuevo con la cuenta correcta.)
  Un ítem de una lista que no se anota: No pude anotar {descripcion} ({monto}): {motivo corto}.  Motivos: "es en dólares y {cuenta} es en pesos", "no tenés cuentas en dólares", "el monto no está claro", "el monto es muy grande". Ninguno: No pude anotar ninguno.
  Sin categoría: No pude anotar {descripcion}. Decime en qué lo gastaste y lo anoto.
D13 Consultas:
  ¿Cuánto tengo?: Tenés {total} en tus cuentas.
                  Libres: {libre}, ya descontado lo que vence hasta el {dd/mm}.
                  En dólares: {total usd} (libres {libre usd}).
  Gastos: Este mes (desde el {dd/mm}) gastaste {total} en {n} gastos.
          Lo que más pesó: {cat1} ({monto1}) y {cat2} ({monto2}).
  Sin gastos: Hoy no anotaste gastos.  /  Este mes (desde el {dd/mm}) no encontré gastos de _{palabra}_.  /  El mes pasado (del {dd/mm} al {dd/mm}) no anotaste gastos en {categoria}.
  Sin gastos pero con compras que cuentan más adelante: Hoy anotaste {total}{ en {categoria} | de _{palabra}_} con tarjeta.  + renglón: Cuenta como gasto el {dd/mm}.  (varias fechas: ... cuando vence cada resumen.  Cuotas sin tarjeta: "para pagar después" en vez de "con tarjeta" y "cuando vence cada pago" en vez de "cuando vence cada resumen".)
  Ingresos y gastos del mes: Este mes (desde el {dd/mm}) entraron {ingresos} y gastaste {gastos}.
  Dólar: Dólar hoy:  + "- Blue: $1.450", "- MEP: $1.400", "- Oficial: $1.050".
  Metas: Tus metas:  + "- {meta}: {actual} de {objetivo} ({p}%)".
  Presupuestos: Tus presupuestos:  + "- {nombre}: usaste {usado} de {limite} (te quedan {resto})" o "(te pasaste por {exceso})".
  Suscripciones: Tus suscripciones:  + "- {nombre}: {monto} por mes"  y al final: Total por mes: {total}
  Errores de consulta: No pude ver {tu saldo | tus gastos | tus metas | tus presupuestos | el dólar} ahora. Probá de nuevo en unos minutos.
D14 ¿Me lo puedo permitir? y fin de mes: quedan como los dejó T1, con estos cambios (web y WhatsApp):
  "No te alcanza." + "No te alcanza ni para un mes." → una sola línea: No te alcanza ni para un mes.
  "No te alcanza." + "Con la plata de tus cuentas lo bancás {n} meses." → No te alcanza: con la plata de tus cuentas lo pagás solo {n} meses.  ("1 mes")
  "Cada mes vas a usar unos {x} de la plata que ya tenés en tus cuentas." → De cada cuota, unos {x} salen de la plata que ya tenés en tus cuentas.
  "Este ciclo ya te faltan..." → Este mes ya te faltan {x} para tus pagos; con esta compra, {y}.
  "Son 1 cuotas de {x}." → nunca: con 1 cuota se dice "en un pago".
  Peso de las cuotas (7.1 T6b, solo en cuotas y desde el 35%, igual que en la web, en dos renglones): Con esta compra, las cuotas del mes que viene serían el {p}% de lo que te entra. + Lo recomendable es no pasar del 35%.
  Nota de interés: Lo calculé sin interés. Si tiene, decime cuánto por año (por ejemplo, 60%).
  Precio pendiente (solo WhatsApp): Decime cuánto sale. Por ejemplo: _¿me puedo permitir algo de 300.000 en 6 cuotas?_   (cuotas: Decime en cuántas cuotas. Por ejemplo: ... )
  Fin de mes: "Puede que no hayas cargado todo: el rango ya lo tiene en cuenta." → Como puede faltar algo por cargar, te doy un número más bajo y uno más alto.
  Fin de mes, cobros posibles sin fecha fija (diferencia de $1.000 o más): Suele entrarte algo más, hasta {monto redondeado al mil}. No lo cuento como seguro.
  En fin de mes, los avisos ("Ojo:") van al final, después de la línea de dólares.
D15 Avisos de una línea:
  Saldo, un movimiento: Ojo: es de antes del {dd/mm}: cuenta en el mes, pero no cambia tu saldo.
  Saldo, varios de una cuenta y todos anteriores: Ojo: son de antes del {dd/mm}: cuentan en el mes, pero no cambian tu saldo.
  Saldo, algunos de una lista: Ojo: {el de {monto} es | {n} son} de antes del {dd/mm}: {cuenta | cuentan} en el mes, pero no {cambia | cambian} tu saldo.
  Saldo, varias cuentas, misma fecha de saldo y todos anteriores: Ojo: son de antes del {dd/mm}: cuentan en el mes, pero no cambian tus saldos.
  Saldo, varias cuentas en cualquier otro caso: Ojo: {n} son de antes de que cargaras tus saldos: cuentan en el mes, pero no los cambian.
  Resumen sin pagar: Ojo: el resumen de {tarjeta corta} de {monto} venció el {dd/mm} y sigue sin pagar.  (varios: Ojo: tenés {n} resúmenes sin pagar; el más viejo venció el {dd/mm}.)
    Con consumos en pesos y en dólares, {monto} dice los dos sin sumarlos: $50.000 y US$200. Lo mismo en "Resumen de tarjeta" de Lo que vence.
  Frescura: queda como está.
  Fin de mes (compartido con la web, N18; desde el 28/12/2026): Ojo: el {d/mm} te faltarían {monto} para cubrir lo que vence.  (dólares: Ojo: el {d/mm} te faltarían {monto} para cubrir lo que vence en dólares.)
  Lo que vence (7.1 T5; una sola vez por recordatorio, después del de resumen sin pagar y del de personas; {cuándo} es "hoy", "mañana" o "el {dd/mm}"; si pasa de 90 caracteres se recorta el nombre con "…"):
    Cuota de un préstamo: Ojo: {cuándo} vence la cuota {n} de tu préstamo de {nombre}: {monto exacto}.
    Adelanto de sueldo: Ojo: {cuándo} se descuenta tu adelanto de sueldo de {nombre}: {monto}.
    Devolverle a una persona: Ojo: quedaste en devolverle {monto} a {nombre} {cuándo}.
    Cobro pactado: Ojo: {nombre} quedó en devolverte {monto} {cuándo}.
    Cuota sin tarjeta: Ojo: {cuándo} vence la cuota {n} de {descripcion}: {monto exacto}.
    Resumen de tarjeta: Ojo: {cuándo} vence el resumen de {tarjeta corta}: {monto}.
    Dos o más: Ojo: tenés {n} vencimientos hasta {cuándo}: miralos en miargentum.com.   (todos hoy: Ojo: tenés {n} vencimientos hoy: miralos en miargentum.com.)
  Personas: Si te acordás para qué era, decime _era el súper_ y lo cambio.  /  Si te acordás qué era, decime _era un regalo_ y lo cambio.
  "Si fue con otra, decime cuál." y "Si fue con otra tarjeta, decime cuál." SE SACAN de todos los mensajes (se enseña una vez en la bienvenida).
D16 Facturas y fotos:
  Factura: Factura de {empresa}: {monto}, vence el {dd/mm}. ¿Ya la pagaste?   ("venció el", "vence hoy")
           Sí: la anoto como gasto de hoy desde {cuenta}.
           No: la guardo en miargentum.com y ahí te aviso antes de que venza.
  Factura en cuotas: Factura de {empresa} en {n} cuotas de {monto}: vencen el {dd/mm} y el {dd/mm}.   (montos distintos: "Factura de {empresa} en {n} cuotas: {monto} el {dd/mm} y {monto} el {dd/mm}.")
                     ¿Ya pagaste la primera?
                     Sí: la anoto como gasto de hoy desde {cuenta} y guardo {la otra | las otras {n}} en miargentum.com.
                     No: guardo las {n} en miargentum.com y ahí te aviso antes de que venzan.
  Guardada: Listo, la guardé en miargentum.com. Ahí te aviso 3 días antes y el día que vence.  /  vencida: Listo, la guardé en miargentum.com como vencida.  /  cuotas: Listo, guardé las {n} cuotas en miargentum.com. Ahí te aviso antes de cada una.
  Segunda cuota: Guardé la segunda cuota ({monto}, vence el {dd/mm}) en miargentum.com.  /  Guardé las otras {n} cuotas en miargentum.com.
  Ya guardada: Ya tenía guardada esa factura.   Pagada: Marqué pagada la factura de {empresa}.
  Comprobante sin vencimiento: ¿Anoto {monto} en {subcategoria} desde {cuenta}? Si todavía no la pagaste, decime que no.
  Foto: Ya tenías cargado todo lo que hay en la foto.  /  No encontré gastos para anotar en la foto.  /  Vi {n} movimientos y anoto los primeros 10. Mandame otra foto con el resto.
        Ya tenías cargado: {descripcion} ({monto}, {fecha}).
        Salteé {un pase | {n} pases} entre tus cuentas. Mandame cada uno aparte:  + lista "- $15.000".
        Salteé {un pago | {n} pagos} con tarjeta. Mandámelos escritos, con la tarjeta y las cuotas:  + lista "- Meli+ $20.990".
        Salteé {uno | {n}} en otra moneda. {Mandámelo escrito | Mandámelos escritos}, en pesos o en dólares:  + lista "- {descripcion}".
        Salteé {uno que no figura | {n} que no figuran} como aprobado{s}.
        Sin total: No se ve el total en la foto. Mandame otra donde se vea, o escribime el gasto.
        Resumen de tarjeta: El pago del resumen se carga en miargentum.com, no por acá.
        Préstamo: Para anotar un préstamo, escribime el monto y las cuotas, así:  + _saqué un préstamo de 500000 en 12 cuotas_ (igual en PDF).
  Rendimientos: Además anoto el rendimiento de {monto} en {cuenta}{fecha}: no es un ingreso.  /  Anoté el rendimiento de {monto} en {cuenta}.  /  Ya tenías el rendimiento de {fecha} en {cuenta}.  /  Ya tenías cargados los rendimientos de {cuenta} hasta {fecha}.  /  Vi un rendimiento de {monto} que no pude anotar. Cargalo en miargentum.com  /  Veo solo rendimientos: cargalos en miargentum.com o mandame gastos o ingresos.  /  No pude anotar el rendimiento{: motivo}.
  PDF: los textos de hoy quedan, salvo lo que choca con B y C. PDF escaneado: se lee como foto.
       Sin total: No encontré el total en el PDF. Escribime el gasto.
       Resumen de tarjeta: El pago del resumen se carga en miargentum.com, no por acá.
D17 Reintegros y "¿Qué es esta plata?":
  Listo, anoté el reintegro de {monto} de {compra}{fecha}.
  Compra con tarjeta cuyo reintegro entró a una cuenta (la última vez de esa tarjeta fue a esa cuenta): Listo, anoté el reintegro de {monto} de {compra}{fecha} en {cuenta}.
  Si no era esa compra, decime _borrá eso_.
  ¿Cuánto te devolvieron? Por ejemplo: _me devolvieron 25000 del súper_.
  ¿De qué compra?  /  ¿De qué gasto?   + lista numerada "1. Súper $100.000" (con fecha: "2. Súper $80.000 · ayer"), sin "Respondé con el número.".
  Esa compra ya tiene su reintegro. Para cambiarlo, entrá a miargentum.com
  El reintegro no puede ser más que la compra.
  Listo, queda como cobro.  /  Listo, los {monto} se restan de {gasto}.  /  Listo: solo pasó por tu cuenta, no es un ingreso.
  No encontré un gasto para restarlo. Hacelo en miargentum.com
D18 Suscripciones:
  ¿Spotify lo pagás todos los meses?   (sí → suscripción; no → gasto de una vez)
  ¿Cada cuánto se paga {servicio}? Mensual, bimestral, trimestral, semestral o anual.   (con lo habitual: "... Lo habitual es {frecuencia}.")
  Respuesta que no es una frecuencia: Decime una: mensual, bimestral, trimestral, semestral o anual.
  ¿Cuánto pagás por {servicio}?
  Propuesta: {servicio}: {monto} {por mes | cada 2 meses | ...} desde {cuenta}, primer cobro el {dd/mm}.
             ¿Anoto la suscripción?
  Hecho: Listo, anoté {servicio}: {monto} {por mes | ...} desde {cuenta}.
         Primer cobro: {dd/mm}.
  Ya existe: Ya tenés {servicio} ({monto} {por mes}). ¿Querés sumar otra?
  Baja: ¿Doy de baja {servicio} ({monto} {por mes})?  →  Listo, di de baja {servicio}.
  Precio: ¿Cambio {servicio} de {viejo} a {nuevo}?  →  Listo, {servicio} ahora es {nuevo}.
  No existe: No tenés ninguna suscripción a {servicio}.
  Cobros atrasados: Anoté {n} cobros de {servicio} que faltaban.
D19 Metas:
  ¿Aporto {monto} a tu meta {meta} desde {cuenta}?
  Listo, aporté {monto} a tu meta {meta}.   Completa: Listo, aporté {monto} a {meta}. ¡Completaste tu meta!
  ¿De qué cuenta sale el aporte a {meta}?  + lista numerada.
  No tenés metas activas.  /  No encontré la meta {nombre}. Preguntame _mis metas_ para verlas.  /  ¿A cuál meta? + lista numerada con las parecidas.
  No te alcanza: {cuenta} tiene {monto}. Elegí otra cuenta o un monto menor.
D20 Saludo, bienvenida y cuenta:
  Saludo: ¡Hola! Mandame un gasto, como _gasté 5000 en el kiosco_, o preguntá _cuánta plata tengo_.
  Saludo con algo a medias: ¡Hola! Quedó a medias anotar {monto} en {subcategoria}.
                            Contestá la pregunta de arriba o mandame otro gasto.
  Otro gasto con algo a medias: Dejé sin anotar los {monto} de {subcategoria}. Vamos con los {monto} de {subcategoria}:  + la pregunta.
  Bienvenida: ¡Listo, ya estamos conectados!
              Mandame tus gastos como se los contarías a un amigo: _almuerzo 3500_.
              También entiendo audios y fotos de tickets.
              Si me equivoco, decime _fue con Galicia_ o _borrá eso_.
  Código vencido: El código venció. Pedí uno nuevo en miargentum.com
  Número ya usado: Ese número ya está conectado a otra cuenta de Argentum.
  Desconectado: Este número se desconectó de tu cuenta porque conectaste otro WhatsApp.
                Si no fuiste vos, cambiá tu contraseña en miargentum.com
  No registrado: No encontré tu cuenta. Creala en miargentum.com
  Cambio de contraseña (texto de respaldo): Se cambió la contraseña de tu cuenta de Argentum.
                                            Si no fuiste vos, cambiala ya: https://miargentum.com/auth/recuperar-password
D21 Cuentas nuevas por WhatsApp (fase_vc4c, decisiones 10A y 5A):
  Alta con saldo: ¿Creo la cuenta {cuenta} con {monto}?
                  ({cuenta} es el nombre visible: Brubank o Galicia · Dólares)
  Hecho: Listo. Creé {cuenta} con {monto}.   /   No: Listo, no la creo.
  Ya existe: Ya tenés {cuenta}.
  Falta dónde o cuánto: Para crearla mandame dónde y cuánto,
                        así: _abrí una cuenta en Brubank con 50000_.   (va en una sola línea)
D22 Apartados y plazo fijo por WhatsApp (fase_vc4d, decisiones 3bA, 7A y 10A):
  Apartado: Apartado {nombre} en {billetera} con {monto}. ¿Para qué es?
            + "1. Para ahorrar" y "2. Para gastos del mes".   (sin nombre: Apartado en ...)
  Hecho: Listo. Creé {cuenta} con {monto} para ahorrar.  (o: para gastos del mes.)
  No: Listo, no lo creo.   Falta dónde o cuánto: Para crearlo mandame dónde y cuánto,
                           así: _abrí un apartado en Galicia con 50000_.   (una sola línea)
  Plazo fijo: ¿Creo el plazo fijo en {billetera} de {monto} a {días} días al {tasa}?
              (UVA: ¿Creo el plazo fijo UVA en ...)
  Hecho: Listo. Creé {cuenta} con {monto}.  + abajo: Vas a cobrar {total} el {d/mm}.
         (UVA: Vas a cobrar unos {total} el {d/mm}.)
  Falta un dato: Mandame dónde, cuánto, a cuántos días y la tasa, así:
                 + abajo: _hice un plazo fijo de 500000 en Galicia a 30 días al 30%_.
  Vencido (aviso al final, una vez cada 3 días):
    Venció tu plazo fijo de {billetera}. ¿Lo renovaste o volvió a tu cuenta?
  Vencido (si la persona lo nombra): Venció {cuenta}. ¿Lo renovaste o volvió a tu cuenta?
                                     + "1. Lo renové" y "2. Volvió a mi cuenta".
  Renovado (V6, 3A: sin tasa dicha, la de hoy del banco): Listo. Lo renové con {total} al {tasa} hasta el {d/mm}.
  Días fuera de rango: El plazo fijo va de 30 días a 10 años. Elegí otro plazo.
  Volvió: Listo. Pasé {total} a {cuenta}.   Sin vencidos: No tenés plazos fijos vencidos.
  Plazo fijo de una meta que volvió (V6, 4A): ¿Sigue siendo para la meta {meta}? + "1. Sí" y "2. No".
    Sí: Listo. Pasé {total} a {apartado}, para tu meta {meta}.   No: Listo. Pasé {total} a {cuenta}.
D23 Metas con cuentas por WhatsApp (fase_vc4d, decisiones 4A y 14A):
  Unir: Listo. Uní {cuenta} a tu meta {meta}.
  Plata de antes: ¿La plata que ya juntaste para {meta} está en {cuenta}?
  Cuenta no encontrada: No encontré esa cuenta. Decime su nombre, así: _Galicia Ahorro_.
  Aporte a una meta con cuentas: los mismos textos de aportes (¿Aporto ...?); es un pase.
  Mis metas: {actual} es el avance (saldos de las cuentas de la meta más lo aportado fuera).
D24 Deudas por WhatsApp (7.1 T6, sin IA; {quién} dice "tu viejo" si la persona escribió "mi viejo"; {cuándo} es " ayer" o " el {dd/mm}" si no es hoy):
  Cuenta: con varias cuentas de día a día en esa moneda, el menú de siempre (¿A qué cuenta entró? / ¿De qué cuenta salió?) y el número anota sin otra pregunta.
  Te prestó: ¿Anoto que {quién} te prestó {monto} en {cuenta}{cuándo}?  Listo: Listo, anoté que {quién} te prestó {monto}.  (si ya le debías: Le debés {total} en total.)
  Le prestaste: ¿Anoto que le prestaste {monto} a {quién} desde {cuenta}{cuándo}?  Listo: Listo, anoté que le prestaste {monto} a {quién}.  (si ya te debía: Te debe {total} en total.)
  Le devolviste: ¿Anoto que le devolviste {monto} a {quién} desde {cuenta}{cuándo}?  Listo: Listo, anoté que le devolviste {monto} a {quién}. + Le debés {resto}. | Ya no le debés nada.
  Te devolvió: ¿Anoto que {quién} te devolvió {monto} en {cuenta}{cuándo}?  Listo: Listo, anoté que {quién} te devolvió {monto}. + Te debe {resto}. | Ya no te debe nada.
  Sin nada anotado (devolver o cobrar, P1), antes de la pregunta: No tenías nada anotado con {quién}: queda saldado.
  Préstamo: ¿Anoto un préstamo de {monto} en {n} cuotas{ de {cuota}}{ en {cuenta}}{cuándo}?  Listo: Listo, anoté tu préstamo de {nombre}: {n} cuotas de {cuota exacta | unos {cuota estimada}}. + La primera sale sola de {cuenta} el {dd/mm}.
  Adelanto: ¿Anoto un adelanto de sueldo de {monto} en {cuenta}{cuándo}?  Listo: Listo, anoté tu adelanto de sueldo de {monto}. + Se descuenta solo de {cuenta} el {dd/mm}: unos {total} con su costo.
  Falta la cantidad de cuotas: Decime también en cuántas cuotas, así: _saqué un préstamo de {monto} en 12 cuotas_.
  Sin cuentas en esa moneda: personas: No tenés cuentas en {pesos | dólares}: va sin cuenta. (antes de la pregunta); préstamo o adelanto: No tenés cuentas en {pesos | dólares}. Creala en miargentum.com
  No: Listo, no lo anoto.  Número fuera de la lista: Ese número no está en la lista. Elegí del 1 al {n}.
  ¿Cuánto debo?: Debés {total pesos}{ y {total dólares}}: + una línea por deuda (- {nombre}: {saldo}{ (con atraso)}; préstamo: Préstamo de {nombre}; adelanto: Adelanto de sueldo de {nombre}; descubierto: Descubierto de {cuenta}); sin nada: No tenés deudas anotadas.
  ¿Quién me debe?: Te deben {total}: + - {quién}: {saldo}{, quedó para el {dd/mm}}; sin nada: No tenés anotado que alguien te deba plata.
  Por persona: Le debés {saldo} a {quién}. | No le debés nada a {quién}.  {Quién} te debe {saldo}. | {Quién} no te debe nada.
  ¿Qué vence?: En los próximos 7 días: + - {nombre}: {monto}{ hoy | (atrasado) | el {dd/mm}} o - {quién} te devuelve {monto} el {dd/mm}; sin nada: No te vence nada en los próximos 7 días.
  Más de 8 líneas: las primeras 7 y - y {n} más en miargentum.com
  Si la plata salió y la cuenta quedó en negativo, última línea: {cuenta} quedó en negativo. (como D1)
  T6b ({préstamo} es "tu préstamo de {nombre}"; los montos de cuotas, exactos):
  Una deuda que ya venía ("Juan me debe 20 mil"), sin mover cuentas: ¿Anoto que {quién} te debe {monto}? | ¿Anoto que le debés {monto} a {quién}?  Listo: Listo, anoté que {quién} te debe {monto}. | Listo, anoté que le debés {monto} a {quién}.  (si ya había: En total son {total}.)
  Saldar sin decir el monto ("ya me devolvió", "ya le devolví a Juan"): la pregunta de Te devolvió o Le devolviste con todo lo que falta. Con más de una: ¿Quién te devolvió? | ¿A quién le devolviste? | ¿Cuál pagaste? + lista numerada. Con nombre y sin nada anotado: No lo tenía anotado. Decime cuánto fue, así: _Juan me devolvió 20000_.
  Lo que sale solo: No hace falta que la anotes: la cuota {n} de {préstamo | compra} sale sola el {dd/mm}. | No hace falta que lo anotes: tu adelanto de sueldo de {nombre} se descuenta solo el {dd/mm}. | No hace falta que la anotes: las cuotas de {préstamo} salen solas. + La próxima cuota es de {monto} el {dd/mm}.  Resumen de tarjeta: El pago del resumen se carga en miargentum.com, no por acá.
  Perdonar: Pasa a ser un {gasto | ingreso} de hoy, sin tocar tus cuentas. (solo si la deuda tiene cuenta) + ¿Anoto que le perdonaste {monto} a {quién}? | ¿Anoto que {quién} te perdonó {monto}?  Si dijo menos de lo que falta, antes: Se perdona todo lo que falta.  Listo: Listo, anoté que le perdonaste {monto} a {quién}. + Ya no te debe nada. | Listo, anoté que {quién} te perdonó {monto}. + Ya no le debés nada.  Nada: No tenés nada anotado con {quién}.
  Cuota atrasada: ¿Anoto que pagaste la cuota {n} de {préstamo}: {monto}{ desde {cuenta}}?  Listo: Listo, anoté la cuota {n} de {préstamo}: {monto}. (si quedan: Te quedan {n} cuotas con atraso.)
  Cuota que no se pagó: ¿Anoto que no pagaste la cuota {n} de {préstamo}: {monto}?  Listo: Listo, la cuota {n} de {préstamo} queda sin pagar. + Cuando la pagues, decime _pagué la cuota del préstamo_.  /  La cuota {n} de {préstamo} ya figura sin pagar.  /  Todavía no venció ninguna cuota de {préstamo}.
  Cuota real: Hoy la cuota está en unos {monto}. (si era estimada) + ¿Cambio la cuota de {préstamo} a {monto}?  Listo: Listo, la cuota de {préstamo} es de {monto}.
  Cancelar: ¿Anoto que cancelaste {préstamo} con {monto}{ desde {cuenta}}?  Sin monto, antes: Según lo anotado, faltaba devolver {monto}. + Si pagaste otro monto, decime _cancelé el préstamo con 400000_.  Listo: Listo, anoté que cancelaste {préstamo} con {monto}. + No salen más cuotas.  Con más de un préstamo: ¿Qué préstamo? + lista numerada.
  Dividir un gasto: {gasto}: {monto}{cuándo}. + ¿Lo divido con {quiénes}: {monto} cada uno? | ¿Lo divido: {quién} {monto} y {quién} {monto}?  (si pasa de 90 caracteres: ¿Lo divido con esas {n} personas: {monto} cada uno? | ¿Lo divido así con esas {n} personas?)  Listo: Listo, tu parte de {gasto} es {monto}. + {Quién} te debe su parte: {monto}. | Te deben su parte: {quién} {monto} y {quién} {monto}.
    Con el gasto en el mismo mensaje: el registro de siempre y al final la misma pregunta.  Con el gasto sin confirmar: Primero contestá si anoto el gasto y después lo divido.
    Sin nombres: Decime con quién, así: _dividilo con Juan y Ana_.  Sin gasto: Decime cuál, así: _dividí la cena con Juan y Ana_.  No está: No encontré ese gasto. Mandámelo así: _gasté 60000 en la cena, dividilo con Juan y Ana_.  Con tarjeta, al final del registro: Ojo: con tarjeta o en cuotas todavía no se puede dividir.
  ¿Qué era? si alguien le debe en esa moneda: ¿Qué era? 1) Me pagaron 2) Parte de un gasto 3) Pasó por mi cuenta 4) Me debían  (4 o _era lo que me debía Juan_: Listo, es lo que te devolvió {quién}: no cuenta como ingreso. + Te debe {resto}. | Ya no te debe nada.; con varios: ¿Quién te devolvió? + lista numerada; sin nadie anotado: Decime quién, así: _era lo que me debía Juan_.)
  Descubierto: ¿Tu banco te deja quedar en negativo?  (si el mensaje dejó más de una en negativo: ¿{cuenta} te deja quedar en negativo?)  Sí: Listo, lo tengo en cuenta. + Estás usando {monto} del descubierto de {cuenta}. + Te cuesta unos {monto} por mes (estimado). | Todavía no hay datos para estimar cuánto cuesta.  No o No sé: Entonces seguramente falta anotar algo en {cuenta}. + Podés poner cuánto tiene hoy en miargentum.com
  T8b, para salir de las deudas ({deuda} en una lista: Préstamo de {nombre}, {Quién}; en una frase: el préstamo de {nombre}, lo de {quién}; {mes} es el mes y el año, porque puede ser dentro de varios: abril de 2027). Solo contestan, sin pregunta al final:
  ¿Cómo salgo de las deudas? | ¿Qué deuda pago primero?: Primero ponete al día: + - {deuda}: {monto}, venció hace {n} días (hasta 3). + Después, poné todo lo de más en la primera y, al terminarla, en la que sigue: + 1. {deuda}: {saldo} (hasta 5, sin las que se cierran al ponerse al día). + Con {monto} más por mes terminás en {mes}{, {n} meses antes}. + Te ahorrás unos {monto} de intereses (estimado). + Así pagás menos intereses. Para cerrar una antes, empezá por {deuda}. (si la más chica es otra) + Usé la mitad de lo que te suele quedar. Otro monto: _si pongo 50000 más por mes_.
    Con una sola: Después, poné lo que puedas de más en {deuda}.  Sin nada atrasado, las dos empiezan con Poné.  Sin saber cuánto le queda por mes: Como venís, terminás en {mes}. | Como venís, {deuda} no baja solo. | Como venís, hay {n} deudas que no bajan solas. + Mirá cuánto cambia si sumás algo: _si pongo 50000 más por mes_.  Con deudas en las dos monedas: Las que están en dólares: _cómo salgo de mis deudas en dólares_.  Sin deudas en esa moneda: No tenés deudas anotadas en {pesos | dólares}.
  Si pongo {monto} más por mes: Con {monto} más por mes terminás en {mes}{, {n} meses antes}. + Te ahorrás unos {monto} de intereses (estimado). + Poné todo lo de más en {deuda} y, al terminar, en la que sigue. (con más de una) + Eso, después de ponerte al día con lo atrasado. (si hay)  Si no alcanza: Con {monto} más por mes no se llega a terminar. Probá con un monto más alto.
  Me faltan {monto}: {monto} {hasta que cobres | a {n} meses}, de la que menos cuesta a la que más: + una línea por opción (Usar lo que tenés guardado; Pedirle a alguien de confianza; Adelanto de sueldo; Quedar en negativo, si tu banco te deja; Préstamo; Pagar menos del total de la tarjeta) con: sin interés | unos {monto} de interés | {n} cuotas de unos {monto}, unos {monto} de interés | suele costar más que un préstamo | todavía no hay datos para estimar cuánto cuesta | no alcanza, pero te faltaría menos | no alcanza, suelen dar hasta la mitad del sueldo. + Las cuotas serían el {n}% de lo que te entra. + Lo recomendable es no pasar del 35%. (desde el 35%) + Son números estimados: antes de aceptar, compará con lo que te ofrecen. + Para más tiempo, decime _me faltan {monto} a 6 meses_. (si no dijo el plazo) | Comparo hasta que cobres, o a 3, 6 o 12 meses. (si dijo otro)
    Sin monto: Decime cuánto te falta, así: _me faltan 100000, qué me conviene_.  En dólares: Eso lo comparo en pesos. Decime cuánto te falta, así: _me faltan 100000, qué me conviene_.
  ¿Qué pasa si no pago? con algo atrasado: {deuda}: {n} días de atraso. + el mismo texto de la web, una frase por línea + Si no llegás a todo, pedí un plan de pagos antes de sacar otro préstamo. + También tenés con atraso: {deudas}.  Sin nada atrasado: Hoy no tenés nada atrasado. + Con un banco o una tarjeta se suman intereses por cada día de atraso. + Hasta 31 días, los demás bancos te siguen viendo al día. + Después es más difícil que te den otro crédito, y se ve durante 24 meses. + Si no llegás a todo, pedí un plan de pagos antes de sacar otro préstamo. (si pregunta por la tarjeta o un préstamo que no anotó, sin la primera)
    A una persona: Quedaste en devolver el {dd/mm}. | Le debés {monto} a {quién}{, para el {dd/mm}}. + Si necesitás más tiempo, acordá otra fecha y cambiala en miargentum.com  /  Si {quién} no me paga: Quedó en devolverte el {dd/mm}. | {Quién} te debe {monto}{, para el {dd/mm}}. + Si le das más tiempo, cambiá la fecha en miargentum.com y te aviso antes.
  Lo que falta en pesos de hoy, segunda línea de Por persona cuando cambió 5% o más (también _cuánto vale hoy lo que me debe Juan_): Por la inflación, equivale a unos {monto} de hoy.
  Errores de los servicios de deudas: el mismo texto de la web con "cuenta" en lugar de "billetera".
  Borrar o cambiar después de anotar una deuda: Las deudas no se borran por acá. Hacelo en miargentum.com  /  Las deudas no se cambian por acá. Hacelo en miargentum.com
D25 Cobros por WhatsApp (sueldos S5, sin IA; {d/m} es día y mes sin ceros como 5/1; nunca se menciona cuánto suele cobrar):
  ¿Cuándo cobro?:
    Futuro: Tu próximo cobro es el {d/m}, en {n} días.  (mañana: Tu próximo cobro es mañana, el {d/m}.)
    Rango del mes: Cobrás entre el {desde} y el {hasta}: calculo que el {d/m}.
    Estimado: Tu próximo cobro sería cerca del {d/m}.
    Hoy: Hoy te toca cobrar.
    Atrasado: Tu cobro del {d/m} todavía no entró. + Cuando cobres, contame, así: _cobré 850 mil ayer_.
    Segunda línea (si hay libre hasta ese día y no está atrasado): Hasta ese día te quedan {monto} libres. | Hasta ese día te faltan {monto}.
    Falta una parte (en lugar de Atrasado): Del cobro del {d/m} todavía falta una parte. + Cuando te la paguen, contame, así: _cobré 400 mil ayer_.
    Forma anotada y sin historia para calcular el día: Cobrás {frase}.  (sin fecha fija o por trabajo: Cobrás {frase}, así que no tengo una fecha.)  Con varios: Cobrás así: + "- {nombre}: {texto con minúscula}"
    Sin datos: Todavía no sé cuándo cobrás. + Contame, por ejemplo: _cobro del 1 al 10_.
    Pregunta por un cobro que no tiene anotado: No tengo anotado cuándo cobrás {el alquiler}. + Contame, por ejemplo: _cobro {el alquiler} el 10_.  (el aguinaldo va sin la segunda línea)
  Configurar cómo cobra:
    Ya está igual: Ya lo tengo así: cobrás {frase}.
    Confirmar: ¿Cobrás {frase}?  (si cambia uno existente, antes: Ahora tengo {nombre}: {texto con minúscula}.  /  si es uno nuevo con nombre y ya hay otros, antes: Lo sumo como otro cobro: {nombre}.  /  si es en dólares: ¿Cobrás {frase} en dólares?  /  si el mes arrancaba al cobrar y con ese cobro no puede, antes: Con eso tu mes va a arrancar siempre {día del mes}.  /  si cambia el cobro que arranca el mes por uno que no puede, antes: Con eso tu mes va a arrancar siempre el 1 de cada mes.)
    Con varios activos: ¿Cuál cobrás {frase}? + lista numerada "1. {nombre}" ... + "{n}. Es otro cobro"
    Guardado: Listo, guardé que cobrás {frase}.  No: Listo, lo dejo como estaba.
  Varios trabajos:
    Ya tiene 2 o más anotados: Ya tengo anotados estos: + "- {nombre}: {texto con minúscula}" + Para cambiar uno, contame, por ejemplo: _cobro los viernes_.
    Pedir formas: Contame cómo cobrás el primero, así: _cobro del 1 al 10_.  /  El primero, {frase}. + Contame cómo cobrás el segundo, así: _cobro los viernes_.  /  El segundo, {frase}. + Contame cómo cobrás el tercero, así: _cobro el 15_.
    No entendió (primera vez): No te entendí. Contame así: _cobro del 1 al 10_ o _cobro los viernes_.
    Con cuál arranca: El {segundo | tercero}, {frase}. + ¿Con cuál arranca tu mes? + lista numerada + "{n}. Siempre el mismo día"  /  Elige uno que no puede arrancar: Con ese no se puede. Elegí del 1 al {n}.
    Guardado: Listo, guardé tus {dos | tres} cobros. + {mes_texto del servicio}
  Todavía no / este mes no:
    Todavía no: Listo, no anoté nada. + Cuando cobres, contame, así: _cobré 850 mil ayer_.
    Este mes no: Listo, no anoté nada.
  Cobro sin monto / una parte:
    Sin monto, o contestó un día o un número de una o dos cifras al aviso: ¿Cuánto cobraste?  (contestó un día en lugar del monto: se pregunta una vez más; la segunda: Listo, no lo anoto.)  /  Una parte o el resto, sin monto: ¿Cuánto te pagaron?  /  Cancelar o no sé: Listo, no lo anoto.
    Número sin "mil" de menos de 10.000 (3 o 4 cifras): ¿Anoto que cobraste {monto}?
    Más de un cobro pendiente al contestar sin concepto: ¿Cuál cobraste? + lista numerada "1. {nombre}" ... + "{n}. Es otro cobro"
  Adelanto / vale:
    Sin monto: ¿De cuánto fue el adelanto? | ¿De cuánto fue el vale?  /  Cancelar: Listo, no lo anoto.
    Duda: ¿Es un adelanto de sueldo de {monto}?
  Dejó de cobrar / cambió de trabajo (nunca comenta sobre el trabajo):
    Sin cobros anotados: No tengo anotado cómo cobrás.  (si cambió de trabajo, segunda línea: Contame, por ejemplo: _cobro del 1 al 10_.)
    Uno o coincide con el nombre: ¿Ya no cobrás esto: {nombre}, {texto con minúscula}?
    Varios: ¿Cuál no cobrás más? + lista numerada + "{n}. Ninguno"
    Guardado: Listo, ya no lo espero.  (si cambió de trabajo, segunda línea: Contame cómo cobrás ahora, así: _cobro del 1 al 10_.)  No o Ninguno: Listo, lo dejo como estaba.
  Cuándo arranca el mes (nunca cambia sin un sí o sin elegir en la lista; {día del mes} es "el 15 de cada mes" o "el último día hábil"):
    Pedir el sí: Ahora tu mes arranca {día del mes | cuando cobrás | con el cobro que más te paga}. + ¿Querés que arranque cuando cobrás? | ¿Querés que arranque siempre {día del mes}?  No: Listo, lo dejo como estaba.
    Ya arranca siempre ese día: Tu mes ya arranca siempre {día del mes}.
    Sin cobros que puedan arrancar: Para eso necesito saber qué día cobrás. + Contame, por ejemplo: _cobro del 1 al 10_.
    Ya arranca cuando cobra: Tu mes ya arranca cuando cobrás.
    Guardado al cobro: Listo, tu mes arranca cuando cobrás.
    Con varios: ¿Con cuál arranca tu mes? + lista numerada + "{n}. Siempre el mismo día"
    Siempre fijo: Listo, tu mes arranca siempre el {dia}. | Listo, tu mes arranca siempre el mismo día.
  Precio de trabajo / pregunta con monto: ¿Anoto que cobraste {monto}?  No: Listo, no lo anoto.
  Otra operación a medias sigue abierta (al final si no termina en pregunta): La pregunta de arriba sigue en pie.
  Avisos al pie (uno solo por mensaje, nunca si la respuesta tiene "?"):
    Arrancó el mes: Arrancó tu mes nuevo.
    Cobro pendiente: ¿Ya cobraste? Si querés, contame: _cobré 850 mil ayer_.
D17 Ayuda (? o ayuda): Esto es lo que puedo hacer. Tocá una y te muestro un ejemplo.  + la lista Ver funciones (10 renglones, el tope de WhatsApp; desde T9 de 7.1 Gastos e ingresos van juntos y se suma Deudas y préstamos). Los ejemplos de cada función están en app/routers/whatsapp/ayuda_wpp.py y salen de frases medidas (frases_bot.json) o de las que el bot lee sin IA. Otra cuenta: Escribí el nombre de la cuenta.  Otra tarjeta: Escribí el nombre de la tarjeta.


E. EXCEPCIONES (las únicas)

1. Textos escritos por la IA (TextoIA) que salen tal cual: hasta M2 no se controlan, porque M2 cambia el modelo de OpenAI y vuelve a grabar las respuestas; en M2 estas reglas entran en el prompt de la IA y el control pasa a valer también para ellos.
2. Plantillas de Meta (resumen del mes, que en la app empieza "*Cerraste el mes*", cambio de mail, cambio de contraseña): viven en Meta y se cambian aparte (Meta tiene que volver a aprobarlas).
3. La web no sigue C2 (cursiva) ni C9 (link): esos dos son solo de WhatsApp.


F. CÓMO SE CONTROLA (pruebas automáticas)

1. app/core/reglas_texto_wpp.py::problemas_texto_wpp(texto) -> list[str] revisa las reglas que se pueden medir (lista de códigos en el prompt fase_textos_wpp).
2. Cada test de pytest: todo texto que el bot manda durante el test (envío real, mock.patch o monkeypatch de enviar_whatsapp) pasa por problemas_texto_wpp; si hay un problema, el test falla.
3. tests/test_reglas_texto_estatico.py: todo texto escrito en el código que va a WhatsApp cumple las reglas de palabras y formato.
4. Suite de regresión: al final, cada mensaje del bot de cada escenario pasa por problemas_texto_wpp; tiene que dar 0.
5. Todo texto nuevo lleva un test que compara el texto exacto (REGLAS_ANTIGRAVITY sección 5).
