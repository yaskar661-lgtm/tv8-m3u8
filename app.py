from datetime import datetime
import re
from urllib.parse import urljoin
from flask import Flask, Response, abort
import requests

app = Flask(__name__)

MASTER_URL = (
    "https://tv8.daioncdn.net/tv8/tv8.m3u8"
    "?app=7ddc255a-ef47-4e81-ab14-c0e5f2949788&ce=3"
)
ERA_BASE = "https://rkhubpaomb.turknet.ercdn.net/fwjkgpasof/tv8"
ERA_SEP = "-"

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

LOOKBACK_TS_RE = re.compile(r"(?<!\d)(1\d{8,})(?:\.\d+)?(?!\d)")
URL_TS_RE = re.compile(r"(?:^|[_/])(1\d*0)(?=-|\.ts$)")
ISO_DT_RE = re.compile(r"#EXT-X-PROGRAM-DATE-TIME:([^\s]+)")
DOT_NUM_RE = re.compile(r"(\d+)(?:\.\d+)?")
SEGMENT_TS_RE = re.compile(r"-(\d{10,})(?:_era)?\.ts(?:\?.*)?$")


def to_epoch_ms(raw_ts: str) -> int:
    val = int(raw_ts)
    return val if len(raw_ts) >= 13 else val * 1000


