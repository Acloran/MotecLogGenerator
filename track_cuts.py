import json
from pathlib import Path


TRACK_CUT_VERSION = 1


def normalize_geo_line(geo_line):
    if geo_line is None:
        return None
    if len(geo_line) != 4:
        raise ValueError("Each beacon line must contain four latitude/longitude values.")
    return tuple(float(value) for value in geo_line)


def build_track_cut_config(primary_line, secondary_lines=None, *, name="", source_path=""):
    normalized_primary = normalize_geo_line(primary_line)
    if normalized_primary is None:
        raise ValueError("A primary beacon line is required to save a track cut.")

    normalized_secondary = [
        normalize_geo_line(geo_line)
        for geo_line in (secondary_lines or [])
    ]
    return {
        "version": TRACK_CUT_VERSION,
        "name": str(name or "").strip(),
        "source_path": str(source_path or "").strip(),
        "primary_line": list(normalized_primary),
        "secondary_lines": [list(geo_line) for geo_line in normalized_secondary],
    }


def parse_track_cut_config(raw_config):
    if not isinstance(raw_config, dict):
        raise ValueError("Track cut config must be a JSON object.")

    version = int(raw_config.get("version", TRACK_CUT_VERSION))
    if version != TRACK_CUT_VERSION:
        raise ValueError("Unsupported track cut config version: %s" % version)

    primary_line = normalize_geo_line(raw_config.get("primary_line"))
    secondary_lines = [
        normalize_geo_line(geo_line)
        for geo_line in (raw_config.get("secondary_lines") or [])
    ]
    return {
        "version": version,
        "name": str(raw_config.get("name", "") or "").strip(),
        "source_path": str(raw_config.get("source_path", "") or "").strip(),
        "primary_line": primary_line,
        "secondary_lines": secondary_lines,
    }


def save_track_cut_config(path, primary_line, secondary_lines=None, *, name="", source_path=""):
    config = build_track_cut_config(
        primary_line,
        secondary_lines,
        name=name,
        source_path=source_path,
    )
    config_path = Path(path)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return str(config_path)


def load_track_cut_config(path):
    config_path = Path(path)
    raw_config = json.loads(config_path.read_text(encoding="utf-8"))
    parsed = parse_track_cut_config(raw_config)
    parsed["path"] = str(config_path)
    return parsed
