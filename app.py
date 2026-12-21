from datetime import datetime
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
ERA_BASE = "https://rkhubpaomb.turknet.ercdn.net/fwjkgpasof"
ERA_SEP = "-"

# 0 = kırpma kapalı (tüm pencereyi korur); pozitif değer = sondan N segment tutar
MAX_SEGMENTS = 0
# 0 = sınırsız; pozitif değer = crea başlangıcı dışındaki iç DISCONTINUITY sınırı
MAX_DISCONTINUITY_SEGMENTS = 0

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
#EXT-X-STREAM-INF:PROGRAM-ID=4300,AVERAGE-BANDWIDTH=700000,BANDWIDTH=800000,NAME=480p,RESOLUTION=854x480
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

MASTER_TTL_SEC = 10.0
VARIANT_TTL_SEC = 1.5
HTTP_TIMEOUT = (3.0, 5.0)

LOOKBACK_TS_RE = re.compile(r"(?<!\d)(1\d{8,})(?:\.\d+)?(?!\d)")
URL_TS_RE = re.compile(r"(?:^|[_/])(1\d*0)(?=-|\.ts$)")
ISO_DT_RE = re.compile(r"#EXT-X-PROGRAM-DATE-TIME:([^\s]+)")
SEGMENT_TS_RE = re.compile(r"[_-](\d{10,})(?:_era)?\.ts(?:\?.*)?$")
DISC_SEQ_RE = re.compile(r"#EXT-X-DISCONTINUITY-SEQUENCE:(\d+)")
MEDIA_SEQ_RE = re.compile(r"#EXT-X-MEDIA-SEQUENCE:(\d+)")
CREA_UUID_RE = re.compile(r"/crea/([0-9a-fA-F-]{8,})/")
CHANNEL_SLUG_RE = re.compile(r"https?://[^/]+/([^/]+)/")
ADV_PAIR_RE = re.compile(r"ADV-(?:IN|OUT|TYPE)=[^,\s]+")

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

STATE_LOCK = threading.Lock()
MASTER_CACHE: dict[str, object] = {"expires": 0.0, "text": None, "variants": {}}
VARIANT_CACHE: dict[str, tuple[float, str]] = {}
VARIANT_LAST_GOOD_URL: dict[str, str] = {}
CREA_START_CACHE: dict[str, dict[str, int]] = {}
LAST_DISC_SEQ: dict[str, int] = {}
ACTIVE_CREA_STATE: dict[str, dict[str, int | str | None]] = {}


def to_epoch_ms(raw_ts: str) -> int:
    val = int(raw_ts)
    return val if len(raw_ts) >= 13 else val * 1000


