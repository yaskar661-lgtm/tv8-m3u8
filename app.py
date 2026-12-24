from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
import math
import re
import threading
import time
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit
from flask import Flask, Response, abort, jsonify, redirect, request
import requests

app = Flask(__name__)

# --- Kaynak ve zamanlama sabitleri ---
MASTER_URL = (
    "https://tv8.daioncdn.net/tv8/tv8.m3u8"
    "?app=7ddc255a-ef47-4e81-ab14-c0e5f2949788&ce=3"
)
DAION_1080P_PDT_URL = (
    "https://tv8.daioncdn.net/tv8/tv8_1080p.m3u8"
    "?app=7ddc255a-ef47-4e81-ab14-c0e5f2949788&ce=3"
)
ERCDN_BASE = "https://rkhubpaomb.turknet.ercdn.net/fwjkgpasof"
DEFAULT_ERA_URL = (
    "https://rkhubpaomb.turknet.ercdn.net/fwjkgpasof/tv8/tv8_1080p-1798034400000_era.ts"
)

REWRITE_ERA_PATH = False

# 0 = kırpma kapalı; pozitif değer = sondan N segment tutar
MAX_SEGMENTS = 0
# 0 = sınırsız; pozitif değer = reklam başlangıcı dışındaki iç DISCONTINUITY sınırı
MAX_DISCONTINUITY_SEGMENTS = 0

MASTER_TTL_SEC = 10.0
VARIANT_TTL_SEC = 1.5
DAION_PDT_TTL_SEC = 2.0
ERCDN_CACHE_TTL_SEC = 1.5
ERCDN_STALE_MAX_SEC = 300.0
ERCDN_PREWARM_INTERVAL_SEC = 4.0
ERCDN_PREWARM_IDLE_STOP_SEC = 180.0
NEG_COOLDOWN_SEC = 5.0
SLOT_SECONDS = Decimal("10")
MAX_PDT_GAP_SEC = Decimal("12")
ERA_QUANT_MS = 1000
MAX_SEQ_MAP = 1024
HTTP_TIMEOUT = (2.0, 5.0)
EPOCH_ZERO = datetime(1970, 1, 1, tzinfo=timezone.utc)

HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://www.tv8.com.tr/",
}

