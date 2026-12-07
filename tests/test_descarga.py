import hashlib
import http.server
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from descarga_imss import ckan, config, descarga, manifiesto

CONTENIDO = bytes(range(256)) * 4096  # 1 MiB


class Servidor(http.server.BaseHTTPRequestHandler):
    """Sirve CONTENIDO con soporte de Range; puede cortar la conexión a la mitad."""
    cortes_restantes = 0
    bloqueos_restantes = 0
    contenido = CONTENIDO

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path in ("/404", "/403"):
            self.send_error(int(self.path[1:]))
            return
        if self.path == "/a-veces-403" and Servidor.bloqueos_restantes > 0:
            Servidor.bloqueos_restantes -= 1
            self.send_error(403)
            return
        datos, desde = self.contenido, 0
        rango = self.headers.get("Range")
        if rango:
            desde = int(rango.split("=")[1].rstrip("-"))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {desde}-{len(datos) - 1}/{len(datos)}")
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(len(datos) - desde))
        self.send_header("ETag", '"abc"')
        self.end_headers()
        if Servidor.cortes_restantes > 0:
            Servidor.cortes_restantes -= 1
            self.wfile.write(datos[desde:desde + 300_000])
            self.wfile.flush()
            self.connection.shutdown(2)  # simula corte de red
            return
        self.wfile.write(datos[desde:])


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Servidor)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_port}/asg-2026-10-31.csv"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        Servidor.cortes_restantes = 0
        Servidor.bloqueos_restantes = 0
        Servidor.contenido = CONTENIDO

    def tearDown(self):
        self.tmp.cleanup()


class TestArchivo(Base):
    def test_descarga_completa(self):
        res = descarga.descargar_archivo(self.url, self.dir / "a.csv", len(CONTENIDO))
        self.assertEqual(res.sha256, hashlib.sha256(CONTENIDO).hexdigest())
        self.assertEqual(res.etag, "abc")
        self.assertEqual((self.dir / "a.csv").read_bytes(), CONTENIDO)
        self.assertFalse((self.dir / "a.csv.part").exists())

    def test_reanuda_tras_cortes(self):
        Servidor.cortes_restantes = 2
        res = descarga.descargar_archivo(self.url, self.dir / "a.csv", len(CONTENIDO),
                                         espera_base=0)
        self.assertEqual(res.http_status, 206)  # el último intento fue una reanudación
        self.assertEqual((self.dir / "a.csv").read_bytes(), CONTENIDO)

    def test_falla_no_borra_version_previa(self):
        (self.dir / "a.csv").write_bytes(b"version previa")
        Servidor.cortes_restantes = 10
        with self.assertRaises(descarga.ErrorDescarga):
            descarga.descargar_archivo(self.url, self.dir / "a.csv", len(CONTENIDO),
                                       reintentos=2, espera_base=0)
        self.assertEqual((self.dir / "a.csv").read_bytes(), b"version previa")

    def test_404_no_reintenta(self):
        url = self.url.rsplit("/", 1)[0] + "/404"
        with mock.patch("time.sleep") as dormir, self.assertRaises(descarga.ErrorPermanente):
            descarga.descargar_archivo(url, self.dir / "a.csv")
        dormir.assert_not_called()


