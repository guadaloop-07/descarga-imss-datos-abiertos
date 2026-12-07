"""Línea de comandos: descarga-imss asg ..."""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from datetime import datetime, timezone

from . import __version__, ckan, cliente, config, descarga, seleccion

log = logging.getLogger("descarga_imss")

CARPETA_CATALOGOS = "_catalogos"
CARPETA_BITACORAS = "_bitacoras"

EJEMPLOS = """\
ejemplos:
  descarga-imss asg --listar --todo            estado de todo el catálogo, sin descargar
  descarga-imss asg --todo                     descarga todo lo que falte o haya cambiado
  descarga-imss asg --anios 2020-2026          solo esos años
  descarga-imss asg --periodos 2024-01:2024-06 solo esos meses
  descarga-imss asg --ultimo                   solo el corte más reciente
  descarga-imss asg --verificar                recalcula SHA-256 contra el manifiesto
  descarga-imss asg --todo --max-archivos 30   por tandas de 30 archivos
  descarga-imss asg --todo --pausa 300         5 minutos entre archivos
  descarga-imss asg --todo --esperar-bloqueos  si el portal bloquea, espera y sigue

códigos de salida: 0 bien, 1 algún archivo falló, 2 error de configuración,
3 el portal limitó el acceso (403/429): esperar y volver a correr
"""


