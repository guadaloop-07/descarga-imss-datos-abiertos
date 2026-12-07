"""Cliente HTTP basado en el `curl` del sistema.

El portal del IMSS está detrás de un firewall (Incapsula) que rechaza con 403 al
cliente HTTP de Python pero acepta a curl, así que todas las peticiones pasan por
curl, sin modificar su identificación (User-Agent)."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

# Códigos de salida de curl que interesan
CURL_HTTP_ERROR = 22      # con --fail: respuesta HTTP >= 400
CURL_SIN_RANGOS = 33      # el servidor no aceptó reanudar (Range)
CURL_PARCIAL = 18         # transferencia cortada a la mitad


class ErrorCliente(Exception):
    def __init__(self, mensaje: str, http_status: int = 0, codigo_curl: int = 0):
        super().__init__(mensaje)
        self.http_status = http_status
        self.codigo_curl = codigo_curl


@dataclass(frozen=True)
class Respuesta:
    http_status: int
    encabezados: dict[str, str]   # del último bloque (tras redirecciones), en minúsculas


def ruta_curl() -> str:
    ruta = shutil.which("curl")
    if not ruta:
        raise ErrorCliente("No se encontró curl en el sistema; instálalo (apt install curl)")
    return ruta


def version_curl() -> str:
    salida = subprocess.run([ruta_curl(), "--version"], capture_output=True, text=True)
    return salida.stdout.split("\n", 1)[0].split(" ")[1] if salida.returncode == 0 else ""


def _comunes(timeout_conexion: int) -> list[str]:
    return [ruta_curl(), "--fail", "--location", "--show-error",
            "--connect-timeout", str(timeout_conexion),
            # aborta si pasan 2 minutos a menos de 1 KB/s (conexión colgada)
            "--speed-limit", "1024", "--speed-time", "120"]


def _encabezados(archivo: Path) -> dict[str, str]:
    """Encabezados del último bloque de respuesta (después de redirecciones)."""
    bloques = archivo.read_text(encoding="latin-1").replace("\r\n", "\n").strip().split("\n\n")
    res: dict[str, str] = {}
    for linea in bloques[-1].split("\n")[1:] if bloques and bloques[-1] else []:
        nombre, _, valor = linea.partition(":")
        res[nombre.strip().lower()] = valor.strip()
    return res


def obtener_json(url: str, timeout: int = 120) -> dict:
    args = _comunes(30) + ["--silent", "--max-time", str(timeout)]
    proc = subprocess.run(args + ["--", url], capture_output=True)
    if proc.returncode != 0:
        raise ErrorCliente(f"curl salió con código {proc.returncode} al consultar {url}: "
                           f"{proc.stderr.decode(errors='replace').strip()}",
                           codigo_curl=proc.returncode)
    return json.loads(proc.stdout)


def descargar(url: str, destino: Path, reanudar: bool, timeout_conexion: int = 30) -> Respuesta:
    """Descarga `url` en `destino`; si `reanudar`, continúa desde su tamaño actual."""
    with tempfile.NamedTemporaryFile(prefix="encabezados_", delete=False) as tmp:
        ruta_enc = Path(tmp.name)
    try:
        args = _comunes(timeout_conexion) + ["--write-out", "%{http_code}",
                                             "--dump-header", str(ruta_enc),
                                             "--output", str(destino)]
        args.append("--progress-bar" if sys.stderr.isatty() else "--silent")
        if reanudar:
            args += ["--continue-at", "-"]
        proc = subprocess.run(args + ["--", url], stdout=subprocess.PIPE, text=True)
        status = int(proc.stdout[-3:]) if proc.stdout[-3:].isdigit() else 0
        if proc.returncode != 0:
            raise ErrorCliente(f"curl salió con código {proc.returncode} (HTTP {status})",
                               http_status=status, codigo_curl=proc.returncode)
        return Respuesta(status, _encabezados(ruta_enc) if ruta_enc.exists() else {})
    finally:
        ruta_enc.unlink(missing_ok=True)
