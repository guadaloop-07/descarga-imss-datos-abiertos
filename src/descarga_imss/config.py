"""Carga de configuración y validación del destino."""
from __future__ import annotations

import os
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path

API_DEFAULT = "https://datos.imss.gob.mx/api/3/action"
ENV_CONFIG = "DESCARGA_IMSS_CONFIG"
ENV_DESTINO = "DESCARGA_IMSS_DESTINO"
# Segundos entre un archivo y el siguiente. El firewall del portal bloquea por unos
# minutos al detectar descargas seguidas (ocurrió tras ~570 MB en 1 minuto).
PAUSA_DEFAULT = 180.0


class ErrorConfig(Exception):
    """Configuración inválida o destino no utilizable."""


@dataclass(frozen=True)
class Config:
    destino: Path
    punto_montaje: Path | None
    api: str
    origen: str  # de dónde salió la configuración, para la bitácora
    pausa_entre_archivos_s: float = PAUSA_DEFAULT


def _candidatos(ruta_cli: str | None) -> list[Path]:
    if ruta_cli:
        return [Path(ruta_cli)]
    if os.environ.get(ENV_CONFIG):
        return [Path(os.environ[ENV_CONFIG])]
    return [Path.cwd() / "config.toml",
            Path.home() / ".config" / "descarga-imss" / "config.toml"]


def cargar(ruta_cli: str | None = None, destino_cli: str | None = None) -> Config:
    """Prioridad: --destino > variable DESCARGA_IMSS_DESTINO > archivo config.toml."""
    datos: dict = {}
    origen = "sin archivo de configuración"
    for ruta in _candidatos(ruta_cli):
        if ruta.is_file():
            with ruta.open("rb") as f:
                datos = tomllib.load(f)
            origen = str(ruta.resolve())
            break
        if ruta_cli or os.environ.get(ENV_CONFIG):
            raise ErrorConfig(f"No existe el archivo de configuración {ruta}")

    destino = destino_cli or os.environ.get(ENV_DESTINO) or datos.get("destino")
    if not destino:
        raise ErrorConfig(
            "No se indicó carpeta de destino: usa --destino, la variable "
            f"{ENV_DESTINO} o 'destino' en config.toml (ver config.example.toml)")
    montaje = datos.get("punto_montaje") or None
    return Config(
        destino=Path(destino).expanduser(),
        punto_montaje=Path(montaje).expanduser() if montaje else None,
        api=(datos.get("api") or API_DEFAULT).rstrip("/"),
        origen=origen,
        pausa_entre_archivos_s=float(datos.get("pausa_entre_archivos_s", PAUSA_DEFAULT)),
    )


def preparar_destino(cfg: Config, bytes_necesarios: int = 0) -> None:
    """Verifica disco montado, permisos y espacio; crea la carpeta si hace falta."""
    if cfg.punto_montaje is not None:
        if not os.path.ismount(cfg.punto_montaje):
            raise ErrorConfig(
                f"{cfg.punto_montaje} no está montado. Conecta el disco externo "
                "antes de descargar.")
        try:
            cfg.destino.resolve().relative_to(cfg.punto_montaje.resolve())
        except ValueError as e:
            raise ErrorConfig(
                f"El destino {cfg.destino} no está dentro de {cfg.punto_montaje}") from e
    cfg.destino.mkdir(parents=True, exist_ok=True)
    if not os.access(cfg.destino, os.W_OK):
        raise ErrorConfig(f"No hay permiso de escritura en {cfg.destino}")
    libre = shutil.disk_usage(cfg.destino).free
    if bytes_necesarios > libre:
        raise ErrorConfig(
            f"Espacio insuficiente en {cfg.destino}: se necesitan "
            f"{bytes_necesarios / 1e9:.1f} GB y hay {libre / 1e9:.1f} GB libres")
