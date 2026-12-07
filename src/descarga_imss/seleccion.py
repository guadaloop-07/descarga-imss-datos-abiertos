"""Filtros para elegir qué recursos descargar: todo, años, periodos o el último."""
from __future__ import annotations

import re

from .ckan import Recurso


class ErrorSeleccion(ValueError):
    pass


def parse_anios(texto: str) -> set[int]:
    """'2020-2022,2024' -> {2020, 2021, 2022, 2024}"""
    anios: set[int] = set()
    for parte in texto.replace(" ", "").split(","):
        m = re.fullmatch(r"(\d{4})(?:-(\d{4}))?", parte)
        if not m:
            raise ErrorSeleccion(f"Año inválido: '{parte}' (usa AAAA o AAAA-AAAA)")
        a, b = int(m[1]), int(m[2] or m[1])
        if a > b:
            raise ErrorSeleccion(f"Rango de años invertido: '{parte}'")
        anios.update(range(a, b + 1))
    return anios


def _parse_mes(texto: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{4})-(\d{2})", texto)
    if not m or not 1 <= int(m[2]) <= 12:
        raise ErrorSeleccion(f"Periodo inválido: '{texto}' (usa AAAA-MM)")
    return int(m[1]), int(m[2])


def parse_periodos(texto: str) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """'2024-01:2024-06,2025-12' -> [((2024,1),(2024,6)), ((2025,12),(2025,12))]"""
    rangos = []
    for parte in texto.replace(" ", "").split(","):
        ini, _, fin = parte.partition(":")
        a, b = _parse_mes(ini), _parse_mes(fin or ini)
        if a > b:
            raise ErrorSeleccion(f"Rango de periodos invertido: '{parte}'")
        rangos.append((a, b))
    return rangos


def por_anios(recursos: list[Recurso], anios: set[int]) -> list[Recurso]:
    return [r for r in recursos if r.anio in anios]


def por_periodos(recursos: list[Recurso], rangos) -> list[Recurso]:
    return [r for r in recursos
            if r.periodo and any(a <= r.periodo <= b for a, b in rangos)]


def ultimo(recursos: list[Recurso], n: int = 1) -> list[Recurso]:
    """Los n cortes más recientes según la fecha del nombre del archivo."""
    con_corte = [r for r in recursos if r.corte]
    con_corte.sort(key=lambda r: r.corte)
    return con_corte[-n:] if n > 0 else []
