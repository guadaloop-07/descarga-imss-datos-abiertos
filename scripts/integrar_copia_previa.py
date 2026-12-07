#!/usr/bin/env python3
"""Documenta e integra la copia previa de ASG («DATOS IMSS») con trazabilidad.

Contexto: «DATOS IMSS» es un respaldo (octubre de 2025) de la PC donde la
administración anterior descargaba los CSV de ASG cada mes. No hay registro de
cuándo ni de qué URL se bajó cada archivo; la mejor evidencia disponible es la
fecha de modificación del archivo, que el respaldo conservó.

Pasos (cada uno es un subcomando):

  inventario   Solo lectura. Registra de cada CSV: tamaño, fecha de modificación,
               fecha de creación en el disco y SHA-256, antes de tocar nada.

  integrar     Usa el inventario, el catálogo del IMSS y el manifiesto de la
               descarga nueva para:
               - mover a _versiones_anteriores/ las versiones que el IMSS cambió,
               - copiar las versiones nuevas (descargadas con trazabilidad),
               - copiar los archivos que faltaban,
               - escribir manifiesto_datos_imss.csv y LEEME.txt.
               Con --simular solo muestra lo que haría.

Ejemplo:
  .venv/bin/python -I scripts/integrar_copia_previa.py inventario \\
      --copia "/media/guadalupe-castillo/IIEG/DATOS IMSS"
  .venv/bin/python -I scripts/integrar_copia_previa.py integrar \\
      --copia "/media/guadalupe-castillo/IIEG/DATOS IMSS" \\
      --nueva /media/guadalupe-castillo/IIEG/imss_datos_abiertos/asg      # simula
  (… mismo comando con --ejecutar para aplicar)
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from descarga_imss import manifiesto as man_nuevo
from descarga_imss.descarga import sha256_archivo

NOMBRE_INVENTARIO = "_inventario_copia_previa.csv"
NOMBRE_MANIFIESTO = "manifiesto_datos_imss.csv"
CARPETA_VERSIONES = "_versiones_anteriores"
NOMBRE_LEEME = "LEEME.txt"

CAMPOS_INVENTARIO = ["archivo", "tamano_bytes", "fecha_modificacion",
                     "fecha_creacion_en_disco", "sha256", "fecha_inventario"]


def _ahora() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _fecha(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).astimezone().isoformat(timespec="seconds")


def _creacion(ruta: Path) -> str:
    """Fecha de creación (birth time) vía stat; '' si el sistema no la ofrece."""
    r = subprocess.run(["stat", "-c", "%W", "--", str(ruta)], capture_output=True, text=True)
    epoch = r.stdout.strip()
    return _fecha(int(epoch)) if r.returncode == 0 and epoch.isdigit() and epoch != "0" else ""


def _escribir_csv(ruta: Path, campos: list[str], filas: list[dict]) -> None:
    tmp = ruta.with_name(ruta.name + ".part")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=campos)
        w.writeheader()
        w.writerows(filas)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, ruta)


def _leer_csv(ruta: Path) -> list[dict]:
    with ruta.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# --------------------------------------------------------------------------- inventario

def inventario(copia: Path) -> Path:
    destino = copia / NOMBRE_INVENTARIO
    if destino.exists():
        sys.exit(f"Ya existe {destino}; no se sobrescribe (es la evidencia del estado "
                 "original). Bórralo a mano si de verdad quieres rehacerlo.")
    csvs = sorted(p for p in copia.iterdir() if p.is_file() and p.suffix.lower() == ".csv")
    filas = []
    for i, p in enumerate(csvs, 1):
        st = p.stat()
        print(f"[{i}/{len(csvs)}] {p.name}", flush=True)
        filas.append({
            "archivo": p.name,
            "tamano_bytes": st.st_size,
            "fecha_modificacion": _fecha(st.st_mtime),
            "fecha_creacion_en_disco": _creacion(p),
            "sha256": sha256_archivo(p),
            "fecha_inventario": _ahora(),
        })
    _escribir_csv(destino, CAMPOS_INVENTARIO, filas)
    print(f"Inventario de {len(filas)} archivos en {destino}")
    return destino


# --------------------------------------------------------------------------- integrar

CAMPOS_MANIFIESTO = [
    "archivo",
    "presente",                   # si/no: si el archivo está hoy en la carpeta
    "dictamen",                   # ver DICTAMENES
    "origen",                     # respaldo_administracion_anterior | descarga_trazable
    "fecha_descarga",
    "tipo_fecha_descarga",        # inferida_de_fecha_modificacion | registrada_al_descargar
    "fecha_llegada_a_disco",      # creación del archivo en este disco
    "tamano_bytes",
    "sha256",
    "url_descarga",               # solo se conoce para descarga_trazable
    "tamano_publicado",           # según el catálogo de referencia
    "last_modified_publicado",
    "url_publicacion_actual",     # dónde se publica hoy (no necesariamente de dónde se bajó)
    "version_anterior",           # ruta relativa de la versión reemplazada
    "version_anterior_fecha_modificacion",
    "version_anterior_sha256",
    "catalogo_referencia",
    "fecha_manifiesto",
]

DICTAMENES = {
    "identico_a_descarga_trazable": "mismo SHA-256 que una descarga nueva con trazabilidad",
    "coincide_con_publicacion": "mismo tamaño que lo publicado en el catálogo de referencia",
    "reemplazado": "el IMSS lo cambió; la versión anterior está en _versiones_anteriores/",
    "agregado": "no estaba en el respaldo; se agregó desde la descarga nueva",
    "requiere_actualizacion_pendiente": "el IMSS lo cambió; falta bajar la versión nueva",
    "falta_pendiente": "no estaba en el respaldo y aún no se descarga",
    "no_publicado_actualmente": "está en el respaldo pero ya no en el catálogo",
}


def _catalogo_mas_reciente(nueva: Path) -> Path:
    cats = sorted((nueva / "_catalogos").glob("catalogo_*.json"))
    if not cats:
        sys.exit(f"No hay catálogos en {nueva / '_catalogos'}")
    return cats[-1]


def _publicados(ruta_catalogo: Path) -> dict[str, dict]:
    cat = json.loads(ruta_catalogo.read_text(encoding="utf-8"))
    return {r["name"]: r for p in cat["paquetes"] for r in p["resources"]
            if (r.get("format") or "").upper() == "CSV"}


def planear(copia: Path, nueva: Path, ruta_catalogo: Path) -> list[dict]:
    """Decide, archivo por archivo, el dictamen y la acción. No modifica nada."""
    ruta_inv = copia / NOMBRE_INVENTARIO
    if not ruta_inv.exists():
        sys.exit(f"Falta {ruta_inv}: corre primero el paso «inventario»")
    inv = {f["archivo"]: f for f in _leer_csv(ruta_inv)}
    pub = _publicados(ruta_catalogo)
    descargados = man_nuevo.ultimas_ok(man_nuevo.leer(nueva / man_nuevo.NOMBRE))
    nuevos = {f["archivo"]: f for f in descargados.values()
              if (nueva / f["archivo"]).exists()}
    ref = f"{ruta_catalogo.name}"

    plan = []
    for nombre in sorted(set(inv) | set(pub)):
        viejo, r, n = inv.get(nombre), pub.get(nombre), nuevos.get(nombre)
        actual = copia / nombre
        item = {"archivo": nombre, "accion": "ninguna", "viejo": viejo, "pub": r, "nuevo": n,
                "catalogo_referencia": ref}
        # ¿Ya se integró en una ejecución anterior? (el archivo actual es la versión nueva)
        ya_integrado = (n is not None and actual.exists()
                        and actual.stat().st_size == int(n["tamano_descargado_bytes"])
                        and (viejo is None or viejo["sha256"] != n["sha256"])
                        and sha256_archivo(actual) == n["sha256"])
        if viejo and not r:
            item["dictamen"] = "no_publicado_actualmente"
        elif viejo and n:  # hay descarga trazable: manda el SHA-256, no el tamaño
            if viejo["sha256"] == n["sha256"]:
                item["dictamen"] = "identico_a_descarga_trazable"
            elif ya_integrado:
                item["dictamen"] = "reemplazado"
            else:
                item["dictamen"], item["accion"] = "reemplazado", "reemplazar"
        elif viejo:  # sin descarga trazable todavía: solo se puede comparar el tamaño
            if int(viejo["tamano_bytes"]) == r.get("size"):
                item["dictamen"] = "coincide_con_publicacion"
            else:
                item["dictamen"] = "requiere_actualizacion_pendiente"
        else:  # publicado pero no estaba en el respaldo
            if ya_integrado:
                item["dictamen"] = "agregado"
            elif n:
                item["dictamen"], item["accion"] = "agregado", "agregar"
            else:
                item["dictamen"] = "falta_pendiente"
        plan.append(item)
    return plan


def _copiar_verificado(origen: Path, destino: Path, sha_esperado: str) -> None:
    """Copia conservando fechas, verifica SHA-256 y solo entonces deja el archivo final."""
    tmp = destino.with_name(destino.name + ".part")
    shutil.copy2(origen, tmp)
    if sha256_archivo(tmp) != sha_esperado:
        tmp.unlink()
        raise RuntimeError(f"El SHA-256 de la copia de {origen.name} no coincide")
    os.replace(tmp, destino)


def aplicar(plan: list[dict], copia: Path, nueva: Path) -> None:
    versiones = copia / CARPETA_VERSIONES
    for item in plan:
        nombre, acc = item["archivo"], item["accion"]
        if acc == "ninguna":
            continue
        n = item["nuevo"]
        if acc == "reemplazar":
            versiones.mkdir(exist_ok=True)
            anterior = versiones / nombre
            if anterior.exists():
                raise RuntimeError(f"Ya existe {anterior}; no se sobrescribe")
            # primero se copia y verifica la versión nueva (como .part), luego se mueve
            # la anterior (mover en el mismo disco conserva sus fechas)
            tmp = copia / (nombre + ".part")
            shutil.copy2(nueva / nombre, tmp)
            if sha256_archivo(tmp) != n["sha256"]:
                tmp.unlink()
                raise RuntimeError(f"El SHA-256 de la copia de {nombre} no coincide")
            os.rename(copia / nombre, anterior)
            os.replace(tmp, copia / nombre)
            print(f"  reemplazado: {nombre} (anterior en {CARPETA_VERSIONES}/)")
        elif acc == "agregar":
            _copiar_verificado(nueva / nombre, copia / nombre, n["sha256"])
            print(f"  agregado:    {nombre}")
        item["accion_realizada"] = True


def _fila_manifiesto(item: dict, copia: Path, ahora: str) -> dict:
    v, r, n, d = item["viejo"], item["pub"], item["nuevo"], item["dictamen"]
    fila = {
        "archivo": item["archivo"],
        "dictamen": d,
        "tamano_publicado": r.get("size", "") if r else "",
        "last_modified_publicado": r.get("last_modified", "") if r else "",
        "url_publicacion_actual": r.get("url", "") if r else "",
        "catalogo_referencia": item["catalogo_referencia"],
        "fecha_manifiesto": ahora,
    }
    actual = copia / item["archivo"]
    if d in ("reemplazado", "agregado"):
        fila.update(
            origen="descarga_trazable",
            fecha_descarga=n["fecha_descarga_local"],
            tipo_fecha_descarga="registrada_al_descargar",
            fecha_llegada_a_disco=_creacion(actual) if actual.exists() else "",
            tamano_bytes=n["tamano_descargado_bytes"],
            sha256=n["sha256"],
            url_descarga=n["url_descarga"],
        )
        if v:
            fila.update(
                version_anterior=f"{CARPETA_VERSIONES}/{item['archivo']}",
                version_anterior_fecha_modificacion=v["fecha_modificacion"],
                version_anterior_sha256=v["sha256"],
            )
    elif v:
        fila.update(
            origen="respaldo_administracion_anterior",
            fecha_descarga=v["fecha_modificacion"],
            tipo_fecha_descarga="inferida_de_fecha_modificacion",
            fecha_llegada_a_disco=v["fecha_creacion_en_disco"],
            tamano_bytes=v["tamano_bytes"],
            sha256=v["sha256"],
        )
    fila["presente"] = "si" if actual.exists() else "no"
    return fila


LEEME = """\
DATOS IMSS — CSV de asegurados (ASG) del portal de datos abiertos del IMSS
==========================================================================

