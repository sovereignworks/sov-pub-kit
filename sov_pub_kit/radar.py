"""Deterministic, local manuscript continuity checks."""

import argparse
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class SceneInput:
    scene_id: str
    text: str
    person: str = "first"
    tense: str = "past"
    location_id: str | None = None
    time_minutes: int | None = None
    present_characters: tuple[str, ...] = ()
    dead_characters: tuple[str, ...] = ()

    def __post_init__(self):
        _nonempty(self.scene_id, "scene_id")
        if self.person not in {"first", "third"}:
            raise ValueError("person must be first or third")
        if self.tense not in {"past", "present"}:
            raise ValueError("tense must be past or present")
        if self.time_minutes is not None and type(self.time_minutes) is not int:
            raise ValueError("time_minutes must be an int or None")


@dataclass(frozen=True)
class TravelEdge:
    from_loc: str
    to_loc: str
    min_minutes: int

    def __post_init__(self):
        _nonempty(self.from_loc, "from_loc")
        _nonempty(self.to_loc, "to_loc")
        if type(self.min_minutes) is not int or self.min_minutes < 0:
            raise ValueError("min_minutes must be a nonnegative int")


@dataclass(frozen=True)
class RadarFinding:
    code: str
    severity: str
    scene_id: str
    line_num: int
    message: str
    quote: str

    @property
    def excerpt(self) -> str:
        return self.quote


def finding_fingerprint(finding: RadarFinding) -> str:
    return hashlib.sha256(
        f"{finding.code}|{finding.scene_id}|{finding.excerpt.strip().lower()}".encode()
    ).hexdigest()[:16]


def _nonempty(value, field):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty str")


_PERSON = re.compile(r"\bI\b|(?i:\b(me|my|mine|myself|we|us|our|ours)\b)")
_MIND = re.compile(
    r"\b(he|she|they)\s+(?:secretly\s+|silently\s+|inwardly\s+)?"
    r"(thought|knew|felt|wondered|realized|believed|hoped|feared)\b",
    re.I,
)
_PRESENT = re.compile(
    r"(?i:\b(?:he|she)\s+(?:walks|runs|opens|closes|stares|looks|whispers|"
    r"shouts|reaches|grabs|steps|turns|stands|sits|is)\b)|"
    r"\bI\s+(?:walk|run|open|close|stare|look|whisper|shout|reach|grab|"
    r"step|turn|stand|sit|am)\b"
)
_PAST = re.compile(
    r"\b(?:I|he|she|they)\s+(?:walked|ran|opened|closed|stared|looked|"
    r"whispered|shouted|reached|grabbed|stepped|turned|stood|sat|was|were)\b",
    re.I,
)
_ACTION = (
    r"\s+(?:said|asked|replied|whispered|shouted|walked|stepped|entered|"
    r"smiled|frowned|nodded|pointed|grabbed|turned|ran|stood|sat)\b"
)


def strip_dialogue(line: str) -> str:
    return re.sub(r'"[^"]*"|\u201c[^\u201d]*\u201d', " ", line)


def _narrative(scene, line, number):
    narrative = strip_dialogue(line)
    if scene.person == "third":
        pattern, code = _PERSON, "POV_PERSON_DRIFT"
    else:
        pattern, code = _MIND, "HEAD_HOPPING"
    if pattern.search(narrative):
        yield RadarFinding(
            code,
            "warn",
            scene.scene_id,
            number,
            "Narrative perspective differs from the scene POV.",
            line,
        )
    pattern = _PRESENT if scene.tense == "past" else _PAST
    if pattern.search(narrative):
        yield RadarFinding(
            "TENSE_DRIFT",
            "warn",
            scene.scene_id,
            number,
            f"Narrative verb differs from {scene.tense} tense.",
            line,
        )