class TestLote(Base):
    def _recurso(self, lm="2026-11-22T08:01:17", size=len(CONTENIDO)):
        return ckan.Recurso("asg-2026", "id-1", "asg-2026-10-31.csv", self.url, size, lm,
                            (2026, 10, 31))

    def _catalogo(self, recursos):
        return ckan.Catalogo(recursos, "https://api/package_search?x", "2026-12-07T00:00:00+00:00",
                             self.dir / "_catalogos" / "c.json")

    def test_nuevo_al_dia_republicado_y_faltante(self):
        r = self._recurso()
        c = descarga.ejecutar([r], self._catalogo([r]), self.dir)
        self.assertEqual(c["ok"], 1)
        filas = manifiesto.leer(self.dir / manifiesto.NOMBRE)
        self.assertEqual(filas[0]["motivo"], "nuevo")
        self.assertEqual(filas[0]["url_descarga"], self.url)
        self.assertEqual(filas[0]["catalogo_local"], "_catalogos/c.json")
        self.assertEqual(filas[0]["sha256"], hashlib.sha256(CONTENIDO).hexdigest())

        # sin cambios: no se vuelve a descargar
        c = descarga.ejecutar([r], self._catalogo([r]), self.dir)
        self.assertEqual((c["ok"], c["al_dia"]), (0, 1))

        # el IMSS lo republica: se sobrescribe y el historial queda en el manifiesto
        Servidor.contenido = CONTENIDO[::-1]
        r2 = self._recurso(lm="2026-12-01T00:00:00")
        descarga.ejecutar([r2], self._catalogo([r2]), self.dir)
        self.assertEqual((self.dir / r.nombre).read_bytes(), CONTENIDO[::-1])
        filas = manifiesto.leer(self.dir / manifiesto.NOMBRE)
        self.assertEqual([f["motivo"] for f in filas], ["nuevo", "republicado"])
        self.assertNotEqual(filas[0]["sha256"], filas[1]["sha256"])

        # alguien borra el archivo local
        (self.dir / r.nombre).unlink()
        self.assertEqual(descarga.plan([r2], self.dir)[0][1], "faltante_local")

    def test_tamano_distinto_se_registra(self):
        r = self._recurso(size=123)
        c = descarga.ejecutar([r], self._catalogo([r]), self.dir)
        self.assertEqual(c["error"], 1)
        fila = manifiesto.leer(self.dir / manifiesto.NOMBRE)[0]
        self.assertEqual(fila["estado"], "tamano_distinto")
        # al no quedar "ok", la siguiente ejecución lo reintenta
        self.assertEqual(descarga.plan([r], self.dir)[0][1], "nuevo")

    def test_se_detiene_tras_fallas_seguidas(self):
        base = self.url.rsplit("/", 1)[0]
        malos = [ckan.Recurso("asg-2026", f"id-{i}", f"asg-2026-0{i}-01.csv", f"{base}/404",
                              10, "x", (2026, i, 1)) for i in range(1, 6)]
        c = descarga.ejecutar(malos, self._catalogo(malos), self.dir, max_fallas_seguidas=3)
        self.assertEqual((c["error"], c["abortado"]), (3, 1))
        filas = manifiesto.leer(self.dir / manifiesto.NOMBRE)
        self.assertEqual(len(filas), 3)
        self.assertTrue(filas[0]["estado"].startswith("error: HTTP 404"))
        self.assertTrue(filas[0]["cliente_http"].startswith("curl "))

    def _varios(self, n, url=None):
        return [ckan.Recurso("asg-2026", f"id-{i}", f"asg-2026-{i:02d}-01.csv", url or self.url,
                             len(CONTENIDO), "x", (2026, i, 1)) for i in range(1, n + 1)]

    def test_bloqueo_403_detiene_todo_sin_reintentar(self):
        base = self.url.rsplit("/", 1)[0]
        rs = self._varios(4, f"{base}/403")
        with mock.patch("time.sleep") as dormir:
            c = descarga.ejecutar(rs, self._catalogo(rs), self.dir, pausa_s=0)
        dormir.assert_not_called()  # ni reintentos ni pausas
        self.assertEqual((c["bloqueado"], c["error"], c["ok"]), (1, 1, 0))
        filas = manifiesto.leer(self.dir / manifiesto.NOMBRE)
        self.assertEqual(len(filas), 1)  # no intentó los demás
        self.assertIn("403", filas[0]["estado"])
        # en la siguiente ejecución se vuelve a intentar
        self.assertEqual(descarga.plan(rs, self.dir)[0][1], "nuevo")

    def test_esperar_bloqueos_espera_y_sigue(self):
        base = self.url.rsplit("/", 1)[0]
        rs = self._varios(2, f"{base}/a-veces-403")
        Servidor.bloqueos_restantes = 3
        esperas = []
        c = descarga.ejecutar(rs, self._catalogo(rs), self.dir, pausa_s=600,
                              esperar_bloqueos=True, dormir=esperas.append)
        self.assertEqual((c["ok"], c["error"], c["bloqueado"], c["esperas_bloqueo"]),
                         (2, 0, 0, 3))
        # 30 min, 1 h, 2 h; luego la pausa normal entre archivos
        self.assertEqual(esperas, [1800, 3600, 7200, 600])
        filas = manifiesto.leer(self.dir / manifiesto.NOMBRE)
        self.assertEqual([f["estado"] for f in filas], ["ok", "ok"])  # sin filas de bloqueo

    def test_espera_tras_bloqueo_tiene_tope(self):
        self.assertEqual([descarga.espera_tras_bloqueo(n) / 60 for n in range(6)],
                         [30, 60, 120, 240, 240, 240])

    def test_pausa_entre_archivos(self):
        rs = self._varios(3)
        esperas = []
        c = descarga.ejecutar(rs, self._catalogo(rs), self.dir, pausa_s=120,
                              dormir=esperas.append)
        self.assertEqual(c["ok"], 3)
        self.assertEqual(esperas, [120, 120])  # entre archivos, no antes del primero

    def test_max_archivos_por_tanda(self):
        rs = self._varios(5)
        c = descarga.ejecutar(rs, self._catalogo(rs), self.dir, max_archivos=2)
        self.assertEqual((c["ok"], c["pendientes_despues"]), (2, 3))
        c = descarga.ejecutar(rs, self._catalogo(rs), self.dir, max_archivos=2)
        self.assertEqual((c["ok"], c["al_dia"], c["pendientes_despues"]), (2, 2, 1))

    def test_verificar_detecta_alteracion(self):
        r = self._recurso()
        descarga.ejecutar([r], self._catalogo([r]), self.dir)
        self.assertEqual(descarga.verificar(self.dir), [])
        (self.dir / r.nombre).write_bytes(b"x" * len(CONTENIDO))
        self.assertEqual(descarga.verificar(self.dir)[0][0], r.nombre)

    def test_bloqueo_impide_dos_ejecuciones(self):
        with descarga.bloqueo(self.dir):
            with self.assertRaises(descarga.ErrorDescarga):
                with descarga.bloqueo(self.dir):
                    pass
        self.assertFalse((self.dir / descarga.NOMBRE_BLOQUEO).exists())


