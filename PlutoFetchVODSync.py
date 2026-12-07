"""Montagem VOD por secoes HLS independentes."""
import json
import math
import re
import subprocess
import sys
from pathlib import Path


def probe(path):
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,duration",
            "-of", "json", str(path)
        ],
        capture_output=True,
        text=True,
        check=True
    )
    durations = {}
    for stream in json.loads(result.stdout)["streams"]:
        try:
            value = float(stream["duration"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(value):
            kind = stream["codec_type"]
            durations[kind] = max(
                value, durations.get(kind, 0.0)
            )
    return durations


def split_playlist(path, prefix, work):
    path = Path(path)
    lines = path.read_text(
        encoding="utf-8-sig"
    ).splitlines()

    if not lines or lines[0].strip() != "#EXTM3U":
        raise RuntimeError("Invalid HLS playlist")

    groups = [[]]
    durations = [0.0]
    active_key = None
    pending = None

    for raw in lines[1:]:
        line = raw.strip()

        if line == "#EXT-X-DISCONTINUITY":
            if pending is not None:
                raise RuntimeError(
                    "Discontinuity inside segment"
                )
            if groups[-1]:
                groups.append([])
                durations.append(0.0)

        elif line.startswith("#EXT-X-KEY:"):
            active_key = line

        elif line.startswith((
            "#EXT-X-BYTERANGE:",
            "#EXT-X-MAP:"
        )):
            raise RuntimeError(
                "Unsupported HLS segment format"
            )

        elif line.startswith("#EXTINF:"):
            if pending is not None:
                raise RuntimeError(
                    "Consecutive EXTINF entries"
                )
            pending = float(
                line.split(":", 1)[1].split(",", 1)[0]
            )

        elif line and not line.startswith("#"):
            if pending is None:
                raise RuntimeError(
                    "HLS segment without EXTINF"
                )

            asset = (path.parent / line).resolve()

            if not asset.is_file() or not asset.stat().st_size:
                raise FileNotFoundError(asset)

            groups[-1].append((
                pending,
                active_key,
                asset.as_uri()
            ))
            durations[-1] += pending
            pending = None

    if pending is not None:
        raise RuntimeError("Incomplete HLS playlist")

    groups = [
        (group, duration)
        for group, duration in zip(groups, durations)
        if group
    ]

    if not groups:
        raise RuntimeError("Empty HLS playlist")

    result = []

    for index, (group, duration) in enumerate(
        groups, 1
    ):
        target = work / f"{prefix}_{index:02d}.m3u8"

        maximum = math.ceil(
            max(item[0] for item in group)
        )

        output = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{max(1, maximum)}",
            "#EXT-X-MEDIA-SEQUENCE:0",
            "#EXT-X-PLAYLIST-TYPE:VOD"
        ]

        previous_key = None

        for seconds, key, uri in group:
            if key != previous_key:
                if key is not None:
                    def rewrite_key(match):
                        original = match.group(1)

                        if "://" in original:
                            raise RuntimeError(
                                "Remote key in local playlist"
                            )

                        key_path = (
                            path.parent / original
                        ).resolve()

                        if not key_path.is_file():
                            raise FileNotFoundError(key_path)

                        return (
                            'URI="' +
                            key_path.as_uri() +
                            '"'
                        )

                    output.append(re.sub(
                        r'URI="([^"]+)"',
                        rewrite_key,
                        key
                    ))

                elif previous_key is not None:
                    output.append(
                        "#EXT-X-KEY:METHOD=NONE"
                    )

                previous_key = key

            output.extend([
                f"#EXTINF:{seconds:.6f},",
                uri
            ])

        output.append("#EXT-X-ENDLIST")
        target.write_text(
            "\n".join(output) + "\n",
            encoding="utf-8"
        )
        result.append((target, duration))

    return result


def execute(command):
    subprocess.run(command, check=True)


def merge_sections(video, audio, output):
    if audio is None:
        raise RuntimeError(
            "Separate audio track required"
        )

    video = Path(video)
    audio = Path(audio)
    output = Path(output)

    work = video.parent / "vod_sync_parts"
    work.mkdir(parents=True, exist_ok=True)

    video_groups = split_playlist(
        video, "video", work
    )
    audio_groups = split_playlist(
        audio, "audio", work
    )

    if len(video_groups) != len(audio_groups):
        raise RuntimeError(
            "Video/audio section counts differ: "
            f"{len(video_groups)} / "
            f"{len(audio_groups)}"
        )

    expected = 0.0
    parts = []

    for index, (
        (vp, vd), (ap, ad)
    ) in enumerate(
        zip(video_groups, audio_groups), 1
    ):
        if abs(vd - ad) > max(
            0.8, max(vd, ad) * 0.005
        ):
            raise RuntimeError(
                f"Section {index} mismatch: "
                f"video={vd:.3f}, audio={ad:.3f}"
            )

        part = work / f"part_{index:02d}.mp4"

        print(
            f"\n[Sync] Part {index}/"
            f"{len(video_groups)}"
            f" | video {vd:.3f}s"
            f" | audio {ad:.3f}s",
            flush=True
        )

        execute([
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "warning",
            "-nostdin",
            "-y",
            "-fflags", "+genpts",
            "-protocol_whitelist",
            "file,crypto,data",
            "-allowed_extensions", "ALL",
            "-i", str(vp),
            "-fflags", "+genpts",
            "-protocol_whitelist",
            "file,crypto,data",
            "-allowed_extensions", "ALL",
            "-i", str(ap),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-af",
            "aresample=async=1000:first_pts=0",
            "-avoid_negative_ts", "make_zero",
            "-f", "mp4",
            str(part)
        ])

        found = probe(part)

        if not {"video", "audio"} <= found.keys():
            raise RuntimeError(
                f"Missing tracks in part {index}"
            )

        if min(
            found["video"], found["audio"]
        ) < vd - max(2.0, vd * 0.01):
            raise RuntimeError(
                f"Incomplete part {index}: {found}"
            )

        if abs(
            found["video"] - found["audio"]
        ) > 2:
            raise RuntimeError(
                f"A/V mismatch in part {index}: {found}"
            )

        expected += (vd + ad) / 2
        parts.append(part)

    concat = work / "concat.txt"

    def quote(path):
        return (
            "'" +
            str(path.resolve()).replace(
                "'", "'\\''"
            ) +
            "'"
        )

    concat.write_text(
        "".join(
            "file " + quote(part) + "\n"
            for part in parts
        ),
        encoding="utf-8"
    )

    partial = output.with_name(
        output.stem + ".sync.partial.mp4"
    )

    print(
        "\n[Sync] Concatenating "
        f"{len(parts)} sections...",
        flush=True
    )

    execute([
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "warning",
        "-nostdin",
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat),
        "-map", "0:v:0",
        "-map", "0:a:0",
        "-c", "copy",
        "-movflags", "+faststart",
        str(partial)
    ])

    found = probe(partial)

    print(
        f"[Sync] Final: {found}"
        f" | expected {expected:.3f}s",
        flush=True
    )

    if not {"video", "audio"} <= found.keys():
        raise RuntimeError(
            "Missing track in final MP4"
        )

    for kind in ("video", "audio"):
        if abs(
            found[kind] - expected
        ) > max(3.0, expected * 0.005):
            raise RuntimeError(
                f"Incomplete {kind}: {found[kind]}"
            )

    if abs(
        found["video"] - found["audio"]
    ) > 2:
        raise RuntimeError(
            "Final audio/video duration mismatch"
        )

    partial.replace(output)

    print(
        f"\n[Sync] Validated: {output}",
        flush=True
    )

    return output


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(
            "Usage: PlutoFetchVODSync.py "
            "video.m3u8 audio.m3u8 output.mp4"
        )

    merge_sections(*sys.argv[1:])
