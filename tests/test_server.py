import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402


class ServerDecimalTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        original = server.DATA_FILE
        server.DATA_FILE = os.path.join(directory.name, "dati.json")
        self.addCleanup(setattr, server, "DATA_FILE", original)
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def post(self, path, body):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.httpd.server_port}{path}",
            data=json.dumps(body).encode(),
            headers={"X-API-Key": server.API_KEY},
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.load(error)

    def test_trip_accepts_comma_and_dot(self):
        for text in ("6,7", "6.7", 6.7):
            status, reply = self.post("/api/tragitti", {"km": text, "consumo": text, "costiAgg": text})
            self.assertEqual(status, 201, reply)
            item = reply["item"]
            self.assertEqual((item["km"], item["consumo"], item["costiAgg"]), (6.7, 6.7, 6.7))

    def test_refuel_accepts_comma_and_dot(self):
        for amount, price in (("50,5", "1,789"), ("50.5", "1.789")):
            status, reply = self.post("/api/rifornimenti", {"importo": amount, "costo": price})
            self.assertEqual(status, 201, reply)
            self.assertEqual((reply["item"]["importo"], reply["item"]["costo"]), (50.5, 1.789))

    def test_invalid_values_are_not_saved(self):
        for value in ("1.234,56", "1.000", "1,000", "abc", "6,7,8", "", "nan", float("nan"), True, None):
            status, _ = self.post("/api/tragitti", {"km": value})
            self.assertEqual(status, 400, repr(value))
            status, _ = self.post("/api/rifornimenti", {"importo": value, "costo": "1,7"})
            self.assertEqual(status, 400, repr(value))
        self.assertFalse(os.path.exists(server.DATA_FILE))

    def test_rounding_never_changes_a_value_silently(self):
        for body in ({"km": "0,004"}, {"km": 0.004}, {"km": "6,755"}, {"km": "12", "consumo": "6,789"}):
            self.assertEqual(self.post("/api/tragitti", body)[0], 400, body)
        for body in ({"importo": "1234,567", "costo": "1,7"}, {"importo": 0.004, "costo": 1.7},
                     {"importo": "5", "costo": "0,0004"}, {"importo": 5, "costo": 0.0004}):
            self.assertEqual(self.post("/api/rifornimenti", body)[0], 400, body)
        self.assertFalse(os.path.exists(server.DATA_FILE))
        self.assertEqual(self.post("/api/tragitti", {"km": "6,75"})[1]["item"]["km"], 6.75)

    def test_static_files_are_revalidated(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.httpd.server_port}/app.js") as response:
            self.assertEqual(response.headers["Cache-Control"], "no-cache")

    def test_full_state_converts_strings(self):
        status, reply = self.post("/api/data", {
            "tragitti": [{"id": 1, "km": "6,7", "consumo": "6.7", "costiAgg": ""}],
            "rifornimenti": [{"id": 1, "importo": "50,5", "costo": "1,789"}],
            "restituzioni": [{"id": 1, "dettaglio": {"Ada": "6,7"}}],
        })
        self.assertEqual(status, 200, reply)
        data = server.load_data()
        self.assertEqual(data["tragitti"][0], {"id": 1, "km": 6.7, "consumo": 6.7, "costiAgg": ""})
        self.assertEqual(data["rifornimenti"][0], {"id": 1, "importo": 50.5, "costo": 1.789})
        self.assertEqual(data["restituzioni"][0]["dettaglio"], {"Ada": 6.7})

    def test_full_state_with_invalid_number_is_not_saved(self):
        status, _ = self.post("/api/data", {"rifornimenti": [{"importo": "1.234,56"}]})
        self.assertEqual(status, 400)
        self.assertFalse(os.path.exists(server.DATA_FILE))


if __name__ == "__main__":
    unittest.main()
