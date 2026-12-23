# Local AI Monitor para Ollama

**¿Cuántos tokens por segundo genera tu modelo y cuánto tarda en responder tu aplicación?** Local AI Monitor muestra ambas medidas junto con el uso de CPU, RAM, GPU y VRAM. Puedes ver una generación en curso, comparar solicitudes terminadas y exportar sus métricas a CSV.

[Descargar ZIP](https://github.com/Ejuarez100/local-ai-monitor-ollama/archive/refs/heads/main.zip) · [Inicio rápido](#inicio-rápido-en-windows) · [English guide](README.en.md) · [Licencia MIT](LICENSE)

![Generación de gemma4:12b a 61.29 t/s en una RTX 3060 con 10.67 GiB de VRAM en uso](monitor-generacion.webp)

*Capturas reales de la v2.1 con una RTX 3060. La v2.2.0 permite elegir la dirección de red y ajustar el costo en tu moneda. El rendimiento depende del modelo, el contexto y el equipo.*

## Inicio rápido en Windows

1. Instala [Python 3.10 o posterior](https://www.python.org/downloads/) y abre [Ollama](https://ollama.com/). Necesitas un modelo local para medir inferencias.
2. [Descarga el proyecto](https://github.com/Ejuarez100/local-ai-monitor-ollama/archive/refs/heads/main.zip) y extrae **toda la carpeta** en una ubicación donde puedas escribir. Conserva juntos `monitor.py`, `dashboard.html` y `requirements.txt`.
3. Abre **Iniciar_Monitor.cmd**. La primera vez crea un entorno virtual en `.venv` e instala `requests` y `psutil`. Necesita internet para descargar esas dependencias.
4. Entra a [http://127.0.0.1:8502/monitor](http://127.0.0.1:8502/monitor) y envía un mensaje desde Ollama. Deja abierta la ventana del lanzador. Para detenerlo, pulsa **Ctrl+C**.

El panel funciona sin GPU NVIDIA. Si `nvidia-smi` está disponible, también muestra utilización, VRAM, temperatura y potencia cuando el controlador proporciona esas mediciones. La aplicación no descarga modelos ni cambia la configuración de Ollama.

Para comprobar tu instalación, ejecuta `python --version` o `py -3 --version` y después `ollama list`. Si la lista está vacía, elige un [modelo del catálogo de Ollama](https://ollama.com/library) que quepa en tu equipo. Por ejemplo, `ollama pull llama3.2:1b` descarga un modelo pequeño.

## Qué puedes observar

### Recursos y energía

![Gráficas de CPU, RAM, GPU, VRAM, potencia y temperatura, junto al modelo cargado y la energía de la sesión](monitor-recursos.webp)

En la gráfica izquierda se ve cómo sube la memoria de video al cargar el modelo. La actividad de la GPU cae al terminar la generación y la memoria sigue ocupada mientras el modelo permanece cargado. La gráfica derecha permite relacionar ese intervalo con el consumo y la temperatura.

La tarjeta de modelos muestra el contexto configurado, la cuantización y el tamaño que informa Ollama cuando están disponibles. La energía acumulada corresponde a las GPU que reportan potencia. Para estimar el costo, escribe la tarifa por kWh en tu moneda. El cálculo excluye el consumo del resto del equipo.

### Historial por solicitud

![Dos solicitudes de chat con sus tokens de entrada, salida, velocidad de generación y tiempo total](monitor-historial.webp)

La primera fila muestra **1,419 tokens de salida en 56.12 segundos**. La velocidad durante la generación fue de **60.83 t/s**. Al incluir toda la espera se obtienen **25.29 t/s** (1,419 ÷ 56.12). Usa la primera cifra para comparar motores y la segunda para comparar la experiencia de los clientes.

## Cómo obtener la primera medición

**Lectura directa.** En Windows el monitor busca `%LOCALAPPDATA%\Ollama\server.log`. Cuando el motor escribe tiempos compatibles con llama.cpp, se pueden ver solicitudes directas de aplicaciones e IDE. Algunas versiones o motores no escriben esas líneas. Las mediciones recuperadas al inicio llevan la etiqueta *Anterior* y no se suman a la sesión actual.

**Proxy local.** Para obtener las métricas finales incluidas en la respuesta de Ollama, envía la solicitud al monitor. El ejemplo de PowerShell usa el primer modelo instalado que devuelve el servidor. También puedes asignar a `$modelo` el nombre de un modelo local que aparezca en `ollama list`.

```powershell
$modelo = (Invoke-RestMethod 'http://127.0.0.1:11434/api/tags').models |
    Where-Object { -not $_.remote_host -and -not $_.remote_model } |
    Select-Object -First 1 -ExpandProperty name
if (-not $modelo) { throw 'Necesitas un modelo local instalado en Ollama.' }
$cuerpo = @{
    model = $modelo
    prompt = 'Explica el uso de una GPU en dos frases.'
    stream = $false
    options = @{ num_predict = 80 }
} | ConvertTo-Json -Depth 4

Invoke-RestMethod -Uri 'http://127.0.0.1:8502/api/generate' -Method Post `
    -ContentType 'application/json' -Body $cuerpo |
    Select-Object eval_count, eval_duration, done
```

Para ejecutar un agente con el proxy, fija `$env:OLLAMA_HOST = 'http://127.0.0.1:8502'` en la terminal que inicia el **cliente**. El servidor de Ollama debe seguir en su puerto habitual, normalmente 11434. Si el agente fija su propia URL, cambia la conexión del cliente. Para clientes compatibles con OpenAI la base es `http://127.0.0.1:8502/v1`.

| Cliente o tarea | Dirección predeterminada |
| --- | --- |
| Abrir el panel en el navegador | `http://127.0.0.1:8502/monitor` |
| Medir chat o generación con la API de Ollama | `POST /api/chat` o `POST /api/generate` en el puerto 8502 |
| Medir solicitudes compatibles con OpenAI | `POST /v1/chat/completions` o `POST /v1/completions` en el puerto 8502 |
| Leer las métricas del panel en JSON | `http://127.0.0.1:8502/monitor/api/status` |
| Descargar el historial en el equipo anfitrión | `http://127.0.0.1:8502/monitor/export.csv` |

El proxy admite un conjunto limitado de rutas. Usa el servidor original de Ollama para descargar, eliminar o administrar modelos.

## Cómo interpretar el panel

| Indicador | Qué mide |
| --- | --- |
| Generación | Tokens de salida divididos entre el tiempo de generación. Con la API nativa se calcula como `eval_count × 10⁹ / eval_duration`. |
| Entrada procesada | Velocidad de procesamiento del prompt. La caché puede reducir el número de tokens procesados. |
| API t/s | Tokens de salida divididos entre el tiempo total observado, incluida la espera. |
| Primer dato | Tiempo hasta el primer fragmento observable al usar el proxy con streaming. |
| Media de sesión | Total de tokens con tiempo de generación conocido dividido entre la suma de esos tiempos. |
| Energía y costo | Estimaciones basadas en las muestras de potencia de las GPU. Escribe tu tarifa por kWh para estimar el costo en tu moneda. |

La tasa en vivo procede de los eventos del motor cuando están disponibles. Los fragmentos de streaming pueden contener varios tokens. Algunas respuestas compatibles con OpenAI omiten los tiempos. Los datos ausentes aparecen como guiones.

El monitor intenta unir lecturas del registro y del proxy por ruta, modelo, duración y tokens. Es una aproximación. Solicitudes concurrentes muy similares, rotación del registro o eventos tardíos pueden producir diferencias. Para comparar modelos, usa la misma tarea, separa la primera carga y compara varias rondas.

## Instalación manual y opciones

Desde la carpeta extraída en PowerShell puedes usar los siguientes comandos.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe monitor.py --no-browser
```

| Opción | Uso |
| --- | --- |
| `--port 8503` | Elegir otro puerto si 8502 está ocupado. Usa el mismo puerto en tu cliente. |
| `--upstream http://127.0.0.1:11435` | Cambiar el puerto de Ollama en el mismo equipo. |
| `--server-log RUTA` | Indicar otra ubicación de `server.log`. |
| `--csv RUTA.csv` | Cambiar el archivo de salida. |
| `--no-browser` | Iniciar sin abrir una pestaña. |
| `--lan IP` | Activar un panel de lectura adicional en una IPv4 privada asignada a este equipo. |

### Ver desde otro equipo de la red

El inicio predeterminado escucha solo en `127.0.0.1`. Para usar un teléfono en una red de confianza, busca la IPv4 del adaptador activo con `ipconfig`, cierra la instancia anterior y ejecuta lo siguiente en PowerShell.

```powershell
$ip = Read-Host 'IPv4 privada de este equipo'
.\Iniciar_Monitor.cmd --lan $ip
```

Abre la dirección que imprime el monitor. La vista de red **no tiene contraseña**. Los equipos de la misma subred con acceso pueden ver las métricas de la sesión y nombres de modelos. El proxy de inferencia y la descarga del CSV quedan en el equipo anfitrión. No publiques este puerto en Internet. El programa no cambia el firewall.

## Datos y diagnóstico

- El CSV se guarda por defecto en `datos_monitor/solicitudes.csv`. Contiene hora, modelo, ruta, estado, conteos y tiempos. El monitor no escribe preguntas ni respuestas en ese archivo. Revisa los nombres de modelos antes de compartirlo.
- **Solo registro** indica que el panel puede leer el archivo, pero la API de Ollama no responde. Comprueba `ollama list` y el puerto del servidor.
- **Cero tokens** puede indicar que el motor no imprime tiempos compatibles. Prueba la solicitud por proxy y espera a que termine. Si funciona, comprueba que tu IDE o agente use el puerto del monitor.
- **El panel no abre**. Comprueba que la consola siga abierta. Si el puerto está ocupado, ejecuta `.\Iniciar_Monitor.cmd --port 8503` y abre `http://127.0.0.1:8503/monitor`.
- **Sin lectura de NVIDIA** indica que no hay datos compatibles de `nvidia-smi`. Las mediciones del sistema y de la API siguen disponibles.

## Desarrollo

Las pruebas utilizan un servidor temporal en el equipo y datos sintéticos. No requieren un modelo, GPU ni una cuenta.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -v
```

Puedes [reportar un problema](https://github.com/Ejuarez100/local-ai-monitor-ollama/issues) o enviar una propuesta de cambio con las pruebas correspondientes. Indica las versiones de Windows, Python y Ollama, el tipo de cliente y los pasos para reproducir el fallo. Omite prompts, registros completos, direcciones privadas y credenciales.

Proyecto independiente distribuido bajo la [licencia MIT](LICENSE). Los modelos se descargan por separado y conservan sus propias licencias.
