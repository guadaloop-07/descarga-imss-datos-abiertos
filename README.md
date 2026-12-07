# descarga-imss-datos-abiertos

Sistema que permite descargar y documentar los datos abiertos del IMSS.

Por ahora cubre el conjunto de **asegurados (ASG)**: un CSV mensual desde agosto de 1997
(≈350 archivos, ≈100 GB), publicado en
<https://datos.imss.gob.mx/organization/imss?tags=ASG&res_format=CSV>.

Cada descarga queda registrada con la URL exacta, la fecha y hora, el tamaño y la huella
SHA-256 del archivo, de modo que cualquier análisis pueda rastrearse hasta su insumo.

## Instalación

Requiere Python 3.11 o superior y `curl` en el sistema; no tiene dependencias de Python.

> Las peticiones pasan por `curl` porque el firewall del portal del IMSS (Incapsula)
> responde 403 al cliente HTTP de Python. A `curl` no se le cambia su identificación.

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
cp config.example.toml config.toml   # y ajusta las rutas
```

## Configuración

`config.toml` (no se versiona):

```toml
destino = "/media/guadalupe-castillo/IIEG/imss_datos_abiertos/asg"
punto_montaje = "/media/guadalupe-castillo/IIEG"   # "" para no validar
api = "https://datos.imss.gob.mx/api/3/action"
pausa_entre_archivos_s = 180                       # ver «Límite de uso del portal»
```

Si `punto_montaje` está definido y el disco no está conectado, el programa se detiene en
lugar de escribir en el disco local. El destino también se puede indicar con `--destino` o
con la variable `DESCARGA_IMSS_DESTINO`; otro archivo de configuración, con `--config` o
`DESCARGA_IMSS_CONFIG`.

## Uso

```bash
descarga-imss asg --listar --todo            # estado del catálogo, sin descargar
descarga-imss asg --todo                     # todo lo que falte o haya cambiado
descarga-imss asg --anios 2020-2026          # por años (también 1997,2000,2024)
descarga-imss asg --periodos 2024-01:2024-06 # por meses (AAAA-MM, inclusive)
descarga-imss asg --ultimo                   # el corte más reciente (--ultimo 3: los 3 últimos)
descarga-imss asg --verificar                # recalcula SHA-256 contra el manifiesto
descarga-imss asg --todo --max-archivos 30   # por tandas de 30 archivos
descarga-imss asg --todo --pausa 300         # 5 minutos entre archivos
descarga-imss asg --todo --esperar-bloqueos  # si el portal bloquea, espera y sigue
```

Códigos de salida: `0` bien, `1` algún archivo falló, `2` error de configuración,
`3` el portal limitó el acceso (esperar y volver a correr).

Se puede volver a correr cualquier comando las veces que sea necesario: solo descarga lo
que falta, lo que se interrumpió o lo que el IMSS volvió a publicar.

"El último" es el corte más reciente según la fecha del nombre del archivo
(`asg-AAAA-MM-DD.csv`), no el archivo subido más recientemente.

## Qué se guarda

```
asg/
├── asg-1997-08-31.csv … asg-2026-10-31.csv   # todos los CSV en la misma carpeta
├── manifiesto_descargas.csv                  # una fila por cada descarga
├── _catalogos/catalogo_<fecha>.json          # respuesta de la API en cada ejecución
└── _bitacoras/descarga_<fecha>.log           # bitácora de cada ejecución
```

### Manifiesto (`manifiesto_descargas.csv`)

| campo | contenido |
|---|---|
| `fecha_descarga_utc`, `fecha_descarga_local` | inicio de la descarga |
| `duracion_s` | segundos que tardó |
| `dataset`, `recurso_id`, `archivo` | identificación en el portal (CKAN) |
| `url_descarga` | URL exacta usada |
| `url_catalogo`, `catalogo_local` | consulta a la API que listó el archivo y su copia local |
| `last_modified_fuente`, `etag_fuente` | versión del archivo según el IMSS |
| `tamano_catalogo_bytes`, `tamano_descargado_bytes` | tamaño esperado y obtenido |
| `sha256` | huella del archivo descargado |
| `http_status`, `estado` | `ok`, `tamano_distinto` o `error: …` |
| `motivo` | `nuevo`, `republicado` (el IMSS cambió el archivo) o `faltante_local` |
| `ruta_local`, `version_programa`, `cliente_http` | dónde quedó, con qué versión del programa y de curl se bajó |

El manifiesto **solo crece**: si el IMSS republica un archivo histórico, el CSV local se
sobrescribe con la versión nueva y el manifiesto conserva la fila de la versión anterior.

### Cómo se protege la descarga

- Cada archivo se baja a `<nombre>.part` y solo reemplaza al anterior cuando terminó
  completo; una falla nunca deja un CSV a medias ni borra la versión previa.
- Si la conexión se corta, reintenta con espera creciente y reanuda desde donde se quedó.
- Si el portal responde 403/429 se detiene de inmediato; si fallan 3 archivos seguidos
  por otras causas, también. Al volver a correr el comando continúa donde se quedó.
- Un archivo `.descarga.lock` impide dos ejecuciones simultáneas sobre la misma carpeta.

## Límite de uso del portal

El firewall del portal bloquea temporalmente (HTTP 403) las conexiones que descargan
muchos archivos seguidos: el 2026-12-07 bloqueó tras dos archivos (~570 MB en un
minuto) y liberó el acceso unos 5 minutos después. Por eso:

- Entre un archivo y el siguiente se espera `pausa_entre_archivos_s` (180 s por
  defecto; `--pausa` lo cambia para una ejecución). Con 180 s, el catálogo completo
  tarda alrededor de un día.
- Al primer 403 o 429 se detiene **toda** la ejecución sin reintentar (reintentar
  prolonga el bloqueo) y sale con código 3. Basta volver a correr el mismo comando
  más tarde: continúa donde se quedó.
- Con `--esperar-bloqueos`, en lugar de detenerse espera 30 min y prueba el mismo
  archivo con una sola petición; si sigue bloqueado duplica la espera (1 h, 2 h, hasta
  4 h). Cada bloqueo queda en la bitácora con su hora. Es el modo recomendado para
  descargas largas en segundo plano.
- `--max-archivos N` permite bajar el catálogo por tandas en días distintos.

## Descargas largas en segundo plano

Para que la descarga siga aunque se cierre la terminal, y que el equipo no se suspenda
mientras corre, se puede lanzar como servicio de usuario de systemd:

```bash
systemd-run --user --unit=descarga-asg \
  --working-directory="$PWD" \
  systemd-inhibit --what=sleep:idle --why="Descarga ASG IMSS" \
  .venv/bin/descarga-imss asg --todo --pausa 600 --esperar-bloqueos

