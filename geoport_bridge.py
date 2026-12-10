"""Lightweight CORS-enabled local HTTP bridge for Location Studio Share -> Auto-Route."""

import argparse
import configparser
import html as html_lib
import json
import math
import os
import re
import socket
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()
PENDING_ITEMS = []
INDIA_FUEL_CACHE = {}  # key: fuel_type -> {"ts": float, "source": str, "cities": {norm: {...}}, "list": [...]}


def _coerce_cfg_value(raw):
    v = str(raw).strip()
    low = v.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if re.fullmatch(r"-?\d+", v):
        try:
            return int(v)
        except ValueError:
            pass
    if re.fullmatch(r"-?\d+\.\d+", v):
        try:
            return float(v)
        except ValueError:
            pass
    return v


def load_app_config():
    """Load configuration from repo .config and optional ~/.geoport/.config."""
    defaults = {
        "server": {
            "main_port": 54325,
            "bridge_host": "0.0.0.0",
            "bridge_port": 54326,
            "bridge_poll_ms": 2200,
            "auto_route_incoming_shares": True,
        },
        "ui": {
            "app_name": "Location Studio",
            "default_theme": "dark",
            "default_tab": "teleport",
            "default_map_lat": 20.5937,
            "default_map_lng": 78.9629,
            "default_map_zoom": 5,
            "default_range_ring_m": 0,
            "stadia_api_key": "",
        },
        "india_fuel": {
            "default_country": "IN",
            "default_fuel_type": "petrol",
            "fallback_city": "New Delhi",
            "fallback_state": "Delhi",
            "default_radius_km": 5,
            "auto_follow_pin": True,
            "price_cache_ttl_sec": 600,
            "ui_price_refresh_ms": 60000,
            "max_stations": 15,
        },
        "routing": {
            "default_profile": "foot",
            "default_speed_kmh": 6,
            "auto_start_route": True,
            "default_playback_mode": "once",
            "natural_drift": False,
            "auto_stop_on_arrival": False,
            "arrival_chime": True,
        },
        "patrol": {
            "default_patrol_radius_m": 500,
            "default_dwell_sec": 5,
        },
        "nearby_radar": {
            "radar_radius_km": 5,
            "radar_max_results": 15,
        },
        "australia_fuel": {
            "default_au_region": "QLD",
            "default_au_grade": "U98",
        },
        "network": {
            "http_timeout_sec": 10,
            "max_pending_shares": 20,
        },
    }
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".config"),
        os.path.join(os.path.expanduser("~"), ".geoport", ".config"),
    ]
    cp = configparser.ConfigParser(interpolation=None)
    loaded_files = cp.read([p for p in candidates if os.path.isfile(p)], encoding="utf-8")
    for sec in cp.sections():
        bucket = defaults.setdefault(sec, {})
        for k, val in cp.items(sec):
            bucket[k] = _coerce_cfg_value(val)
    defaults["_files"] = loaded_files
    return defaults


APP_CONFIG = load_app_config()
INDIA_FUEL_TTL_SEC = int(APP_CONFIG["india_fuel"].get("price_cache_ttl_sec", 600))

CITY_ALIASES = {
    "bengaluru": "bangalore",
    "gurugram": "gurgaon",
    "delhi": "new delhi",
    "nct of delhi": "new delhi",
    "ncr": "new delhi",
    "thiruvananthapuram": "trivandrum",
    "kochi": "cochin",
    "kozhikode": "calicut",
    "puducherry": "pondicherry",
    "prayagraj": "allahabad",
    "varanasi": "benares",
    "vishakhapatnam": "visakhapatnam",
    "vizag": "visakhapatnam",
    "belagavi": "belgaum",
    "kalaburagi": "gulbarga",
    "mysuru": "mysore",
    "mangaluru": "mangalore",
    "hubballi": "hubli",
    "shivamogga": "shimoga",
    "tumakuru": "tumkur",
    "chhatrapati sambhajinagar": "aurangabad",
}

