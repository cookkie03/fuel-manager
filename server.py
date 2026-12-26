#!/usr/bin/env python3
"""Fuel Manager — HTTPS server with REST API + static file serving.

Endpoints:
  GET  /api/data          → full state (persone, tragitti, rifornimenti, restituzioni, spese)
  POST /api/data          → full state save (backward compat)
  POST /api/sync          → merge the web app's state with the server's
  GET  /api/persone       → list of persone
  POST /api/tragitti      → add a tragitto
  POST /api/rifornimenti  → add a rifornimento

Authentication: X-API-Key header (or ?api_key= query param for convenience).
/api/sync also accepts the app's own pages (same origin), so no key is shipped
in the public code. Anyone who can reach the server can therefore write: keep it
on a private network.

Every write first copies dati.json into DATA_DIR/backups/ and adds a random id
to its "revisioni" list. The app's last synced state is trusted only if its id is
in that list: with a missing, older or replaced dati.json nothing is deleted.
"""

import json
import math
import os
import re
import shutil
import threading
import uuid
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from datetime import date, datetime
from urllib.parse import urlsplit

from merge import merge_states

PORT = 8599
APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", APP_DIR)
DATA_FILE = os.path.join(DATA_DIR, "dati.json")

# API key — defaults to dev key, override via env var
API_KEY = os.environ.get("FUEL_API_KEY", "fuel-dev-key-2026")

DEFAULT_DATA = {
    "persone": ["Luca"],
    "tragitti": [],
    "benzina": [],
    "restituzioni": [],
    "spese": []
}

data_lock = threading.RLock()
MAX_BACKUPS = 200
MAX_REVISIONS = 1000


# ── Data helpers ──────────────────────────────────────────────

def load_data():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r") as f:
            return normalize(json.load(f))
    return normalize(DEFAULT_DATA)  # fresh lists, "rifornimenti" included


def backup_dir():
    path = os.path.join(os.path.dirname(DATA_FILE), "backups")
    os.makedirs(path, exist_ok=True)
    return path


