import contextlib
import hashlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from descarga_imss import manifiesto

_RUTA = Path(__file__).resolve().parents[1] / "scripts" / "integrar_copia_previa.py"
_spec = importlib.util.spec_from_file_location("integrar_copia_previa", _RUTA)
icp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(icp)


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class TestIntegrar(unittest.TestCase):
    """Casos (contenido viejo → publicado/descargado):
    a  idéntico a la descarga nueva
    b  mismo tamaño que lo publicado, sin descarga nueva
    c  tamaño distinto, con descarga nueva            → reemplazar
    d  tamaño distinto, sin descarga nueva            → pendiente
    e  no estaba en la copia, con descarga nueva      → agregar
    f  no estaba en la copia, sin descarga nueva      → pendiente
    g  está en la copia pero ya no se publica
    h  mismo tamaño que lo publicado pero distinto SHA-256 que la descarga → reemplazar
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        raiz = Path(self.tmp.name)
        self.copia, self.nueva = raiz / "DATOS IMSS", raiz / "nueva"
        self.copia.mkdir()
        (self.nueva / "_catalogos").mkdir(parents=True)

        viejos = {"a": b"AAAA", "b": b"BBBB", "c": b"CC", "d": b"DD", "g": b"GG", "h": b"HHHH"}
        publicados = {"a": b"AAAA", "b": b"BBBB", "c": b"CCCCCC", "d": b"DDDDDD",
                      "e": b"EEEE", "f": b"FFFF", "h": b"hhhh"}
        descargados = {"a", "c", "e", "h"}
        self.viejos, self.publicados = viejos, publicados

        for k, v in viejos.items():
            p = self.copia / f"asg-{k}.csv"
            p.write_bytes(v)
            os.utime(p, (1592318688, 1592318688))  # 2020-06-16: fecha "de descarga" vieja
        cat = {"paquetes": [{"name": "asg-x", "resources": [
            {"name": f"asg-{k}.csv", "format": "CSV", "size": len(v), "url": f"https://x/{k}",
             "last_modified": "2026-11-22T08:00:00"} for k, v in publicados.items()]}]}
        (self.nueva / "_catalogos" / "catalogo_20261207T000000Z.json").write_text(
            json.dumps(cat), encoding="utf-8")
        for k in sorted(descargados):
            v = publicados[k]
            (self.nueva / f"asg-{k}.csv").write_bytes(v)
            manifiesto.agregar(self.nueva / manifiesto.NOMBRE, {
                "fecha_descarga_local": "2026-12-07T16:00:00-06:00", "recurso_id": k,
                "archivo": f"asg-{k}.csv", "url_descarga": f"https://x/{k}",
                "tamano_descargado_bytes": len(v), "sha256": sha(v), "estado": "ok"})
        with contextlib.redirect_stdout(io.StringIO()):
            icp.inventario(self.copia)

    def tearDown(self):
        self.tmp.cleanup()

    def _integrar(self, ejecutar):
        with contextlib.redirect_stdout(io.StringIO()):
            return icp.integrar(self.copia, self.nueva, None, ejecutar)

    def test_inventario_registra_fechas_y_sha(self):
        inv = {f["archivo"]: f for f in icp._leer_csv(self.copia / icp.NOMBRE_INVENTARIO)}
        self.assertEqual(len(inv), 6)
        self.assertEqual(inv["asg-a.csv"]["sha256"], sha(b"AAAA"))
        self.assertTrue(inv["asg-a.csv"]["fecha_modificacion"].startswith("2020-06-16"))
        with self.assertRaises(SystemExit):  # nunca se sobrescribe el inventario
            icp.inventario(self.copia)

    def test_dictamenes(self):
        plan = {i["archivo"][4]: (i["dictamen"], i["accion"]) for i in self._integrar(False)}
        self.assertEqual(plan, {
            "a": ("identico_a_descarga_trazable", "ninguna"),
            "b": ("coincide_con_publicacion", "ninguna"),
            "c": ("reemplazado", "reemplazar"),
            "d": ("requiere_actualizacion_pendiente", "ninguna"),
            "e": ("agregado", "agregar"),
            "f": ("falta_pendiente", "ninguna"),
            "g": ("no_publicado_actualmente", "ninguna"),
            "h": ("reemplazado", "reemplazar"),
        })

    def test_simulacion_no_toca_nada(self):
        antes = sorted(p.name for p in self.copia.iterdir())
        self._integrar(False)
        self.assertEqual(sorted(p.name for p in self.copia.iterdir()), antes)

    def test_ejecutar_reemplaza_conserva_y_documenta(self):
        self._integrar(True)
        versiones = self.copia / icp.CARPETA_VERSIONES
        # versión anterior conservada con su fecha original; la nueva en su lugar
        self.assertEqual((versiones / "asg-c.csv").read_bytes(), b"CC")
        self.assertEqual((versiones / "asg-c.csv").stat().st_mtime, 1592318688)
        self.assertEqual((self.copia / "asg-c.csv").read_bytes(), b"CCCCCC")
        self.assertEqual((self.copia / "asg-h.csv").read_bytes(), b"hhhh")
        self.assertEqual((self.copia / "asg-e.csv").read_bytes(), b"EEEE")
        self.assertFalse(list(self.copia.glob("*.part")))

        man = {f["archivo"]: f for f in icp._leer_csv(self.copia / icp.NOMBRE_MANIFIESTO)}
        self.assertEqual(len(man), 8)
        c, b = man["asg-c.csv"], man["asg-b.csv"]
        self.assertEqual((c["origen"], c["tipo_fecha_descarga"]),
                         ("descarga_trazable", "registrada_al_descargar"))
        self.assertEqual(c["url_descarga"], "https://x/c")
        self.assertEqual(c["version_anterior"], f"{icp.CARPETA_VERSIONES}/asg-c.csv")
        self.assertEqual(c["version_anterior_sha256"], sha(b"CC"))
        self.assertEqual((b["origen"], b["tipo_fecha_descarga"], b["url_descarga"]),
                         ("respaldo_administracion_anterior",
                          "inferida_de_fecha_modificacion", ""))
        self.assertTrue(b["fecha_descarga"].startswith("2020-06-16"))
        self.assertEqual((man["asg-f.csv"]["presente"], man["asg-b.csv"]["presente"]),
                         ("no", "si"))
        self.assertIn("inferida_de_fecha_modificacion",
                      (self.copia / icp.NOMBRE_LEEME).read_text(encoding="utf-8"))

    def test_reejecutar_es_idempotente(self):
        self._integrar(True)
        plan = self._integrar(True)
        self.assertEqual([i for i in plan if i["accion"] != "ninguna"], [])
        dict2 = {i["archivo"][4]: i["dictamen"] for i in plan}
        self.assertEqual((dict2["c"], dict2["e"], dict2["h"]),
                         ("reemplazado", "agregado", "reemplazado"))


if __name__ == "__main__":
    unittest.main()
