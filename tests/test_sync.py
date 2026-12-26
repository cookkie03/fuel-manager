import copy
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from test_server import server
from merge import merge_states


def trip(id, km=10, **extra):
    return {"id": id, "data": "2026-01-02", "km": km, "consumo": 6.7,
            "partecipanti": ["Luca", "Ada"], "costiAgg": 0, **extra}


def state(*trips, **extra):
    return {"persone": ["Luca", "Ada"], "tragitti": list(trips),
            "rifornimenti": [], "restituzioni": [], **extra}


def kms(merged):
    return sorted(t["km"] for t in merged["tragitti"])


class MergeTest(unittest.TestCase):
    def merge(self, base, local, remote):
        inputs = copy.deepcopy((base, local, remote))
        merged, conflicts = merge_states(base, local, remote)
        self.assertEqual((base, local, remote), inputs, "inputs must not change")
        ids = [t["id"] for t in merged["tragitti"]]
        self.assertEqual(len(ids), len(set(ids)), "ids must be unique")
        return merged, conflicts

    def test_first_sync_keeps_both_sides_without_duplicates(self):
        old = [trip(1, 10), trip(2, 20)]
        merged, conflicts = self.merge(None, state(*old, trip(1790000000000, 30)), state(*old, trip(3, 40)))
        self.assertEqual((kms(merged), conflicts), ([10, 20, 30, 40], 0))

    def test_identical_trips_with_different_ids_are_two_trips(self):
        merged, _ = self.merge(None, state(trip(5), trip(6)), state(trip(5)))
        self.assertEqual(len(merged["tragitti"]), 2)
        merged, _ = self.merge(state(), state(trip(5)), state(trip(6)))
        self.assertEqual(len(merged["tragitti"]), 2)

    def test_same_id_different_content_keeps_both(self):
        merged, conflicts = self.merge(None, state(trip(1, 10)), state(trip(1, 99)))
        self.assertEqual((kms(merged), conflicts), ([10, 99], 1))
        self.assertEqual([t["km"] for t in merged["tragitti"] if t.get("daRivedere")], [99])
        again, _ = self.merge(None, state(trip(1, 10)), merged)  # reply was lost
        self.assertEqual(kms(again), [10, 99])
        again, _ = self.merge(None, state(trip(1, 99)), merged)  # renamed copy
        self.assertEqual(kms(again), [10, 99])

    def test_representation_is_not_a_difference(self):
        mine = trip(1, 10, extraNuovo=True)
        theirs = {"id": 1, "data": "2026-01-02", "km": "10", "consumo": "6,7",
                  "personeNomi": ["Ada", "Luca"], "pesi": {"Luca": 1, "Ada": 3}}
        merged, conflicts = self.merge(None, state(mine), state(theirs))
        self.assertEqual((len(merged["tragitti"]), conflicts), (1, 0))
        self.assertEqual(merged["tragitti"][0]["pesi"], {"Luca": 1, "Ada": 3})

    def test_delete_and_edit_follow_the_side_that_changed(self):
        base = state(trip(1, 10), trip(2, 20), trip(3, 30))
        local = state(trip(2, 20), trip(3, 33))             # deleted 1, edited 3
        remote = state(trip(1, 10), trip(3, 30), trip(4, 40))  # deleted 2, added 4
        merged, conflicts = self.merge(base, local, remote)
        self.assertEqual((kms(merged), conflicts), ([33, 40], 0))

    def test_edit_wins_over_delete(self):
        merged, _ = self.merge(state(trip(1, 10)), state(trip(1, 11)), state())
        self.assertEqual(kms(merged), [11])
        merged, _ = self.merge(state(trip(1, 10)), state(), state(trip(1, 12)))
        self.assertEqual(kms(merged), [12])

    def test_extra_fields_edited_on_the_server_survive(self):
        base = state(trip(1, 10, pesi={"Luca": 1, "Ada": 1}))
        edited = state(trip(1, 10, pesi={"Luca": 1, "Ada": 3}))
        for local in (copy.deepcopy(base), state(trip(1, 11, pesi={"Luca": 1, "Ada": 1}))):
            merged, _ = self.merge(base, local, edited)
            self.assertEqual(merged["tragitti"][0]["pesi"], {"Luca": 1, "Ada": 3})
        merged, _ = self.merge(base, edited, copy.deepcopy(base))
        self.assertEqual(merged["tragitti"][0]["pesi"], {"Luca": 1, "Ada": 3})

    def test_people_and_uncatalogued_collections(self):
        base = state(spese=[{"id": 1, "x": 1}])
        local = state()
        local["persone"] = ["Luca", "Bo"]  # removed Ada, added Bo
        merged, _ = self.merge(base, local, state(spese=[{"id": 1, "x": 1}]))
        self.assertEqual(merged["persone"], ["Luca", "Bo"])
        self.assertEqual(merged["spese"], [{"id": 1, "x": 1}])


