from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import math
import re
import threading
import time
from urllib.parse import urljoin
from flask import Flask, Response, abort, request
import requests

app = Flask(__name__)

MASTER_URL = (
    "https://tv8.daioncdn.net/tv8/tv8.m3u8"
    "?app=7ddc255a-ef47-4e81-ab14-c0e5f2949788&ce=3"
)
ERCDN_BASE = "https://rkhubpaomb.turknet.ercdn.net/fwjkgpasof"

# 0 = kırpma kapalı; pozitif değer = sondan N segment tutar
MAX_SEGMENTS = 0
# 0 = sınırsız; pozitif değer = crea başlangıcı dışındaki iç DISCONTINUITY sınırı
MAX_DISCONTINUITY_SEGMENTS = 0

MASTER_TTL_SEC = 10.0
VARIANT_TTL_SEC = 1.5
ERCDN_CACHE_TTL_SEC = 1.5
HTTP_TIMEOUT = (2.5, 4.0)
SLOT_SECONDS = Decimal("10")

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
#EXT-X-STREAM-INF:PROGRAM-ID=4300,AVERAGE-BANDWIDTH=700000,BANDWIDTH=854x480,NAME=480p,RESOLUTION=854x480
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
ADV_PAIR_RE = re.compile(r"ADV-(?:IN|OUT|TYPE)=[^,\s]+")
ADV_OUT_RE = re.compile(r"ADV-OUT=(\d+)", re.IGNORECASE)
MEDIA_SEQ_RE = re.compile(r"#EXT-X-MEDIA-SEQUENCE:(\d+)")
DISC_SEQ_RE = re.compile(r"#EXT-X-DISCONTINUITY-SEQUENCE:(\d+)")
TARGET_DUR_RE = re.compile(r"^#EXT-X-TARGETDURATION:(\d+)")
SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

STATE_LOCK = threading.Lock()
MASTER_CACHE: dict[str, object] = {"expires": 0.0, "text": None, "variants": {}}
VARIANT_CACHE: dict[str, tuple[float, str]] = {}
VARIANT_LAST_GOOD_URL: dict[str, str] = {}
ERCDN_CACHE: dict[str, tuple[float, str]] = {}


