"""Descarga de archivos con reanudación, verificación y registro en el manifiesto."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import socket
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, cliente, manifiesto
from .ckan import Catalogo, Recurso

log = logging.getLogger("descarga_imss")

BLOQUE = 1024 * 1024
NOMBRE_BLOQUEO = ".descarga.lock"


class ErrorDescarga(Exception):
    pass


class ErrorPermanente(ErrorDescarga):
    """Error que no se arregla reintentando (p. ej. 404)."""


class ErrorBloqueo(ErrorDescarga):
    """El portal rechazó la petición por límite de uso (403/429): hay que parar todo."""


@dataclass(frozen=True)
class Resultado:
    http_status: int
    tamano: int
    sha256: str
    etag: str


# --------------------------------------------------------------------------- bloqueo

@contextmanager
def bloqueo(carpeta: Path):
    """Impide que dos ejecuciones escriban a la vez en la misma carpeta."""
    ruta = carpeta / NOMBRE_BLOQUEO
    try:
        fd = os.open(ruta, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        info = ruta.read_text(encoding="utf-8", errors="replace").strip()
        raise ErrorDescarga(
            f"Ya hay una descarga en curso en {carpeta} ({info}). Si no es así "
            f"(p. ej. se apagó el equipo), borra {ruta} y vuelve a intentar.") from None
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"pid={os.getpid()} equipo={socket.gethostname()} "
                f"inicio={datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    try:
        yield
    finally:
        ruta.unlink(missing_ok=True)


# --------------------------------------------------------------------------- utilidades

def sha256_archivo(ruta: Path) -> str:
    h = hashlib.sha256()
    with ruta.open("rb") as f:
        for b in iter(lambda: f.read(BLOQUE), b""):
            h.update(b)
    return h.hexdigest()


def _total(resp: cliente.Respuesta, tamano_esperado: int | None) -> int | None:
    """Tamaño total del archivo según los encabezados (Content-Range o Content-Length)."""
    m = re.search(r"/(\d+)$", resp.encabezados.get("content-range", ""))
    if m:
        return int(m[1])
    largo = resp.encabezados.get("content-length", "")
    if resp.http_status == 200 and largo.isdigit():
        return int(largo)
    return tamano_esperado


# --------------------------------------------------------------------------- un archivo

# HTTP que no se arreglan reintentando el mismo archivo
HTTP_PERMANENTES = {400, 401, 404, 410}
# HTTP con que el firewall del portal indica que se excedió el ritmo permitido.
# Reintentarlos solo prolonga el bloqueo, así que se detiene toda la ejecución.
HTTP_BLOQUEO = {403, 429}


def descargar_archivo(url: str, destino: Path, tamano_esperado: int | None = None,
                      reintentos: int = 5, espera_base: float = 5.0) -> Resultado:
    """Descarga `url` a `destino` pasando por `destino.part`.

    - Si la conexión se corta, curl reanuda desde donde se quedó (Range).
    - Solo reemplaza `destino` cuando la descarga terminó y el tamaño cuadra,
      así que una falla nunca deja un archivo a medias ni borra la versión previa.
    """
    parcial = destino.with_name(destino.name + ".part")
    parcial.unlink(missing_ok=True)  # nunca reanudar un .part de otra ejecución
    ultimo_error: Exception | None = None
    for intento in range(1, reintentos + 1):
        try:
            reanudar = parcial.exists() and parcial.stat().st_size > 0
            resp = cliente.descargar(url, parcial, reanudar)
            tamano = parcial.stat().st_size
            total = _total(resp, tamano_esperado)
            if total is not None and tamano < total:
                raise ErrorDescarga(f"descarga incompleta: {tamano} de {total} bytes")
            with parcial.open("rb+") as f:
                os.fsync(f.fileno())
            sha = sha256_archivo(parcial)
            os.replace(parcial, destino)
            return Resultado(resp.http_status, tamano, sha,
                             resp.encabezados.get("etag", "").strip('"'))
        except cliente.ErrorCliente as e:
            if e.http_status in HTTP_BLOQUEO:
                parcial.unlink(missing_ok=True)
                raise ErrorBloqueo(f"el portal respondió HTTP {e.http_status} "
                                   "(límite de descargas)") from e
            if e.http_status in HTTP_PERMANENTES:
                parcial.unlink(missing_ok=True)
                raise ErrorPermanente(f"HTTP {e.http_status} en {url}") from e
            if e.codigo_curl == cliente.CURL_SIN_RANGOS or e.http_status == 416:
                parcial.unlink(missing_ok=True)  # no se puede reanudar: empezar de cero
            ultimo_error = e
        except (OSError, ErrorDescarga) as e:
            ultimo_error = e
        if intento == reintentos:
            break
        espera = min(300.0, espera_base * 2 ** (intento - 1))
        log.warning("    intento %d/%d falló (%s); reintento en %.0f s",
                    intento, reintentos, ultimo_error, espera)
        time.sleep(espera)
    parcial.unlink(missing_ok=True)
    raise ErrorDescarga(f"no se pudo descargar tras {reintentos} intentos: {ultimo_error}")


# --------------------------------------------------------------------------- lote

def motivo_descarga(r: Recurso, previa: dict | None, destino: Path) -> str | None:
    """Por qué hay que descargar el recurso, o None si ya está al día."""
    if previa is None:
        return "nuevo"
    if previa.get("last_modified_fuente", "") != r.last_modified:
        return "republicado"
    if not destino.exists():
        return "faltante_local"
    esperado = r.tamano if r.tamano is not None else int(previa["tamano_descargado_bytes"])
    if destino.stat().st_size != esperado:
        return "faltante_local"
    return None


def plan(recursos: list[Recurso], carpeta: Path) -> list[tuple[Recurso, str | None]]:
    previas = manifiesto.ultimas_ok(manifiesto.leer(carpeta / manifiesto.NOMBRE))
    return [(r, motivo_descarga(r, previas.get(r.recurso_id), carpeta / r.nombre))
            for r in recursos]


# Espera tras un bloqueo del portal con --esperar-bloqueos: 30 min, 1 h, 2 h, 4 h, 4 h…
ESPERA_BLOQUEO_INICIAL_S = 30 * 60
ESPERA_BLOQUEO_MAXIMA_S = 4 * 60 * 60


def espera_tras_bloqueo(n: int, inicial: float = ESPERA_BLOQUEO_INICIAL_S,
                        maxima: float = ESPERA_BLOQUEO_MAXIMA_S) -> float:
    """Segundos a esperar tras el n-ésimo bloqueo seguido (n empieza en 0)."""
    return min(maxima, inicial * 2 ** n)


def ejecutar(recursos: list[Recurso], catalogo: Catalogo, carpeta: Path,
             reintentos: int = 5, max_fallas_seguidas: int = 3, pausa_s: float = 0,
             max_archivos: int | None = None, esperar_bloqueos: bool = False,
             dormir=time.sleep) -> dict[str, int]:
    """Descarga los recursos pendientes y registra cada intento en el manifiesto.

    - Espera `pausa_s` segundos entre un archivo y el siguiente, para no exceder
      el límite de uso del portal.
    - Descarga a lo más `max_archivos` en esta ejecución (por tandas).
    - Si el portal responde 403/429 (bloqueo):
        * sin `esperar_bloqueos`, se detiene de inmediato;
        * con `esperar_bloqueos`, espera (30 min, 1 h, 2 h, hasta 4 h) y vuelve a
          intentar el mismo archivo con una sola petición, sin limite de esperas.
    - Se detiene si fallan `max_fallas_seguidas` archivos seguidos por otras causas."""
    ruta_manifiesto = carpeta / manifiesto.NOMBRE
    pendientes = [(r, m) for r, m in plan(recursos, carpeta) if m]
    cuenta = {"seleccionados": len(recursos), "al_dia": len(recursos) - len(pendientes),
              "ok": 0, "error": 0, "abortado": 0, "bloqueado": 0,
              "pendientes_despues": 0, "esperas_bloqueo": 0}
    bloqueos_seguidos = 0
    if max_archivos is not None and len(pendientes) > max_archivos:
        cuenta["pendientes_despues"] = len(pendientes) - max_archivos
        pendientes = pendientes[:max_archivos]
        log.info("Tanda de %d archivo(s); quedarán %d para la siguiente ejecución",
                 max_archivos, cuenta["pendientes_despues"])
    seguidas = 0
    cliente_http = f"curl {cliente.version_curl()}"
    if cuenta["al_dia"]:
        log.info("%d archivo(s) ya están al día y se omiten", cuenta["al_dia"])
    for i, (r, motivo) in enumerate(pendientes, 1):
        if i > 1 and pausa_s > 0:
            log.info("    pausa de %.0f s antes del siguiente archivo", pausa_s)
            dormir(pausa_s)
        destino = carpeta / r.nombre
        mb = (r.tamano or 0) / 1e6
        log.info("[%d/%d] %s (%.0f MB, %s)", i, len(pendientes), r.nombre, mb, motivo)
        while True:
            fila, bloqueo = _intentar(r, motivo, destino, catalogo, carpeta, reintentos,
                                      cliente_http)
            if bloqueo and esperar_bloqueos:
                espera = espera_tras_bloqueo(bloqueos_seguidos)
                bloqueos_seguidos += 1
                cuenta["esperas_bloqueo"] += 1
                log.warning("    BLOQUEO: %s. Espera de %.0f min y se reintenta %s",
                            bloqueo, espera / 60, r.nombre)
                dormir(espera)
                continue
            break
        if fila["estado"] == "ok":
            bloqueos_seguidos = 0
            cuenta["ok"] += 1
        else:
            cuenta["error"] += 1
        manifiesto.agregar(ruta_manifiesto, fila)
        if bloqueo:
            cuenta["bloqueado"] = 1
            log.error("    BLOQUEO: %s", bloqueo)
            log.error("Se detiene la descarga: el portal limitó el acceso. Espera un rato "
                      "(suele levantarse en minutos u horas) y vuelve a correr el comando, "
                      "o usa --esperar-bloqueos para que espere sola.")
            break
        seguidas = 0 if fila["estado"] == "ok" else seguidas + 1
        if max_fallas_seguidas and seguidas >= max_fallas_seguidas:
            cuenta["abortado"] = 1
            log.error("Se detiene la descarga: %d archivos seguidos fallaron. Revisa la "
                      "bitácora y vuelve a correr el comando para continuar.", seguidas)
            break
    return cuenta


def _intentar(r: Recurso, motivo: str, destino: Path, catalogo: Catalogo, carpeta: Path,
              reintentos: int, cliente_http: str) -> tuple[dict, str | None]:
    """Un intento de descarga de un recurso. Devuelve la fila del manifiesto y, si
    el portal bloqueó, la descripción del bloqueo (si no, None)."""
    inicio = datetime.now(timezone.utc)
    fila = {
        "fecha_descarga_utc": inicio.isoformat(timespec="seconds"),
        "fecha_descarga_local": inicio.astimezone().isoformat(timespec="seconds"),
        "dataset": r.dataset,
        "recurso_id": r.recurso_id,
        "archivo": r.nombre,
        "url_descarga": r.url,
        "url_catalogo": catalogo.url_consulta,
        "catalogo_local": (str(catalogo.ruta_copia.relative_to(carpeta))
                           if catalogo.ruta_copia and catalogo.ruta_copia.is_relative_to(carpeta)
                           else str(catalogo.ruta_copia or "")),
        "last_modified_fuente": r.last_modified,
        "tamano_catalogo_bytes": r.tamano if r.tamano is not None else "",
        "motivo": motivo,
        "ruta_local": str(destino),
        "version_programa": __version__,
        "cliente_http": cliente_http,
    }
    bloqueo = None
    try:
        res = descargar_archivo(r.url, destino, r.tamano, reintentos=reintentos)
        estado = "ok" if r.tamano is None or res.tamano == r.tamano else "tamano_distinto"
        fila.update(http_status=res.http_status, tamano_descargado_bytes=res.tamano,
                    sha256=res.sha256, etag_fuente=res.etag, estado=estado)
        if estado != "ok":
            log.warning("    tamaño descargado %d ≠ catálogo %d", res.tamano, r.tamano)
    except ErrorBloqueo as e:
        bloqueo = str(e)
        fila["estado"] = f"error: {e}"
    except ErrorDescarga as e:
        fila["estado"] = f"error: {e}"
        log.error("    ERROR: %s", e)
    fila["duracion_s"] = round((datetime.now(timezone.utc) - inicio).total_seconds(), 1)
    return fila, bloqueo


def verificar(carpeta: Path) -> list[tuple[str, str]]:
    """Recalcula SHA-256 de lo descargado y lo compara con el manifiesto."""
    problemas = []
    previas = manifiesto.ultimas_ok(manifiesto.leer(carpeta / manifiesto.NOMBRE))
    for i, fila in enumerate(sorted(previas.values(), key=lambda f: f["archivo"]), 1):
        ruta = carpeta / fila["archivo"]
        log.info("[%d/%d] verificando %s", i, len(previas), fila["archivo"])
        if not ruta.exists():
            problemas.append((fila["archivo"], "no existe"))
        elif sha256_archivo(ruta) != fila["sha256"]:
            problemas.append((fila["archivo"], "SHA-256 distinto al del manifiesto"))
    return problemas