def _presence(scene, line, number, known_characters):
    dead_set = set(scene.dead_characters)
    present_set = set(scene.present_characters)
    candidates = [(name, "DEAD_CHARACTER_ACTION") for name in scene.dead_characters]
    if present_set:
        candidates.extend(
            (name, "ABSENT_CHARACTER")
            for name in known_characters
            if name not in present_set and name not in dead_set
        )
    for name, code in candidates:
        if re.search(rf"\b{re.escape(name)}" + _ACTION, line, re.I):
            yield RadarFinding(
                code,
                "error",
                scene.scene_id,
                number,
                f"{name} acts despite being marked dead or absent.",
                line,
            )


def _edge_map(travel_edges):
    result = {}
    for edge in travel_edges:
        for key in ((edge.from_loc, edge.to_loc), (edge.to_loc, edge.from_loc)):
            result[key] = min(result.get(key, edge.min_minutes), edge.min_minutes)
    return result


def _travel(prev, cur, edges):
    if not prev.location_id or not cur.location_id:
        return
    if prev.location_id == cur.location_id:
        return
    if prev.time_minutes is None or cur.time_minutes is None:
        return
    min_m = edges.get((prev.location_id, cur.location_id))
    if min_m is None:
        return
    previous_characters = set(prev.present_characters)
    shared = [name for name in cur.present_characters if name in previous_characters]
    elapsed = cur.time_minutes - prev.time_minutes
    if elapsed < min_m:
        for name in shared:
            message = (
                f"{name} travels from {prev.location_id} to {cur.location_id} "
                f"in {elapsed} minutes, requiring at least {min_m} minutes."
            )
            yield RadarFinding("IMPOSSIBLE_TRAVEL", "error", cur.scene_id, 1, message, "")


def run_radar(
    book_id: str,
    scenes: Sequence[SceneInput],
    *,
    known_characters: Sequence[str] = (),
    travel_edges: Sequence[TravelEdge] = (),
    dismissed: set[tuple[str, str, int]] | None = None,
    dismissed_fingerprints: set[str] | None = None,
) -> dict:
    findings = []
    edges = _edge_map(travel_edges)
    for index, scene in enumerate(scenes):
        for number, line in enumerate(scene.text.splitlines(), 1):
            findings.extend(_narrative(scene, line, number))
            findings.extend(_presence(scene, line, number, known_characters))
        if index:
            findings.extend(_travel(scenes[index - 1], scene, edges))
    excluded = dismissed or set()
    findings = [
        f
        for f in findings
        if (f.code, f.scene_id, f.line_num) not in excluded
        and finding_fingerprint(f) not in (dismissed_fingerprints or set())
    ]
    error_count = sum(f.severity == "error" for f in findings)
    report = {
        "schema_version": 1,
        "book_id": book_id,
        "ok": error_count == 0,
        "scenes_checked": len(scenes),
        "error_count": error_count,
        "warn_count": sum(f.severity == "warn" for f in findings),
        "checks_run": ["pov_person", "tense", "character_presence", "location_travel"],
        "findings": [{**asdict(f), "fingerprint": finding_fingerprint(f)} for f in findings],
    }
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":")).encode("utf-8")
    report["report_sha256"] = hashlib.sha256(canonical).hexdigest()
    return report


def _write_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(report, sort_keys=True, indent=2) + "\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--out-report", required=True, type=Path)
    args = parser.parse_args(argv)
    data = json.loads(args.input.read_text(encoding="utf-8"))
    scenes = []
    for item in data["scenes"]:
        fields = dict(item)
        for key in ("present_characters", "dead_characters"):
            fields[key] = tuple(fields.get(key, ()))
        scenes.append(SceneInput(**fields))
    report = run_radar(
        data["book_id"],
        scenes,
        known_characters=data.get("known_characters", ()),
        travel_edges=[TravelEdge(**edge) for edge in data.get("travel_edges", ())],
        dismissed={tuple(item) for item in data.get("dismissed", ())},
        dismissed_fingerprints={str(item) for item in data.get("dismissed_fingerprints", ())},
    )
    _write_report(args.out_report, report)
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