journalctl --user -u descarga-asg -f     # ver el avance
systemctl --user stop descarga-asg       # detenerla (lo ya descargado queda registrado)
```

El servicio termina si se cierra la sesión del usuario o se apaga el equipo.

## Copia previa («DATOS IMSS»)

`scripts/integrar_copia_previa.py` documenta e integra un respaldo previo de los CSV
(descargados a mano por la administración anterior, sin registro):

```bash
# 1. Solo lectura: tamaño, fecha de modificación, llegada al disco y SHA-256 de cada CSV
.venv/bin/python -I scripts/integrar_copia_previa.py inventario --copia "<DATOS IMSS>"
# 2. Simula: dictamen de cada archivo frente al catálogo y a la descarga trazable
.venv/bin/python -I scripts/integrar_copia_previa.py integrar --copia "<DATOS IMSS>" --nueva <destino>
# 3. Aplica: mueve versiones cambiadas a _versiones_anteriores/, copia las nuevas
#    (verificando SHA-256) y escribe manifiesto_datos_imss.csv y LEEME.txt
.venv/bin/python -I scripts/integrar_copia_previa.py integrar --copia "<DATOS IMSS>" --nueva <destino> --ejecutar
```

En los archivos del respaldo la fecha de descarga se **infiere** de la fecha de
modificación (`tipo_fecha_descarga = inferida_de_fecha_modificacion`); en los que vienen
de la descarga trazable, se **registró** al descargar. Cuando hay descarga trazable de un
archivo, manda el SHA-256; si no, solo se compara el tamaño contra el catálogo. El paso
`integrar` se puede volver a correr conforme avance la descarga completa.

## Notas sobre la fuente

- Algunos nombres traen fechas inexistentes (p. ej. `asg-2010-02-29.csv`); se conservan
  tal como los publica el IMSS.
- 1997 empieza en agosto (5 archivos).

## Pruebas

```bash
.venv/bin/python -m unittest discover -s tests -v
```
