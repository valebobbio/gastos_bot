# Bot de gastos, ingresos y deudas

Programa en Python 3.10+ que recibe mensajes de Telegram y guarda cada movimiento en una fila del documento Google Sheets **2026**, respetando la plantilla `Plantilla_gastos.xlsx`:

- **Egresos:** Producto, Tipo, Fecha, Cantidad, Precio unitario, Precio total, Origen.
- **Ingresos:** Origen, Destino, Fecha, Comentario, Total.
- **Deudas:** Fecha, Acreedor, Descripción, Total, Cuotas, Cuotas pagadas, Monto cuota, Pagado, FechaLim, Estado.
- **Resumen:** Mes, Cuenta, Total anterior, Total ingresos, Total egresos, Balance mensual, Balance total. _Acceso de solo lectura._

El bot no modifica las hojas **Resumen** y **Calendario**. Las fechas se guardan como fechas reales y los importes como números, compatibles con las fórmulas de la plantilla. Revisá manualmente los períodos de Calendario: la plantilla adjunta contiene solamente agosto–diciembre y algunos límites no coinciden con el inicio/fin natural de cada mes.

## 1. Preparar Google Sheets

1. Subí `Plantilla_gastos.xlsx` a Google Drive y abrila con Google Sheets.
2. Convertí el archivo a formato Google Sheets (**Archivo → Guardar como Hojas de cálculo de Google**) y llamalo **2026**. No basta con renombrar el archivo Excel.
3. En Google Cloud, creá un proyecto y habilitá **Google Sheets API** y **Google Drive API**.
4. Creá una **cuenta de servicio**, generá una clave JSON y guardala como `credentials.json` junto a `bot.py`.
5. Compartí el documento **2026** con el `client_email` de ese JSON, con permiso de **Editor**. No hace falta publicarlo ni dar acceso a cualquiera con el enlace.

También podés guardar el JSON completo en `GOOGLE_SERVICE_ACCOUNT_JSON` dentro de `.env`, entre comillas simples, en lugar de usar un archivo. Esta opción tiene prioridad.

## 2. Configurar y ejecutar

Creá el bot con **@BotFather** en Telegram, copiá la plantilla `.env.example` como `.env` y completá tus datos:

```bash
cp .env.example .env
```

*(En Windows PowerShell: `Copy-Item .env.example .env`)*. Luego editá `.env` con tu token, tu ID de Telegram y los datos de tu planilla.