STATE_CAPITAL_FALLBACK = {
    "andhra pradesh": "vijayawada",
    "arunachal pradesh": "itanagar",
    "assam": "guwahati",
    "bihar": "patna",
    "chhattisgarh": "raipur",
    "goa": "panaji",
    "gujarat": "ahmedabad",
    "haryana": "chandigarh",
    "himachal pradesh": "shimla",
    "jharkhand": "ranchi",
    "karnataka": "bangalore",
    "kerala": "trivandrum",
    "madhya pradesh": "bhopal",
    "maharashtra": "mumbai",
    "manipur": "imphal",
    "meghalaya": "shillong",
    "mizoram": "aizawl",
    "nagaland": "kohima",
    "odisha": "bhubaneswar",
    "orissa": "bhubaneswar",
    "punjab": "chandigarh",
    "rajasthan": "jaipur",
    "sikkim": "gangtok",
    "tamil nadu": "chennai",
    "telangana": "hyderabad",
    "tripura": "agartala",
    "uttar pradesh": "lucknow",
    "uttarakhand": "dehradun",
    "west bengal": "kolkata",
    "delhi": "new delhi",
    "jammu and kashmir": "srinagar",
    "jammu kashmir": "srinagar",
    "ladakh": "leh",
    "puducherry": "pondicherry",
    "pondicherry": "pondicherry",
    "chandigarh": "chandigarh",
    "andaman and nicobar islands": "port blair",
    "dadra and nagar haveli and daman and diu": "daman",
    "lakshadweep": "kavaratti",
}