class SyncEndpointTest(unittest.TestCase):
    same = {"Sec-Fetch-Site": "same-origin"}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        original = server.DATA_FILE
        server.DATA_FILE = os.path.join(directory.name, "dati.json")
        self.addCleanup(setattr, server, "DATA_FILE", original)
        self.backups = os.path.join(directory.name, "backups")
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.host = f"127.0.0.1:{self.httpd.server_port}"
        # old-format file, as left on the server before the web app stopped saving
        with open(server.DATA_FILE, "w") as f:
            json.dump({"persone": ["Luca"], "benzina": [
                {"id": 1, "data": "2026-01-01", "spesa": 50, "costoCarburante": 1.7}],
                "tragitti": [trip(1, 10)]}, f)
        with open(server.DATA_FILE, "rb") as f:
            self.original = f.read()

    def request(self, path, body=None, headers=None):
        request = urllib.request.Request(
            f"http://{self.host}{path}",
            data=None if body is None else json.dumps(body).encode(), headers=headers or {})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.load(error)

    def test_phone_with_more_entries_reaches_an_old_server(self):
        phone = state(trip(1, 10), trip(1790000000000, 30),
                      rifornimenti=[{"id": 1, "data": "2026-01-01", "importo": 50, "costo": 1.7}])
        status, reply = self.request("/api/sync", {"base": None, "local": phone},
                                     {"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 200, reply)
        self.assertEqual(kms(server.load_data()), [10, 30])
        self.assertEqual(len(server.load_data()["rifornimenti"]), 1)
        with open(os.path.join(self.backups, "original-dati.json"), "rb") as f:
            self.assertEqual(f.read(), self.original)
        self.assertEqual(len([n for n in os.listdir(self.backups) if n.startswith("client-")]), 1)

    def test_only_this_app_or_the_key_may_sync(self):
        body = {"base": None, "local": state()}
        for headers in ({}, {"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://example.com"},
                        {"Sec-Fetch-Site": "cross-site", "Origin": f"https://{self.host}"}):
            self.assertEqual(self.request("/api/sync", body, headers)[0], 401, headers)
        for headers in ({"Origin": f"https://{self.host}"}, {"X-API-Key": server.API_KEY}):
            self.assertEqual(self.request("/api/sync", body, headers)[0], 200, headers)
        # the old replace-everything endpoint still needs the key
        self.assertEqual(self.request("/api/data", state(), {"Sec-Fetch-Site": "same-origin"})[0], 401)

    def test_old_cached_app_cannot_read_and_overwrite_the_phone(self):
        for headers in ({"Sec-Fetch-Site": "same-origin"}, {"Referer": f"https://{self.host}/"}):
            self.assertEqual(self.request("/api/data", headers=headers)[0], 409, headers)
        for headers in ({}, {"X-API-Key": server.API_KEY, "Referer": "x"}, {"Sec-Fetch-Site": "none"}):
            self.assertEqual(self.request("/api/data", headers=headers)[0], 200, headers)
        self.assertEqual(self.request("/api/persone")[0], 200)

    def test_shortcut_entry_survives_app_saves(self):
        same = {"Sec-Fetch-Site": "same-origin"}
        _, first = self.request("/api/sync", {"base": None, "local": state()}, same)
        base = first["data"]
        status, added = self.request("/api/tragitti", {"km": "7,5"}, {"X-API-Key": server.API_KEY})
        self.assertEqual(status, 201, added)
        phone = copy.deepcopy(base)
        phone["tragitti"] = []  # deletes the old trip, never saw the new one
        _, reply = self.request("/api/sync", {"base": base, "local": phone}, same)
        self.assertEqual(kms(reply["data"]), [7.5])

    def synced(self):
        """A phone holding 10, 20, 30, all of them on the server."""
        phone = state(trip(1, 10), trip(2, 20), trip(3, 30))
        _, reply = self.request("/api/sync", {"base": None, "local": phone}, self.same)
        return reply["data"]

    def resync(self, base):
        _, reply = self.request("/api/sync", {"base": base, "local": base}, self.same)
        return kms(reply["data"]), kms(server.load_data())

    def test_missing_data_file_deletes_nothing(self):
        base = self.synced()
        os.remove(server.DATA_FILE)
        self.assertEqual(self.resync(base), ([10, 20, 30], [10, 20, 30]))

    def test_restored_older_file_deletes_nothing(self):
        for restored in (self.original, None):
            base = self.synced()
            if restored is None:  # an older file written by this server
                self.request("/api/sync", {"base": None, "local": state(trip(1, 10))}, self.same)
                with open(os.path.join(self.backups, "original-dati.json"), "rb") as f:
                    restored = f.read()
            with open(server.DATA_FILE, "wb") as f:
                f.write(restored)
            self.assertEqual(self.resync(base), ([10, 20, 30], [10, 20, 30]))

    def test_older_revision_of_the_same_history_is_not_trusted(self):
        _, first = self.request("/api/sync", {"base": None, "local": state(trip(1, 10))}, self.same)
        with open(server.DATA_FILE, "rb") as f:
            older = f.read()
        phone = copy.deepcopy(first["data"])
        phone["tragitti"].append(trip(2, 20))
        _, second = self.request("/api/sync", {"base": first["data"], "local": phone}, self.same)
        with open(server.DATA_FILE, "wb") as f:
            f.write(older)
        self.assertEqual(self.resync(second["data"]), ([10, 20], [10, 20]))

    def test_deletion_still_reaches_the_server_after_other_writes(self):
        base = self.synced()
        self.request("/api/tragitti", {"km": 5}, {"X-API-Key": server.API_KEY})
        phone = copy.deepcopy(base)
        phone["tragitti"] = [t for t in phone["tragitti"] if t["km"] != 20]
        _, reply = self.request("/api/sync", {"base": base, "local": phone}, self.same)
        self.assertEqual(kms(reply["data"]), [5, 10, 30])

    def test_full_replace_with_the_key_deletes_nothing_on_the_phone(self):
        base = self.synced()
        self.request("/api/data", state(trip(1, 10)), {"X-API-Key": server.API_KEY})
        self.assertEqual(self.resync(base)[0], [10, 20, 30])

    def test_retries_store_the_same_client_state_once(self):
        for _ in range(3):
            self.request("/api/sync", {"base": None, "local": state()}, self.same)
        self.assertEqual(len([n for n in os.listdir(self.backups) if n.startswith("client-")]), 1)

    def test_invalid_payload_and_corrupt_file_write_nothing(self):
        same = {"Sec-Fetch-Site": "same-origin"}
        for body in ({}, {"local": []}, {"local": {}}):
            self.assertEqual(self.request("/api/sync", body, same)[0], 400, body)
        with open(server.DATA_FILE, "rb") as f:
            self.assertEqual(f.read(), self.original)


class PackagingTest(unittest.TestCase):
    def test_docker_image_and_offline_cache_have_every_file(self):
        root = os.path.dirname(server.__file__)
        with open(os.path.join(root, "Dockerfile")) as f:
            dockerfile = f.read()
        for name in ("server.py", "merge.py", "decimal.js", "app.js", "index.html"):
            self.assertIn(f"COPY {name} .", dockerfile)


if __name__ == "__main__":
    unittest.main()