def fetch_text(url: str) -> str:
    resp = SESSION.get(url, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.text


def resolve_ercdn_base(name: str) -> str:
    clean_name = name.strip().strip("/") or "tv8"
    return f"{ERCDN_BASE}/{clean_name}/"


def normalize_ercdn_manifest(raw_text: str, name: str) -> str:
    """Önbelleğe almadan önce http/https içermeyen satırları Türknet base URL ile birleştirir."""
    base_url = resolve_ercdn_base(name)
    out_lines: list[str] = []
    for raw in raw_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            out_lines.append(line)
            continue
        if SCHEME_RE.match(line):
            out_lines.append(line)
        else:
            out_lines.append(urljoin(base_url, line.lstrip("/")))
    return "\n".join(out_lines) + "\n"


def fetch_ercdn_manifest_cached(name: str, quality: str = "1080p") -> str:
    key = f"{name}:{quality}"
    now = time.monotonic()

    with STATE_LOCK:
        cached = ERCDN_CACHE.get(key)
        if cached and now < cached[0]:
            return cached[1]

    base_url = resolve_ercdn_base(name)
    url = f"{base_url}{name}_{quality}.m3u8"
    try:
        raw_text = fetch_text(url)
    except requests.RequestException:
        with STATE_LOCK:
            if key in ERCDN_CACHE:
                return ERCDN_CACHE[key][1]
        raise

    normalized = normalize_ercdn_manifest(raw_text, name=name)
    with STATE_LOCK:
        ERCDN_CACHE[key] = (now + ERCDN_CACHE_TTL_SEC, normalized)
    return normalized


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

    for quality, (res, name) in QUALITY_MAP.items():
        matched: str | None = None
        for i, line in enumerate(lines):
            if line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
                candidate = urljoin(MASTER_URL, lines[i + 1])
                if fallback_url is None:
                    fallback_url = candidate
                if res in line or f"NAME={name}" in line:
                    matched = candidate
                    break
        if matched is None and fallback_url is not None:
            matched = fallback_url
        if matched is not None:
            variants[quality] = matched

    with STATE_LOCK:
        MASTER_CACHE["text"] = master_text
        MASTER_CACHE["variants"] = dict(variants)
        MASTER_CACHE["expires"] = now + MASTER_TTL_SEC
        for q, u in variants.items():
            VARIANT_LAST_GOOD_URL[q] = u

    return master_text, variants


def get_variant_playlist_cached(quality: str) -> str:
    now = time.monotonic()
    with STATE_LOCK:
        cached = VARIANT_CACHE.get(quality)
        if cached and now < cached[0]:
            return cached[1]

    try:
        _, variants = get_master_and_variants()
        variant_url = variants.get(quality) or VARIANT_LAST_GOOD_URL.get(quality)
        if not variant_url:
            raise ValueError("Varyant playlist bulunamadı.")
        content = fetch_text(variant_url)
    except requests.RequestException:
        with STATE_LOCK:
            if quality in VARIANT_CACHE:
                return VARIANT_CACHE[quality][1]
        raise

    with STATE_LOCK:
        VARIANT_CACHE[quality] = (now + VARIANT_TTL_SEC, content)
    return content


def to_decimal_dur(raw: str | Decimal | float) -> Decimal:
    return raw if isinstance(raw, Decimal) else Decimal(str(raw))


def dur_to_ms(dur: Decimal) -> int:
    return int((dur * Decimal("1000")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def remainder_from_normal_dur(normal_dur: Decimal) -> tuple[Decimal, int]:
    clamped = max(Decimal("0"), min(SLOT_SECONDS, normal_dur))
    rem_sec = (SLOT_SECONDS - clamped).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return rem_sec, dur_to_ms(rem_sec)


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
    parts = [desc] + [t for t in adv if t not in desc]
    return f"#EXTINF:{dur:.6f}, {','.join(parts)}"


def upsert_adv(tokens: list[str], new_tokens: list[str]) -> list[str]:
    merged = {t.split("=", 1)[0]: t for t in tokens}
    for t in new_tokens:
        merged[t.split("=", 1)[0]] = t
    return list(merged.values())


def has_adv_out(prefix: list[str], extinf: str, adv: list[str]) -> bool:
    if any(tok.upper().startswith("ADV-OUT=") for tok in adv):
        return True
    if ADV_OUT_RE.search(extinf):
        return True
    return any(ADV_OUT_RE.search(p) for p in prefix)


def is_ad_entry(prefix: list[str], extinf: str, adv: list[str], seg_url: str) -> bool:
    low_url = seg_url.lower()
    if "crea" in low_url or "_era.ts" in low_url:
        return True
    if any(tok.upper().startswith(("ADV-IN=", "ADV-TYPE=ADV", "ADV-OUT=")) for tok in adv):
        return True
    return any("ADV-" in p.upper() for p in prefix)


def extract_tail_adv_records(
    ercdn_manifest: str,
    name: str,
) -> list[tuple[list[str], str, str]]:
    """ercdn manifestinin son satırlarından ADV içeren kayıtları sırayla döndürür."""
    base_url = resolve_ercdn_base(name)
    lines = [ln.strip() for ln in ercdn_manifest.splitlines() if ln.strip()]
    records: list[tuple[list[str], str, str]] = []

    pending_prefix: list[str] = []
    current_extinf: str | None = None

    for ln in lines:
        if ln.startswith("#EXTINF:"):
            current_extinf = ln
            continue
        if ln.startswith("#"):
            pending_prefix.append(ln)
            continue
        if current_extinf is not None:
            seg_url = ln if SCHEME_RE.match(ln) else urljoin(base_url, ln.lstrip("/"))
            records.append((list(pending_prefix), current_extinf, seg_url))
            pending_prefix = []
            current_extinf = None

    tail: list[tuple[list[str], str, str]] = []
    for prefix, extinf, seg_url in reversed(records):
        has_adv = ("ADV-" in extinf.upper()) or any("ADV-" in p.upper() for p in prefix)
        if has_adv:
            tail.append((prefix, extinf, seg_url))
        elif tail:
            break

    tail.reverse()
    return tail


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
    # Kesim noktası ADV-IN içeriyorsa ve ADV-OUT henüz geçmediyse geriye çek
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


def splice_variant_with_ercdn(
    source_m3u8: str,
    name: str,
    ercdn_m3u8: str | None = None,
    max_segments: int = MAX_SEGMENTS,
    max_discontinuity_segments: int = MAX_DISCONTINUITY_SEGMENTS,
) -> str:
    src_lines = [ln.strip() for ln in source_m3u8.splitlines() if ln.strip()]
    adv_records = extract_tail_adv_records(ercdn_m3u8, name=name) if ercdn_m3u8 else []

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
            full_url = urljoin(MASTER_URL, ln)
            dur, desc, adv, raw_extinf = current_extinf
            items.append((list(pending_prefix), dur, desc, adv, raw_extinf, full_url))
            pending_prefix = []
            current_extinf = None

    out: list[str] = list(header)
    in_crea = False
    adv_idx = 0
    used_inner_disc = 0
    entry_disc_kept = False
    last_adv_url: str | None = None
    last_adv_out_idx: int | None = None

    for prefix, dur, desc, adv, raw_extinf, seg_url in items:
        is_ad = is_ad_entry(prefix, raw_extinf, adv, seg_url)
        src_has_adv_out = has_adv_out(prefix, raw_extinf, adv)

        if is_ad:
            if in_crea and seg_url == last_adv_url and not src_has_adv_out:
                continue

            if not in_crea:
                in_crea = True
                adv_idx = 0
                used_inner_disc = 0
                entry_disc_kept = False

            if adv_records and adv_idx < len(adv_records):
                adv_prefix, adv_extinf, adv_url = adv_records[adv_idx]
                adv_idx += 1

                for tag_list in (prefix, adv_prefix):
                    for tag in tag_list:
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

                a_dur, a_desc, a_adv = parse_extinf(adv_extinf)
                if adv_idx == 1:
                    a_adv = upsert_adv(a_adv, ["ADV-IN=0", "ADV-TYPE=ADV"])
                out.append(format_extinf(a_dur, a_desc, a_adv))
                last_adv_out_idx = len(out) - 1
                out.append(adv_url)
                last_adv_url = adv_url

                # crea bitişini doğrudan ADV-OUT üzerinden anla
                if has_adv_out(adv_prefix, adv_extinf, a_adv) or src_has_adv_out:
                    in_crea = False
                    adv_idx = 0
                    used_inner_disc = 0
                    entry_disc_kept = False
                    last_adv_url = None
                    last_adv_out_idx = None
                    out.append("#EXT-X-DISCONTINUITY")
            else:
                out.extend(prefix)
                adv_tokens = upsert_adv(adv, ["ADV-IN=0", "ADV-TYPE=ADV"]) if adv_idx == 0 else adv
                out.append(format_extinf(dur, desc, adv_tokens))
                last_adv_out_idx = len(out) - 1
                out.append(seg_url)
                last_adv_url = seg_url
                adv_idx += 1

                if src_has_adv_out:
                    in_crea = False
                    adv_idx = 0
                    used_inner_disc = 0
                    entry_disc_kept = False
                    last_adv_url = None
                    last_adv_out_idx = None
                    out.append("#EXT-X-DISCONTINUITY")
            continue

        # Normal daioncdn segmentine gelindi: açık kalmış ADV bloğu varsa ADV-OUT ile kapat
        if in_crea and last_adv_out_idx is not None:
            p_dur, p_desc, p_adv = parse_extinf(out[last_adv_out_idx])
            _, rem_ms = remainder_from_normal_dur(dur)
            out_ms = rem_ms if dur < SLOT_SECONDS and rem_ms > 0 else dur_to_ms(p_dur)
            out[last_adv_out_idx] = format_extinf(
                p_dur,
                p_desc,
                upsert_adv(p_adv, [f"ADV-OUT={out_ms}"]),
            )
            in_crea = False
            adv_idx = 0
            used_inner_disc = 0
            entry_disc_kept = False
            last_adv_url = None
            last_adv_out_idx = None
            if "#EXT-X-DISCONTINUITY" not in prefix:
                out.append("#EXT-X-DISCONTINUITY")

        out.extend(prefix)
        out.append(format_extinf(dur, desc, adv))
        out.append(seg_url)

    # Manifest sonu hâlâ ADV-OUT görmeden bittiyse çıkış etiketini kapat
    if in_crea and last_adv_out_idx is not None:
        p_dur, p_desc, p_adv = parse_extinf(out[last_adv_out_idx])
        out[last_adv_out_idx] = format_extinf(
            p_dur,
            p_desc,
            upsert_adv(p_adv, [f"ADV-OUT={dur_to_ms(p_dur)}"]),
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
    return "\n".join(out) + "\n"


@app.route("/master.m3u8")
def master():
    return Response(MASTER_M3U8, mimetype="application/vnd.apple.mpegurl")


@app.route("/tv8_<quality>.m3u8")
def variant(quality: str):
    if quality not in QUALITY_MAP:
        abort(404)

    raw_max = request.args.get("max_segments", "").strip()
    max_segments = int(raw_max) if raw_max.isdigit() else MAX_SEGMENTS

    raw_disc = request.args.get("max_discontinuity_segments", "").strip()
    max_disc = int(raw_disc) if raw_disc.isdigit() else MAX_DISCONTINUITY_SEGMENTS

    channel = request.args.get("channel", "tv8").strip().lower() or "tv8"

    try:
        source_m3u8 = get_variant_playlist_cached(quality)
    except requests.RequestException as exc:
        return Response(f"#EXTM3U\n#EXT-X-ERROR: {exc}\n", status=502)

    ercdn_m3u8: str | None = None
    try:
        ercdn_m3u8 = fetch_ercdn_manifest_cached(channel, quality=quality)
    except requests.RequestException:
        ercdn_m3u8 = None

    rendered = splice_variant_with_ercdn(
        source_m3u8=source_m3u8,
        name=channel,
        ercdn_m3u8=ercdn_m3u8,
        max_segments=max_segments,
        max_discontinuity_segments=max_disc,
    )
    return Response(rendered, mimetype="application/vnd.apple.mpegurl")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