def timestamp():
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def write_json(path, data):
    """Write a whole file or nothing."""
    with open(path + ".tmp", "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + ".tmp", path)


def backup_data():
    if not os.path.exists(DATA_FILE):
        return
    directory = backup_dir()
    original = os.path.join(directory, "original-dati.json")  # never pruned
    if not os.path.exists(original):
        shutil.copyfile(DATA_FILE, original)
    shutil.copyfile(DATA_FILE, os.path.join(directory, f"dati-{timestamp()}.json"))
    old = sorted(n for n in os.listdir(directory) if n.startswith("dati-"))
    for name in old[:-MAX_BACKUPS]:
        os.remove(os.path.join(directory, name))


def revisions():
    """Ids of the writes that led to the current dati.json, oldest first."""
    try:
        with open(DATA_FILE, "r") as f:
            history = json.load(f).get("revisioni")
    except (OSError, ValueError, AttributeError):
        return []
    return history if isinstance(history, list) else []


def save_data(data, replaced=False):
    """Store the state. replaced=True starts a new history, so the app cannot
    take what is missing from the new data as deleted."""
    with data_lock:
        history = [] if replaced else revisions()
        backup_data()
        history = [*history, uuid.uuid4().hex][-MAX_REVISIONS:]
        write_json(DATA_FILE, {**data, "revisioni": history})


def keep_client_state(local):
    """Keep what a client sent; a retry of the same state is stored once."""
    directory = backup_dir()
    old = sorted(n for n in os.listdir(directory)
                 if n.startswith("client-") and n.endswith(".json"))
    if old:
        with open(os.path.join(directory, old[-1]), "r") as f:
            if json.load(f) == local:
                return
    write_json(os.path.join(directory, f"client-{timestamp()}.json"), local)


def sync_data(base, local):
    """Merge a client state into the stored one and return the result."""
    if not local.get("rifornimenti") and local.get("benzina"):
        local = {**local, "rifornimenti": normalize(local)["rifornimenti"]}
    with data_lock:
        history = revisions()
        if base is not None and base.get("revisione") not in history:
            base = None  # not an ancestor of this file: delete nothing
        if base is None:  # first sync or import: keep exactly what the client sent
            keep_client_state(local)
        current = load_data()
        merged, conflicts = merge_states(base, local, current)
        if merged != current or not history:
            save_data(merged)
        return {**merged, "revisione": revisions()[-1]}, conflicts


def today_iso():
    return date.today().isoformat()


def next_id(data, key):
    """Return next safe integer id for a given collection."""
    items = data.get(key, [])
    if not items:
        return 1
    max_id = 0
    for item in items:
        if isinstance(item, dict):
            max_id = max(max_id, item.get("id", 0))
    # time based, so the id of a deleted entry is never handed out again
    return max(max_id + 1, int(datetime.now().timestamp() * 1000))


def normalize(s):
    """Ensure all expected keys exist and migrate old schema."""
    if not s:
        s = {}
    out = {
        "persone": list(s.get("persone", [])),
        "tragitti": list(s.get("tragitti", [])),
        "rifornimenti": list(s.get("rifornimenti", [])),
        "restituzioni": list(s.get("restituzioni", [])),
        "spese": list(s.get("spese", [])),
    }
    # migrate old "benzina" → "rifornimenti"
    if not out["rifornimenti"] and s.get("benzina"):
        out["rifornimenti"] = [
            {
                "id": b.get("id") or (i + 1),
                "data": b.get("data", ""),
                "importo": b.get("spesa", 0),
                "costo": b.get("costoCarburante", 0),
            }
            for i, b in enumerate(s["benzina"])
        ]
    return out


# ── Validation ───────────────────────────────────────────────

_DECIMAL = re.compile(r"[+-]?([0-9]+([.,][0-9]*)?|[.,][0-9]+)")


def parse_number(value, decimals=2):
    """Read a JSON number or a decimal string with comma or dot.

    Raises ValueError for anything else. A string with more decimals than the
    field allows is rejected, so "1.000" is never read as 1 by mistake.
    """
    if isinstance(value, bool):
        raise ValueError("not a number")
    if isinstance(value, str):
        text = value.strip()
        if not _DECIMAL.fullmatch(text) or len(re.split("[.,]", text + ".")[1]) > decimals:
            raise ValueError("not a number")
        value = text.replace(",", ".")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("not a number")
    return number


# Numeric fields of the full state, with the ones priced to three decimals.
STATE_NUMBERS = {
    "tragitti": ("km", "consumo", "costiAgg"),
    "rifornimenti": ("importo", "costo"),
    "benzina": ("spesa", "costoCarburante"),
}
THREE_DECIMALS = {"costo", "costoCarburante"}  # the others allow two


def convert_state_numbers(body):
    """Turn numeric strings of a full state into numbers, in place.

    Returns an error message for the first value that cannot be read.
    Empty strings and missing values are left as they are.
    """
    def records(key):
        items = body.get(key)
        return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []

    targets = [(key, item, field) for key, fields in STATE_NUMBERS.items()
               for item in records(key) for field in fields]
    targets += [("restituzioni", item["dettaglio"], person)
                for item in records("restituzioni")
                if isinstance(item.get("dettaglio"), dict)
                for person in item["dettaglio"]]

    for key, holder, field in targets:
        value = holder.get(field)
        if isinstance(value, str) and value.strip():
            try:
                holder[field] = parse_number(value, 3 if field in THREE_DECIMALS else 2)
            except ValueError:
                return f"{key}: invalid number"
    return None


def validate_tragitto(body):
    """Validate tragitto payload, return (cleaned_dict, error_msg)."""
    if not isinstance(body, dict):
        return None, "Body must be a JSON object"

    km = body.get("km")
    if km is None:
        return None, "Missing required field: km"
    try:
        km = round(parse_number(km), 2)
    except (ValueError, TypeError, OverflowError):
        return None, "km must be a number"
    if km <= 0:
        return None, "km must be > 0"
    if km > 100000:
        return None, "km seems too large (max 100000)"

    consumo = body.get("consumo", 6.7)
    try:
        consumo = round(parse_number(consumo), 2)
    except (ValueError, TypeError, OverflowError):
        return None, "consumo must be a number"
    if consumo <= 0 or consumo > 50:
        return None, "consumo must be between 0 and 50"

    data = body.get("data", today_iso())
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(data)):
        return None, "data must be YYYY-MM-DD format"

    partecipanti = body.get("partecipanti", ["Luca"])
    if not isinstance(partecipanti, list) or not partecipanti:
        return None, "partecipanti must be a non-empty list"
    partecipanti = [str(p).strip() for p in partecipanti if p and str(p).strip()]
    if not partecipanti:
        return None, "partecipanti must have at least one name"

    costi_agg = body.get("costiAgg", 0)
    try:
        costi_agg = round(parse_number(costi_agg), 2)
    except (ValueError, TypeError, OverflowError):
        return None, "costiAgg must be a number"
    if costi_agg < 0 or costi_agg > 10000:
        return None, "costiAgg must be between 0 and 10000"

    return {
        "data": data,
        "km": km,
        "consumo": consumo,
        "partecipanti": partecipanti,
        "costiAgg": costi_agg,
    }, None


def validate_rifornimento(body):
    """Validate rifornimento payload, return (cleaned_dict, error_msg)."""
    if not isinstance(body, dict):
        return None, "Body must be a JSON object"

    importo = body.get("importo")
    if importo is None:
        return None, "Missing required field: importo"
    try:
        importo = round(parse_number(importo), 2)
    except (ValueError, TypeError, OverflowError):
        return None, "importo must be a number"
    if importo <= 0 or importo > 10000:
        return None, "importo must be between 0 and 10000"

    costo = body.get("costo")
    if costo is None:
        return None, "Missing required field: costo"
    try:
        costo = round(parse_number(costo, decimals=3), 3)
    except (ValueError, TypeError, OverflowError):
        return None, "costo must be a number"
    if costo <= 0 or costo > 10:
        return None, "costo must be between 0 and 10"

    data = body.get("data", today_iso())
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(data)):
        return None, "data must be YYYY-MM-DD format"

    return {
        "data": data,
        "importo": importo,
        "costo": costo,
    }, None


