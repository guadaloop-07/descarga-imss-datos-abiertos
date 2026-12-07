import json
import tempfile
import unittest
from pathlib import Path

from descarga_imss import ckan, seleccion


def recurso(nombre, rid=None, size=10, lm="2026-11-22T08:01:17"):
    return {"id": rid or nombre, "name": nombre, "format": "CSV", "url": f"https://x/{nombre}",
            "size": size, "last_modified": lm, "state": "active"}


PAQUETES = [
    {"name": "asg-2010", "resources": [recurso("asg-2010-02-29.csv"), recurso("asg-2010-01-31.csv")]},
    {"name": "asg-2025", "resources": [recurso("asg-2025-12-31.csv"),
                                       {**recurso("leeme.pdf"), "format": "PDF"}]},
    {"name": "asg-2026", "resources": [recurso("asg-2026-10-31.csv"), recurso("asg-2026-09-30.csv")]},
]


class TestCatalogo(unittest.TestCase):
    def test_extrae_solo_csv_ordenados_por_corte(self):
        rs = ckan.extraer_recursos(PAQUETES)
        self.assertEqual([r.nombre for r in rs], [
            "asg-2010-01-31.csv", "asg-2010-02-29.csv", "asg-2025-12-31.csv",
            "asg-2026-09-30.csv", "asg-2026-10-31.csv"])

    def test_corte_acepta_fechas_inexistentes(self):
        self.assertEqual(ckan.corte_desde_nombre("asg-2010-02-29.csv"), (2010, 2, 29))
        self.assertIsNone(ckan.corte_desde_nombre("otro.csv"))

    def test_pagina_y_guarda_copia(self):
        llamadas = []

        def falso(url):
            llamadas.append(url)
            inicio = int(url.split("start=")[1].split("&")[0])
            return {"success": True,
                    "result": {"count": 3, "results": PAQUETES[inicio:inicio + 2]}}

        with tempfile.TemporaryDirectory() as d:
            cat = ckan.consultar("https://api", Path(d), filas=2, get_json=falso)
            self.assertEqual(len(llamadas), 2)
            self.assertEqual(len(cat.recursos), 5)
            copia = json.loads(cat.ruta_copia.read_text(encoding="utf-8"))
            self.assertEqual(len(copia["paquetes"]), 3)
            self.assertEqual(copia["urls_consulta"], llamadas)
            self.assertIn("tags%3AASG", cat.url_consulta)


class TestSeleccion(unittest.TestCase):
    def setUp(self):
        self.rs = ckan.extraer_recursos(PAQUETES)

    def test_anios(self):
        self.assertEqual(seleccion.parse_anios("2020-2022, 2024"), {2020, 2021, 2022, 2024})
        self.assertEqual(len(seleccion.por_anios(self.rs, {2026})), 2)
        for malo in ("20", "2022-2020", "abc"):
            with self.assertRaises(seleccion.ErrorSeleccion):
                seleccion.parse_anios(malo)

    def test_periodos(self):
        rangos = seleccion.parse_periodos("2025-12:2026-09,2010-02")
        nombres = [r.nombre for r in seleccion.por_periodos(self.rs, rangos)]
        self.assertEqual(nombres, ["asg-2010-02-29.csv", "asg-2025-12-31.csv", "asg-2026-09-30.csv"])
        for malo in ("2024-13", "2024-06:2024-01", "2024"):
            with self.assertRaises(seleccion.ErrorSeleccion):
                seleccion.parse_periodos(malo)

    def test_ultimo(self):
        self.assertEqual([r.nombre for r in seleccion.ultimo(self.rs)], ["asg-2026-10-31.csv"])
        self.assertEqual([r.nombre for r in seleccion.ultimo(self.rs, 2)],
                         ["asg-2026-09-30.csv", "asg-2026-10-31.csv"])


if __name__ == "__main__":
    unittest.main()