def _argumentos(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="descarga-imss",
        description="Descarga con trazabilidad los datos abiertos del IMSS.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="conjunto", required=True)

    asg = sub.add_parser(
        "asg", help="asegurados (ASG): un CSV mensual desde 1997",
        epilog=EJEMPLOS, formatter_class=argparse.RawDescriptionHelpFormatter)
    sel = asg.add_mutually_exclusive_group(required=True)
    sel.add_argument("--todo", action="store_true", help="todo el catálogo")
    sel.add_argument("--anios", metavar="AÑOS", help="p. ej. 2020-2026 o 1997,2000,2024")
    sel.add_argument("--periodos", metavar="PERIODOS",
                     help="p. ej. 2024-01:2024-06 o 2025-12 (AAAA-MM, inclusive)")
    sel.add_argument("--ultimo", nargs="?", type=int, const=1, metavar="N",
                     help="el corte más reciente (o los N más recientes)")
    sel.add_argument("--verificar", action="store_true",
                     help="recalcula SHA-256 de lo descargado contra el manifiesto")
    asg.add_argument("--listar", action="store_true",
                     help="muestra qué se descargaría, sin descargar")
    asg.add_argument("--destino", help="carpeta de destino (anula config.toml)")
    asg.add_argument("--config", help="ruta a config.toml")
    asg.add_argument("--reintentos", type=int, default=5, help="por archivo (default 5)")
    asg.add_argument("--pausa", type=float, metavar="SEG",
                     help="segundos de espera entre archivos (anula config.toml; "
                          f"default {config.PAUSA_DEFAULT:.0f})")
    asg.add_argument("--max-archivos", type=int, metavar="N",
                     help="descargar a lo más N archivos en esta ejecución")
    asg.add_argument("--esperar-bloqueos", action="store_true",
                     help="si el portal responde 403/429, esperar (30 min, 1 h, 2 h, "
                          "hasta 4 h) y seguir, en lugar de detenerse")
    return p.parse_args(argv)


def _configurar_bitacora(cfg: config.Config | None) -> None:
    log.setLevel(logging.INFO)
    consola = logging.StreamHandler(sys.stderr)
    consola.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(consola)
    if cfg is not None:
        carpeta = cfg.destino / CARPETA_BITACORAS
        carpeta.mkdir(parents=True, exist_ok=True)
        ahora = datetime.now(timezone.utc)
        archivo = logging.FileHandler(carpeta / f"descarga_{ahora:%Y%m%dT%H%M%SZ}.log",
                                      encoding="utf-8")
        archivo.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(archivo)


def _seleccionar(args, recursos):
    if args.todo:
        return recursos
    if args.anios:
        return seleccion.por_anios(recursos, seleccion.parse_anios(args.anios))
    if args.periodos:
        return seleccion.por_periodos(recursos, seleccion.parse_periodos(args.periodos))
    return seleccion.ultimo(recursos, args.ultimo)


def main(argv=None) -> int:
    args = _argumentos(argv)
    try:
        cfg = config.cargar(args.config, args.destino)
        if args.listar:
            _configurar_bitacora(None)
            montado = cfg.punto_montaje is None or os.path.ismount(cfg.punto_montaje)
            carpeta_ok = montado and cfg.destino.exists()
            return _listar(args, cfg, carpeta_ok)

        config.preparar_destino(cfg)
        _configurar_bitacora(cfg)
        log.info("descarga-imss %s | destino %s | config %s",
                 __version__, cfg.destino, cfg.origen)

        if args.verificar:
            with descarga.bloqueo(cfg.destino):
                problemas = descarga.verificar(cfg.destino)
            for archivo, problema in problemas:
                log.error("%s: %s", archivo, problema)
            log.info("Verificación terminada: %d problema(s)", len(problemas))
            return 1 if problemas else 0

        with descarga.bloqueo(cfg.destino):
            catalogo = _consultar_catalogo(cfg, args.esperar_bloqueos)
            log.info("Catálogo: %d CSV publicados; copia en %s",
                     len(catalogo.recursos), catalogo.ruta_copia)
            elegidos = _seleccionar(args, catalogo.recursos)
            if not elegidos:
                log.warning("La selección no corresponde a ningún archivo del catálogo")
                return 1
            pendientes = [r for r, m in descarga.plan(elegidos, cfg.destino) if m]
            faltan = sum(r.tamano or 0 for r in pendientes)
            log.info("Seleccionados %d; por descargar %d (%.1f GB)",
                     len(elegidos), len(pendientes), faltan / 1e9)
            config.preparar_destino(cfg, faltan)
            pausa = args.pausa if args.pausa is not None else cfg.pausa_entre_archivos_s
            log.info("Pausa entre archivos: %.0f s", pausa)
            cuenta = descarga.ejecutar(elegidos, catalogo, cfg.destino, args.reintentos,
                                       pausa_s=pausa, max_archivos=args.max_archivos,
                                       esperar_bloqueos=args.esperar_bloqueos)
        motivo = (" (detenido: el portal limitó el acceso)" if cuenta["bloqueado"]
                  else " (detenido por fallas)" if cuenta["abortado"] else "")
        log.info("Terminado%s: %d descargados, %d ya al día, %d con error",
                 motivo, cuenta["ok"], cuenta["al_dia"], cuenta["error"])
        if cuenta["esperas_bloqueo"]:
            log.info("El portal bloqueó %d vez/veces durante la ejecución",
                     cuenta["esperas_bloqueo"])
        if cuenta["pendientes_despues"]:
            log.info("Quedan %d archivo(s) para la siguiente tanda",
                     cuenta["pendientes_despues"])
        log.info("Manifiesto: %s", cfg.destino / descarga.manifiesto.NOMBRE)
        if cuenta["bloqueado"]:
            return 3
        return 1 if cuenta["error"] else 0
    except cliente.ErrorCliente as e:
        if not log.handlers:
            _configurar_bitacora(None)
        if _es_bloqueo(e):
            log.error("El portal limitó el acceso al consultar el catálogo (%s). Espera un "
                      "rato y vuelve a intentar.", e)
            return 3
        log.error("ERROR al consultar el portal: %s", e)
        return 2
    except (config.ErrorConfig, seleccion.ErrorSeleccion, descarga.ErrorDescarga) as e:
        if not log.handlers:
            _configurar_bitacora(None)
        log.error("ERROR: %s", e)
        return 2
    except KeyboardInterrupt:
        log.error("Interrumpido. Lo ya descargado quedó registrado; vuelve a correr "
                  "el mismo comando para continuar.")
        return 130


def _es_bloqueo(e: cliente.ErrorCliente) -> bool:
    return e.http_status in descarga.HTTP_BLOQUEO or "error: 403" in str(e) \
        or "error: 429" in str(e)


def _consultar_catalogo(cfg: config.Config, esperar_bloqueos: bool,
                        dormir=time.sleep) -> ckan.Catalogo:
    """Consulta el catálogo; con esperar_bloqueos, espera si el portal bloquea."""
    n = 0
    while True:
        try:
            return ckan.consultar(cfg.api, cfg.destino / CARPETA_CATALOGOS)
        except cliente.ErrorCliente as e:
            if not (esperar_bloqueos and _es_bloqueo(e)):
                raise
            espera = descarga.espera_tras_bloqueo(n)
            n += 1
            log.warning("El portal bloqueó la consulta del catálogo; espera de %.0f min",
                        espera / 60)
            dormir(espera)


def _listar(args, cfg: config.Config, carpeta_ok: bool) -> int:
    if args.verificar:
        raise seleccion.ErrorSeleccion("--listar no se combina con --verificar")
    catalogo = ckan.consultar(cfg.api)  # sin guardar copia: solo es una consulta
    elegidos = _seleccionar(args, catalogo.recursos)
    estados = (descarga.plan(elegidos, cfg.destino) if carpeta_ok
               else [(r, "nuevo") for r in elegidos])
    if not carpeta_ok:
        log.info("(el destino %s aún no existe o el disco no está montado: "
                 "se muestra todo como pendiente)", cfg.destino)
    for r, motivo in estados:
        print(f"{r.nombre:24} {(r.tamano or 0) / 1e6:8.1f} MB  "
              f"{'al día' if motivo is None else 'pendiente: ' + motivo}")
    pend = [r for r, m in estados if m]
    print(f"\n{len(elegidos)} seleccionados, {len(pend)} pendientes "
          f"({sum(r.tamano or 0 for r in pend) / 1e9:.1f} GB)")
    return 0