# ── HTTP Handler ─────────────────────────────────────────────

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=APP_DIR, **kwargs)

    def _check_auth(self):
        """Check API key, return True if authorized."""
        # Check header
        key = self.headers.get("X-API-Key", "")
        if key == API_KEY:
            return True
        # Check query param (useful for simple GET requests / testing)
        if "api_key=" in self.path:
            for part in self.path.split("?")[1].split("&"):
                if part.startswith("api_key=") and part[8:] == API_KEY:
                    return True
        return False

    def end_headers(self):
        # Make browsers revalidate, so an update never mixes old and new files.
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def _same_origin(self):
        """True for requests made by this server's own pages."""
        site = self.headers.get("Sec-Fetch-Site")
        if site:
            return site == "same-origin"
        origin = self.headers.get("Origin")
        return bool(origin) and urlsplit(origin).netloc == self.headers.get("Host")

    def _from_old_app(self):
        """The previous web app replaces the phone's data with any reply to
        GET /api/data. It is still cached on phones at the first launch after an
        update, so browser pages get an error instead. Shortcuts send neither
        of these headers."""
        in_page = (self.headers.get("Sec-Fetch-Site") == "same-origin"
                   or self.headers.get("Referer"))
        return bool(in_page) and not self._check_auth()

    def _json_response(self, obj, code=200):
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.send_header("Access-Control-Expose-Headers", "X-Request-Id")
        self.end_headers()
        self.wfile.write(payload)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        try:
            body = self.rfile.read(length)
            return json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None

    def do_GET(self):
        path = self.path.split("?")[0]

        if path == "/api/data":
            if self._from_old_app():
                self._json_response({"error": "Aggiorna l'app"}, 409)
                return
            self._json_response(load_data())

        elif path == "/api/persone":
            data = load_data()
            persone = data.get("persone", [])
            self._json_response({"persone": persone})

        else:
            super().do_GET()

    def do_POST(self):
        path = self.path.split("?")[0]

        # Auth check for write endpoints
        if not (self._check_auth() or (path == "/api/sync" and self._same_origin())):
            self._json_response({"error": "Unauthorized — provide X-API-Key header"}, 401)
            return

        if path == "/api/sync":
            body = self._read_body()
            local = body.get("local") if isinstance(body, dict) else None
            if not isinstance(local, dict) or not isinstance(local.get("tragitti"), list):
                self._json_response({"error": "Invalid state"}, 400)
                return
            base = body.get("base")
            merged, conflicts = sync_data(base if isinstance(base, dict) else None, local)
            self._json_response({"ok": True, "data": merged, "conflicts": conflicts})

        elif path == "/api/data":
            # Full state save (backward compat)
            body = self._read_body()
            if body is None:
                self._json_response({"error": "Invalid JSON"}, 400)
                return
            if isinstance(body, dict):
                err = convert_state_numbers(body)
                if err:
                    self._json_response({"error": err}, 400)
                    return
            data = normalize(body)
            save_data(data, replaced=True)
            self._json_response({"ok": True})

        elif path == "/api/tragitti":
            body = self._read_body()
            if body is None:
                self._json_response({"error": "Invalid JSON"}, 400)
                return
            cleaned, err = validate_tragitto(body)
            if err:
                self._json_response({"error": err}, 400)
                return
            with data_lock:
                data = load_data()
                cleaned["id"] = next_id(data, "tragitti")
                data["tragitti"].append(cleaned)
                save_data(data)
            self._json_response({"ok": True, "id": cleaned["id"], "item": cleaned}, 201)

        elif path == "/api/rifornimenti":
            body = self._read_body()
            if body is None:
                self._json_response({"error": "Invalid JSON"}, 400)
                return
            cleaned, err = validate_rifornimento(body)
            if err:
                self._json_response({"error": err}, 400)
                return
            with data_lock:
                data = load_data()
                cleaned["id"] = next_id(data, "rifornimenti")
                data["rifornimenti"].append(cleaned)
                save_data(data)
            self._json_response({"ok": True, "id": cleaned["id"], "item": cleaned}, 201)

        else:
            self._json_response({"error": "not found"}, 404)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.end_headers()

    def log_message(self, format, *args):
        pass


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Fuel Manager API running on http://0.0.0.0:{PORT}")
    print(f"  → http://host.example.ts.net:{PORT}")
    print(f"  API Key: {API_KEY}")
    print(f"  Endpoints:")
    print(f"    GET  /api/data")
    print(f"    GET  /api/persone")
    print(f"    POST /api/tragitti      {{data, km, consumo, partecipanti, costiAgg}}")
    print(f"    POST /api/rifornimenti  {{data, importo, costo}}")
    print(f"    POST /api/data         (full state, backward compat)")
    print(f"    POST /api/sync         (web app)")
    server.serve_forever()