class TestCatalogoConEspera(unittest.TestCase):
    def test_consulta_espera_si_bloquea(self):
        from descarga_imss import cli, cliente
        error = cliente.ErrorCliente(
            "curl salió con código 22: curl: (22) The requested URL returned error: 403",
            codigo_curl=22)
        cat = object()
        with tempfile.TemporaryDirectory() as d:
            cfg = config.Config(Path(d), None, "https://api", "prueba")
            esperas = []
            with mock.patch.object(ckan, "consultar", side_effect=[error, error, cat]):
                self.assertIs(cli._consultar_catalogo(cfg, True, esperas.append), cat)
            self.assertEqual(esperas, [1800, 3600])
            with mock.patch.object(ckan, "consultar", side_effect=[error]):
                with self.assertRaises(cliente.ErrorCliente):
                    cli._consultar_catalogo(cfg, False, esperas.append)


class TestConfig(unittest.TestCase):
    def test_disco_no_montado_no_crea_carpetas(self):
        with tempfile.TemporaryDirectory() as d:
            no_montado = Path(d) / "disco"
            destino = no_montado / "asg"
            cfg = config.Config(destino, no_montado, config.API_DEFAULT, "prueba")
            with self.assertRaises(config.ErrorConfig):
                config.preparar_destino(cfg)
            self.assertFalse(no_montado.exists())

    def test_prioridad_destino(self):
        with tempfile.TemporaryDirectory() as d:
            toml = Path(d) / "config.toml"
            toml.write_text('destino = "/de/archivo"\npunto_montaje = ""\n', encoding="utf-8")
            self.assertEqual(str(config.cargar(str(toml)).destino), "/de/archivo")
            self.assertEqual(str(config.cargar(str(toml), "/de/cli").destino), "/de/cli")
            self.assertIsNone(config.cargar(str(toml)).punto_montaje)
            self.assertEqual(config.cargar(str(toml)).pausa_entre_archivos_s,
                             config.PAUSA_DEFAULT)
            toml.write_text('destino = "/x"\npausa_entre_archivos_s = 60\n', encoding="utf-8")
            self.assertEqual(config.cargar(str(toml)).pausa_entre_archivos_s, 60.0)


if __name__ == "__main__":
    unittest.main()
