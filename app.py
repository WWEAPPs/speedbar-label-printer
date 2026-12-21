"""Speed Bar: Square -> Star TSP100IV SK label engine (CloudPRNT).

Label layout (40 mm linerless roll, printer "Printable Area" = 32 mm):
  line 1  "1/3" at the left edge, customer name centred
  line 2  short rotating message, italic, always centred
  WARM / ICED and the extras / toppings float to whatever space is empty (see render_label)
  line 3  drink instructions, one line, FIXED HEIGHT (long orders get narrower letters):
          1/2|3/4 full -> ST|W -> [milk] (white on black, nothing for Full Cream)
          -> syrup (C/V/H) -> D (decaf, underlined) -> drink (C, F, L, SB, PL, LB ...)
          -> ! (extra hot) -> sugar / Equal (smaller, lowered)
Printed height 131 dots (16.4 mm); the printer adds about 8.5 mm of blank paper, so the cut label is about 24.5 mm.
"""
import os
import re
import io
import json
import hmac
import base64
import random
import hashlib
import sqlite3
import uuid
import time
import asyncio
import logging
from datetime import datetime, timezone
from urllib.parse import unquote
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, Request, Response, HTTPException
from fastapi.responses import HTMLResponse
from PIL import Image, ImageDraw, ImageFont
from dotenv import load_dotenv

load_dotenv()

VERSION = "0.10.1"

API_VERSION = os.getenv("SQUARE_API_VERSION", "2026-08-19")
SQUARE_BASE_URL = os.getenv("SQUARE_BASE_URL", "https://connect.squareup.com").rstrip("/")
ACCESS_TOKEN = os.getenv("SQUARE_ACCESS_TOKEN", "")
WEBHOOK_SIGNATURE_KEY = os.getenv("SQUARE_WEBHOOK_SIGNATURE_KEY", "")
WEBHOOK_URL = os.getenv("SQUARE_WEBHOOK_URL", "")
LOCATION_ID = os.getenv("SQUARE_LOCATION_ID", "")
MILK_MODIFIER_LIST_IDS = {x.strip() for x in os.getenv("MILK_MODIFIER_LIST_IDS", "").split(",") if x.strip()}
STAR_PRINTER_MAC = os.getenv("STAR_PRINTER_MAC", "").lower().replace("-", ":")
ADMIN_KEY = os.getenv("ADMIN_KEY", "")

# Only these Square categories get a label (empty = every item).
LABEL_CATEGORIES = {
    x.strip().upper() for x in os.getenv(
        "LABEL_CATEGORIES",
        "SB Hot Coffee,SB Hot Drinks,SB Hot Tea",   # hot drinks only
    ).split(",") if x.strip()
}
# Payments older than this are ignored, so a restart or a printer that was off never prints old orders.
MAX_PAYMENT_AGE_MIN = float(os.getenv("MAX_PAYMENT_AGE_MIN", "10"))
# Paper test: while the clock is before this moment (epoch seconds, UTC), a few sample labels are queued at start-up.
# It expires on its own, so a later restart never prints them again.
TEST_UNTIL = float(os.getenv("TEST_UNTIL", "0") or 0)
MEM_TRACE = os.getenv("MEM_TRACE", "0") == "1"      # also log which lines of code hold the memory (slower)
MEM_LOG_S = int(os.getenv("MEM_LOG_S", "600"))

# ---------------------------------------------------------------- layout
PRINT_WIDTH = int(os.getenv("PRINT_WIDTH_DOTS", "256"))      # 32 mm at 8 dots/mm
LABEL_HEIGHT = int(os.getenv("LABEL_HEIGHT_DOTS", "131"))  # 16.4 mm printed; with the printer's own blank paper the cut label is about 24.5 mm, its minimum
TOP_MARGIN = 2         # the printer already adds about 6 mm of blank paper above
NAME_MAX = 34
NAME_MIN = 22
MSG_SIZE = 20
MSG_GAP = 5             # name -> message
BODY_GAP = 7
LINE_GAP = 10
TEMP_SIZE = 22
COUNT_SIZE = 20       # "1/3" top left, about 2 mm tall
TOP_SIZE = 20         # toppings after the message (NOFRO, CIN...)
EDGE = 3              # tiny margin for "1/3" (left) and toppings (right)
BOTTOM_MARGIN = 10    # room under the drink line for the lowered sugar / Equal
MAX_LINE_H = 58       # ceiling for the instruction line (about 7 mm), so short orders are not huge
SUGAR_DROP = 8        # sugar / Equal sit this much below the line, like a subscript
BODY_BASE = 40         # instruction line is drawn at this size, then fitted
SEG_GAP = 7            # fixed space between items on the instruction line (~0.9 mm)
MIN_STRETCH = 1.30     # letters always at least 30% taller than normal
SUB_SCALE = 0.75       # sugar / Equal smaller...
SUB_DROP = 0.28        # ...and lowered

HERE = Path(__file__).resolve().parent
_FONT_DIRS = [HERE, HERE / "fonts", Path("/usr/share/fonts/truetype/dejavu")]


def _font_path(name: str) -> str:
    for d in _FONT_DIRS:
        p = d / name
        if p.exists():
            return str(p)
    raise RuntimeError(f"Font not found: {name}")


NAME_FONT = _font_path("DejaVuSans-Bold.ttf")
BODY_FONT = _font_path("DejaVuSansCondensed-Bold.ttf")
MSG_FONT = _font_path("DejaVuSans-Oblique.ttf")

MESSAGES = [
    "Have a great day!", "Enjoy your coffee!", "Make it a good one!", "You've got this!",
    "Enjoy every sip!", "Have a lovely day!", "Thanks for coming in!", "Brewed with care",
    "Made just for you", "Make today count!", "Keep shining!", "Today is yours!",
    "Go get 'em!", "Sip, smile, repeat", "Stay awesome!", "One sip at a time",
    "Good things are brewing", "You make our day!", "Enjoy the moment", "Fuel for great days",
    "Take a moment for you", "Here's to a good day", "Coffee and good vibes", "See you tomorrow!",
]

DB = HERE / "speedbar.sqlite3"
app = FastAPI(title="Speed Bar Square -> Star Label Engine", version=VERSION)