def snap_to_10s_ms(ts_ms: int) -> int:
    return (ts_ms // 10_000) * 10_000


def build_era_url(quality: str, ts_ms: int) -> str:
    return f"{ERA_BASE}/tv8_{quality}{ERA_SEP}{ts_ms}_era.ts"


def extract_segment_ts_ms(url: str) -> int | None:
    m = SEGMENT_TS_RE.search(url)
    if not m:
        return None
    val = m.group(1)
    return int(val) if len(val) >= 13 else int(val) * 1000


def fetch_text(url: str) -> str:
    resp = requests.get(url, headers=HEADERS, timeout=10)
    resp.raise_for_status()
    return resp.text


def resolve_variant_url(quality: str) -> str:
    master_text = fetch_text(MASTER_URL)
    lines = [line.strip() for line in master_text.splitlines() if line.strip()]
    res, name = QUALITY_MAP[quality]

    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF") and (res in line or f"NAME={name}" in line):
            if i + 1 < len(lines):
                return urljoin(MASTER_URL, lines[i + 1])

    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
            return urljoin(MASTER_URL, lines[i + 1])

    raise ValueError("Varyant playlist bulunamadı.")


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
        match = LOOKBACK_TS_RE.search(line)
        if match:
            return match.group(1)
    return None


def find_program_date_epoch_ms(raw_lines: list[str], seg_idx: int) -> int | None:
    for i in range(seg_idx - 1, -1, -1):
        match = ISO_DT_RE.search(raw_lines[i])
        if match:
            iso = match.group(1).replace("Z", "+00:00")
            try:
                return int(round(datetime.fromisoformat(iso).timestamp() * 1000))
            except ValueError:
                return None
    return None


def strip_existing_adv(line: str) -> str:
    return re.sub(r",ADV-(?:IN|OUT|TYPE)=[^,\s]+", "", line)


def ensure_no_desc(line: str) -> str:
    line = strip_existing_adv(line)
    if "no desc" in line:
        return line
    if line.startswith("#EXTINF:"):
        parts = line.split(",", 1)
        if len(parts) == 1:
            return f"{line}, no desc"
        desc = parts[1].strip()
        return f"{parts[0]}, {desc} no desc" if desc else f"{parts[0]}, no desc"
    return f"{line},no desc"


def append_after_no_desc(line: str, suffix: str) -> str:
    return f"{ensure_no_desc(line)}{suffix}"


def set_last_extinf_suffix(out_lines: list[str], suffix: str) -> None:
    for i in range(len(out_lines) - 1, -1, -1):
        if out_lines[i].startswith("#EXTINF"):
            out_lines[i] = append_after_no_desc(out_lines[i], suffix)
            return


def process_variant_playlist(content: str, quality: str) -> str:
    raw_lines = content.splitlines()
    out_lines: list[str] = []

    in_crea = False
    crea_start_ts_ms: int | None = None
    last_crea_ts_ms: int | None = None
    last_emitted_ts_ms: int | None = None
    crea_segment_idx = 0

    for idx, raw in enumerate(raw_lines):
        line = raw.strip()
        if not line:
            continue

        if line.startswith("#EXTINF"):
            out_lines.append(ensure_no_desc(line))
            continue

        if line.startswith("#"):
            out_lines.append(line)
            continue

        full_seg_url = urljoin(MASTER_URL, line)

        if "crea" in full_seg_url:
            url_ts = extract_url_timestamp(full_seg_url)
            lookback_ts = find_lookback_timestamp(raw_lines, idx, lookback=3)
            iso_epoch_ms = find_program_date_epoch_ms(raw_lines, idx)

            if not in_crea:
                in_crea = True
                crea_segment_idx = 1

                chosen_ts_str = url_ts or lookback_ts
                if chosen_ts_str:
                    base_ms = snap_to_10s_ms(to_epoch_ms(chosen_ts_str))
                elif iso_epoch_ms is not None:
                    base_ms = snap_to_10s_ms(iso_epoch_ms)
                else:
                    base_ms = None

                if base_ms is not None:
                    # Önceki segment damgasının gerisine düşmesini engelle
                    if last_emitted_ts_ms is not None and base_ms <= last_emitted_ts_ms:
                        base_ms = snap_to_10s_ms(last_emitted_ts_ms) + 10_000

                    crea_start_ts_ms = base_ms
                    last_crea_ts_ms = base_ms
                    last_emitted_ts_ms = base_ms
                    seg_out = build_era_url(quality, base_ms)
                else:
                    crea_start_ts_ms = None
                    last_crea_ts_ms = None
                    seg_out = full_seg_url

                set_last_extinf_suffix(out_lines, ",ADV-IN=0,ADV-TYPE=ADV")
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
                    if last_emitted_ts_ms is not None and next_ms <= last_emitted_ts_ms:
                        next_ms = last_emitted_ts_ms + 10_000
                    last_crea_ts_ms = next_ms
                    last_emitted_ts_ms = next_ms
                    seg_out = build_era_url(quality, next_ms)
                else:
                    seg_out = full_seg_url

                out_lines.append(seg_out)
            continue

        # crea bittiği an (normal segment geldiğinde)
        if in_crea:
            in_crea = False
            crea_segment_idx = 0

            lookback_text = "\n".join(raw_lines[max(0, idx - 3):idx])
            end_match = DOT_NUM_RE.search(lookback_text)
            end_epoch_ms = find_program_date_epoch_ms(raw_lines, idx)

            if crea_start_ts_ms is not None:
                diff_ms: int | None = None
                if end_match:
                    candidate_ms = to_epoch_ms(end_match.group(1))
                    if candidate_ms >= crea_start_ts_ms:
                        diff_ms = candidate_ms - crea_start_ts_ms
                if diff_ms is None and end_epoch_ms is not None and end_epoch_ms >= crea_start_ts_ms:
                    diff_ms = end_epoch_ms - crea_start_ts_ms

                if diff_ms is not None:
                    set_last_extinf_suffix(out_lines, f",ADV-OUT={diff_ms}")

            crea_start_ts_ms = None
            last_crea_ts_ms = None

        seg_ts_ms = extract_segment_ts_ms(full_seg_url)
        if seg_ts_ms is not None:
            if last_emitted_ts_ms is not None and seg_ts_ms <= last_emitted_ts_ms:
                seg_ts_ms = last_emitted_ts_ms + 10_000
            last_emitted_ts_ms = seg_ts_ms

        out_lines.append(full_seg_url)

    return "\n".join(out_lines) + "\n"


@app.route("/master.m3u8")
def master():
    return Response(MASTER_M3U8, mimetype="application/vnd.apple.mpegurl")


@app.route("/tv8_<quality>.m3u8")
def variant(quality: str):
    if quality not in QUALITY_MAP:
        abort(404)
    try:
        variant_url = resolve_variant_url(quality)
        content = fetch_text(variant_url)
        processed = process_variant_playlist(content, quality)
        return Response(processed, mimetype="application/vnd.apple.mpegurl")
    except requests.RequestException as exc:
        return Response(f"#EXTM3U\n#EXT-X-ERROR: {exc}\n", status=502)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