def get_lan_ip():
    """Return best-effort local LAN IPv4 address for display in Shortcut tips."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def get_candidate_ips():
    """Return all non-loopback IPv4 addresses and detect Windows Mobile Hotspot IP."""
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and not ip.startswith("169.254.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    lan = get_lan_ip()
    if lan and not lan.startswith("127.") and lan not in ips:
        ips.insert(0, lan)
    hotspot_ip = next((ip for ip in ips if ip.startswith("192.168.137.")), None)
    return ips, hotspot_ip, lan


def _expand_redirect_url(url):
    """Expand short Maps redirect URLs (maps.app.goo.gl, goo.gl/maps) if needed."""
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 LocationStudioBridge/1.0"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=4.5) as resp:
            return resp.geturl() or url
    except Exception:
        return url


def normalize_shared_route(dest_raw, start_raw=""):
    """Expand Maps URLs and extract start/destination coordinates or names when present."""
    dest = str(dest_raw or "").strip()
    start = str(start_raw or "").strip()
    if re.match(r"^https?://", dest, re.IGNORECASE):
        expanded = _expand_redirect_url(dest)
        parsed = urllib.parse.urlparse(expanded)
        qs = urllib.parse.parse_qs(parsed.query)
        if not start:
            saddr = (qs.get("saddr") or qs.get("origin") or [""])[0].strip()
            if saddr:
                start = saddr
        daddr = (qs.get("daddr") or qs.get("destination") or [""])[0].strip()
        if daddr:
            dest = daddr
        else:
            # Handle Google Maps /dir/<start>/<dest>/... paths when present
            m_dir = re.search(r"/maps/dir/([^/@?]+)/([^/@?]+)", parsed.path)
            if m_dir:
                s_seg = urllib.parse.unquote(m_dir.group(1).replace("+", " ")).strip()
                d_seg = urllib.parse.unquote(m_dir.group(2).replace("+", " ")).strip()
                if s_seg and not start and s_seg.lower() not in ("", "current location", "my location"):
                    start = s_seg
                if d_seg:
                    dest = d_seg
            else:
                dest = expanded
    return dest, start


def _norm_city_name(name):
    c = re.sub(r"[^a-z0-9\s]", " ", (name or "").lower())
    c = re.sub(r"\s+", " ", c).strip()
    return CITY_ALIASES.get(c, c)


def _fetch_html(url, timeout=None):
    to = float(timeout or APP_CONFIG["network"].get("http_timeout_sec", 10))
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=to) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def _parse_goodreturns_tables(html_text, unit):
    """Parse GoodReturns HTML separating City rows and State/UT rows."""
    cities = {}
    states = {}
    for table in re.findall(r"<table[^>]*>(.*?)</table>", html_text, re.S):
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S)
        if not rows:
            continue
        hdr = " ".join([
            re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", "", c))).strip().lower()
            for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", rows[0], re.S)
        ])
        is_state_table = "state" in hdr and "city" not in hdr
        target = states if is_state_table else cities
        for row in rows:
            cols = [
                re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", "", c))).strip()
                for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)
            ]
            cols = [c for c in cols if c]
            if len(cols) < 2:
                continue
            name_raw = cols[0]
            if any(bad in name_raw.lower() for bad in ("city", "state", "date", "ltr", "today", "properties")):
                continue
            m_price = re.search(r"(\d+(?:\.\d+)?)", cols[1].replace(",", ""))
            if not m_price:
                continue
            price_val = float(m_price.group(1))
            if price_val < 20 or price_val > 300:
                continue
            change_str = cols[2] if len(cols) > 2 else "0.00"
            norm = _norm_city_name(name_raw)
            if norm and norm not in target:
                target[norm] = {
                    "city": name_raw,
                    "norm": norm,
                    "price": price_val,
                    "change": change_str,
                    "unit": unit,
                    "source": "GoodReturns Live",
                }
    return cities, states


def _parse_bankbazaar_table(html_text, unit):
    items = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", html_text, re.S):
        cols = [
            re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", "", c))).strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)
        ]
        cols = [c for c in cols if c]
        if len(cols) < 2:
            continue
        city_raw = cols[0]
        if any(bad in city_raw.lower() for bad in ("city", "state", "date", "ltr")):
            continue
        m_price = re.search(r"(\d+(?:\.\d+)?)\s*(?:\(([^)]*)\))?", cols[1].replace(",", ""))
        if not m_price:
            continue
        price_val = float(m_price.group(1))
        if price_val < 20 or price_val > 300:
            continue
        change_str = (m_price.group(2) or "0").strip()
        norm = _norm_city_name(city_raw)
        if norm and norm not in items:
            items[norm] = {
                "city": city_raw,
                "norm": norm,
                "price": price_val,
                "change": change_str,
                "unit": unit,
                "source": "BankBazaar Live",
            }
    return items


def get_india_fuel_prices(fuel_type="petrol", force_refresh=False):
    ft = (fuel_type or "petrol").strip().lower()
    if ft not in ("petrol", "diesel", "cng"):
        ft = "petrol"
    now = time.time()
    cached = INDIA_FUEL_CACHE.get(ft)
    if cached and not force_refresh and (now - cached["ts"] < INDIA_FUEL_TTL_SEC):
        return cached

    unit = "₹/kg" if ft == "cng" else "₹/L"
    merged_cities = {}
    merged_states = {}

    if ft in ("petrol", "diesel"):
        bb_url = f"https://www.bankbazaar.com/fuel/{ft}-price-india.html"
        try:
            merged_cities.update(_parse_bankbazaar_table(_fetch_html(bb_url), unit))
        except Exception:
            pass

    gr_url = f"https://www.goodreturns.in/{ft}-price.html"
    try:
        gr_cities, gr_states = _parse_goodreturns_tables(_fetch_html(gr_url), unit)
        merged_cities.update(gr_cities)
        merged_states.update(gr_states)
    except Exception:
        pass

    ordered = sorted(merged_cities.values(), key=lambda x: x["city"].lower())
    ordered_states = sorted(merged_states.values(), key=lambda x: x["city"].lower())
    payload = {
        "fuel": ft,
        "unit": unit,
        "ts": now,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(ordered),
        "state_count": len(ordered_states),
        "cities": merged_cities,
        "states": merged_states,
        "list": ordered,
        "states_list": ordered_states,
    }
    if ordered or ordered_states:
        INDIA_FUEL_CACHE[ft] = payload
    return payload


def _haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return r * 2 * math.asin(math.sqrt(a))


NEARBY_CATEGORY_TERMS = {
    "metro": ["metro station", "subway station"],
    "railway": ["railway station", "train station"],
    "hospital": ["hospital", "clinic"],
    "police": ["police station", "traffic police"],
    "mall": ["shopping mall", "mall"],
    "ev": ["charging station", "ev charging"],
    "cafe": ["cafe", "coffee"],
    "atm": ["atm", "bank"],
    "petrol": ["fuel", "petrol pump"],
    "cng": ["cng station", "cng"],
}


def _infer_fuel_brand(raw_name, extra):
    brand = extra.get("brand") or extra.get("operator") or ""
    if brand:
        return brand
    low = (raw_name or "").lower()
    for needle, label in (
        ("indian oil", "IndianOil"),
        ("iocl", "IndianOil"),
        ("bharat petroleum", "Bharat Petroleum"),
        ("bpcl", "Bharat Petroleum"),
        ("hindustan petroleum", "HPCL"),
        ("hpcl", "HPCL"),
        ("shell", "Shell"),
        ("nayara", "Nayara"),
        ("jio", "Jio-bp / Reliance"),
        ("reliance", "Jio-bp / Reliance"),
    ):
        if needle in low:
            return label
    return ""


def _search_nominatim_places(lat, lng, radius_km, search_terms, default_name="Place", default_brand="Place", infer_fuel=False, max_results=15):
    delta_lat = max(0.02, min(0.25, radius_km / 111.0))
    delta_lng = max(0.02, min(0.25, radius_km / max(20.0, 111.0 * math.cos(math.radians(lat)))))
    viewbox = f"{lng - delta_lng:.5f},{lat + delta_lat:.5f},{lng + delta_lng:.5f},{lat - delta_lat:.5f}"

    seen = {}
    for term in search_terms:
        url = (
            "https://nominatim.openstreetmap.org/search?format=json&limit=20&addressdetails=1&extratags=1"
            f"&q={urllib.parse.quote(term)}&viewbox={viewbox}&bounded=1"
        )
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "LocationStudio/1.0"})
            with urllib.request.urlopen(req, timeout=8) as r:
                items = json.loads(r.read().decode("utf-8"))
        except Exception:
            items = []

        for it in items:
            try:
                slat = float(it["lat"])
                slng = float(it["lon"])
            except Exception:
                continue
            key = f"{slat:.4f},{slng:.4f}"
            if key in seen:
                continue
            dist = _haversine_km(lat, lng, slat, slng)
            if dist > radius_km * 1.6:
                continue
            addr = it.get("address") or {}
            extra = it.get("extratags") or {}
            raw_name = (it.get("name") or extra.get("brand") or addr.get("amenity") or default_name).strip()
            brand = _infer_fuel_brand(raw_name, extra) if infer_fuel else (extra.get("brand") or addr.get("amenity") or default_brand)
            locality = ", ".join([p for p in [addr.get("road"), addr.get("suburb") or addr.get("neighbourhood"), addr.get("city") or addr.get("town") or addr.get("state_district")] if p])
            seen[key] = {
                "name": raw_name,
                "brand": brand or default_brand,
                "lat": slat,
                "lng": slng,
                "distance_km": round(dist, 2),
                "address": locality or it.get("display_name", ""),
                "state": addr.get("state", ""),
                "city": addr.get("city") or addr.get("town") or addr.get("state_district") or "",
                "postcode": addr.get("postcode", ""),
            }
        if len(seen) >= max_results:
            break

    return sorted(seen.values(), key=lambda x: x["distance_km"])[:max_results]


def search_india_fuel_stations(lat, lng, radius_km=6.0, query_type="fuel"):
    qt = (query_type or "fuel").strip().lower()
    terms = NEARBY_CATEGORY_TERMS["cng"] if qt == "cng" else NEARBY_CATEGORY_TERMS["petrol"]
    limit = max(1, min(30, int(APP_CONFIG["india_fuel"].get("max_stations", 15))))
    return _search_nominatim_places(lat, lng, radius_km, terms, default_name="Petrol Station", default_brand="Fuel Pump", infer_fuel=True, max_results=limit)


def search_nearby_places(lat, lng, radius_km=5.0, category="metro"):
    cat = (category or "metro").strip().lower()
    terms = NEARBY_CATEGORY_TERMS.get(cat, [cat])
    limit = max(1, min(30, int(APP_CONFIG["nearby_radar"].get("radar_max_results", 15))))
    return _search_nominatim_places(lat, lng, radius_km, terms, default_name=cat.title(), default_brand=cat.title(), infer_fuel=(cat in ("petrol", "cng")), max_results=limit)


class BridgeHandler(BaseHTTPRequestHandler):
    """Handle CORS preflight, /health, /share, /pending, and /ack requests."""

    server_version = "LocationBridge/1.0"

    def log_message(self, format, *args):
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        print(f"{ts} - LocationBridge - {format % args}", flush=True)

    def _send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")

    def _send_json(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def _enqueue_share(self, dest, start="", autostart=True):
        item = {
            "id": uuid.uuid4().hex[:10],
            "dest": str(dest or "").strip(),
            "start": str(start or "").strip(),
            "autostart": bool(autostart),
            "created_at": time.time(),
        }
        max_q = max(5, int(APP_CONFIG["network"].get("max_pending_shares", 20)))
        with LOCK:
            PENDING_ITEMS.append(item)
            if len(PENDING_ITEMS) > max_q:
                del PENDING_ITEMS[:-max_q]
        return item

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/config":
            global APP_CONFIG, INDIA_FUEL_TTL_SEC
            APP_CONFIG = load_app_config()
            INDIA_FUEL_TTL_SEC = int(APP_CONFIG["india_fuel"].get("price_cache_ttl_sec", 600))
            self._send_json(200, {"ok": True, "config": APP_CONFIG})
            return

        if parsed.path == "/health":
            all_ips, hotspot_ip, lan_ip = get_candidate_ips()
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "location-share-bridge",
                    "lan_ip": lan_ip,
                    "hotspot_ip": hotspot_ip,
                    "all_ips": all_ips,
                    "pending_count": len(PENDING_ITEMS),
                },
            )
            return

        if parsed.path == "/pending":
            with LOCK:
                items = list(PENDING_ITEMS)
            self._send_json(200, {"items": items})
            return

        if parsed.path == "/share":
            qs = urllib.parse.parse_qs(parsed.query)
            dest = (qs.get("dest") or qs.get("destination") or qs.get("q") or [""])[0]
            start = (qs.get("start") or [""])[0]
            autostart = (qs.get("autostart") or ["1"])[0] not in ("0", "false", "no")
            if not dest.strip():
                self._send_json(400, {"ok": False, "error": "Missing dest query parameter"})
                return
            dest, start = normalize_shared_route(dest, start)
            item = self._enqueue_share(dest, start=start, autostart=autostart)
            self._send_json(200, {"ok": True, "queued": item})
            return

        if parsed.path == "/india_fuel/prices":
            qs = urllib.parse.parse_qs(parsed.query)
            fuel_type = (qs.get("fuel") or ["petrol"])[0]
            city_query = (qs.get("city") or [""])[0].strip()
            state_query = (qs.get("state") or [""])[0].strip()
            force_refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            data = get_india_fuel_prices(fuel_type, force_refresh=force_refresh)
            cities_map = data.get("cities", {})
            states_map = data.get("states", {})
            selected = None
            matched_by = "default"

            if city_query:
                norm_q = _norm_city_name(city_query)
                selected = cities_map.get(norm_q) or states_map.get(norm_q)
                if selected:
                    matched_by = "city"
                else:
                    for k, v in cities_map.items():
                        if norm_q in k or k in norm_q:
                            selected = v
                            matched_by = "city"
                            break

            if not selected and state_query:
                norm_st = _norm_city_name(state_query)
                selected = states_map.get(norm_st)
                if not selected:
                    for k, v in states_map.items():
                        if norm_st in k or k in norm_st:
                            selected = v
                            break
                if not selected:
                    cap = STATE_CAPITAL_FALLBACK.get(norm_st)
                    if cap:
                        selected = cities_map.get(cap)
                if selected:
                    matched_by = "state"

            if not selected and (data.get("list") or data.get("states_list")):
                fb_city = _norm_city_name(APP_CONFIG["india_fuel"].get("fallback_city", "New Delhi"))
                selected = cities_map.get(fb_city) or cities_map.get("new delhi") or (data.get("list") or data.get("states_list"))[0]
                matched_by = "default"

            self._send_json(
                200,
                {
                    "ok": bool(data.get("list") or data.get("states_list")),
                    "fuel": data.get("fuel"),
                    "unit": data.get("unit"),
                    "updated_at": data.get("updated_at"),
                    "count": data.get("count", 0),
                    "state_count": data.get("state_count", 0),
                    "matched_by": matched_by,
                    "selected": selected,
                    "cities": data.get("list", []),
                    "states": data.get("states_list", []),
                },
            )
            return

        if parsed.path in ("/india_fuel/stations", "/nearby_places"):
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                lat = float((qs.get("lat") or ["28.6139"])[0])
                lng = float((qs.get("lng") or ["77.2090"])[0])
                radius_km = max(1.0, min(30.0, float((qs.get("radius_km") or ["5"])[0])))
            except ValueError:
                self._send_json(400, {"ok": False, "error": "Invalid lat/lng"})
                return
            if parsed.path == "/india_fuel/stations":
                query_type = (qs.get("fuel") or ["petrol"])[0]
                places = search_india_fuel_stations(lat, lng, radius_km=radius_km, query_type=query_type)
                self._send_json(200, {"ok": True, "lat": lat, "lng": lng, "radius_km": radius_km, "count": len(places), "stations": places})
            else:
                cat = (qs.get("category") or ["metro"])[0]
                places = search_nearby_places(lat, lng, radius_km=radius_km, category=cat)
                self._send_json(200, {"ok": True, "category": cat, "lat": lat, "lng": lng, "radius_km": radius_km, "count": len(places), "places": places})
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            data = {}

        if parsed.path == "/share":
            dest = data.get("dest") or data.get("destination") or data.get("q") or ""
            start = data.get("start") or ""
            autostart = data.get("autostart", True)
            if not str(dest).strip():
                self._send_json(400, {"ok": False, "error": "Missing dest field"})
                return
            dest, start = normalize_shared_route(dest, start)
            item = self._enqueue_share(dest, start=start, autostart=autostart)
            self._send_json(200, {"ok": True, "queued": item})
            return

        if parsed.path == "/ack":
            ack_id = data.get("id")
            with LOCK:
                if ack_id:
                    PENDING_ITEMS[:] = [x for x in PENDING_ITEMS if x["id"] != ack_id]
                else:
                    PENDING_ITEMS.clear()
            self._send_json(200, {"ok": True, "remaining": len(PENDING_ITEMS)})
            return

        self._send_json(404, {"ok": False, "error": "Not found"})


def main():
    default_host = str(APP_CONFIG["server"].get("bridge_host", "0.0.0.0"))
    default_port = int(APP_CONFIG["server"].get("bridge_port", 54326))
    parser = argparse.ArgumentParser(description="Location Studio Share Bridge")
    parser.add_argument("--host", default=default_host)
    parser.add_argument("--port", type=int, default=default_port)
    args = parser.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), BridgeHandler)
    lan = get_lan_ip()
    print(f"Location Studio Share Bridge listening on http://{args.host}:{args.port} (LAN: http://{lan}:{args.port})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
