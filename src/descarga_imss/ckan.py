"""Consulta del catálogo CKAN del portal de datos abiertos del IMSS."""
from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import cliente

# Filtro equivalente a https://datos.imss.gob.mx/organization/imss?tags=ASG&res_format=CSV
FILTRO_ASG = "organization:imss tags:ASG res_format:CSV"
PAGINA_FUENTE = "https://datos.imss.gob.mx/organization/imss?tags=ASG&res_format=CSV"
_PATRON_CORTE = re.compile(r"^asg-(\d{4})-(\d{2})-(\d{2})\.csv$", re.IGNORECASE)


@dataclass(frozen=True)
class Recurso:
    """Un CSV publicado en el portal."""
    dataset: str           # p. ej. asg-2024
    recurso_id: str        # UUID del recurso en CKAN
    nombre: str            # p. ej. asg-2024-01-31.csv
    url: str
    tamano: int | None     # bytes según el catálogo
    last_modified: str     # fecha de modificación según el catálogo
    corte: tuple[int, int, int] | None  # (año, mes, día) tomado del nombre

    @property
    def anio(self) -> int | None:
        return self.corte[0] if self.corte else None

    @property
    def periodo(self) -> tuple[int, int] | None:
        return self.corte[:2] if self.corte else None


@dataclass(frozen=True)
class Catalogo:
    recursos: list[Recurso]
    url_consulta: str          # primera URL de la consulta (la que reproduce el listado)
    fecha_consulta_utc: str
    ruta_copia: Path | None    # copia de la respuesta cruda de la API


def corte_desde_nombre(nombre: str) -> tuple[int, int, int] | None:
    """Fecha de corte (año, mes, día) del nombre del archivo.

    Se usa una tupla y no un date porque el portal publica nombres con fechas
    inexistentes (p. ej. asg-2010-02-29.csv)."""
    m = _PATRON_CORTE.match(nombre)
    return tuple(int(x) for x in m.groups()) if m else None  # type: ignore[return-value]


def url_busqueda(api: str, inicio: int, filas: int, filtro: str = FILTRO_ASG) -> str:
    q = urllib.parse.urlencode({"fq": filtro, "rows": filas, "start": inicio, "sort": "name asc"})
    return f"{api}/package_search?{q}"


def extraer_recursos(paquetes: list[dict]) -> list[Recurso]:
    recursos = []
    for p in paquetes:
        for r in p.get("resources", []):
            if (r.get("format") or "").upper() != "CSV" or r.get("state", "active") != "active":
                continue
            recursos.append(Recurso(
                dataset=p["name"],
                recurso_id=r["id"],
                nombre=r["name"],
                url=r["url"],
                tamano=r.get("size"),
                last_modified=r.get("last_modified") or r.get("metadata_modified") or "",
                corte=corte_desde_nombre(r["name"]),
            ))
    recursos.sort(key=lambda x: (x.corte or (0, 0, 0), x.nombre))
    return recursos


def consultar(api: str, carpeta_copias: Path | None = None, filas: int = 100,
              get_json=cliente.obtener_json) -> Catalogo:
    """Pagina package_search y, si se indica carpeta, guarda la respuesta cruda."""
    paquetes: list[dict] = []
    urls: list[str] = []
    inicio = 0
    while True:
        url = url_busqueda(api, inicio, filas)
        urls.append(url)
        res = get_json(url)
        if not res.get("success"):
            raise RuntimeError(f"La API respondió sin éxito: {url}")
        paquetes.extend(res["result"]["results"])
        inicio += filas
        if inicio >= res["result"]["count"]:
            break

    ahora = datetime.now(timezone.utc)
    ruta = None
    if carpeta_copias is not None:
        carpeta_copias.mkdir(parents=True, exist_ok=True)
        ruta = carpeta_copias / f"catalogo_{ahora:%Y%m%dT%H%M%SZ}.json"
        ruta.write_text(json.dumps({
            "fecha_consulta_utc": ahora.isoformat(timespec="seconds"),
            "pagina_fuente": PAGINA_FUENTE,
            "urls_consulta": urls,
            "paquetes": paquetes,
        }, ensure_ascii=False, indent=1), encoding="utf-8")
    return Catalogo(extraer_recursos(paquetes), urls[0],
                    ahora.isoformat(timespec="seconds"), ruta)
