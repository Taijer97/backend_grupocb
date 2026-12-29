# Gnsis 2 · Backend

API del ERP de Grupo CB: compras, stock, créditos, cobranzas, préstamos personales, gastos, comisiones y administración.
Trabaja sobre la base MySQL del sistema anterior, con algunas tablas nuevas.

La interfaz está en otro repositorio: [frontend_grupocb](https://github.com/Taijer97/frontend_grupocb).

**Tecnologías:** Python 3.14, FastAPI, SQLAlchemy 2, PyMySQL, Redis (opcional) y [uv](https://docs.astral.sh/uv/).

## Inicio rápido con datos de prueba

Usa SQLite: no necesita MySQL ni Redis. Los comandos son para PowerShell y se ejecutan en la carpeta de este repositorio.

1. Instala las dependencias:

   ```powershell
   uv sync
   ```

2. Crea un archivo `.env.sqlite` (no se sube a Git):

   ```ini
   DATABASE_URL=sqlite:///./gnsis.db
   JWT_SECRET=<32 caracteres o más, al azar>
   REDIS_URL=off
   SEED_ADMIN_USERNAME=admin
   SEED_ADMIN_PASSWORD=<una clave de prueba>
   ```

   Para generar `JWT_SECRET`:

   ```powershell
   uv run python -c "import secrets; print(secrets.token_hex(32))"
   ```

3. Carga los datos de prueba:

   ```powershell
   uv run --env-file .env.sqlite python -m app.seed
   ```

4. Levanta la API en el puerto 8011:

   ```powershell
   uv run --env-file .env.sqlite uvicorn app.main:app --port 8011 --reload
   ```

Comprueba que responde en http://localhost:8011/api/health. Se entra con el usuario y la clave del paso 2.

> Lo que no pongas en `.env.sqlite` se toma de `.env`, si existe. Por eso conviene dejar `REDIS_URL=off`: así la demo no usa el Redis real.

## Uso con MySQL

1. Copia el ejemplo y completa tus valores:

   ```powershell
   Copy-Item .env.example .env
   ```

2. Aplica los [archivos SQL](#base-de-datos) que falten en esa base.

3. Levanta la API en el puerto 8010:

   ```powershell
   uv run uvicorn app.main:app --port 8010 --reload
   ```

Se entra con los usuarios de la tabla `employee` (apodo o correo). El usuario de prueba no existe aquí: `app.seed` se niega a ejecutarse contra MySQL.

## Configuración (`.env`)

| Variable | Para qué sirve |
|---|---|
| `DATABASE_URL` | Conexión: `mysql+pymysql://usuario:clave@servidor:3306/base` |
| `JWT_SECRET` | Firma de las sesiones. Mínimo 32 caracteres; **cambia siempre el valor de ejemplo** |
| `JWT_EXPIRE_MINUTES` | Duración de la sesión (720 = 12 horas) |
| `CORS_ORIGINS` | Direcciones web permitidas, separadas por comas |
| `APP_ENV` | `production` o `development`. En desarrollo se publica `/api/docs` |
| `REDIS_URL` | Vacío u `off`: funciona en memoria, con un solo proceso |
| `LEGACY_PASSWORD_FORMAT`, `LEGACY_PASSWORD_SALT` | Fórmula de las contraseñas MD5 del sistema anterior |
| `BOLETA_API_URL`, `BOLETA_API_TOKEN` | Servicio que lee la boleta MINEDU desde su QR |
| `DEV_LOGIN_USER`, `DEV_LOGIN_PASSWORD` | Acceso de desarrollo. Solo funciona con `APP_ENV=development` |
| `SEED_ADMIN_USERNAME`, `SEED_ADMIN_PASSWORD` | Administrador que crea la carga de datos de prueba |
| `SUNAT_DIR` | Carpeta con los certificados para emitir (ver «Emisión electrónica») |

`.env` y `.env.sqlite` no se suben a Git. Nunca pongas claves reales en `.env.example`.

## Base de datos

Con SQLite, las tablas y columnas nuevas se crean solas al arrancar. **Con MySQL la aplicación nunca cambia la estructura**: los cambios están en [`sql/`](sql) y los ejecuta una persona con la cuenta de administrador de MySQL.

Saca un respaldo antes y aplica los archivos en este orden:

| N.º | Archivo | Qué agrega |
|---|---|---|
| 1 | `2026-12-16_commission_rule.sql` | Porcentajes de comisión |
| 2 | `2026-12-16_deletion_request.sql` | Solicitudes de eliminación y anulación |
| 3 | `2026-12-16_prestamos_personales.sql` | Préstamos personales |
| 4 | `2026-12-17_gastos.sql` | Gastos de oficina |
| 5 | `2026-12-17_ui_comisiones.sql` | Pantalla de comisiones y sus permisos |
| 6 | `2026-12-17_user_preference.sql` | Preferencias de cada usuario |
| 7 | `2026-12-18_credit_evaluation.sql` | Evaluación crediticia |
| 8 | `2026-12-18_rendiciones.sql` | Rendición mensual de gastos |
| 9 | `2026-12-21_indices_rendimiento.sql` | Índices de rendimiento |
| 10 | `2026-12-22_indice_cuotas_mes.sql` | Índice de cuotas por mes |
| 11 | `2026-12-22_caja_chica.sql` | Caja chica |
| 12 | `2026-12-22_arqueo_caja.sql` | Arqueo de caja (va **después** de caja chica) |
| 13 | `2026-12-23_auditoria.sql` | Auditoría y rol Desarrollador |
| 14 | `2026-12-28_emision_electronica.sql` | Boletas y facturas electrónicas |
| 15 | `2026-12-28_empresa_por_almacen.sql` | Empresa de cada almacén (va **después** de emisión electrónica) |
| 16 | `2026-12-28_comprobantes_unify.sql` | Comprobantes importados de Unify, solo de consulta (va **después** de emisión electrónica) |
| 17 | `2026-12-28_cruce_unify.sql` | Cruce de los comprobantes de Unify con los contratos (va **después** del 16) |
| 18 | `2026-12-28_notas_electronicas.sql` | Notas de crédito y débito electrónicas (va **después** de emisión electrónica) |
| 19 | `2026-12-28_notas_sobre_unify.sql` | Notas sobre los comprobantes importados de Unify (va **después** del 16 y del 18; una sola vez) |
| 20 | `2026-12-28_comunicacion_baja.sql` | Baja de comprobantes ante SUNAT (va **después** del 19) |
| 21 | `2026-12-29_facturas_al_credito.sql` | Facturas al crédito: cuotas por cobrar de la venta y las informadas a SUNAT |
| 22 | `2026-12-29_reestructuracion_prestamos.sql` | Préstamos: guarda cómo deshacer aplazamientos, reprogramaciones y refinanciamientos |
| 23 | `2026-12-29_permiso_analisis.sql` | Permiso propio para Análisis de ventas; lo conservan los roles que ven Ventas |

Los archivos 9, 10 y 11 se ejecutan una sola vez: si se repiten, dan error porque el índice o la columna ya existe.

Hay dos archivos aparte:

- **`2026-12-23_usuario_limitado.sql`** crea la cuenta que usa la aplicación, que solo lee y escribe datos. Antes cambia en el archivo la clave, el nombre de la base y desde dónde se conecta, y no guardes ahí la clave real.
- **`2026-12-23_contrasenas.sql`** amplía la columna de contraseñas para el formato scrypt. Aplícalo **solo cuando el sistema anterior ya no use esa base**, porque no puede leer el formato nuevo.

## Herramientas

| Comando | Qué hace |
|---|---|
| `uv run python -m app.tools.check_password <usuario>` | Averigua la fórmula de las contraseñas antiguas. Solo lee |
| `uv run python -m app.tools.upgrade_passwords` | Cuenta las contraseñas que siguen en MD5. Con `--aplicar` las convierte; **no se puede deshacer** |
| `uv run python -m app.tools.sync_ploans <archivo.json>` | Simula la carga de préstamos personales. Con `--apply` la guarda |

## Pruebas

```powershell
uv run pytest
```

Usan una base en memoria y no tocan MySQL, Redis ni `gnsis.db`. Ejecuta siempre todas juntas: algunos archivos dependen de los datos que crean los anteriores.

## Organización del código

```
app/
  main.py          arranque, middlewares y registro de rutas
  config.py        variables de entorno
  database.py      conexión y consultas en paralelo
  models.py        tablas
  schemas.py       datos de entrada y salida
  security.py      contraseñas y sesiones
  permissions.py   roles y permisos por pantalla
  store_scope.py   qué tiendas puede ver cada usuario
  audit.py         registro de quién hizo qué
  realtime.py      avisos por WebSocket, bloqueos y caché
  routers/         rutas de la API, por módulo
  services/        lógica compartida (créditos, stock, UGEL, préstamos, boletas)
  tools/           herramientas de línea de comandos
sql/               cambios de estructura para MySQL
tests/             pruebas
```

- Todas las rutas empiezan con `/api`.
- Las respuestas correctas traen `{"success": true, "data": …}`; los errores, `{"success": false, "message": "…"}`.
- La sesión va en la cabecera `Authorization: Bearer <token>`.
- El tiempo real usa el WebSocket `/api/ws`.

### Al agregar una ruta

1. Regístrala en `main.py` con `enforce_permissions`.
2. Indica en `permissions.py` qué pantalla la autoriza (`RULES` o `READS`). **Una ruta sin regla no exige ningún permiso de pantalla.**
3. Si cambia datos, revisa `invalidation_for` en `realtime.py` para que se actualicen las pantallas abiertas.
4. Si necesita tablas o columnas nuevas, agrega el archivo en `sql/` con la fecha en el nombre.

## Reglas del negocio

- **Roles:** *Desarrollador* puede todo. *Administrador* puede todo menos el apartado Desarrollador. Los demás dependen de sus permisos por pantalla: ver, agregar, editar y eliminar.
- **Saldo de un crédito:** monto − cuota inicial − pagado − descontado. «Pagado» no incluye la cuota inicial.
- **Cierre de cuotas:** al procesar pagos, el saldo de una cuota cerrada pasa a una cuota adicional al final del cronograma. Todas las cuotas elegidas se guardan juntas o no se guarda ninguna.
- **Reestructurar préstamos** (`services/ploan_restructure.py`): aplazar y reprogramar no agregan interés; refinanciar aplica la tasa elegida solo al capital que falta. La cuota movida queda «Aplazada», «Reprogramada» o «Refinanciada» y deja de contar como deuda.
- **Refinanciación:** el crédito nuevo incluye el saldo del anterior y queda enlazado con él. El anterior no se modifica.
- **Evaluación crediticia:** con 6 cuotas o menos se descuenta 25 % a los productos, nunca al saldo refinanciado. La regla también está en `CreditEvaluation.tsx`, en el frontend: cámbiala en los dos lados.
- **Compras:** el costo del producto se reemplaza por el de la última compra, con IGV; no es un promedio. Anular una compra crea un movimiento contrario y se rechaza si no hay stock suficiente.
- **Movimientos de stock:** el destino toma el costo del origen. No se anulan: se corrigen con otro movimiento en sentido contrario.
- **Eliminaciones:** eliminar un contrato o un préstamo, o anular una compra, crea una solicitud. El cambio se aplica cuando se aprueba en «Registros eliminados».

## Emisión electrónica

Las boletas y facturas se firman y se envían directamente a SUNAT. Cada empresa puede estar en uno de tres modos, que se eligen en la pantalla **Configuración de emisión**:

| Modo | Qué hace |
|---|---|
| Apagada | No emite. Las ventas siguen con el talonario |
| Pruebas | Emite comprobantes sin valor legal en el ambiente beta de SUNAT, desde el detalle de una venta. No necesita certificado |
| Producción | Cada venta emite su comprobante con valor legal al registrarse |

Cada empresa emite solo lo que salió de sus almacenes ([`services/origin.py`](app/services/origin.py)). Una venta con productos de dos empresas da dos comprobantes:

- Equipo con serie: cuenta el último almacén que lo envió a una tienda.
- Producto sin serie: cuentan los almacenes que abastecieron a esa tienda. Si son de varias empresas, lo elige quien registra.
- Lo que sale de un almacén sin empresa asignada no se puede emitir.

Control en Créditos ([`services/emission.py`](app/services/emission.py)): cada contrato y cada producto lleva la etiqueta «Sin emitir», «Parcial», «Por confirmar» o «Emitido». Cuentan los comprobantes de producción no rechazados y los importados de Unify cruzados con sus productos. Se controlan todos los contratos; `EDOC_CONTROL_FROM` (opcional) limita el control desde esa fecha. Quedan sin etiqueta los contratos que solo tienen deuda refinanciada.

Notas de crédito y débito ([`services/edoc_notes.py`](app/services/edoc_notes.py)): se emiten desde una boleta o factura ya aceptada por SUNAT, con su misma serie y numeración propia, o desde una importada de Unify (con la serie del punto de emisión; cuentan las notas que ya tenía en Unify). No cambian la venta, las cuotas ni el stock. Si la nota es de anulación o de error en el RUC y SUNAT la acepta, los productos se pueden emitir otra vez.

Facturas al crédito ([`services/sale_terms.py`](app/services/sale_terms.py)): lo que el cliente paga al comprar se registra como cobrado y el resto queda en cuotas de la venta, que se cobran una por una. La factura informa a SUNAT el monto pendiente y cada cuota con su vencimiento.

Baja de comprobantes ([`services/edoc_voids.py`](app/services/edoc_voids.py)): para los emitidos por error que no se entregaron, hasta 7 días después de emitirlos. Las facturas y sus notas van en una comunicación de baja; las boletas y las suyas, en un resumen diario. SUNAT responde con un ticket que se consulta solo. Al aceptarse, los productos se pueden emitir otra vez.

Para producción, copia en la carpeta de `SUNAT_DIR` dos archivos por empresa. No se suben a Git ni se cargan desde la aplicación:

- `<RUC>.p12` (o `.pfx`): certificado digital.
- `<RUC>.env`: `CERT_PASSWORD`, `SOL_USER` y `SOL_PASSWORD` (usuario secundario SOL).

El logo de cada empresa se sube desde **Configuración de emisión** y queda en `SUNAT_DIR/logos/<RUC>.png`: inclúyelo en las copias de seguridad.

Los envíos reales que SUNAT no respondió se reintentan solos cada 10 minutos. Usa series distintas a las del sistema anterior.

## Producción

- Usa `APP_ENV=production`, un `JWT_SECRET` propio y la cuenta limitada de MySQL.
- No uses `--reload`.
- Sin Redis, ejecuta **un solo proceso**. Para usar varios, configura `REDIS_URL`.
- Publica la API detrás de un proxy con HTTPS que también redirija el WebSocket. Hay un ejemplo de Nginx en el [README del frontend](https://github.com/Taijer97/frontend_grupocb#producción).
- El proxy debe enviar la IP real en `X-Forwarded-For`; la usan la auditoría y el bloqueo por intentos fallidos. Si está en otra máquina, inicia uvicorn con `--forwarded-allow-ips=<IP del proxy>`.

## Pendiente

- Cobros parciales de una cuota de factura y la nota de crédito por cambio de fechas de pago (motivo 13).
- El TXT de «Periodos de pago» tiene un formato provisional: falta ajustarlo con un archivo real de la UGEL (`_txt` en `app/routers/deductions.py`).