`GOOGLE_SPREADSHEET_ID` es opcional. Es el texto entre `/d/` y `/edit` de la URL del documento. Usalo si hay varios documentos llamados 2026; tiene prioridad sobre el nombre.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 bot.py
```

Si no conocés tu ID, dejá `TELEGRAM_ALLOWED_USER_IDS` vacío, iniciá el programa y mandale `/id` al bot en privado. Copiá el número al `.env`, detené el programa con `Ctrl+C` y volvé a iniciarlo. Sin IDs autorizados no se puede registrar información. Se pueden autorizar varios IDs separados por comas.

El programa debe permanecer en ejecución para recibir mensajes; usa polling y no necesita un servidor web. Ejecutá **una sola instancia por documento** y evitá insertar/eliminar filas manualmente mientras se procesa un mensaje. Los cambios en `.env` requieren reiniciar.

## 3. Formato de los mensajes

Cada línea representa un movimiento. Los campos se separan con `|`; los nombres y comentarios pueden tener espacios, pero no `|` ni saltos de línea. Las líneas vacías se ignoran. Máximo: 50 movimientos por mensaje.

### Gastos

```text
gasto | producto | tipo | cantidad | precio unitario | origen | fecha opcional
```

`Origen` es la cuenta de la que sale el dinero (Efectivo, Banco, Mercado Pago, etc.). `Tipo` es una categoría libre. Cantidad puede tener decimales; con cantidad 0, el total es el precio unitario, como en la plantilla.

Un solo mensaje con varios productos:

```text
gasto | Leche | Alimentos | 2 | 1500 | Efectivo
gasto | Pan | Alimentos | 1 | 2500 | Efectivo
gasto | Nafta | Transporte | 15,5 | 1200 | Banco | 02/10/2026
```

Se guardan tres filas en Egresos. El precio total se calcula con una fórmula por fila.

### Ingresos

```text
ingreso | origen | destino | total | comentario | fecha opcional
```

```text
ingreso | Trabajo | Banco | 850000 | Sueldo | 01/10/2026
ingreso | Venta bicicleta | Efectivo | 120000 | -
```

`Destino` es la cuenta que recibe el dinero. `-` deja el comentario vacío.

### Deudas

```text
deuda | acreedor | descripción | total | cuotas | cuotas pagadas | vencimiento | fecha opcional
```

```text
deuda | Banco | Notebook | 600000 | 6 | 0 | 15/11/2026
deuda | Juan | Préstamo personal | 50000 | 0 | 0 | - | 02/10/2026
```

- Cuotas y cuotas pagadas son enteros no negativos; no puede haber más cuotas pagadas que cuotas.
- Cuotas 0 significa sin cuotas; en ese caso, cuotas pagadas debe ser 0.
- Vencimiento `-` significa sin fecha límite. No puede ser anterior a la fecha de la deuda.
- **Monto cuota**, **Pagado** y **Estado** se calculan mediante fórmulas. Estado puede ser Pendiente, Vencida o Pagada.
- Para deudas en cuotas, editar **Cuotas pagadas** en Google Sheets actualiza las fórmulas. Para una deuda sin cuotas que se cancela, reemplazá manualmente la fórmula de **Pagado** por el importe abonado. El bot registra deudas nuevas; no tiene comandos para actualizar pagos.
- Registrar una deuda **no crea un egreso automáticamente**. Si corresponde registrar también un desembolso, enviá una línea `gasto` aparte, evitando contabilizarlo dos veces.

### Mezclar movimientos en un mensaje

```text
gasto | Café | Alimentos | 1 | 2500 | Efectivo
ingreso | Trabajo | Banco | 850000 | Sueldo
deuda | Banco | Heladera | 900000 | 12 | 2 | 15/11/2026
```

También se aceptan `/gasto | ...`, `/ingreso | ...`, `/deuda | ...` y `egreso | ...`.

### Fechas, importes y validación

- La fecha final es opcional: si se omite, se usa el día actual según `BOT_TIMEZONE`.
- Fechas aceptadas: `02/10/2026`, `2026-10-02` y `hoy`.
- Importes aceptados: `1500`, `1500,50`, `1.500,50` y `1500.50`. **Si hay solo un punto, es decimal**, no separador de miles. Para mil quinientos escribí `1500` o `1.500,00`, no `1.500`.
- No se admiten símbolos de moneda, importes negativos ni separadores ambiguos. Precio unitario y total deben ser positivos.
- Si alguna línea es inválida, el bot indica cuál y **no guarda ninguna**. Una vez validado el mensaje, todas sus filas se escriben juntas en una operación atómica de Google Sheets.
- El bot crea una hoja técnica oculta, **_BotRegistro**, para identificar mensajes ya guardados. No la elimines. El mismo mensaje de Telegram reprocesado no se duplica; reenviar/copiar el texto como un mensaje nuevo **sí crea movimientos nuevos**.
- Si la conexión falla durante el guardado, revisá el documento antes de reenviar: Google podría haber completado la operación aunque el bot no haya recibido la respuesta.
- Las fórmulas precargadas en filas vacías de la plantilla no hacen que se salten esas filas. El bot agrega después del último movimiento real.
- Usá los mismos nombres de cuentas en Egresos, Ingresos y Resumen para que coincidan los totales.

Comandos: `/start`, `/ayuda`, `/help`, `/cuentas`, `/tipos`, `/resumen`, `/ajuste`, `/mostrar` y `/id`. Solo se registran movimientos en chats privados de usuarios autorizados.

### Tickets por foto (OCR local)

Podés enviar la foto de un ticket de compra (como foto normal o como archivo de imagen) para extraer automáticamente los productos, cantidades, precios unitarios y fecha:

- **Cuenta (`Origen`):** si dejás el comentario vacío usa `Itaú` por defecto; si agregás un comentario a la foto (ej. `mp` o `cred`), se resuelve contra tu lista de `/cuentas`.
- **`Tipo` automático:** busca cada producto en el historial de `Egresos` para sugerir el tipo más probable; si no encuentra coincidencia, asigna `Otros` (o `Otro` según tu lista desplegable).
- **Confirmación:** el bot responde con un borrador en formato estándar; respondé `ok` / `si` para guardarlo, `cancelar` para descartarlo, o copiá y enviá las líneas corregidas.
- **Requisito del sistema:** requiere el binario `tesseract` instalado (en Ubuntu/Debian: `sudo apt install tesseract-ocr tesseract-ocr-spa`; en PythonAnywhere ya suele venir preinstalado en `/usr/bin/tesseract`). Opcionalmente podés fijar `TESSERACT_CMD` y `OCR_LANG` en `.env`.

## Pruebas y verificación antes de un PR

Usá el Python del entorno virtual `.venv` (no el `python3` del sistema) para evitar errores de módulos faltantes. Antes de hacer `push` o abrir un PR, corré las mismas validaciones que ejecuta GitHub Actions (`.github/workflows/ci.yml`):

```bash
# Instalar ruff una sola vez en el entorno virtual (solo para desarrollo local)
.venv/bin/pip install ruff