def snap_to_10s_ms(ts_ms: int) -> int:
    return (ts_ms // 10_000) * 10_000


def extract_channel_slug(url: str, fallback: str = "tv8") -> str:
    m = CHANNEL_SLUG_RE.search(url)
    if not m:
        return fallback
    slug = m.group(1).strip()
    return slug or fallback


def build_era_url(channel: str, quality: str, ts_ms: int) -> str:
    return f"{ERA_BASE}/{channel}/{channel}_{quality}{ERA_SEP}{ts_ms}_era.ts"


def extract_segment_ts_ms(url: str) -> int | None:
    m = SEGMENT_TS_RE.search(url)
    if not m:
        return None
    val = m.group(1)
    return int(val) if len(val) >= 13 else int(val) * 1000


def fetch_text(url: str) -> str:
    resp = SESSION.get(url, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.text


def get_master_and_variants() -> tuple[str, dict[str, str]]:
    now = time.monotonic()
    with STATE_LOCK:
        cached_text = MASTER_CACHE["text"]
        cached_variants = dict(MASTER_CACHE["variants"])
        if cached_text is not None and now < float(MASTER_CACHE["expires"]):
            return str(cached_text), cached_variants

    try:
        master_text = fetch_text(MASTER_URL)
    except requests.RequestException:
        with STATE_LOCK:
            if MASTER_CACHE["text"] is not None:
                return str(MASTER_CACHE["text"]), dict(MASTER_CACHE["variants"])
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


def extract_url_timestamp(url: str) -> str | None:
    path = url.split("?", 1)[0]
    if not path.endswith(".ts"):
        return None
    stem = path.rsplit("/", 1)[-1][:-3]
    base = stem.split("-", 1)[0]
    match = URL_TS_RE.search(base)
    return match.group(1) if match else None


def find_lookback_timestamp(raw_lines: list[str], seg_idx: int, lookback: int = 3) -> str | None:
    window = raw_lines[max(0, seg_idx - lookback):seg_idx]
    for line in reversed(window):
        if "EXT-X-MEDIA-SEQUENCE" in line or "EXT-X-TARGETDURATION" in line:
            continue
        match = LOOKBACK_TS_RE.search(line)
        if match:
            return match.group(1)
    return None


def parse_iso_epoch_ms(iso_raw: str) -> int | None:
    iso = iso_raw.strip()
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        return int(round(datetime.fromisoformat(iso).timestamp() * 1000))
    except ValueError:
        return None


def find_program_date_epoch_ms(raw_lines: list[str], seg_idx: int) -> int | None:
    for i in range(seg_idx - 1, -1, -1):
        match = ISO_DT_RE.search(raw_lines[i])
        if match:
            return parse_iso_epoch_ms(match.group(1))
    return None


def find_first_program_date_epoch_ms(raw_lines: list[str]) -> int | None:
    for line in raw_lines:
        match = ISO_DT_RE.search(line)
        if match:
            return parse_iso_epoch_ms(match.group(1))
    return None


def extract_sequence_value(raw_lines: list[str], regex: re.Pattern[str]) -> int:
    for line in raw_lines:
        m = regex.search(line.strip())
        if m:
            return int(m.group(1))
    return 0


def parse_extinf_line(line: str) -> tuple[str, str, list[str]]:
    if not line.startswith("#EXTINF:"):
        return line, "", []

    body = line[len("#EXTINF:"):]
    if "," not in body:
        return f"#EXTINF:{body}", "no desc", []

    dur_raw, rest = body.split(",", 1)
    adv_tokens = [t.strip() for t in ADV_PAIR_RE.findall(rest)]
    cleaned_rest = ADV_PAIR_RE.sub("", rest)
    cleaned_rest = re.sub(r"\s*,\s*", ",", cleaned_rest).strip(" ,")

    if not cleaned_rest:
        desc = "no desc"
    elif "no desc" not in cleaned_rest:
        desc = f"{cleaned_rest} no desc"
    else:
        desc = cleaned_rest

    return f"#EXTINF:{dur_raw.strip()}", desc, adv_tokens


def format_extinf_line(dur_part: str, desc: str, adv_tokens: list[str]) -> str:
    tokens = [desc]
    for tok in adv_tokens:
        if tok not in tokens:
            tokens.append(tok)
    return f"{dur_part}, {','.join(tokens)}"


def upsert_extinf_adv(out_lines: list[str], target_idx: int, new_tokens: list[str]) -> None:
    if target_idx < 0 or target_idx >= len(out_lines):
        return
    if not out_lines[target_idx].startswith("#EXTINF:"):
        return

    dur_part, desc, existing = parse_extinf_line(out_lines[target_idx])
    merged: dict[str, str] = {}
    for tok in existing:
        merged[tok.split("=", 1)[0]] = tok
    for tok in new_tokens:
        merged[tok.split("=", 1)[0]] = tok

    out_lines[target_idx] = format_extinf_line(dur_part, desc, list(merged.values()))


def find_last_extinf_index(out_lines: list[str]) -> int | None:
    for i in range(len(out_lines) - 1, -1, -1):
        if out_lines[i].startswith("#EXTINF:"):
            return i
    return None


def get_or_set_crea_start(quality: str, block_key: str, candidate_ms: int) -> int:
    with STATE_LOCK:
        q_cache = CREA_START_CACHE.setdefault(quality, {})
        if block_key in q_cache:
            return q_cache[block_key]
        q_cache[block_key] = candidate_ms
        if len(q_cache) > 128:
            for k in list(q_cache.keys())[:-128]:
                q_cache.pop(k, None)
        return candidate_ms


def next_segment_is_crea(raw_lines: list[str], start_idx: int) -> bool:
    for j in range(start_idx + 1, len(raw_lines)):
        nxt = raw_lines[j].strip()
        if not nxt or nxt.startswith("#"):
            continue
        return "crea" in urljoin(MASTER_URL, nxt)
    return False


def trim_leading_segments(out_lines: list[str], max_segments: int) -> list[str]:
    """Sondan max_segments adet (EXTINF + URL) kaydını bozmadan korur."""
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

    dropped_entries = entries[:-max_segments]
    kept_entries = entries[-max_segments:]

    dropped_disc = 0
    for ent in dropped_entries:
        prefix = ent["prefix_tags"]
        inner = ent["inner_tags"]
        if isinstance(prefix, list):
            dropped_disc += sum(1 for t in prefix if t == "#EXT-X-DISCONTINUITY")
        if isinstance(inner, list):
            dropped_disc += sum(1 for t in inner if t == "#EXT-X-DISCONTINUITY")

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
        prefix = ent["prefix_tags"]
        inner = ent["inner_tags"]
        if isinstance(prefix, list):
            rebuilt.extend(prefix)
        rebuilt.append(str(ent["extinf"]))
        if isinstance(inner, list):
            rebuilt.extend(inner)
        rebuilt.append(str(ent["url"]))

    return rebuilt


def process_variant_playlist(
    content: str,
    quality: str,
    max_segments: int = MAX_SEGMENTS,
    max_discontinuity_segments: int = MAX_DISCONTINUITY_SEGMENTS,
) -> str:
    raw_lines = content.splitlines()
    out_lines: list[str] = []

    base_disc_seq = extract_sequence_value(raw_lines, DISC_SEQ_RE)
    base_media_seq = extract_sequence_value(raw_lines, MEDIA_SEQ_RE)
    window_start_ms = find_first_program_date_epoch_ms(raw_lines)

    disc_seq_jumped = False
    with STATE_LOCK:
        prev_disc_seq = LAST_DISC_SEQ.get(quality)
        if prev_disc_seq is not None and base_disc_seq > prev_disc_seq:
            disc_seq_jumped = True
        LAST_DISC_SEQ[quality] = base_disc_seq
        prev_crea = dict(ACTIVE_CREA_STATE.get(quality, {}))

    disc_count = 0
    seg_count = 0

    in_crea = False
    crea_block_key: str | None = None
    crea_start_ts_ms: int | None = None
    crea_anchor_epoch_ms: int | None = None
    last_crea_ts_ms: int | None = None
    last_era_ts_ms: int | None = None
    crea_segment_idx = 0
    just_exited_crea = False

    pending_crea_entry_disc = False
    crea_disc_seen_in_block = False
    used_disc_in_crea = 0

    has_any_crea_in_window = any("crea" in ln for ln in raw_lines if not ln.startswith("#"))
    pending_seq_jump_out_ms: int | None = None

    if disc_seq_jumped and not has_any_crea_in_window and prev_crea:
        anchor_prev = prev_crea.get("anchor_ms")
        if isinstance(anchor_prev, int) and window_start_ms is not None and window_start_ms >= anchor_prev:
            pending_seq_jump_out_ms = window_start_ms - anchor_prev
        with STATE_LOCK:
            ACTIVE_CREA_STATE.pop(quality, None)

    for idx, raw in enumerate(raw_lines):
        line = raw.strip()
        if not line:
            continue

        if line == "#EXT-X-DISCONTINUITY":
            if in_crea:
                if not crea_disc_seen_in_block:
                    crea_disc_seen_in_block = True
                    disc_count += 1
                    out_lines.append(line)
                elif max_discontinuity_segments > 0 and used_disc_in_crea >= max_discontinuity_segments:
                    continue
                else:
                    used_disc_in_crea += 1
                    disc_count += 1
                    out_lines.append(line)
            else:
                if next_segment_is_crea(raw_lines, idx):
                    pending_crea_entry_disc = True
                disc_count += 1
                out_lines.append(line)
            continue

        if line.startswith("#EXTINF:"):
            dur_part, desc, adv_tokens = parse_extinf_line(line)
            out_lines.append(format_extinf_line(dur_part, desc, adv_tokens))
            continue

        if line.startswith("#"):
            out_lines.append(line)
            continue

        full_seg_url = urljoin(MASTER_URL, line)
        channel_slug = extract_channel_slug(full_seg_url, fallback="tv8")
        _ = base_media_seq + seg_count
        seg_count += 1

        if "crea" in full_seg_url:
            url_ts = extract_url_timestamp(full_seg_url)
            lookback_ts = find_lookback_timestamp(raw_lines, idx, lookback=3)
            iso_epoch_ms = find_program_date_epoch_ms(raw_lines, idx)
            uuid_match = CREA_UUID_RE.search(full_seg_url)
            crea_uuid = uuid_match.group(1) if uuid_match else f"disc-{base_disc_seq + disc_count}"

            last_extinf_idx = find_last_extinf_index(out_lines)

            if not in_crea:
                in_crea = True
                just_exited_crea = False
                crea_segment_idx = 1
                crea_disc_seen_in_block = pending_crea_entry_disc
                pending_crea_entry_disc = False
                used_disc_in_crea = 0
                crea_block_key = f"{channel_slug}:{crea_uuid}:{base_disc_seq + disc_count}"

                chosen_ts_str = url_ts or lookback_ts
                if chosen_ts_str:
                    raw_base_ms = snap_to_10s_ms(to_epoch_ms(chosen_ts_str))
                elif iso_epoch_ms is not None:
                    raw_base_ms = snap_to_10s_ms(iso_epoch_ms)
                else:
                    raw_base_ms = None

                if raw_base_ms is not None:
                    cached_start_ms = get_or_set_crea_start(quality, crea_block_key, raw_base_ms)
                    base_ms = cached_start_ms
                    if last_era_ts_ms is not None and base_ms <= last_era_ts_ms:
                        base_ms = last_era_ts_ms + 10_000

                    crea_start_ts_ms = cached_start_ms
                    crea_anchor_epoch_ms = iso_epoch_ms if iso_epoch_ms is not None else cached_start_ms
                    last_crea_ts_ms = base_ms
                    last_era_ts_ms = base_ms
                    seg_out = build_era_url(channel_slug, quality, base_ms)
                else:
                    crea_start_ts_ms = None
                    crea_anchor_epoch_ms = iso_epoch_ms
                    last_crea_ts_ms = None
                    seg_out = full_seg_url

                if last_extinf_idx is not None:
                    upsert_extinf_adv(out_lines, last_extinf_idx, ["ADV-IN=0", "ADV-TYPE=ADV"])
                out_lines.append(seg_out)
            else:
                crea_segment_idx += 1
                if last_crea_ts_ms is not None:
                    next_ms = last_crea_ts_ms + 10_000
                elif iso_epoch_ms is not None:
                    next_ms = snap_to_10s_ms(iso_epoch_ms) + (crea_segment_idx - 1) * 10_000
                else:
                    next_ms = None

                if next_ms is not None:
                    if last_era_ts_ms is not None and next_ms <= last_era_ts_ms:
                        next_ms = last_era_ts_ms + 10_000
                    last_crea_ts_ms = next_ms
                    last_era_ts_ms = next_ms
                    seg_out = build_era_url(channel_slug, quality, next_ms)
                else:
                    seg_out = full_seg_url

                out_lines.append(seg_out)

            with STATE_LOCK:
                ACTIVE_CREA_STATE[quality] = {
                    "channel": channel_slug,
                    "block_key": crea_block_key,
                    "start_ms": crea_start_ts_ms,
                    "anchor_ms": crea_anchor_epoch_ms,
                    "disc_seq": base_disc_seq + disc_count,
                }
            continue

        last_extinf_idx = find_last_extinf_index(out_lines)

        if in_crea:
            in_crea = False
            just_exited_crea = True
            crea_segment_idx = 0
            pending_crea_entry_disc = False
            crea_disc_seen_in_block = False
            used_disc_in_crea = 0

            end_epoch_ms = find_program_date_epoch_ms(raw_lines, idx)
            anchor_ms = crea_anchor_epoch_ms if crea_anchor_epoch_ms is not None else crea_start_ts_ms

            if anchor_ms is not None and end_epoch_ms is not None and end_epoch_ms >= anchor_ms:
                diff_ms = end_epoch_ms - anchor_ms
                if last_extinf_idx is not None:
                    upsert_extinf_adv(out_lines, last_extinf_idx, [f"ADV-OUT={diff_ms}"])

            crea_block_key = None
            crea_start_ts_ms = None
            crea_anchor_epoch_ms = None
            last_crea_ts_ms = None

            with STATE_LOCK:
                ACTIVE_CREA_STATE.pop(quality, None)
        else:
            pending_crea_entry_disc = False

        seg_ts_ms = extract_segment_ts_ms(full_seg_url)
        if seg_ts_ms is not None:
            if just_exited_crea and last_era_ts_ms is not None and seg_ts_ms <= last_era_ts_ms:
                seg_ts_ms = last_era_ts_ms + 10_000
                full_seg_url = re.sub(
                    r"([_-])\d{10,}(\.ts(?:\?.*)?)$",
                    rf"\g<1>{seg_ts_ms}\2",
                    full_seg_url,
                )
            if last_era_ts_ms is None or seg_ts_ms > last_era_ts_ms:
                last_era_ts_ms = seg_ts_ms
        just_exited_crea = False

        out_lines.append(full_seg_url)

    if pending_seq_jump_out_ms is not None:
        first_extinf = next((i for i, l in enumerate(out_lines) if l.startswith("#EXTINF:")), None)
        if first_extinf is not None:
            upsert_extinf_adv(out_lines, first_extinf, [f"ADV-OUT={pending_seq_jump_out_ms}"])

    out_lines = trim_leading_segments(out_lines, max_segments)
    return "\n".join(out_lines) + "\n"


@app.route("/master.m3u8")
def master():
    return Response(MASTER_M3U8, mimetype="application/vnd.apple.mpegurl")


@app.route("/tv8_<quality>.m3u8")
def variant(quality: str):
    if quality not in QUALITY_MAP:
        abort(404)

    raw_max = request.args.get("max_segments", "").strip()
    max_segments = int(raw_max) if raw_max.isdigit() else MAX_SEGMENTS

    raw_max_disc = request.args.get("max_discontinuity_segments", "").strip()
    max_disc = int(raw_max_disc) if raw_max_disc.isdigit() else MAX_DISCONTINUITY_SEGMENTS

    try:
        processed = process_variant_playlist(
            get_variant_playlist_cached(quality),
            quality,
            max_segments=max_segments,
            max_discontinuity_segments=max_disc,
        )
        return Response(processed, mimetype="application/vnd.apple.mpegurl")
    except requests.RequestException as exc:
        return Response(f"#EXTM3U\n#EXT-X-ERROR: {exc}\n", status=502)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