Esta carpeta es un respaldo, hecho en octubre de 2025, de la PC donde la
administración anterior descargaba cada mes los CSV de ASG
(https://datos.imss.gob.mx/organization/imss?tags=ASG&res_format=CSV).
El {fecha} se documentó y se actualizó con el script
scripts/integrar_copia_previa.py del repositorio descarga-imss-datos-abiertos.

Archivos de control
-------------------
manifiesto_datos_imss.csv
    Una fila por archivo: origen, fecha de descarga, tamaño, SHA-256 y dictamen.
_inventario_copia_previa.csv
    Estado original de la carpeta ANTES de cualquier cambio (tamaño, fecha de
    modificación, fecha de llegada al disco y SHA-256 de cada CSV).
_versiones_anteriores/
    Versiones originales de los archivos que el IMSS cambió después de que se
    descargaron. Se conservan porque pueden ser las que se usaron en análisis
    anteriores.

Sobre las fechas de descarga
----------------------------
- origen = respaldo_administracion_anterior: no hay registro de la descarga.
  La fecha es la de MODIFICACIÓN del archivo, que el respaldo conservó; como el
  flujo de trabajo era descargar y no editar, se toma como fecha probable de
  descarga (tipo_fecha_descarga = inferida_de_fecha_modificacion). La URL exacta
  de origen se desconoce.
- origen = descarga_trazable: descargado con descarga-imss; la fecha, la URL y
  el SHA-256 se registraron en el momento de la descarga (también están en
  imss_datos_abiertos/asg/manifiesto_descargas.csv).

Dictámenes (comparación con el catálogo {catalogo})
-------------------------------------------------------------------------
{dictamenes}
Resumen
-------
{resumen}
"""


def escribir_documentacion(plan: list[dict], copia: Path) -> None:
    ahora = _ahora()
    filas = [_fila_manifiesto(i, copia, ahora) for i in plan]
    _escribir_csv(copia / NOMBRE_MANIFIESTO, CAMPOS_MANIFIESTO, filas)
    cuenta: dict[str, int] = {}
    for f in filas:
        cuenta[f["dictamen"]] = cuenta.get(f["dictamen"], 0) + 1
    texto = LEEME.format(
        fecha=ahora[:10],
        catalogo=plan[0]["catalogo_referencia"] if plan else "",
        dictamenes="".join(f"- {k}: {v}\n" for k, v in DICTAMENES.items()),
        resumen="".join(f"- {k}: {v}\n" for k, v in sorted(cuenta.items())),
    )
    (copia / NOMBRE_LEEME).write_text(texto, encoding="utf-8")
    print(f"Escritos {copia / NOMBRE_MANIFIESTO} y {copia / NOMBRE_LEEME}")


def integrar(copia: Path, nueva: Path, catalogo: Path | None, ejecutar: bool) -> list[dict]:
    ruta_cat = catalogo or _catalogo_mas_reciente(nueva)
    print(f"Catálogo de referencia: {ruta_cat}")
    plan = planear(copia, nueva, ruta_cat)
    cuenta: dict[str, int] = {}
    for i in plan:
        cuenta[i["dictamen"]] = cuenta.get(i["dictamen"], 0) + 1
    print("Dictámenes:", ", ".join(f"{k}={v}" for k, v in sorted(cuenta.items())))
    acciones = [i for i in plan if i["accion"] != "ninguna"]
    pendientes = [i for i in plan if i["dictamen"].endswith("_pendiente")]
    print(f"\nAcciones ({len(acciones)}):")
    for i in acciones:
        print(f"  {i['accion']:10} {i['archivo']}")
    if pendientes:
        print(f"\nPendientes de descarga ({len(pendientes)}): "
              + ", ".join(i["archivo"] for i in pendientes))
    if not ejecutar:
        print("\nSIMULACIÓN: no se modificó nada. Agrega --ejecutar para aplicar.")
        return plan
    print("\nAplicando…")
    aplicar(plan, copia, nueva)
    escribir_documentacion(plan, copia)
    return plan


# --------------------------------------------------------------------------- main

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="paso", required=True)
    a = sub.add_parser("inventario", help="registra tamaño, fechas y SHA-256 (solo lectura)")
    a.add_argument("--copia", required=True, type=Path, help="carpeta DATOS IMSS")
    b = sub.add_parser("integrar", help="reemplaza/agrega archivos y escribe el manifiesto")
    b.add_argument("--copia", required=True, type=Path, help="carpeta DATOS IMSS")
    b.add_argument("--nueva", required=True, type=Path,
                   help="carpeta de la descarga trazable (imss_datos_abiertos/asg)")
    b.add_argument("--catalogo", type=Path,
                   help="catálogo JSON de referencia (default: el más reciente de --nueva)")
    b.add_argument("--ejecutar", action="store_true",
                   help="aplicar los cambios (sin esta opción solo se simula)")
    args = ap.parse_args(argv)
    if args.paso == "inventario":
        inventario(args.copia)
    else:
        integrar(args.copia, args.nueva, args.catalogo, args.ejecutar)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
