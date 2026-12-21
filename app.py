import re
from urllib.parse import urljoin
from flask import Flask, Response, abort
import requests

app = Flask(__name__)

MASTER_URL = (
    "https://tv8.daioncdn.net/tv8/tv8.m3u8"
    "?app=7ddc255a-ef47-4e81-ab14-c0e5f2949788&ce=3"
)
ERA_BASE = "https://rkhubpaomb.turknet.ercdn.net/fwjkgpasof/tv8/"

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

TS_REGEX = re.compile(r"\b(1\d{10,})\b")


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

    # Eşleşme bulunamazsa ilk stream'e düş
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
            return urljoin(MASTER_URL, lines[i + 1])

    raise ValueError("Varyant playlist bulunamadı.")


def ensure_no_desc(line: str) -> str:
    return line if "no desc" in line else f"{line},no desc"


def append_after_no_desc(line: str, suffix: str) -> str:
    line = ensure_no_desc(line)
    return f"{line}{suffix}"


def process_variant_playlist(content: str, quality: str) -> str:
    raw_lines = content.splitlines()
    out_lines = []

    in_crea = False
    crea_seen_count = 0
    last_crea_ts_ms = None
    crea_start_ts = None

    for idx, raw in enumerate(raw_lines):
        line = raw.strip()
        if not line:
            continue

        is_segment = not line.startswith("#")
        full_seg_url = urljoin(MASTER_URL, line) if is_segment else line

        if is_segment and "crea" in full_seg_url:
            crea_seen_count += 1

            # 3 satır geride 1 ile başlayan timestamp ara
            lookback = "\n".join(raw_lines[max(0, idx - 3):idx])
            match = TS_REGEX.search(lookback)
            found_ts = match.group(1) if match else None

            if not in_crea:
                # İlk crea segmenti
                in_crea = True
                crea_start_ts = found_ts
                if found_ts:
                    last_crea_ts_ms = int(found_ts) * 1000
                    seg_out = f"{ERA_BASE}/tv8_{quality}_{found_ts}_era.ts"
                else:
                    seg_out = full_seg_url

                # Önceki satır EXTINF / tag ise ADV-IN ekle
                if out_lines and out_lines[-1].startswith("#EXTINF"):
                    out_lines[-1] = append_after_no_desc(out_lines[-1], ",ADV-IN=0,ADV-TYPE=ADV")
                out_lines.append(seg_out)
            else:
                # İlk crea sonrası segment: +10 saniye (10000 ms)
                if last_crea_ts_ms is not None:
                    last_crea_ts_ms += 10_000
                    ts_val = str(last_crea_ts_ms // 1000)
                    seg_out = f"{ERA_BASE}/tv8_{quality}_{ts_val}_era.ts"
                elif found_ts:
                    ts_val = str(int(found_ts) + 10)
                    seg_out = f"{ERA_BASE}/tv8_{quality}_{ts_val}_era.ts"
                else:
                    seg_out = full_seg_url
                out_lines.append(seg_out)
            continue

        # crea bittiği an
        if in_crea and is_segment:
            in_crea = False
            lookback = "\n".join(raw_lines[max(0, idx - 3):idx])
            end_match = re.search(r"(\d+)(?:\.\d+)?", lookback)
            if crea_start_ts and end_match:
                end_before_dot = end_match.group(1)
                try:
                    diff_val = int(end_before_dot) - int(crea_start_ts)
                    if diff_val >= 0 and out_lines:
                        for j in range(len(out_lines) - 1, -1, -1):
                            if out_lines[j].startswith("#EXTINF"):
                                out_lines[j] = append_after_no_desc(
                                    out_lines[j], f",ADV-OUT={diff_val}000"
                                )
                                break
                except ValueError:
                    pass
            crea_start_ts = None

        if line.startswith("#EXTINF"):
            line = ensure_no_desc(line)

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
