---
name: continuity-radar
description: >-
  Manuscript continuity, POV discipline, tense consistency, character presence,
  death/resurrection tracking, and travel-time feasibility integrated with
  sov_pub_kit/radar.py. Use when auditing drafts for plot holes or craft drift.
metadata:
  layer: domain-knowledge-pack
  app: publishing
  privacy_tier: public
  verified_at: "2026-12-01"
  expires_at: "2027-06-01"
---

# Continuity & Craft Radar Protocol (Sage — Continuity Editor Hat)

## 1. Automated Deterministic Checks (`sov_pub_kit.radar`)
Always run `python3 -m sov_pub_kit.radar` on structured chapter inputs before editorial sign-off:
- **`POV_PERSON_DRIFT` / `HEAD_HOPPING`:** Flags unannounced shifts between first-person and third-person narration or multiple interior POVs inside a single scene (dialogue text inside quotes is exempted).
- **`TENSE_DRIFT`:** Flags past↔present tense jumps within a scene (frame narratives such as epistolary openers should be explicitly reviewed or dismissed).
- **`ABSENT_CHARACTER`:** Flags characters acting or speaking in a scene where they are not in the scene's present cast.
- **`DEAD_CHARACTER_ACTION`:** Flags characters previously marked deceased performing live actions in later scenes (flashbacks/ghosts require explicit dismissal with rationale).
- **`IMPOSSIBLE_TRAVEL`:** Flags consecutive scenes placing the same character in distant locations faster than feasible travel time.

## 2. Sticky Dismissals & Triage Discipline
- Never silence findings blindly: every dismissal must record a concrete reason (e.g., *"intentional epistolary present-tense frame"*).
- Key dismissals by **content hash** (or stable `(scene_id, code, content_hash)`) so legitimate dismissals survive chapter re-imports and renumbering without hiding genuinely new errors.
- Treat `severity == "error"` findings as release blockers; review all `warn` findings before locking copy.