# Linter y pruebas unitarias
.venv/bin/ruff check .
.venv/bin/python -m unittest discover -s tests -v
```

Si `ruff` reporta detalles auto-arreglables (como orden de imports), podés corregirlos con:

```bash
.venv/bin/ruff check --fix .
```

Las pruebas no necesitan tokens ni acceso a Telegram/Google. No compartas `.env` ni `credentials.json`: contienen secretos y están excluidos en `.gitignore`.

## 4. Despliegue gratuito en PythonAnywhere (webhook)

En el plan gratuito de PythonAnywhere no hay tareas *Always-on* para `run_polling()`, pero sí podés correr el bot 24/7 usando la web app gratuita con **webhook** (sin instalar dependencias extra):

1. Subí o cloná el proyecto en `/home/TU_USUARIO/gastos_bot` junto con `credentials.json` y `.env`.
2. En una consola Bash de PythonAnywhere, creá el entorno virtual e instalá dependencias:
   ```bash
   cd ~/gastos_bot
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
3. Generá un secreto aleatorio para el webhook y agregá las dos variables al `.env`:
   ```bash
   python3 webhook.py generate-secret
   ```
   ```dotenv
   TELEGRAM_WEBHOOK_URL=https://TU_USUARIO.pythonanywhere.com/webhook
   TELEGRAM_WEBHOOK_SECRET=el_secreto_generado
   ```
4. En la pestaña **Web** de PythonAnywhere:
   - Creá una app con **Manual configuration** (Python 3.10+).
   - En **Virtualenv**, poné `/home/TU_USUARIO/gastos_bot/.venv`.
   - Editá el **WSGI configuration file** y reemplazá su contenido por:
     ```python
     import sys

     sys.path.insert(0, "/home/TU_USUARIO/gastos_bot")
     from webhook import application
     ```
   - Hacé clic en **Reload** y comprobá que `https://TU_USUARIO.pythonanywhere.com/health` devuelva `ok`.
5. En la consola Bash (con el `.venv` activo), registrá el webhook en Telegram:
   ```bash
   python3 webhook.py set
   python3 webhook.py info
   ```

Recordá entrar cada 3 meses a la pestaña **Web** de PythonAnywhere para extender la app gratuita. Si alguna vez querés volver a correr `python3 bot.py` en local con polling, ejecutá primero `python3 webhook.py delete`.