MASTER_M3U8 = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-INDEPENDENT-SEGMENTS
#EXT-X-STREAM-INF:PROGRAM-ID=4300,AVERAGE-BANDWIDTH=2000000,BANDWIDTH=2200000,NAME=1080p,RESOLUTION=1920x1080
tv8_1080p.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=4300,AVERAGE-BANDWIDTH=950000,BANDWIDTH=1050000,NAME=720p,RESOLUTION=1280x720
tv8_720p.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=4300,AVERAGE-BANDWIDTH=700000,BANDWIDTH=850000,NAME=480p,RESOLUTION=854x480
tv8_480p.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=4300,AVERAGE-BANDWIDTH=500000,BANDWIDTH=550000,NAME=360p,RESOLUTION=640x360
tv8_360p.m3u8
"""

QUALITY_MAP = {
    "1080p": ("1920x1080", "1080p"),
    "720p": ("1280x720", "720p"),
    "480p": ("854x480", "480p"),
    "360p": ("640x360", "360p"),
}

EXTINF_RE = re.compile(r"^#EXTINF:([0-9]+(?:\.[0-9]+)?)(?:,(.*))?$")
ADV_PAIR_RE = re.compile(r"ADV-(?:IN|OUT|TYPE)=[^,\s]+", re.IGNORECASE)
ADV_OUT_RE = re.compile(r"ADV-OUT=(\d+)", re.IGNORECASE)
MEDIA_SEQ_RE = re.compile(r"#EXT-X-MEDIA-SEQUENCE:(\d+)")
DISC_SEQ_RE = re.compile(r"#EXT-X-DISCONTINUITY-SEQUENCE:(\d+)")
TARGET_DUR_RE = re.compile(r"^#EXT-X-TARGETDURATION:(\d+)")
DISCONT_RE = re.compile(r"^#EXT-X-DISCONTINUITY$")
DISCONT_SEQ_RE = re.compile(r"^(#EXT-X-DISCONTINUITY-SEQUENCE:)(\d+)$")
PDT_LINE_RE = re.compile(r"^#EXT-X-PROGRAM-DATE-TIME:(.+)$")
SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)
SAFE_CHANNEL_RE = re.compile(r"^[a-z0-9_-]+$")
ERA_TS_RE = re.compile(r"_era\.ts(?:\?.*)?$", re.IGNORECASE)
ERA_PATH_EPOCH_RE = re.compile(r"(-\d{10,})(?=_era\.ts$)", re.IGNORECASE)
SEGMENT_EPOCH_RE = re.compile(r"-(\d{10,})(?:\.ts)?(?:$|\?)", re.IGNORECASE)

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

STATE_LOCK = threading.Lock()
IN_FLIGHT: set[str] = set()
NEG_CACHE: dict[str, float] = {}
MASTER_CACHE: dict[str, object] = {"expires": 0.0, "text": None, "variants": {}}
VARIANT_CACHE: dict[str, tuple[float, float, str]] = {}
VARIANT_LAST_GOOD_URL: dict[str, str] = {}
DAION_PDT_CACHE: dict[str, tuple[float, float, str]] = {}
ERCDN_CACHE: dict[str, tuple[float, float, str]] = {}
SEQ_URL_MAP: OrderedDict[tuple[str, int], str] = OrderedDict()

ACTIVE_ERCDN_TARGETS: dict[tuple[str, str], float] = {}
PREWARM_STARTED = False


def sanitize_channel(raw: str | None) -> str:
    val = (raw or "tv8").strip().strip("/").lower()
    if not val or not SAFE_CHANNEL_RE.match(val):
        return "tv8"
    return val


def normalize_url(line: str, base_url: str) -> str:
    cleaned = line.strip()
    if SCHEME_RE.match(cleaned):
        full = cleaned
    else:
        full = urljoin(base_url.rstrip("/") + "/", cleaned.lstrip("/"))
    return full[:-1] if full.endswith("?") else full


def fetch_text(url: str) -> str:
    resp = SESSION.get(url, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.text


def resolve_ercdn_base(name: str) -> str:
    clean_name = sanitize_channel(name)
    return f"{ERCDN_BASE}/{clean_name}/"


def build_ercdn_manifest_url(name: str, quality: str) -> tuple[str, str]:
    clean_name = sanitize_channel(name)
    q = quality if quality in QUALITY_MAP else "720p"
    base_url = resolve_ercdn_base(clean_name)
    return base_url, f"{base_url}{clean_name}_{q}.m3u8"


def normalize_ercdn_manifest(raw_text: str, base_url: str) -> str:
    out_lines: list[str] = []
    for raw in raw_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            out_lines.append(line)
        else:
            out_lines.append(normalize_url(line, base_url))
    return "\n".join(out_lines) + "\n"


def _get_cached_with_swr(
    key: str,
    url: str,
    ttl_sec: float,
    stale_max_sec: float,
    cache_dict: dict[str, tuple[float, float, str]],
    transform=None,
) -> str:
    now = time.monotonic()
    with STATE_LOCK:
        neg_until = NEG_CACHE.get(key, 0.0)
        cached = cache_dict.get(key)
        stale: str | None = None
        if cached is not None:
            expires_at, stored_at, val = cached
            if now < expires_at:
                return val
            if (now - stored_at) <= stale_max_sec:
                stale = val
        if now < neg_until and stale is not None:
            return stale
        if now < neg_until and stale is None:
            raise RuntimeError(f"cooldown active for {key}")
        already_running = key in IN_FLIGHT
        if not already_running:
            IN_FLIGHT.add(key)

    if already_running:
        if stale is not None:
            return stale
        raw = fetch_text(url)
        val = transform(raw) if transform else raw
        ts = time.monotonic()
        with STATE_LOCK:
            cache_dict[key] = (ts + ttl_sec, ts, val)
            NEG_CACHE.pop(key, None)
        return val

    def _refresh() -> None:
        try:
            raw = fetch_text(url)
            val = transform(raw) if transform else raw
            ts = time.monotonic()
            with STATE_LOCK:
                cache_dict[key] = (ts + ttl_sec, ts, val)
                NEG_CACHE.pop(key, None)
        except Exception:
            with STATE_LOCK:
                NEG_CACHE[key] = time.monotonic() + NEG_COOLDOWN_SEC
        finally:
            with STATE_LOCK:
                IN_FLIGHT.discard(key)

    if stale is not None:
        threading.Thread(target=_refresh, daemon=True).start()
        return stale

    try:
        raw = fetch_text(url)
        val = transform(raw) if transform else raw
        ts = time.monotonic()
        with STATE_LOCK:
            cache_dict[key] = (ts + ttl_sec, ts, val)
            NEG_CACHE.pop(key, None)
        return val
    except Exception:
        with STATE_LOCK:
            NEG_CACHE[key] = time.monotonic() + NEG_COOLDOWN_SEC
            IN_FLIGHT.discard(key)
        raise
    finally:
        with STATE_LOCK:
            IN_FLIGHT.discard(key)


def fetch_daion_1080p_pdt_manifest() -> str | None:
    try:
        return _get_cached_with_swr(
            key="daion:1080p:pdt",
            url=DAION_1080P_PDT_URL,
            ttl_sec=DAION_PDT_TTL_SEC,
            stale_max_sec=ERCDN_STALE_MAX_SEC,
            cache_dict=DAION_PDT_CACHE,
        )
    except Exception:
        with STATE_LOCK:
            cached = DAION_PDT_CACHE.get("daion:1080p:pdt")
        return cached[2] if cached is not None else None


def _touch_ercdn_target(name: str, quality: str) -> None:
    clean_name = sanitize_channel(name)
    q = quality if quality in QUALITY_MAP else "720p"
    with STATE_LOCK:
        ACTIVE_ERCDN_TARGETS[(clean_name, q)] = time.monotonic()


def _ercdn_prewarm_loop() -> None:
    while True:
        time.sleep(ERCDN_PREWARM_INTERVAL_SEC)
        now = time.monotonic()
        with STATE_LOCK:
            targets = [
                (name, q)
                for (name, q), last_seen in list(ACTIVE_ERCDN_TARGETS.items())
                if (now - last_seen) <= ERCDN_PREWARM_IDLE_STOP_SEC
            ]
            for key in list(ACTIVE_ERCDN_TARGETS.keys()):
                if (now - ACTIVE_ERCDN_TARGETS[key]) > ERCDN_PREWARM_IDLE_STOP_SEC:
                    del ACTIVE_ERCDN_TARGETS[key]

        for name, q in targets:
            base_url, url = build_ercdn_manifest_url(name, q)
            key = f"ercdn:{name}:{q}"
            with STATE_LOCK:
                cached = ERCDN_CACHE.get(key)
                neg_until = NEG_CACHE.get(key, 0.0)
                if cached is not None and now < cached[0]:
                    continue
                if now < neg_until or key in IN_FLIGHT:
                    continue
                IN_FLIGHT.add(key)
            try:
                raw = fetch_text(url)
                val = normalize_ercdn_manifest(raw, base_url)
                ts = time.monotonic()
                with STATE_LOCK:
                    ERCDN_CACHE[key] = (ts + ERCDN_CACHE_TTL_SEC, ts, val)
                    NEG_CACHE.pop(key, None)
            except Exception:
                with STATE_LOCK:
                    NEG_CACHE[key] = time.monotonic() + NEG_COOLDOWN_SEC
            finally:
                with STATE_LOCK:
                    IN_FLIGHT.discard(key)


def ensure_ercdn_prewarmer() -> None:
    global PREWARM_STARTED
    with STATE_LOCK:
        if PREWARM_STARTED:
            return
        PREWARM_STARTED = True
        threading.Thread(target=_ercdn_prewarm_loop, daemon=True).start()


def fetch_ercdn_manifest_cached(name: str, quality: str = "720p") -> str:
    clean_name = sanitize_channel(name)
    q = quality if quality in QUALITY_MAP else "720p"
    _touch_ercdn_target(clean_name, q)
    ensure_ercdn_prewarmer()

    base_url, url = build_ercdn_manifest_url(clean_name, q)
    try:
        return _get_cached_with_swr(
            key=f"ercdn:{clean_name}:{q}",
            url=url,
            ttl_sec=ERCDN_CACHE_TTL_SEC,
            stale_max_sec=ERCDN_STALE_MAX_SEC,
            cache_dict=ERCDN_CACHE,
            transform=lambda txt: normalize_ercdn_manifest(txt, base_url),
        )
    except Exception:
        if q != "1080p":
            fb_base, fb_url = build_ercdn_manifest_url(clean_name, "1080p")
            return _get_cached_with_swr(
                key=f"ercdn:{clean_name}:1080p",
                url=fb_url,
                ttl_sec=ERCDN_CACHE_TTL_SEC,
                stale_max_sec=ERCDN_STALE_MAX_SEC,
                cache_dict=ERCDN_CACHE,
                transform=lambda txt: normalize_ercdn_manifest(txt, fb_base),
            )
        raise


def get_master_and_variants() -> tuple[str, dict[str, str]]:
    now = time.monotonic()
    with STATE_LOCK:
        cached_text = MASTER_CACHE["text"]
        cached_variants = dict(MASTER_CACHE["variants"])  # type: ignore[arg-type]
        if cached_text is not None and now < float(MASTER_CACHE["expires"]):  # type: ignore[arg-type]
            return str(cached_text), cached_variants

    try:
        master_text = fetch_text(MASTER_URL)
    except requests.RequestException:
        with STATE_LOCK:
            if MASTER_CACHE["text"] is not None:
                return str(MASTER_CACHE["text"]), dict(MASTER_CACHE["variants"])  # type: ignore[arg-type]
        raise

    lines = [line.strip() for line in master_text.splitlines() if line.strip()]
    variants: dict[str, str] = {}
    fallback_url: str | None = None
    master_base = MASTER_URL.rsplit("/", 1)[0] + "/"

    for quality, (res, name) in QUALITY_MAP.items():
        matched: str | None = None
        for i, line in enumerate(lines):
            if line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
                candidate = normalize_url(lines[i + 1], master_base)
                if fallback_url is None:
                    fallback_url = candidate
                if f"RESOLUTION={res}" in line or f"NAME={name}" in line:
                    matched = candidate
                    break
        if matched is None and fallback_url is not None:
            matched = fallback_url
        if matched is not None:
            variants[quality] = matched

    with STATE_LOCK:
        MASTER_CACHE["text"] = master_text
        MASTER_CACHE["variants"] = dict(variants)
        MASTER_CACHE["expires"] = time.monotonic() + MASTER_TTL_SEC
        for q, u in variants.items():
            VARIANT_LAST_GOOD_URL[q] = u

    return master_text, variants


def get_variant_playlist_cached(quality: str) -> tuple[str, str]:
    with STATE_LOCK:
        last_url = VARIANT_LAST_GOOD_URL.get(quality)

    _, variants = get_master_and_variants()
    variant_url = variants.get(quality) or last_url
    if not variant_url:
        raise ValueError("Varyant playlist bulunamadı.")

    content = _get_cached_with_swr(
        key=f"var:{quality}",
        url=variant_url,
        ttl_sec=VARIANT_TTL_SEC,
        stale_max_sec=ERCDN_STALE_MAX_SEC,
        cache_dict=VARIANT_CACHE,
    )
    with STATE_LOCK:
        VARIANT_LAST_GOOD_URL[quality] = variant_url
    return content, variant_url


def to_decimal_dur(raw: str | Decimal | float) -> Decimal:
    return raw if isinstance(raw, Decimal) else Decimal(str(raw))


def dur_to_ms(dur: Decimal) -> int:
    return int((dur * Decimal("1000")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def slot_remainder_dur(adjacent_dur: Decimal) -> Decimal:
    rem = (SLOT_SECONDS - adjacent_dur).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return rem if rem > Decimal("0") else SLOT_SECONDS


def dt_to_decimal_sec(dt: datetime) -> Decimal:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    delta = dt - EPOCH_ZERO
    return (
        Decimal(delta.days) * Decimal(86400)
        + Decimal(delta.seconds)
        + (Decimal(delta.microseconds) / Decimal(1_000_000))
    )


def parse_pdt_decimal_sec(val: str) -> Decimal | None:
    try:
        dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
        return dt_to_decimal_sec(dt)
    except ValueError:
        return None


def decimal_sec_to_epoch_ms(sec: Decimal, quantum_ms: int = ERA_QUANT_MS, rounding=ROUND_DOWN) -> int:
    exact_ms = sec * Decimal(1000)
    if quantum_ms <= 1:
        return int(exact_ms.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    q = Decimal(quantum_ms)
    slots = (exact_ms / q).quantize(Decimal("1"), rounding=rounding)
    return int(slots * q)


def slot_aligned_epoch_ms(sec: Decimal) -> int:
    slot_ms = int(SLOT_SECONDS * Decimal(1000))
    ms = decimal_sec_to_epoch_ms(sec, quantum_ms=ERA_QUANT_MS, rounding=ROUND_DOWN)
    return (ms // slot_ms) * slot_ms


def format_decimal_pdt(sec: Decimal) -> str:
    total_ms = (sec * Decimal(1000)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    ms_int = int(total_ms)
    epoch_sec, rem_ms = divmod(ms_int, 1000)
    dt = datetime.fromtimestamp(epoch_sec, tz=timezone.utc)
    return f"{dt.strftime('%Y-%m-%dT%H:%M:%S')}.{rem_ms:03d}Z"


def extract_segment_epoch_ms(url: str) -> int | None:
    path = urlsplit(url).path
    m = SEGMENT_EPOCH_RE.search(path)
    if not m:
        return None
    raw = m.group(1)
    val = int(raw)
    return val * 1000 if len(raw) == 10 else val


def build_epoch_pdt_chain_from_daion(
    source_m3u8: str,
    source_base_url: str,
) -> dict[int, Decimal]:
    """
    daioncdn 1080p playlist'indeki PDT çapalardan hareketle, tüm segmentlerin
    epoch_ms -> PDT (saniye) zincirini #EXTINF süreleriyle ileri/geri türetir.
    """
    lines = [ln.strip() for ln in source_m3u8.splitlines() if ln.strip()]
    entries: list[tuple[int | None, Decimal, Decimal | None]] = []

    pending_pdt: Decimal | None = None
    pending_dur: Decimal | None = None

    for ln in lines:
        m_pdt = PDT_LINE_RE.match(ln)
        if m_pdt:
            pending_pdt = parse_pdt_decimal_sec(m_pdt.group(1))
            continue
        m_ext = EXTINF_RE.match(ln)
        if m_ext:
            pending_dur = to_decimal_dur(m_ext.group(1))
            continue
        if ln.startswith("#"):
            continue

        full_url = normalize_url(ln, source_base_url)
        epoch_ms = extract_segment_epoch_ms(full_url)
        dur = pending_dur if pending_dur is not None else SLOT_SECONDS
        entries.append((epoch_ms, dur, pending_pdt))
        pending_pdt = None
        pending_dur = None

    if not entries:
        return {}

    computed_pdt: list[Decimal | None] = [p for _, _, p in entries]

    # İlk bilinen PDT'den geriye duration ile türet
    first_known = next((i for i, p in enumerate(computed_pdt) if p is not None), None)
    if first_known is not None:
        cur = computed_pdt[first_known]
        for i in range(first_known - 1, -1, -1):
            cur = cur - entries[i][1]  # type: ignore[operator]
            computed_pdt[i] = cur

        # İleriye doğru duration ile zincirle (yeni gerçek PDT varsa hizala)
        for i in range(len(entries)):
            dur = entries[i][1]
            if i == 0:
                if computed_pdt[0] is None:
                    computed_pdt[0] = entries[first_known][2]  # type: ignore[assignment]
                continue
            expected = computed_pdt[i - 1] + entries[i - 1][1]  # type: ignore[operator]
            explicit = computed_pdt[i]
            if explicit is None or abs(explicit - expected) > MAX_PDT_GAP_SEC:
                computed_pdt[i] = expected

    anchors: dict[int, Decimal] = {}
    for (epoch_ms, _, _), pdt_sec in zip(entries, computed_pdt):
        if epoch_ms is not None and pdt_sec is not None:
            anchors[epoch_ms] = pdt_sec
    return anchors


def derive_pdt_map_from_daioncdn(
    items: list[dict[str, object]],
    source_m3u8: str,
    source_base_url: str,
) -> dict[int, Decimal]:
    anchors = build_epoch_pdt_chain_from_daion(source_m3u8, source_base_url)
    if not anchors or not items:
        return {}

    derived: dict[int, Decimal] = {}
    anchor_epochs = sorted(anchors.keys())

    matched_indices: list[int] = []
    for idx, item in enumerate(items):
        url = str(item.get("url", ""))
        if is_era_url(url):
            continue
        epoch_ms = extract_segment_epoch_ms(url)
        if epoch_ms is not None and epoch_ms in anchors:
            derived[idx] = anchors[epoch_ms]
            matched_indices.append(idx)

    if matched_indices:
        first_match = matched_indices[0]
        cur_sec = derived[first_match]
        for idx in range(first_match - 1, -1, -1):
            dur = to_decimal_dur(items[idx].get("dur", SLOT_SECONDS))  # type: ignore[arg-type]
            cur_sec = cur_sec - dur
            derived[idx] = cur_sec

    if 0 not in derived:
        first_url = str(items[0].get("url", ""))
        first_epoch = extract_segment_epoch_ms(first_url)
        if first_epoch is not None and not is_era_url(first_url):
            nearest_epoch = min(anchor_epochs, key=lambda e: abs(e - first_epoch))
            delta_sec = Decimal(first_epoch - nearest_epoch) / Decimal(1000)
            derived[0] = anchors[nearest_epoch] + delta_sec
        else:
            derived[0] = anchors[anchor_epochs[0]]

    cur_sec = derived[0]
    for idx in range(len(items)):
        if idx in derived and idx > 0:
            anchored_sec = derived[idx]
            if abs(anchored_sec - cur_sec) <= MAX_PDT_GAP_SEC:
                cur_sec = anchored_sec
            else:
                derived[idx] = cur_sec
        else:
            derived[idx] = cur_sec

        dur = to_decimal_dur(items[idx].get("dur", SLOT_SECONDS))  # type: ignore[arg-type]
        cur_sec = derived[idx] + dur

    return derived


def parse_extinf(line: str) -> tuple[Decimal, str, list[str]]:
    m = EXTINF_RE.match(line.strip())
    if not m:
        return SLOT_SECONDS, "no desc", []
    dur = to_decimal_dur(m.group(1))
    rest = (m.group(2) or "").strip()
    adv = [t.strip() for t in ADV_PAIR_RE.findall(rest)]
    cleaned = ADV_PAIR_RE.sub("", rest)
    cleaned = re.sub(r"\s*,\s*", ",", cleaned).strip(" ,")
    desc = cleaned if cleaned else "no desc"
    if "no desc" not in desc:
        desc = f"{desc} no desc"
    return dur, desc, adv


def format_extinf(dur: Decimal, desc: str, adv: list[str]) -> str:
    parts = [desc] + [t for t in adv if t and t not in desc]
    return f"#EXTINF:{dur:.6f}, {','.join(parts)}"


def upsert_adv(tokens: list[str], new_tokens: list[str]) -> list[str]:
    merged: dict[str, str] = {}
    for t in tokens:
        merged[t.split("=", 1)[0].upper()] = t
    for t in new_tokens:
        merged[t.split("=", 1)[0].upper()] = t
    return list(merged.values())


def has_adv_out(prefix: list[str], extinf: str, adv: list[str]) -> bool:
    if any(tok.upper().startswith("ADV-OUT=") for tok in adv):
        return True
    if ADV_OUT_RE.search(extinf):
        return True
    return any(ADV_OUT_RE.search(p) for p in prefix)


def is_crea_url(url: str) -> bool:
    return "crea" in url.lower()


def is_era_url(url: str) -> bool:
    return bool(ERA_TS_RE.search(url))


def is_ad_entry(prefix: list[str], extinf: str, adv: list[str], seg_url: str) -> bool:
    if is_crea_url(seg_url) or is_era_url(seg_url):
        return True
    if any(tok.upper().startswith(("ADV-IN=", "ADV-TYPE=ADV", "ADV-OUT=")) for tok in adv):
        return True
    return any("ADV-" in p.upper() for p in prefix)


def tag_era_query_only(url: str, sec: Decimal, slot_idx: int) -> str:
    slot_epoch_ms = decimal_sec_to_epoch_ms(sec, quantum_ms=ERA_QUANT_MS, rounding=ROUND_DOWN)
    parts = urlsplit(url)
    path = parts.path
    if REWRITE_ERA_PATH:
        aligned_ms = slot_aligned_epoch_ms(sec)
        path = ERA_PATH_EPOCH_RE.sub(f"-{aligned_ms}", path)
    query_pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False) if k != "ts"]
    query_pairs.append(("ts", f"{slot_epoch_ms}_{slot_idx}"))
    return urlunsplit((parts.scheme, parts.netloc, path, urlencode(query_pairs), parts.fragment))


def extract_era_urls(ercdn_manifest: str | None, name: str, quality: str) -> list[str]:
    clean_name = sanitize_channel(name)
    base_url = resolve_ercdn_base(clean_name)
    urls: list[str] = []

    if ercdn_manifest:
        for raw in ercdn_manifest.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            full_url = normalize_url(line, base_url)
            if is_era_url(full_url) and full_url not in urls:
                urls.append(full_url)

    if not urls:
        urls.append(DEFAULT_ERA_URL)

    return urls


def dedupe_consecutive_pdt(lines: list[str]) -> list[str]:
    cleaned: list[str] = []
    last_pdt: str | None = None
    for line in lines:
        if line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            if line == last_pdt:
                continue
            last_pdt = line
        elif line.startswith("#EXTINF:"):
            last_pdt = None
        cleaned.append(line)
    return cleaned


def collapse_adjacent_discontinuities(lines: list[str]) -> list[str]:
    cleaned: list[str] = []
    prev_was_disc = False
    for line in lines:
        if DISCONT_RE.match(line.strip()):
            if prev_was_disc:
                continue
            prev_was_disc = True
            cleaned.append("#EXT-X-DISCONTINUITY")
            continue
        if line.strip():
            prev_was_disc = False
        cleaned.append(line)
    return cleaned


def clean_ad_discontinuities_and_pdt(
    lines: list[str],
    source_m3u8: str | None = None,
    source_base_url: str | None = None,
) -> list[str]:
    items: list[dict[str, object]] = []
    header: list[str] = []
    pending_tags: list[str] = []
    pending_pdt: str | None = None
    current_extinf: str | None = None
    current_dur = SLOT_SECONDS
    seen_seg = False

    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        m_pdt = PDT_LINE_RE.match(s)
        if m_pdt:
            pending_pdt = m_pdt.group(1).strip()
            if not seen_seg:
                header.append(s)
            continue
        m_ext = EXTINF_RE.match(s)
        if m_ext:
            seen_seg = True
            current_extinf = s
            current_dur = to_decimal_dur(m_ext.group(1))
            continue
        if s.startswith("#"):
            if not seen_seg:
                header.append(s)
            else:
                pending_tags.append(s)
            continue
        if current_extinf is not None:
            items.append({
                "tags": list(pending_tags),
                "pdt": pending_pdt,
                "extinf": current_extinf,
                "dur": current_dur,
                "url": s,
                "is_ad": is_crea_url(s) or is_era_url(s),
                "has_adv_in": "ADV-IN=" in current_extinf.upper(),
                "has_adv_out": "ADV-OUT=" in current_extinf.upper(),
            })
            pending_tags = []
            pending_pdt = None
            current_extinf = None

    removed_disc = 0
    in_ad_block = False
    out_items: list[dict[str, object]] = []

    for idx, item in enumerate(items):
        tags: list[str] = list(item["tags"])  # type: ignore[arg-type]
        is_ad = bool(item["is_ad"])
        has_adv_in = bool(item["has_adv_in"])
        has_adv_out = bool(item["has_adv_out"])
        next_is_ad = (idx + 1 < len(items)) and bool(items[idx + 1]["is_ad"])

        if has_adv_in or (is_ad and not in_ad_block):
            in_ad_block = True
        elif in_ad_block and is_ad:
            kept: list[str] = []
            for t in tags:
                if DISCONT_RE.match(t):
                    removed_disc += 1
                else:
                    kept.append(t)
            tags = kept

        if in_ad_block and is_ad and not next_is_ad and (idx + 1 < len(items)):
            next_tags = items[idx + 1]["tags"]  # type: ignore[index]
            if isinstance(next_tags, list) and any(DISCONT_RE.match(t) for t in next_tags):
                kept = []
                for t in tags:
                    if DISCONT_RE.match(t):
                        removed_disc += 1
                    else:
                        kept.append(t)
                tags = kept

        item["tags"] = tags
        out_items.append(item)

        if has_adv_out or not is_ad:
            in_ad_block = False

    updated_header: list[str] = []
    for h in header:
        m_ds = DISCONT_SEQ_RE.match(h)
        if m_ds:
            old_val = int(m_ds.group(2))
            updated_header.append(f"{m_ds.group(1)}{max(0, old_val - removed_disc)}")
        else:
            updated_header.append(h)

    pdt_source_m3u8 = fetch_daion_1080p_pdt_manifest() or source_m3u8
    pdt_source_base = DAION_1080P_PDT_URL.rsplit("/", 1)[0] + "/" if pdt_source_m3u8 else source_base_url

    derived_pdt: dict[int, Decimal] = {}
    if pdt_source_m3u8 and pdt_source_base:
        derived_pdt = derive_pdt_map_from_daioncdn(out_items, pdt_source_m3u8, pdt_source_base)

    cur_sec: Decimal | None = None
    prev_dur: Decimal | None = None
    rendered: list[str] = list(updated_header)

    for idx, item in enumerate(out_items):
        pdt_raw = item["pdt"]
        dur = to_decimal_dur(item["dur"])  # type: ignore[arg-type]
        is_ad = bool(item["is_ad"])
        next_is_ad = (idx + 1 < len(out_items)) and bool(out_items[idx + 1]["is_ad"])

        if idx in derived_pdt:
            effective_sec = derived_pdt[idx]
            cur_sec = effective_sec
        else:
            if isinstance(pdt_raw, str):
                parsed = parse_pdt_decimal_sec(pdt_raw)
                if parsed is not None:
                    if cur_sec is None:
                        cur_sec = parsed
                    else:
                        expected_sec = cur_sec + (prev_dur if prev_dur is not None else Decimal("0"))
                        gap = abs(parsed - expected_sec)
                        if gap > MAX_PDT_GAP_SEC:
                            cur_sec = expected_sec
                        else:
                            cur_sec = parsed
            effective_sec = cur_sec if cur_sec is not None else Decimal(str(time.time()))

        for t in item["tags"]:  # type: ignore[arg-type]
            rendered.append(t)

        rendered.append(f"#EXT-X-PROGRAM-DATE-TIME:{format_decimal_pdt(effective_sec)}")

        ext_line = str(item["extinf"])
        url = str(item["url"])

        if "ADV-IN=" in ext_line.upper() and "ADV-OUT=" in ext_line.upper() and next_is_ad:
            ext_line = re.sub(r",?ADV-OUT=\d+", "", ext_line, flags=re.IGNORECASE)
        elif is_ad and not next_is_ad and "ADV-OUT=" not in ext_line.upper():
            ext_line = f"{ext_line},ADV-OUT={dur_to_ms(dur)}"

        if is_era_url(url):
            url = tag_era_query_only(url, effective_sec, idx)
        elif url.endswith("?"):
            url = url[:-1]

        prev_dur = dur
        cur_sec = effective_sec + dur

        rendered.append(ext_line)
        rendered.append(url)

    return collapse_adjacent_discontinuities(dedupe_consecutive_pdt(rendered))


def trim_leading_segments(out_lines: list[str], max_segments: int) -> list[str]:
    if max_segments <= 0:
        return out_lines

    header_lines: list[str] = []
    base_media_seq = 0
    base_disc_seq = 0
    entries: list[dict[str, object]] = []
    pending_tags: list[str] = []
    current_extinf: str | None = None
    current_tags: list[str] = []
    seen_segment = False

    for line in out_lines:
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            m = MEDIA_SEQ_RE.search(line)
            if m:
                base_media_seq = int(m.group(1))
            continue
        if line.startswith("#EXT-X-DISCONTINUITY-SEQUENCE:"):
            m = DISC_SEQ_RE.search(line)
            if m:
                base_disc_seq = int(m.group(1))
            continue
        if line.startswith("#EXTINF:"):
            seen_segment = True
            current_extinf = line
            current_tags = []
            continue
        if not line.startswith("#"):
            if current_extinf is not None:
                entries.append({
                    "prefix_tags": pending_tags,
                    "extinf": current_extinf,
                    "inner_tags": current_tags,
                    "url": line,
                })
                pending_tags = []
                current_extinf = None
                current_tags = []
            continue
        if not seen_segment:
            header_lines.append(line)
        elif current_extinf is not None:
            current_tags.append(line)
        else:
            pending_tags.append(line)

    if len(entries) <= max_segments:
        return out_lines

    cutoff = len(entries) - max_segments
    while cutoff > 0:
        ext = str(entries[cutoff]["extinf"])
        if "ADV-IN=" in ext and "ADV-OUT=" not in ext:
            cutoff -= 1
        else:
            break

    if cutoff <= 0:
        return out_lines

    dropped_entries = entries[:cutoff]
    kept_entries = entries[cutoff:]

    dropped_disc = 0
    for ent in dropped_entries:
        for key in ("prefix_tags", "inner_tags"):
            tags = ent[key]
            if isinstance(tags, list):
                dropped_disc += sum(1 for t in tags if t == "#EXT-X-DISCONTINUITY")

    new_media_seq = base_media_seq + len(dropped_entries)
    new_disc_seq = base_disc_seq + dropped_disc

    rebuilt: list[str] = []
    inserted_seqs = False
    for ln in header_lines:
        rebuilt.append(ln)
        if ln == "#EXT-X-VERSION:3" and not inserted_seqs:
            rebuilt.append(f"#EXT-X-MEDIA-SEQUENCE:{new_media_seq}")
            rebuilt.append(f"#EXT-X-DISCONTINUITY-SEQUENCE:{new_disc_seq}")
            inserted_seqs = True

    if not inserted_seqs:
        pos = 1 if rebuilt and rebuilt[0] == "#EXTM3U" else 0
        rebuilt.insert(pos, f"#EXT-X-MEDIA-SEQUENCE:{new_media_seq}")
        rebuilt.insert(pos + 1, f"#EXT-X-DISCONTINUITY-SEQUENCE:{new_disc_seq}")

    for ent in kept_entries:
        for key in ("prefix_tags", "inner_tags"):
            tags = ent[key]
            if isinstance(tags, list):
                rebuilt.extend(tags)
        rebuilt.append(str(ent["extinf"]))
        rebuilt.append(str(ent["url"]))

    return rebuilt


def register_seq_urls(quality: str, urls: list[str]) -> None:
    with STATE_LOCK:
        for seq, url in enumerate(urls, start=1):
            key = (quality, seq)
            SEQ_URL_MAP[key] = url
            SEQ_URL_MAP.move_to_end(key)
        while len(SEQ_URL_MAP) > MAX_SEQ_MAP:
            SEQ_URL_MAP.popitem(last=False)


def splice_variant_with_ercdn(
    quality: str,
    source_m3u8: str,
    source_base_url: str,
    name: str,
    ercdn_m3u8: str | None = None,
    max_segments: int = MAX_SEGMENTS,
    max_discontinuity_segments: int = MAX_DISCONTINUITY_SEGMENTS,
    use_302_routes: bool = False,
) -> str:
    clean_name = sanitize_channel(name)
    src_lines = [ln.strip() for ln in source_m3u8.splitlines() if ln.strip()]
    era_urls = extract_era_urls(ercdn_m3u8, name=clean_name, quality=quality)

    header: list[str] = []
    items: list[tuple[list[str], Decimal, str, list[str], str, str]] = []
    pending_prefix: list[str] = []
    current_extinf: tuple[Decimal, str, list[str], str] | None = None
    seen_segment = False

    for ln in src_lines:
        if ln.startswith("#EXTINF:"):
            seen_segment = True
            dur, desc, adv = parse_extinf(ln)
            current_extinf = (dur, desc, adv, ln)
            continue
        if ln.startswith("#"):
            if not seen_segment:
                header.append(ln)
            else:
                pending_prefix.append(ln)
            continue
        if current_extinf is not None:
            full_url = normalize_url(ln, source_base_url)
            dur, desc, adv, raw_extinf = current_extinf
            items.append((list(pending_prefix), dur, desc, adv, raw_extinf, full_url))
            pending_prefix = []
            current_extinf = None

    out: list[str] = list(header)
    in_crea = False
    adv_idx = 0
    used_inner_disc = 0
    entry_disc_kept = False
    prev_normal_dur: Decimal | None = None
    crea_indices: list[int] = []

    def _apply_crea_boundaries(next_normal_dur: Decimal | None) -> None:
        if not crea_indices:
            return
        first_idx = crea_indices[0]
        last_idx = crea_indices[-1]

        if prev_normal_dur is not None and prev_normal_dur < SLOT_SECONDS:
            f_dur, f_desc, f_adv = parse_extinf(out[first_idx])
            out[first_idx] = format_extinf(slot_remainder_dur(prev_normal_dur), f_desc, f_adv)

        l_dur, l_desc, l_adv = parse_extinf(out[last_idx])
        if next_normal_dur is not None and next_normal_dur < SLOT_SECONDS:
            exit_dur = slot_remainder_dur(next_normal_dur)
        elif next_normal_dur == SLOT_SECONDS:
            exit_dur = SLOT_SECONDS
        else:
            exit_dur = l_dur
        out[last_idx] = format_extinf(exit_dur, l_desc, l_adv)

    def _reset_crea(next_normal_dur: Decimal | None = None) -> None:
        nonlocal in_crea, adv_idx, used_inner_disc, entry_disc_kept, crea_indices
        _apply_crea_boundaries(next_normal_dur)
        in_crea = False
        adv_idx = 0
        used_inner_disc = 0
        entry_disc_kept = False
        crea_indices = []

    for prefix, dur, desc, adv, raw_extinf, seg_url in items:
        is_ad = is_ad_entry(prefix, raw_extinf, adv, seg_url)
        src_has_adv_out = has_adv_out(prefix, raw_extinf, adv)

        if is_ad:
            if not in_crea:
                in_crea = True
                adv_idx = 0
                used_inner_disc = 0
                entry_disc_kept = False
                crea_indices = []

            era_url = era_urls[adv_idx % len(era_urls)] if is_crea_url(seg_url) else seg_url
            adv_tokens = list(adv)
            if adv_idx == 0:
                adv_tokens = upsert_adv(adv_tokens, ["ADV-IN=0", "ADV-TYPE=ADV"])
            adv_idx += 1

            for tag in prefix:
                if tag == "#EXT-X-DISCONTINUITY":
                    if not entry_disc_kept:
                        entry_disc_kept = True
                        if tag not in out[-2:]:
                            out.append(tag)
                    elif max_discontinuity_segments <= 0 or used_inner_disc < max_discontinuity_segments:
                        used_inner_disc += 1
                        if tag not in out[-2:]:
                            out.append(tag)
                elif tag not in out[-2:]:
                    out.append(tag)

            out.append(format_extinf(dur, desc, adv_tokens))
            crea_indices.append(len(out) - 1)
            out.append(era_url)

            if src_has_adv_out:
                _reset_crea(None)
                out.append("#EXT-X-DISCONTINUITY")
            continue

        if in_crea:
            _reset_crea(dur)
            if "#EXT-X-DISCONTINUITY" not in prefix:
                out.append("#EXT-X-DISCONTINUITY")

        out.extend(prefix)
        out.append(format_extinf(dur, desc, adv))
        out.append(seg_url)
        prev_normal_dur = dur

    if in_crea:
        _reset_crea(None)

    out = clean_ad_discontinuities_and_pdt(
        out,
        source_m3u8=source_m3u8,
        source_base_url=source_base_url,
    )

    max_dur = 10
    for ln in out:
        m = EXTINF_RE.match(ln)
        if m:
            max_dur = max(max_dur, math.ceil(float(m.group(1))))

    for i, ln in enumerate(out):
        m = TARGET_DUR_RE.match(ln)
        if m:
            out[i] = f"#EXT-X-TARGETDURATION:{max(int(m.group(1)), max_dur)}"

    out = trim_leading_segments(out, max_segments)

    if use_302_routes:
        urls: list[str] = []
        rewritten: list[str] = []
        for ln in out:
            if not ln.startswith("#"):
                seq = len(urls) + 1
                urls.append(ln)
                rewritten.append(f"/tv8_{quality}_{seq}.ts?u={quote(ln, safe='')}")
            else:
                rewritten.append(ln)
        register_seq_urls(quality, urls)
        out = rewritten

    return "\n".join(out) + "\n"


@app.route("/health")
def health():
    now = time.monotonic()
    with STATE_LOCK:
        return jsonify(
            status="ok",
            master_ttl_left=round(max(0.0, float(MASTER_CACHE["expires"]) - now), 2),  # type: ignore[arg-type]
            daion_pdt_cached="daion:1080p:pdt" in DAION_PDT_CACHE,
            variants_cached=sorted(VARIANT_CACHE.keys()),
            ercdn_cached=sorted(ERCDN_CACHE.keys()),
            active_ercdn_targets=[f"{k[0]}:{k[1]}" for k in ACTIVE_ERCDN_TARGETS.keys()],
            in_flight=sorted(IN_FLIGHT),
            active_cooldowns={k: round(exp - now, 2) for k, exp in NEG_CACHE.items() if exp > now},
            seq_map_size=len(SEQ_URL_MAP),
        )


@app.route("/master.m3u8")
def master():
    return Response(MASTER_M3U8, mimetype="application/vnd.apple.mpegurl")


@app.route("/tv8_<quality>.m3u8", methods=["GET", "POST"])
def variant(quality: str):
    if quality not in QUALITY_MAP:
        abort(404)

    raw_max = request.args.get("max_segments", "").strip()
    max_segments = int(raw_max) if raw_max.isdigit() else MAX_SEGMENTS

    raw_disc = request.args.get("max_discontinuity_segments", "").strip()
    max_disc = int(raw_disc) if raw_disc.isdigit() else MAX_DISCONTINUITY_SEGMENTS

    channel = sanitize_channel(request.args.get("channel", "tv8"))
    use_302 = request.args.get("redirect") == "1"
    posted = request.get_data(as_text=True).strip() if request.method == "POST" else ""

    if posted:
        source_m3u8 = posted
        variant_base_url = f"https://tv8.daioncdn.net/tv8/{quality}/"
    else:
        try:
            source_m3u8, variant_url = get_variant_playlist_cached(quality)
            variant_base_url = variant_url.rsplit("/", 1)[0] + "/"
        except Exception:
            with STATE_LOCK:
                cached_var = VARIANT_CACHE.get(quality)
            if cached_var is not None:
                source_m3u8 = cached_var[2]
                variant_base_url = f"https://tv8.daioncdn.net/tv8/{quality}/"
            else:
                ercdn_base, ercdn_url = build_ercdn_manifest_url(channel, quality)
                try:
                    source_m3u8 = fetch_text(ercdn_url)
                    variant_base_url = ercdn_base
                except Exception as exc:
                    return Response(f"#EXTM3U\n#EXT-X-ERROR: {exc}\n", status=502)

    ercdn_m3u8: str | None = None
    try:
        ercdn_m3u8 = fetch_ercdn_manifest_cached(channel, quality=quality)
    except Exception:
        ercdn_m3u8 = None

    rendered = splice_variant_with_ercdn(
        quality=quality,
        source_m3u8=source_m3u8,
        source_base_url=variant_base_url,
        name=channel,
        ercdn_m3u8=ercdn_m3u8,
        max_segments=max_segments,
        max_discontinuity_segments=max_disc,
        use_302_routes=use_302,
    )
    return Response(
        rendered,
        mimetype="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-store"},
    )


@app.route("/tv8_<quality>_<int:sequence>.ts")
def segment_redirect(quality: str, sequence: int):
    if quality not in QUALITY_MAP:
        abort(404)

    target = request.args.get("u", "").strip()
    if not target:
        with STATE_LOCK:
            target = SEQ_URL_MAP.get((quality, sequence), "")
    if not target.startswith(("http://", "https://")):
        abort(404)



    return redirect(target, code=302)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