# ---------------------------------------------------------------- storage
@contextmanager
def db():
    """One short-lived connection: commit (or roll back) and always CLOSE it.

    `with sqlite3.connect(...)` only commits; it leaves the connection open. The printer polls every 2 seconds,
    so each poll left one open connection behind and the service passed its 512 MB about every 2.5 hours."""
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS processed_events(
            event_id TEXT PRIMARY KEY, created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS catalog_cache(
            key TEXT PRIMARY KEY, value TEXT, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS print_jobs(
            id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            line_uid TEXT NOT NULL,
            unit_index INTEGER NOT NULL,
            png BLOB NOT NULL,
            state TEXT NOT NULL DEFAULT 'READY',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            printed_at DATETIME,
            UNIQUE(order_id, line_uid, unit_index))""")


log = logging.getLogger("uvicorn.error")
HTTP: Optional[httpx.AsyncClient] = None       # one connection to Square, reused (no new TLS handshake per call)

# catalog loaded in memory at start-up and refreshed every few hours
CAT_NAMES: dict[str, str] = {}                 # category id -> upper-case name
ITEM_CATS: dict[str, set] = {}                 # item id -> category ids
VAR_ITEM: dict[str, str] = {}                  # variation id -> item id
MOD_LIST: dict[str, tuple] = {}                # modifier id -> (list id, list name)
CATALOG_LOADED_AT = 0.0
CATALOG_REFRESH_S = 3 * 3600

PRINTER = {"last_poll": 0.0, "status": ""}     # what the printer reported in its last poll
JOB_T: dict[str, tuple] = {}                   # job id -> (payment epoch, queued epoch), for timing logs


def client() -> httpx.AsyncClient:
    global HTTP
    if HTTP is None or HTTP.is_closed:
        HTTP = httpx.AsyncClient(timeout=12, limits=httpx.Limits(max_keepalive_connections=10, keepalive_expiry=300))
    return HTTP


async def load_catalog():
    global CAT_NAMES, ITEM_CATS, VAR_ITEM, MOD_LIST, CATALOG_LOADED_AT
    cats, item_cats, var_item, mod_list = {}, {}, {}, {}
    cursor, pages = None, 0
    while True:
        path = "/v2/catalog/list?types=ITEM,CATEGORY,MODIFIER_LIST"
        if cursor:
            path += f"&cursor={cursor}"
        data = await square_get(path)
        for o in data.get("objects") or []:
            t = o.get("type")
            if t == "CATEGORY":
                name = (o.get("category_data") or {}).get("name")
                if name:
                    cats[o["id"]] = name.strip().upper()
            elif t == "ITEM":
                idata = o.get("item_data") or {}
                ids = {c.get("id") for c in idata.get("categories") or [] if c.get("id")}
                if idata.get("category_id"):
                    ids.add(idata["category_id"])
                if (idata.get("reporting_category") or {}).get("id"):
                    ids.add(idata["reporting_category"]["id"])
                item_cats[o["id"]] = ids
                for v in idata.get("variations") or []:
                    var_item[v["id"]] = o["id"]
            elif t == "MODIFIER_LIST":
                ldata = o.get("modifier_list_data") or {}
                for m in ldata.get("modifiers") or []:
                    mod_list[m["id"]] = (o["id"], ldata.get("name", ""))
        cursor, pages = data.get("cursor"), pages + 1
        if not cursor or pages > 50:
            break
    CAT_NAMES, ITEM_CATS, VAR_ITEM, MOD_LIST = cats, item_cats, var_item, mod_list
    CATALOG_LOADED_AT = time.time()
    log.info("CATALOG loaded: %d items, %d variations, %d categories, %d modifiers",
             len(item_cats), len(var_item), len(cats), len(mod_list))


async def catalog_loop():
    while True:
        try:
            await load_catalog()
            await asyncio.sleep(CATALOG_REFRESH_S)
        except asyncio.CancelledError:
            raise
        except Exception as e:                  # never stop the service; try again in a minute
            log.warning("CATALOG load failed: %s", e)
            await asyncio.sleep(60)


def rss_mb() -> float:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS"):
                    return int(line.split()[1]) / 1024
    except Exception:
        pass
    return -1.0


async def mem_loop():
    """Every few minutes, log how much memory the service uses and, with MEM_TRACE, the lines of code holding most of it."""
    import gc
    import tracemalloc
    if MEM_TRACE:
        tracemalloc.start(1)
    while True:
        try:
            objs = gc.get_objects()
            conns = sum(1 for o in objs if isinstance(o, sqlite3.Connection))
            log.info("MEM: rss=%.0f MB, sqlite_connections=%d, objects=%d, tasks=%d",
                     rss_mb(), conns, len(objs), len(asyncio.all_tasks()))
            del objs
            if MEM_TRACE:
                cur, peak = tracemalloc.get_traced_memory()
                top = tracemalloc.take_snapshot().statistics("lineno")[:6]
                log.info("MEM python=%.0f MB; top: %s", cur / 1e6,
                         " | ".join(f"{t.traceback[0].filename.split('/')[-1]}:{t.traceback[0].lineno} {t.size / 1e6:.1f}MB x{t.count}"
                                    for t in top))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("MEM log failed: %s", e)
        await asyncio.sleep(MEM_LOG_S)


@app.on_event("startup")
async def startup():
    init_db()
    asyncio.create_task(mem_loop())
    if time.time() < TEST_UNTIL:
        queue_samples()
    if ACCESS_TOKEN:
        asyncio.create_task(catalog_loop())


@app.on_event("shutdown")
async def shutdown():
    if HTTP is not None:
        await HTTP.aclose()


def cache_get(key: str):
    with db() as conn:
        row = conn.execute("SELECT value FROM catalog_cache WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else None


def cache_set(key: str, value):
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO catalog_cache(key, value) VALUES (?,?)", (key, json.dumps(value)))


def event_seen(event_id: str) -> bool:
    with db() as conn:
        return bool(conn.execute("SELECT 1 FROM processed_events WHERE event_id=?", (event_id,)).fetchone())


def mark_event(event_id: str):
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO processed_events(event_id) VALUES (?)", (event_id,))


# ---------------------------------------------------------------- Square
def verify_square_signature(raw_body: bytes, signature: str) -> bool:
    if not WEBHOOK_SIGNATURE_KEY or not WEBHOOK_URL:
        return False
    digest = hmac.new(WEBHOOK_SIGNATURE_KEY.encode(), WEBHOOK_URL.encode() + raw_body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode("ascii"), signature or "")


def _headers():
    if not ACCESS_TOKEN:
        raise RuntimeError("SQUARE_ACCESS_TOKEN is not configured")
    return {"Authorization": f"Bearer {ACCESS_TOKEN}", "Square-Version": API_VERSION,
            "Content-Type": "application/json"}


async def square_get(path: str):
    r = await client().get(f"{SQUARE_BASE_URL}{path}", headers=_headers())
    r.raise_for_status()
    return r.json()


async def square_post(path: str, body: dict):
    r = await client().post(f"{SQUARE_BASE_URL}{path}", headers=_headers(), json=body)
    r.raise_for_status()
    return r.json()


async def catalog_object(object_id: str) -> dict:
    """Catalog object plus its related objects, cached."""
    key = f"obj:{object_id}"
    hit = cache_get(key)
    if hit is not None:
        return hit
    data = await square_get(f"/v2/catalog/object/{object_id}?include_related_objects=true")
    cache_set(key, data)
    return data


async def modifier_list(modifier_id: str) -> tuple[Optional[str], str]:
    """(modifier list id, modifier list name) for a modifier."""
    if modifier_id in MOD_LIST:                    # catalog already in memory: no call to Square
        return MOD_LIST[modifier_id]
    data = await catalog_object(modifier_id)
    mlid = ((data.get("object") or {}).get("modifier_data") or {}).get("modifier_list_id")
    if not mlid:
        return None, ""
    for rel in data.get("related_objects") or []:
        if rel.get("id") == mlid:
            return mlid, (rel.get("modifier_list_data") or {}).get("name", "")
    lst = await catalog_object(mlid)
    return mlid, ((lst.get("object") or {}).get("modifier_list_data") or {}).get("name", "")


async def item_categories(variation_id: str) -> set[str]:
    """Upper-case names of the categories of the item that owns this variation."""
    item_id = VAR_ITEM.get(variation_id) or (variation_id if variation_id in ITEM_CATS else None)
    if item_id and all(c in CAT_NAMES for c in ITEM_CATS.get(item_id, ())):
        return {CAT_NAMES[c] for c in ITEM_CATS[item_id]}
    data = await catalog_object(variation_id)
    obj = data.get("object") or {}
    item = None
    if obj.get("type") == "ITEM":
        item = obj
    else:
        item_id = (obj.get("item_variation_data") or {}).get("item_id")
        for rel in data.get("related_objects") or []:
            if rel.get("id") == item_id:
                item = rel
        if item is None and item_id:
            item = (await catalog_object(item_id)).get("object") or {}
    idata = (item or {}).get("item_data") or {}
    ids = [c.get("id") for c in idata.get("categories") or [] if c.get("id")]
    if idata.get("category_id"):
        ids.append(idata["category_id"])
    if (idata.get("reporting_category") or {}).get("id"):
        ids.append(idata["reporting_category"]["id"])
    names = set()
    for cid in dict.fromkeys(ids):
        cobj = (await catalog_object(cid)).get("object") or {}
        name = (cobj.get("category_data") or {}).get("name")
        if name:
            names.add(name.strip().upper())
    return names


async def customer_name(order: dict) -> str:
    if order.get("ticket_name"):
        return str(order["ticket_name"]).strip().upper()
    for f in order.get("fulfillments") or []:
        for key in ("pickup_details", "delivery_details", "shipment_details", "in_store_details"):
            name = ((f.get(key) or {}).get("recipient") or {}).get("display_name")
            if name:
                return str(name).strip().upper()
    if order.get("customer_id"):
        try:
            c = (await square_get(f"/v2/customers/{order['customer_id']}")).get("customer") or {}
            name = c.get("given_name") or c.get("nickname") or c.get("family_name")
            if name:
                return str(name).strip().upper()
        except Exception:
            pass
    return ""


# ---------------------------------------------------------------- abbreviations
def norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().upper())


FILL = {"3/4 FULL": "¾", "1/2 FULL": "½"}
STRENGTH = {"STRONG": "ST", "WEAK": "W", "ST": "ST", "W": "W"}   # "SB Temporal" uses ST / W
SYRUP = {"CARAMEL": "C", "VANILLA": "V", "HAZELNUT": "HZ", "C": "C", "V": "V", "HZ": "HZ"}
# toppings / froth: small, raised, just left of the drink
TOPPINGS = {"NO CHOCO ON TOP": "NOC", "EXTRA CHOCO ON TOP": "XCHOC", "CHOCO ON TOP": "CHOC",
            "CINNAMON ON TOP": "CIN", "NO FROTH": "NOFRO", "EXTRA FROTH": "XFRO"}
SUP_SCALE = 0.45       # toppings: about the size of WARM
DECAF = {"DECAF", "D"}
MILK = {"SKIM": "S", "ALMOND": "A", "OAT": "O", "SOY": "SOY", "LACTOSE FREE": "Z",
        "LEMON": "LEMON", "WATER": "WATER"}
TEMP = {"WARM": "WARM", "ICED / CUP": "ICED", "ICED": "ICED"}
# a dash of milk (list "SB Dash Milk/Water": teas, long black, espresso) prints small
DASH = {"FULL CREAM": "M", "SKIM": "SM", "SOY": "SOY M", "OAT": "O M", "ALMOND": "A M",
        "LACTOSE FREE": "Z M", "LEMON": "LEMON", "WATER": "WATER"}
DASH_SIZE = 22          # same size as WARM
EXTRA_HOT = {"! EXTRA HOT", "EXTRA HOT", "!"}
EXTRAS = {"NO LID / BYO": "BYO", "HERE": "HERE"}
SWEET_RE = re.compile(r"^(1/2|\d+)\s*(SUGARS?|EQUALS?|HONEY)$")
SIZE_WORDS = {"REG", "REGULAR", "LARGE", "LRG", "SMALL", "SML", "SM", "LG"}
# order matters: first match wins
DRINKS = [
    ("ENGLISH BREAKFAST", "EBT"), ("GREEN TEA", "GT"), ("PEPPERMINT", "PPT"), ("CHAMOMILE", "CHAMOT"),
    ("EARL GREY", "EGT"), ("LEMONGRASS", "LGT"), ("MACCHIATO", "MAC"),
    ("HOT CHOCOLATE", "HC"), ("CHAI", "CHAI"), ("MATCHA", "MATCHA"), ("MASALA", "MASALA"), ("MOCHA", "MOCHA"),
    ("FLAT WHITE", "F"), ("FW", "F"), ("CAPPUCCINO", "C"), ("CAPUCCINO", "C"), ("CAP", "C"),
    ("LATTE", "L"), ("PICCOLO", "PL"), ("LONG BLACK", "LB"), ("LB", "LB"),
    ("ESPRESSO", "SB"), ("SHORT BLACK", "SB"),
]


KNOWN_HOT = {code for _, code in DRINKS}


def drink_code(item_name: str, variation_name: str = "") -> tuple[str, bool]:
    """(drink code, iced?) from the Square item name."""
    words = [w for w in re.split(r"[\s()]+", norm(item_name)) if w and w not in SIZE_WORDS]
    iced = bool(words) and words[0] == "ICED"
    if iced:
        words = words[1:]
    text = " ".join(words)
    for key, code in DRINKS:
        if re.search(rf"(^|\s){re.escape(key)}(\s|$)", text):
            return code, iced
    return text, iced


def build_label(item: dict, mods: list[dict]) -> tuple[list[dict], Optional[str], list[str]]:
    """Segments for line 3, WARM/ICED, and extras for line 4.
    mods: [{"name": str, "list_name": str, "is_milk": bool}]"""
    fill, strength = None, None
    milks, syrups, sweets, extras, tops, dashes = [], [], [], [], [], []
    decaf = extra_hot = False
    temp = None

    code, iced = drink_code(item.get("name") or "", item.get("variation_name") or "")
    if iced:
        temp = "ICED"

    for m in mods:
        n = norm(m["name"])
        if not n:
            continue
        if n in FILL:
            fill = FILL[n]
        elif n in STRENGTH:
            strength = STRENGTH[n]
        elif n in DECAF:
            decaf = True
        elif n in SYRUP:
            syrups.append(SYRUP[n])
        elif n in TOPPINGS:
            tops.append(TOPPINGS[n])
        elif n in TEMP:
            temp = TEMP[n]
        elif n in EXTRA_HOT:
            extra_hot = True
        elif "DASH" in norm(m.get("list_name")) and n in DASH:
            dashes.append(DASH[n])        # a dash of milk always shows, even full cream ("M")
        elif n == "FULL CREAM":
            pass
        elif n in MILK:
            milks.append(MILK[n])
        elif m.get("is_milk"):
            milks.append(n)
        elif SWEET_RE.match(n):
            qty, kind = SWEET_RE.match(n).groups()
            qty = "½" if qty == "1/2" else qty
            sweets.append(qty + ("" if kind.startswith("SUGAR") else "eq" if kind.startswith("EQUAL") else "H"))
        else:
            extras.append(EXTRAS.get(n, n))

    if "DOUBLE ESPRESSO" in norm(item.get("name")):
        strength = strength or "ST"     # a double espresso is written ST SB

    segs = []
    if fill:
        segs.append({"text": fill})
    if strength:
        segs.append({"text": strength})
    for mk in milks:
        segs.append({"text": mk, "milk": True})
    for dk in dashes:
        segs.append({"text": dk, "milk": dk not in ("LEMON", "WATER"), "dash": True})
    for s in syrups:
        segs.append({"text": s})
    if decaf:
        segs.append({"text": "D", "underline": True})
    if code:
        segs.append({"text": code})
    if extra_hot:
        segs.append({"text": "!"})
    for s in sweets:
        segs.append({"text": s, "sub": True})
    note = norm(item.get("note"))
    if note:
        extras.append(note[:30])
    return segs, temp, extras, tops


# ---------------------------------------------------------------- rendering
def _f(path, size):
    return ImageFont.truetype(path, max(6, int(size)))


def _seg_box(draw, seg, size):
    """font, width, top, bottom (relative to baseline), pad."""
    if seg.get("text") == "Ⓩ":
        f = _f(BODY_FONT, size)
        l, t, r, b = draw.textbbox((0, 0), "Z", font=f, anchor="ls")
        cap = b - t
        rad = cap * 0.62
        pad = max(2, size // 18)
        w = int(2 * rad) + 2 * pad + 2
        return f, w, int(-(cap / 2) - rad), int(-(cap / 2) + rad), pad
    scale = SUB_SCALE if seg.get("sub") else SUP_SCALE if seg.get("sup") else 1
    f = _f(BODY_FONT, size * scale)
    l, t, r, b = draw.textbbox((0, 0), seg["text"], font=f, anchor="ls")
    pad = max(2, size // 18) if seg.get("milk") else 0
    if seg.get("sup"):
        cap_top = draw.textbbox((0, 0), "C", font=_f(BODY_FONT, size), anchor="ls")[1]
        lift = cap_top - t           # raise it so its top lines up with the capitals
        return f, (r - l), t + lift, b + lift, 0
    return f, (r - l) + 2 * pad, t, b, pad


def _seg_images(segs, size):
    scratch = ImageDraw.Draw(Image.new("L", (10, 10), 255))
    asc = desc = 0
    boxes = []
    for s in segs:
        f, w, t, b, pad = _seg_box(scratch, s, size)
        drop = int(size * SUB_DROP) if s.get("sub") else 0
        asc = max(asc, -t + pad)
        desc = max(desc, b + pad + drop)
        if s.get("underline"):             # room for the decaf underline
            desc = max(desc, max(2, size // 12) + max(2, size // 14) + 1)
        boxes.append((s, f, w, t, b, pad, drop))
    h = asc + desc + 1
    out = []
    for s, f, w, t, b, pad, drop in boxes:
        im = Image.new("L", (max(1, w), h), 255)
        d = ImageDraw.Draw(im)
        if s.get("text") == "Ⓩ":
            d.rectangle([0, asc + t - pad, w - 1, asc + b + pad], fill=0)
            cy = asc + (t + b) / 2
            rad = (b - t) / 2
            cx = w / 2
            lw = max(2, size // 12)
            d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=255, width=lw)
            zf = _f(BODY_FONT, size * 0.62)
            d.text((cx, cy), "Z", font=zf, fill=255, anchor="mm")
        elif s.get("milk"):
            d.rectangle([0, asc + t - pad, w - 1, asc + b + pad], fill=0)
            d.text((pad, asc), s["text"], font=f, fill=255, anchor="ls")
        elif s.get("sup"):
            lift = t - d.textbbox((0, 0), s["text"], font=f, anchor="ls")[1]
            d.text((0, asc + lift), s["text"], font=f, fill=0, anchor="ls")
        else:
            d.text((0, asc + drop), s["text"], font=f, fill=0, anchor="ls")
            if s.get("underline"):
                th = max(2, size // 14)
                uy = asc + drop + max(2, size // 12)
                d.rectangle([0, uy, w - 1, uy + th - 1], fill=0)
        out.append(im)
    return out, h, asc


def render_label(name: str, message: str, segs: list[dict], temp: Optional[str] = None,
                 extras: Optional[list[str]] = None, count: Optional[str] = None,
                 tops: Optional[list[str]] = None) -> bytes:
    """Compact label, three lines (the printer adds about 8.5 mm of blank paper on its own):
    Line 1: "2/3" small at the left edge, name centred.
    Line 2: message, always centred on the full width.
    Line 3: drink instructions, fixed height.
    WARM / ICED and the extras / toppings (HERE, BYO, NOFRO, CIN...) have no fixed place: each one goes to the
    empty space that is free, in this order:
      WARM / ICED       -> drink line (right, then left; the drink line moves aside if that makes room)
                           -> message line -> name line.
      extras / toppings -> the side OPPOSITE to WARM / ICED first: message line -> drink line -> name line,
                           then the same side.
    Last resorts: the name gets narrower to make room beside it; only then the message is dropped for the extras."""
    W = PRINT_WIDTH
    GAP = 10                               # clear space between a floating item and the centred text
    img = Image.new("L", (W, LABEL_HEIGHT), 255)
    d = ImageDraw.Draw(img)

    def box(text, font):
        l, t, r, b = d.textbbox((0, 0), text, font=font, anchor="ls")
        return l, t, r, b, r - l

    # ---- line 1: count + name (geometry)
    rl, rt, rr, rb = d.textbbox((0, 0), "JAMIE", font=_f(NAME_FONT, NAME_MAX), anchor="ls")
    name_base = TOP_MARGIN - rt
    y = name_base + rb
    count_w = 0
    if count:
        cf = _f(BODY_FONT, COUNT_SIZE)
        cl, ct, cr, cb, cw = box(count, cf)
        d.text((-cl, TOP_MARGIN - ct), count, font=cf, fill=0, anchor="ls")
        count_w = cw + 6

    def fit_name(room):
        size = NAME_MAX
        while size > 16 and box(name, _f(NAME_FONT, size))[4] > room:
            size -= 1
        return _f(NAME_FONT, size)

    nf = fit_name(W - 2 * count_w) if name else None
    name_w = box(name, nf)[4] if name else 0

    # ---- line 2: message (geometry)
    mf = _f(MSG_FONT, MSG_SIZE)
    if message:
        while mf.size > 12 and box(message, mf)[4] > W:
            mf = _f(MSG_FONT, mf.size - 1)
    msg_w = box(message, mf)[4] if message else 0
    ml, mt, mr, mb = d.textbbox((0, 0), "Hg", font=_f(MSG_FONT, MSG_SIZE), anchor="ls")
    msg_base = y + MSG_GAP - mt
    y = msg_base + mb

    # ---- line 3: drink (geometry)
    top = y + BODY_GAP
    slot = max(20, LABEL_HEIGHT - BOTTOM_MARGIN - top)
    line_h = min(slot, MAX_LINE_H)
    top = top + (slot - line_h) // 2
    main = [s_ for s_ in segs if not s_.get("sub")]
    sugar = " ".join(s_["text"] for s_ in segs if s_.get("sub"))
    sf = _f(BODY_FONT, TEMP_SIZE)
    sb = d.textbbox((0, 0), sugar, font=sf, anchor="ls") if sugar else None
    sugar_w = (sb[2] - sb[0]) + SEG_GAP if sugar else 0
    ims, widths, small, small_w = [], [], {}, 0
    baseline = top + line_h
    if main:
        stretch = [s_ for s_ in main if not s_.get("dash")]
        small = {id(s_): _seg_images([s_], DASH_SIZE) for s_ in main if s_.get("dash")}
        small_w = sum(v[0][0].width for v in small.values())
        if stretch:
            ims, h0, asc0 = _seg_images(stretch, BODY_BASE)
            sy = line_h / h0
            natural = sum(im.width for im in ims)
            room = W - SEG_GAP * (len(main) - 1) - sugar_w - small_w
            sx = min(sy / MIN_STRETCH, room / natural)
            widths = [max(1, int(round(im.width * sx))) for im in ims]
            baseline = top + int(round(asc0 * sy))
        else:
            baseline = top + int(line_h * 0.7)
        drink_w = sum(widths) + small_w + SEG_GAP * (len(main) - 1) + sugar_w
    else:
        drink_w = sugar_w

    # ---- floating items: find the free space
    tf = _f(BODY_FONT, TEMP_SIZE)
    tpf = _f(BODY_FONT, TOP_SIZE)
    side_text = " ".join(list(extras or []) + list(tops or []))
    centred = {1: name_w, 2: msg_w, 3: drink_w}
    left_fixed = {1: count_w, 2: 0, 3: 0}          # the count already sits at the left of line 1
    used = {(n, sd): 0 for n in (1, 2, 3) for sd in ("L", "R")}
    placed = []                                     # (text, font, line, side)

    def free(line, sd):
        """Width still empty on that side of a line while its text stays centred on the full width."""
        cw_ = centred[line]
        if cw_ == 0:                               # nothing centred there: the whole line, minus what is used
            other = "L" if sd == "R" else "R"
            return W - left_fixed[line] - used[(line, other)] - used[(line, sd)]
        half = (W - cw_) // 2 - GAP
        if sd == "L":
            half -= left_fixed[line]
        return half - used[(line, sd)]

    def try_place(text, font, order):
        w = box(text, font)[4]
        for line, sd in order:
            if w <= free(line, sd):
                used[(line, sd)] += w + 6
                placed.append((text, font, line, sd))
                return sd
        sd3 = next((sd for line, sd in order if line == 3), None)
        if sd3 and drink_w + GAP + w + used[(3, "L")] + used[(3, "R")] <= W:
            used[(3, sd3)] += w + 6                 # the drink line moves aside when the total room is enough
            placed.append((text, font, 3, sd3))
            return sd3
        return None

    def beside_name(text, font, sd):
        """Last empty place: beside the name, which gets narrower (never below 20 px)."""
        w = box(text, font)[4]
        room = W - count_w - used[(1, "L")] - used[(1, "R")] - (w + 6) - 4
        if name and box(name, _f(NAME_FONT, 20))[4] > room:
            return False
        if not name and room < 0:
            return False
        used[(1, sd)] += w + 6
        placed.append((text, font, 1, sd))
        return True

    narrow_name = False
    temp_side = "R"
    if temp:
        temp_side = try_place(temp, tf, [(3, "R"), (3, "L"), (2, "R"), (2, "L"), (1, "R"), (1, "L")])
        if not temp_side:
            temp_side = "R"
            beside_name(temp, tf, "R") or placed.append((temp, tf, 1, "R"))
            narrow_name = True
    if side_text:
        while tpf.size > 12 and box(side_text, tpf)[4] > W:
            tpf = _f(BODY_FONT, tpf.size - 1)
        a = "L" if temp_side == "R" else "R"        # the extras look for ANOTHER empty place: the opposite side first
        b = "R" if a == "L" else "L"
        if not try_place(side_text, tpf, [(2, a), (3, a), (1, a), (2, b), (3, b), (1, b)]):
            if beside_name(side_text, tpf, a) or beside_name(side_text, tpf, b):
                narrow_name = True
            else:                                   # nothing empty: no message, the extras take its line
                message, msg_w, centred[2] = "", 0, 0
                placed.append((side_text, tpf, 2, a))
                used[(2, a)] += box(side_text, tpf)[4] + 6

    # ---- draw line 1
    if name:
        if narrow_name:
            lo, hi = count_w + used[(1, "L")], W - used[(1, "R")]
            nf = fit_name(hi - lo - 4)
            nl, nt, nr, nb, nw = box(name, nf)
            d.text((lo + (hi - lo - nw) // 2 - nl, name_base), name, font=nf, fill=0, anchor="ls")
        else:
            nl, nt, nr, nb, nw = box(name, nf)
            d.text(((W - nw) // 2 - nl, name_base), name, font=nf, fill=0, anchor="ls")

    # ---- draw line 2: the message is always centred on the full width
    if message:
        l_, t_, r_, b_, w_ = box(message, mf)
        d.text(((W - w_) // 2 - l_, msg_base), message, font=mf, fill=0, anchor="ls")

    # ---- draw line 3
    resL, resR = used[(3, "L")], used[(3, "R")]
    x = (W - drink_w) // 2
    if x < resL + (GAP if resL else 0) or x + drink_w > W - resR - (GAP if resR else 0):
        lo = resL + (GAP if resL else 0)            # not enough room when centred: centre in what is left
        hi = W - resR - (GAP if resR else 0)
        x = lo + max(0, (hi - lo - drink_w) // 2)
    if main:
        big = iter(zip(ims, widths))
        for s_ in main:
            if s_.get("dash"):
                (sim,), _, sasc = small[id(s_)]
                img.paste(sim, (x, baseline - sasc))
                x += sim.width + SEG_GAP
            else:
                im, w = next(big)
                img.paste(im.resize((w, line_h), Image.LANCZOS), (x, top))
                x += w + SEG_GAP
        if sugar:
            d.text((x - sb[0], baseline + SUGAR_DROP), sugar, font=sf, fill=0, anchor="ls")
    elif sugar:
        d.text((x - sb[0], top + line_h // 2), sugar, font=sf, fill=0, anchor="ls")

    # ---- draw the floating items
    bases = {1: name_base, 2: msg_base, 3: baseline}
    edge = {(n, sd): 0 for n in (1, 2, 3) for sd in ("L", "R")}
    for text, font, line, sd in placed:
        l_, t_, r_, b_, w_ = box(text, font)
        if sd == "R":
            xx = W - edge[(line, "R")] - w_ - l_
        else:
            xx = left_fixed[line] + edge[(line, "L")] - l_
        d.text((xx, bases[line]), text, font=font, fill=0, anchor="ls")
        edge[(line, sd)] += w_ + 6

    buf = io.BytesIO()
    img.convert("1", dither=Image.NONE).save(buf, format="PNG")
    return buf.getvalue()


def render_calibration(height: int) -> bytes:
    """Corner-test label: letters and a 1-dot line touching every edge of the image, to see on paper
    what the printer really prints and how long the cut label is for a given height in dots."""
    height = max(60, min(int(height), 400))
    w = PRINT_WIDTH
    img = Image.new("L", (w, height), 255)
    d = ImageDraw.Draw(img)
    f = _f(BODY_FONT, 20)

    def put(text, left=None, right=None, top=None, bottom=None):
        l, t, r, b = d.textbbox((0, 0), text, font=f, anchor="ls")
        x = -l if left is not None else (right - r + 1)
        y = (top - t) if top is not None else (bottom - b + 1)
        d.text((x, y), text, font=f, fill=0, anchor="ls")
        return b - t

    row = put("AA", left=0, top=0)
    put("BB", right=w - 1, top=0)
    put("A", left=0, top=row + 3)
    put("B", right=w - 1, top=row + 3)
    put("DD", left=0, bottom=height - 1)
    put("DD", right=w - 1, bottom=height - 1)
    put("D", left=0, bottom=height - 1 - row - 3)
    put("D", right=w - 1, bottom=height - 1 - row - 3)

    # 1-dot lines on the four edges, broken in the middle so the letters stay readable
    for x0, x1 in ((w // 3, 2 * w // 3),):
        d.line((x0, 0, x1, 0), fill=0)
        d.line((x0, height - 1, x1, height - 1), fill=0)
    d.line((0, height // 3, 0, 2 * height // 3), fill=0)
    d.line((w - 1, height // 3, w - 1, 2 * height // 3), fill=0)

    label = f"{height} = {height / 8:.1f}mm"
    cf = _f(BODY_FONT, 18)
    l, t, r, b = d.textbbox((0, 0), label, font=cf, anchor="ls")
    d.text(((w - (r - l)) // 2 - l, (height - (b - t)) // 2 - t), label, font=cf, fill=0, anchor="ls")

    buf = io.BytesIO()
    img.convert("1", dither=Image.NONE).save(buf, format="PNG")
    return buf.getvalue()


def queue_calibration(height: int):
    with db() as conn:
        conn.execute("INSERT INTO print_jobs(id, order_id, line_uid, unit_index, png, state) VALUES (?,?,?,?,?,'READY')",
                     (str(uuid.uuid4()), f"cal-{uuid.uuid4()}", "cal", 1, render_calibration(height)))
    log.info("CALIBRATION label queued: %d dots", height)


# ---------------------------------------------------------------- orders -> jobs
async def labels_for_order(order: dict) -> list[dict]:
    """Every label of an order, without queueing: [{line_uid, qty, png, why}]."""
    if LOCATION_ID and order.get("location_id") != LOCATION_ID:
        return []
    items = order.get("line_items") or []
    var_ids = list({it["catalog_object_id"] for it in items
                    if it.get("catalog_object_id") and it.get("item_type") != "CUSTOM_AMOUNT"})
    mod_ids = list({m["catalog_object_id"] for it in items for m in it.get("modifiers") or []
                    if m.get("catalog_object_id")})

    async def safe(coro):
        try:
            return await coro
        except Exception as e:                    # a failed lookup is handled per item below
            return e

    # all lookups at the same time instead of one after another
    res = await asyncio.gather(customer_name(order), *[safe(item_categories(v)) for v in var_ids],
                               *[safe(modifier_list(m)) for m in mod_ids])
    name = res[0]
    cats_by_var = dict(zip(var_ids, res[1:1 + len(var_ids)]))
    list_by_mod = dict(zip(mod_ids, res[1 + len(var_ids):]))
    out = []
    for item in items:
        line_uid = item.get("uid") or str(uuid.uuid4())
        qty = max(1, int(float(item.get("quantity", "1") or 1)))
        cat_id = item.get("catalog_object_id")
        custom = item.get("item_type") == "CUSTOM_AMOUNT" or not cat_id

        if custom:
            note = norm(item.get("note")) or (norm(item.get("name")) if norm(item.get("name")) not in ("", "CUSTOM AMOUNT") else "")
            if not note or drink_code(note)[0] not in KNOWN_HOT:
                continue                      # custom amount: label only if its note names a hot drink
            segs, temp, extras, tops = [{"text": note[:24]}], None, [], []
        else:
            if LABEL_CATEGORIES:
                cats = cats_by_var.get(cat_id)
                if isinstance(cats, set):
                    if not (cats & LABEL_CATEGORIES):
                        continue              # food, cold drinks, etc.
                elif drink_code(item.get("name") or "")[0] not in KNOWN_HOT:
                    continue                  # catalog lookup failed: print only known hot drink names
            mods = []
            for m in item.get("modifiers") or []:
                list_name, is_milk = "", False
                found = list_by_mod.get(m.get("catalog_object_id"))
                if isinstance(found, tuple):
                    mlid, list_name = found
                    is_milk = mlid in MILK_MODIFIER_LIST_IDS
                mods.append({"name": m.get("name") or "", "list_name": list_name, "is_milk": is_milk})
            segs, temp, extras, tops = build_label(item, mods)
        out.append({"line_uid": line_uid, "qty": qty, "name": name, "segs": segs, "temp": temp, "extras": extras,
                    "tops": tops})
    return out


def label_units(labs: list[dict]):
    """One entry per printed label, with "k/N" when the order (same bill) has more than one drink."""
    total = sum(l["qty"] for l in labs)
    k = 0
    for lab in labs:
        for unit in range(1, lab["qty"] + 1):
            k += 1
            yield lab, unit, (f"{k}/{total}" if total > 1 else None)


async def make_jobs_from_order(order: dict, pay_epoch: Optional[float] = None) -> int:
    """Queue the labels of an order; returns how many new labels were queued."""
    new = 0
    for lab, unit, count in label_units(await labels_for_order(order)):
        png = render_label(lab["name"], random.choice(MESSAGES), lab["segs"], lab["temp"], lab["extras"], count,
                           lab.get("tops"))
        job_id = str(uuid.uuid4())
        with db() as conn:
            added = conn.execute(
                "INSERT OR IGNORE INTO print_jobs(id, order_id, line_uid, unit_index, png, state) VALUES (?,?,?,?,?,'READY')",
                (job_id, order.get("id", ""), lab["line_uid"], unit, png)).rowcount
        if added:
            new += 1
            JOB_T[job_id] = (pay_epoch, time.time())
    return new


def payment_epoch(payment: dict) -> Optional[float]:
    ts = payment.get("created_at")
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() if ts else None
    except ValueError:
        return None


def payment_age_minutes(payment: dict) -> float:
    t = payment_epoch(payment)
    return (time.time() - t) / 60 if t else 0.0


def order_has_jobs(order_id: str) -> bool:
    with db() as conn:
        return bool(conn.execute("SELECT 1 FROM print_jobs WHERE order_id=? LIMIT 1", (order_id,)).fetchone())


@app.post("/square/webhook")
async def square_webhook(request: Request):
    raw = await request.body()
    if not verify_square_signature(raw, request.headers.get("x-square-hmacsha256-signature", "")):
        raise HTTPException(status_code=403, detail="Invalid Square signature")
    payload = json.loads(raw)
    event_id = payload.get("event_id")
    if not event_id:
        return {"ok": True}
    if event_seen(event_id):
        return {"ok": True, "duplicate": True}

    typ = payload.get("type")
    payment = (((payload.get("data") or {}).get("object") or {}).get("payment") or {})
    if typ in ("payment.created", "payment.updated") and payment.get("status") == "COMPLETED":
        if LOCATION_ID and payment.get("location_id") != LOCATION_ID:
            mark_event(event_id)
            return {"ok": True, "ignored_location": True}
        if payment_age_minutes(payment) > MAX_PAYMENT_AGE_MIN:
            mark_event(event_id)
            return {"ok": True, "ignored_old": True}
        order_id = payment.get("order_id")
        pay_key = f"pay:{payment.get('id')}"
        # Square notifies each payment twice (created + updated): do the work only once
        if event_seen(pay_key) or (order_id and order_has_jobs(order_id)):
            mark_event(event_id)
            return {"ok": True, "duplicate": True}
        if order_id:
            t0 = time.time()
            order = (await square_get(f"/v2/orders/{order_id}")).get("order") or {}
            pay_t = payment_epoch(payment)
            n = await make_jobs_from_order(order, pay_t)
            log.info("SALE %s: %d label(s) queued in %d ms; %.1f s after payment",
                     (order_id or "")[-6:], n, (time.time() - t0) * 1000, (time.time() - pay_t) if pay_t else -1)
        mark_event(pay_key)
    mark_event(event_id)
    return {"ok": True}


# ---------------------------------------------------------------- CloudPRNT
def printer_allowed(request: Request):
    if not STAR_PRINTER_MAC:
        return True
    mac = (request.headers.get("x-star-mac") or request.query_params.get("mac") or "").lower().replace("-", ":")
    return mac == STAR_PRINTER_MAC


def _token(request: Request):
    return (request.headers.get("x-star-token") or request.query_params.get("token")
            or request.query_params.get("jobToken"))


@app.post("/cloudprnt")
async def cloudprnt_poll(request: Request):
    if not printer_allowed(request):
        raise HTTPException(status_code=401, detail="Unknown printer")
    try:
        body = await request.json()
        PRINTER["status"] = unquote(str(body.get("statusCode", "")))
    except Exception:
        pass
    PRINTER["last_poll"] = time.time()
    with db() as conn:
        job = conn.execute("SELECT id FROM print_jobs WHERE state='READY' ORDER BY created_at ASC LIMIT 1").fetchone()
    if not job:
        return {"jobReady": False}
    return {"jobReady": True, "mediaTypes": ["image/png"], "jobToken": job["id"], "deleteMethod": "DELETE"}


@app.get("/cloudprnt")
async def cloudprnt_get(request: Request):
    if not printer_allowed(request):
        raise HTTPException(status_code=401, detail="Unknown printer")
    token = _token(request)
    if not token:
        raise HTTPException(status_code=404, detail="No job token")
    with db() as conn:
        row = conn.execute("SELECT png FROM print_jobs WHERE id=? AND state IN ('READY','SENT')", (token,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Job not found")
        conn.execute("UPDATE print_jobs SET state='SENT' WHERE id=?", (token,))
    return Response(content=row["png"], media_type="image/png")


@app.delete("/cloudprnt")
async def cloudprnt_delete(request: Request):
    if not printer_allowed(request):
        raise HTTPException(status_code=401, detail="Unknown printer")
    token = _token(request)
    if token:
        with db() as conn:
            conn.execute("UPDATE print_jobs SET state='PRINTED', printed_at=CURRENT_TIMESTAMP WHERE id=?", (token,))
        t = JOB_T.pop(token, None)
        if t:
            pay_t, queued_t = t
            log.info("PRINTED: %.1f s after payment (%.1f s waiting for the printer)",
                     (time.time() - pay_t) if pay_t else -1, time.time() - queued_t)
    return Response(status_code=200)


# ---------------------------------------------------------------- status and tools
@app.get("/health")
def health():
    with db() as conn:
        ready = conn.execute("SELECT COUNT(*) c FROM print_jobs WHERE state='READY'").fetchone()["c"]
    since = round(time.time() - PRINTER["last_poll"]) if PRINTER["last_poll"] else None
    return {"ok": True, "ready_jobs": ready, "rss_mb": round(rss_mb()), "width_dots": PRINT_WIDTH, "label_height_dots": LABEL_HEIGHT,
            "version": VERSION,
            "printer_online": since is not None and since < 30,
            "printer_last_poll_s": since,
            "printer_status": PRINTER["status"],
            "catalog_loaded_min_ago": round((time.time() - CATALOG_LOADED_AT) / 60) if CATALOG_LOADED_AT else None}


SAMPLE = [{"text": "¾"}, {"text": "ST"}, {"text": "SOY", "milk": True}, {"text": "C"},
          {"text": "D", "underline": True}, {"text": "C"}, {"text": "3", "sub": True}]


SAMPLE_LABELS = [   # name, message, instructions, WARM/ICED, extras, count, toppings
    ("JAMIE", "Have a great day!", [{"text": "F"}], None, None, None, None),
    ("JAMIE", "Enjoy your coffee!", SAMPLE, "WARM", ["HERE"], None, None),
    ("CHRISTOPHER", "Make it a good one!", [{"text": "SOY", "milk": True}, {"text": "L"}, {"text": "2", "sub": True}],
     "ICED", None, "2/3", None),
    ("MARIA", "You've got this!", [{"text": "C"}, {"text": "!"}], "WARM", ["HERE", "BYO"], "1/3", ["NOC", "CIN"]),
]


def queue_samples():
    with db() as conn:
        for i, lab in enumerate(SAMPLE_LABELS, 1):
            conn.execute("INSERT INTO print_jobs(id, order_id, line_uid, unit_index, png, state) VALUES (?,?,?,?,?,'READY')",
                         (str(uuid.uuid4()), f"sample-{uuid.uuid4()}", "sample", i, render_label(*lab)))
    log.info("SAMPLE labels queued: %d", len(SAMPLE_LABELS))


@app.get("/preview")
def preview(name: str = "JAMIE", msg: str = "Have a great day!", temp: str = "WARM", count: str = ""):
    return Response(content=render_label(name.upper(), msg, SAMPLE, temp or None, None, count or None),
                    media_type="image/png")


def _admin(key: str):
    if not ADMIN_KEY or not hmac.compare_digest(key or "", ADMIN_KEY):
        raise HTTPException(status_code=403, detail="Forbidden")


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>body{{font-family:-apple-system,Segoe UI,sans-serif;max-width:560px;margin:40px auto;padding:0 16px;color:#222}}
h1{{font-size:22px}} img{{border:1px solid #bbb;border-radius:6px;image-rendering:pixelated;width:320px;margin:6px 0}}
.o{{margin:18px 0;padding-top:10px;border-top:1px solid #ddd}}</style></head><body>{body}</body></html>""")


@app.get("/admin/clear")
def admin_clear(key: str = ""):
    """Empty the print queue (marks waiting labels as printed)."""
    _admin(key)
    with db() as conn:
        n = conn.execute("UPDATE print_jobs SET state='PRINTED', printed_at=CURRENT_TIMESTAMP "
                         "WHERE state IN ('READY','SENT')").rowcount
    return _page("Queue cleared", f"<h1>Queue cleared</h1><p>{n} label(s) removed. New sales will print as usual.</p>")


@app.get("/admin/test")
def admin_test(key: str = ""):
    """Queue one sample label."""
    _admin(key)
    png = render_label("TEST", random.choice(MESSAGES), SAMPLE, "WARM", ["HERE"])
    with db() as conn:
        conn.execute("INSERT INTO print_jobs(id, order_id, line_uid, unit_index, png, state) VALUES (?,?,?,?,?,'READY')",
                     (str(uuid.uuid4()), f"test-{uuid.uuid4()}", "test", 1, png))
    return _page("Test label", "<h1>Test label queued</h1><p>It should print within a few seconds.</p>")


@app.get("/admin/calibrate")
def admin_calibrate(key: str = "", h: int = 195):
    """Queue one corner-test label of the given height in dots."""
    _admin(key)
    queue_calibration(h)
    return _page("Calibration label", f"<h1>Calibration label queued</h1><p>{h} dots.</p>")


@app.get("/admin/recent")
async def admin_recent(key: str = "", n: int = 8):
    """Show the labels the last orders would produce. Prints nothing."""
    _admin(key)
    body = {"location_ids": [LOCATION_ID], "limit": max(1, min(n, 20)),
            "query": {"filter": {"state_filter": {"states": ["OPEN", "COMPLETED"]}},
                      "sort": {"sort_field": "CREATED_AT", "sort_order": "DESC"}}}
    orders = (await square_post("/v2/orders/search", body)).get("orders") or []
    html = [f"<h1>Last {len(orders)} orders</h1><p>Preview only, nothing is printed.</p>"]
    for o in orders:
        items = ", ".join(f"{li.get('quantity')} × {li.get('name') or li.get('item_type')} "
                          f"{li.get('variation_name') or ''} [{'; '.join(m.get('name', '') for m in li.get('modifiers') or [])}]"
                          for li in o.get("line_items") or [])
        labs = await labels_for_order(o)
        imgs = "".join(
            f'<img src="data:image/png;base64,{base64.b64encode(render_label(l["name"], "Have a great day!", l["segs"], l["temp"], l["extras"], c, l.get("tops"))).decode()}">'
            for l, _, c in label_units(labs)) or "<p><i>no label</i></p>"
        html.append(f'<div class="o"><b>{(o.get("created_at") or "")[:16]} {o.get("state", "")}</b><br><small>{items}</small><br>{imgs}</div>')
    return _page("Recent orders", "".join(html))
