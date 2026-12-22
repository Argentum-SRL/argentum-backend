# Usuario Demo de Argentum (Lucía Demo)

Este módulo provee la generación completa, determinística y realista del usuario demo `demo.argentum@argentum.com`.

## Perfil de la Persona

- **Identidad**: Lucía Demo, 29 años, diseñadora gráfica en relación de dependencia en CABA. Vive sola y alquila.
- **Billeteras**:
  - `Galicia` (ARS, principal, cobro de sueldo).
  - `Mercado Pago` (ARS, gastos cotidianos y transferencias).
  - `Efectivo` (ARS, saldo inicial $40.000, cafés y controles mensuales).
  - `Dólares` (USD, compras mensuales de ahorro y gastos del viaje a Brasil).
  - `Balanz` (ARS, inversión con TNA 32% y devengamiento mensual de rendimientos).
- **Varias cuentas (paso V7, `scripts/demo/cuentas_demo.py`, desde el 25/10/2026)**:
  - `Galicia · Plazo fijo`: $1.000.000 a 30 días al 29% desde el 27/10/2026. Cada corrida
    renueva los vencidos hasta hoy por 30 días ("Lo renové": la tasa de hoy del banco si hay
    dato; si no, la de antes).
  - `Mercado Pago · Mudanza` (apartado de ahorro): recibe $100.000 de Galicia el día 27.
  - `Mercado Pago · Verdulería` (apartado del que salen gastos): recibe $70.000 de Galicia el
    día 26 y de ahí salen las compras de verdulería de cada sábado; la app deduce que es plata
    para gastar.
  - Meta `Mudanza` ($3.000.000) respaldada por el apartado y el plazo fijo.
  - Mercado Crédito (cuotas sin tarjeta) desde Mercado Pago: aire acondicionado (28/10/2026,
    6 cuotas de $90.000) y colchón (15/04/2027, 6 cuotas de $60.000), con un pase de Galicia
    el día antes de cada cuota.
- **Deudas (paso T9 de 7.1, `scripts/demo/deudas_demo.py`, desde el 05/11/2026)**:
  - Debés: préstamo del Galicia ($600.000 en 6 cuotas, la primera de $125.000), plata que le
    prestó su mamá y devuelve en partes, un adelanto de sueldo en febrero de 2027 y un préstamo
    del Banco Nación desde junio de 2027.
  - Te deben: Caro (devuelve en partes), Nico (US$ 50) y los gastos compartidos (asado, regalo
    grupal y finde en la costa), que se cobran por "¿Qué es esta plata?".
  - Cerradas: lo de Tomi, perdonado, y lo que se fue saldando.
  - Es una lista fija de eventos con fecha: cada corrida anota los que ya llegaron y no están.
    Lo que alguien borró o cerró a mano se saltea.
- **Tarjetas de crédito**:
  - `•••• 4521 (apodo Visa Galicia)` (cierre día 20, vencimiento día 3 del mes siguiente,
    percepción 30%).
- **Flujos financieros**:
  - Sueldo neto con paritarias y medio aguinaldo (SAC) semestral.
  - Gastos fijos (alquiler, expensas, luz, gas, agua).
  - Suscripciones mensuales (Netflix, Spotify, ChatGPT Plus en USD, Gym, Prepaga, Celular).
  - Gastos variables y cotidianos (supermercado, delivery, café, SUBE, salidas, farmacia, indumentaria).
  - Compras en cuotas (electrodomésticos, calzado, tecnología).
  - Metas de ahorro ("Viaje a Brasil" con aportes y retiro de fondos, "Fondo de emergencia").
  - Inversiones en Balanz y rendimientos de cuenta remunerada.
  - Presupuestos mensuales (Supermercado, Delivery, Salidas, Café).
  - Reintegros comerciales (promociones de supermercado recibidas y pendientes).
  - Casos especiales: "Pasó por mi cuenta", "¿Qué es esta plata?", y devolución total de compra.

## Modos de Ejecución

El script CLI principal es `scripts.demo.cargar_demo`:

### 1. Creación Inicial (`--crear`)
Crea la cuenta de usuario y genera todos los movimientos del plan desde el 25/05/2026 hasta la fecha indicada (`--hoy`), además de proyectar a futuro aquellos eventos que la aplicación permite fechar anticipadamente (hasta el 21/08/2027).

```bash
# La clave se ingresa interactivamente por consola o mediante la variable de entorno DEMO_PASSWORD
python -m scripts.demo.cargar_demo --crear
```

Para pruebas o simulaciones con fecha fija:
```bash
python -m scripts.demo.cargar_demo --crear --hoy 2026-11-02
```

### 2. Ponerse al Día (`--ponerse-al-dia`)
Actualiza los movimientos que no podían fecharse a futuro en la creación inicial (pagos de resumen de tarjeta, rendimientos devengados, aportes a metas y controles de saldo) que hayan vencido entre la última carga y la fecha actual. Es una operación idempotente.
Sobre una demo creada antes de V7 agrega las cuentas, la meta, los pases y las cuotas sin tarjeta que faltan y queda igual a una demo nueva; sobre una de antes de T9, las deudas. También anota el reintegro de una compra cuyo reintegro llegó después de la corrida anterior (si el resumen de esa fecha todavía no se pagó). Los movimientos con fecha futura quedan con fecha de carga de hoy.

```bash
python -m scripts.demo.cargar_demo --ponerse-al-dia
```

### 3. Borrado Completo (`--borrar`)
Elimina al usuario demo y la totalidad de sus billeteras, tarjetas, transacciones, metas, suscripciones y presupuestos utilizando el servicio oficial `usuario_service.eliminar_usuario`. Requiere confirmación explícita escribiendo la dirección de email del usuario demo.

```bash
python -m scripts.demo.cargar_demo --borrar
```

## Reglas de Seguridad y Aislamiento

1. **Aislamiento estricto**: Todas las operaciones filtran exclusivamente por el identificador del usuario demo (`demo.argentum@argentum.com`). Ninguna fila perteneciente a otro usuario es consultada ni alterada.
2. **Notificaciones silenciadas**: La cuenta se crea con todas las alertas por correo electrónico y WhatsApp desactivadas.
3. **Determinismo**: La generación utiliza una semilla fija para asegurar reproducibilidad exacta.
4. **Respeto a las reglas de negocio**: Los movimientos se crean mediante los servicios oficiales de la aplicación (`transaccion_service`, `pago_resumen_service`, `meta_service`, etc.), garantizando la integridad de saldos y relaciones.

## Cuadre de saldos

El generador crea transferencias a futuro para mantener los saldos positivos del plan.
Como la app no aplica transferencias cuando llega su fecha (las personas no pueden
cargarlas a futuro), el saldo guardado de la demo se desfasa respecto del teórico
oficial (`conciliacion_service.calcular_saldo_teorico`).

El cuadre corre automáticamente al final de `--ponerse-al-dia` y solo toca billeteras
de la cuenta demo (sin crear ni borrar movimientos). También puede ejecutarse aparte:
Antes de aplicar frena si hay movimientos con fecha llegada sin aplicar (--ponerse-al-dia).

```bash
# Simulación (solo lectura, hace rollback al terminar)
python -m scripts.demo.cuadre_saldos_demo [--hoy AAAA-MM-DD]

# Aplicar cambios (pide escribir "SI" antes del commit)
python -m scripts.demo.cuadre_saldos_demo --aplicar [--hoy AAAA-MM-DD]
```

