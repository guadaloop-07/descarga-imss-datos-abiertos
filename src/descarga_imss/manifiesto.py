"""Manifiesto de descargas: CSV de solo agregado, una fila por intento de descarga.

Nunca se reescriben ni borran filas: si un archivo se vuelve a descargar
(porque el IMSS lo republicó), se agrega una fila nueva y la anterior queda
como historial."""
from __future__ import annotations

import csv
import os
from pathlib import Path

NOMBRE = "manifiesto_descargas.csv"

CAMPOS = [
    "fecha_descarga_utc",       # inicio de la descarga, ISO 8601 en UTC
    "fecha_descarga_local",     # mismo instante en hora local
    "duracion_s",
    "dataset",                  # p. ej. asg-2024
    "recurso_id",               # UUID del recurso en CKAN
    "archivo",                  # nombre del CSV
    "url_descarga",             # URL exacta usada
    "url_catalogo",             # consulta a la API que listó el recurso
    "catalogo_local",           # copia de la respuesta de la API (JSON)
    "last_modified_fuente",     # fecha de modificación según el catálogo
    "etag_fuente",              # ETag que devolvió el servidor
    "tamano_catalogo_bytes",
    "tamano_descargado_bytes",
    "sha256",
    "http_status",
    "motivo",                   # nuevo | republicado | faltante_local | reintento
    "estado",                   # ok | tamano_distinto | error: ...
    "ruta_local",
    "version_programa",
    "cliente_http",             # p. ej. curl 8.5.0
]


def leer(ruta: Path) -> list[dict]:
    if not ruta.exists():
        return []
    with ruta.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def ultimas_ok(filas: list[dict]) -> dict[str, dict]:
    """Última descarga exitosa por recurso_id."""
    res: dict[str, dict] = {}
    for fila in filas:
        if fila.get("estado") == "ok":
            res[fila["recurso_id"]] = fila
    return res


def agregar(ruta: Path, fila: dict) -> None:
    nuevo = not ruta.exists() or ruta.stat().st_size == 0
    with ruta.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS, extrasaction="raise")
        if nuevo:
            w.writeheader()
        w.writerow({c: fila.get(c, "") for c in CAMPOS})
        f.flush()
        os.fsync(f.fileno())
