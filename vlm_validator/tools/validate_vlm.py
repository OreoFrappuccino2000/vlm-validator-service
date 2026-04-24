"""
validate_vlm.py  –  Dify Plugin Tool
=====================================
Validates and cleans VLM (Vision Language Model) output for PUBG Mobile
e-sports commentary, optimized for short-video delivery.

Architecture (3 layers):
  L1. Schema & basic cleaning
      - Build ground-truth k→video_time map from extracted frames
      - Override video_time with ground truth, log drift
      - Drop out-of-range k, unresolvable timestamps, low-confidence events
      - Smart deduplication by (type, actor, target) — NOT just type
      - Assign priority per conflict_rules.md (5 tiers)
  L2. E-sports logic validation
      - Timestamp monotonicity
      - Kill-chain causality (knock → elimination/revival ordering)
      - State machine (alive → knocked → eliminated → alive*)
      - Short-video rhythm optimization (density, climax points)
  L3. Semantic enrichment
      - Intent recognition: multi_kill / rescue_attempt / team_fight / team_wipe
      - Preserves original VLM-extracted player / team names verbatim
      - Event-chain construction (optional)

Returns cleaned four-dimensional output (events/views/metrics/squads)
plus intent_analysis, drift_log, short_video_optimization, sanity_checks, stats.

Game-IP extensibility: a `game_type` parameter is reserved so the same plugin
shell can host other game-specific rule packs in the future (valorant, ml, etc.).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from typing import Any, Dict, Generator, List, Optional, Tuple

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage

# ─────────────────────────────────────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────────────────────────────────────

DEBUG = os.environ.get("DEBUG", "0").strip().lower() in ("1", "true", "yes", "y")

logger = logging.getLogger("vlm_validator")
if not logger.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("[VLM-VALIDATOR] %(levelname)s %(message)s"))
    logger.addHandler(_h)
logger.setLevel(logging.DEBUG if DEBUG else logging.INFO)

# ─────────────────────────────────────────────────────────────────────────────
# Constants — PUBG Mobile defaults (aligned with conflict_rules.md & skills.md)
# ─────────────────────────────────────────────────────────────────────────────

# Event priority — 5 tiers from conflict_rules.md (1 = highest)
# Covers all 44 event types defined in the PUBG Mobile VLM prompt (Combat /
# Support / Utility / Position / Zone / Vehicle / Special / Highlight-add-ons)
# plus a few generic aliases we keep for backward compatibility
# (e.g. "kill", "knock", "revive").
_EVENT_PRIORITY_MAP: Dict[str, int] = {
    # ─── Tier 1: kill-class (highest priority, climax points) ───────────
    "player_elimination": 1, "team_elimination": 1, "finish_confirmed": 1,
    # Highlight add-ons (kill sub-types + chicken dinner + blue-zone death)
    "headshot_kill": 1, "blue_zone_death": 1, "chicken_dinner": 1,
    # generic aliases
    "kill": 1, "final_kill": 1, "execution": 1, "elimination": 1,

    # ─── Tier 2: knock / fight-start (high-impact combat beats) ─────────
    "player_knock": 2, "teamfight_start": 2,
    # Highlight add-ons (airdrop contest is a fight-opener)
    "airdrop_contest": 2,
    # generic aliases
    "knock": 2, "down": 2, "player_down": 2,

    # ─── Tier 3: damage / pressure / utility with direct combat effect ──
    "damage_pressure": 3, "spray_transfer": 3, "trade_event": 3,
    "grenade_damage": 3, "grenade_whiff": 3, "molotov_throw": 3,
    "smoke_deploy": 3, "flash_throw": 3, "stun_effect_visible": 3,
    "vehicle_explosion": 3, "vehicle_driveby": 3,
    "killfeed_update": 3, "ui_banner_visible": 3,
    # Highlight add-ons (blue-zone ticking HP damage)
    "zone_damage": 3,
    # generic aliases
    "damage": 3, "hit": 3, "explosion": 3, "ui_update": 3, "combat": 3,

    # ─── Tier 4: movement / positioning / support / macro ───────────────
    # Support / recovery
    "player_revival_started": 4, "player_revival_completed": 4,
    "revive_attempt_visible": 4, "reset_recovery": 4,
    # Utility (non-damaging throws)
    "grenade_throw": 4,
    # Position / movement
    "entry_push": 4, "exit_building": 4, "stair_hold": 4, "stair_push": 4,
    "reposition": 4, "sprint_to_cover": 4, "sprint_to_revive": 4,
    "hold_outside_building": 4, "hold_inside_building": 4, "peek_duel": 4,
    # Zone / macro
    "zone_pressure": 4, "zone_entry": 4, "zone_exit": 4,
    "edge_hold": 4, "gatekeep": 4,
    # Vehicle (non-combat)
    "vehicle_rotate": 4, "vehicle_stop": 4,
    # Highlight add-ons (survival / looting)
    "loot_pickup": 4,
    # generic aliases
    "movement": 4, "revive": 4, "loot": 4, "zone": 4,
    "reload": 4, "positioning": 4,

    # ─── Tier 5: filler / color / catch-all ─────────────────────────────
    "other_gameplay_signal": 5,
    "filler": 5, "color": 5, "ambient": 5,
}
_DEFAULT_PRIORITY = 4

# Event type families (for causality/state-machine checks)
# NOTE: `team_elimination`, `finish_confirmed`, `headshot_kill`, and
# `blue_zone_death` all count as kills so that multi_kill / team_wipe intent
# detectors pick them up (headshot is just a kill sub-type; blue_zone_death
# is still an "elimination event" visible in killfeed). `revive_attempt_visible`
# counts as a revive so rescue_attempt detection catches visible revive UI
# even without an explicit start/complete event.
_KILL_TYPES = {
    "player_elimination", "team_elimination", "finish_confirmed",
    "headshot_kill", "blue_zone_death",
    "kill", "final_kill", "execution", "elimination",
}
_KNOCK_TYPES = {"player_knock", "knock", "down", "player_down"}
_REVIVE_TYPES = {
    "revive", "player_revival_started", "player_revival_completed",
    "revive_attempt_visible",
}

# Soft / continuous pressure events. These describe an exchange of fire or
# sustained damage *without* a definitive UI-confirmed knock or elimination
# in this frame. They are NOT part of the kill-chain causality graph and
# are NOT tracked by the per-target state machine — including them would
# flag natural combat flows ("A suppresses B, B then knocks A") as
# false causality violations.
_SOFT_PRESSURE_TYPES = {
    "damage_pressure", "spray_transfer", "trade_event",
    "peek_duel", "gatekeep",
}

# ── Filtering thresholds ─────────────────────────────────────────────────────
_CONFIDENCE_THRESHOLD      = 0.55   # < this → drop
_CONFIDENCE_HIGH           = 0.90   # ≥ this → auto-pass without context check
_TIMESTAMP_DRIFT_THRESHOLD = 0.5    # seconds — log if VLM drifts > this from GT
_DEDUP_MIN_GAP             = 1.0    # seconds — same (type, actor, target) within this → dedup
_MERGE_THRESHOLD           = 1.0    # seconds — from conflict_rules.md merge rule

# ── Simultaneous-event clustering (for segmentation downstream) ──────────────
# Two events whose video_time differs by < this threshold are considered to
# have happened at the same instant (same sampled frame). Downstream
# segmentation will collapse them into ONE commentary slot anchored at the
# earliest real video_time — never inventing timestamps.
# 0.05s is tighter than any realistic frame-sampling interval (typically
# 1.3s/frame at 20 frames per 26s clip), so only truly same-frame events
# cluster together.
_SIMULTANEOUS_CLUSTER_THRESHOLD = 0.05

# ── Intent detection windows ─────────────────────────────────────────────────
# Multi-kill window widened to 15s (lenient mode): same actor scoring ≥2
# eliminations within 15s is tagged as a multi_kill sequence even if other
# events (revive, movement, knock) happen in between. Downstream RAG uses
# this tag to escalate wording ("double/triple/quad kill") on the LAST
# elimination in the cluster — individual slots still anchor to real
# ground-truth video_time.
_MULTI_KILL_TIME_WINDOW    = 15.0   # lenient mode — gap-only, ignores intervening events
_RESCUE_TIME_WINDOW        = 3.0    # from skills.md
_TEAM_FIGHT_TIME_WINDOW    = 10.0   # from skills.md
_TEAM_WIPE_TIME_WINDOW     = 10.0   # same-target-team eliminations window

# ── Short-video optimization (from conflict_rules.md + product reqs) ─────────
_SHORT_VIDEO_MAX_DENSITY   = 2.0    # events per second, above this → thin out
_SHORT_VIDEO_MIN_GAP       = 0.3    # min inter-event gap for commentary pacing
_CLIMAX_PRIORITY_THRESHOLD = 2      # events with priority ≤ 2 count as climax
_RHYTHM_TARGET_DENSITY     = 1.0    # ideal events per second for short video

# ── L1B: Event-specific evidence requirements (P0 specialized validation) ────
# Each of the 7 highlight / meta event types below has its own visual
# evidence signature. Without the right signature they are almost always
# VLM hallucinations. Action codes: "drop" removes the event; "downgrade"
# rewrites it to a weaker type (tracked in diagnostics.downgraded count).
_AIRDROP_CONTEST_WINDOW    = 15.0   # seconds — window for ≥2 teams at airdrop
_TEAM_ELIM_WINDOW          = 10.0   # seconds — window for ≥2 elims on same target_team
_ZONE_KEYWORDS             = ("WINNER WINNER", "CHICKEN DINNER", "\u5927\u5409\u5927\u5229")
_HEADSHOT_KEYWORDS         = ("HEADSHOT", "Headshot", "headshot", "\u7206\u5934")
_TEAM_ELIM_KEYWORDS        = ("TEAM ELIMINATED", "Team Eliminated", "SQUAD WIPED", "\u6574\u961f\u6dd8\u6c70")
_BLUE_ZONE_KEYWORDS        = ("BLUE ZONE", "Blue Zone", "blue_zone", "zone", "\u6bd2\u5708")


# ═════════════════════════════════════════════════════════════════════════════
# Tool entry point
# ═════════════════════════════════════════════════════════════════════════════

class ValidateVlmTool(Tool):
    """Dify Plugin Tool: PUBG Mobile VLM output validator for short-video commentary."""

    def _invoke(
        self, tool_parameters: dict[str, Any]
    ) -> Generator[ToolInvokeMessage, None, None]:

        # ── Parse inputs ────────────────────────────────────────────────
        vlm_output_raw = (tool_parameters.get("vlm_output_json") or "").strip()
        frames_raw     = (tool_parameters.get("frames_json") or "").strip()
        game_type      = (tool_parameters.get("game_type") or "pubg_mobile").strip().lower()

        if not vlm_output_raw:
            yield self.create_json_message({"error": "vlm_output_json is required."})
            return
        if not frames_raw:
            yield self.create_json_message({"error": "frames_json is required."})
            return

        try:
            vlm = json.loads(vlm_output_raw)
        except json.JSONDecodeError as e:
            yield self.create_json_message({"error": f"Invalid vlm_output_json: {e}"})
            return
        try:
            frames = json.loads(frames_raw)
        except json.JSONDecodeError as e:
            yield self.create_json_message({"error": f"Invalid frames_json: {e}"})
            return

        if not isinstance(frames, list) or not frames:
            yield self.create_json_message({"error": "frames list is empty or not an array."})
            return

        # Frame count and video duration estimate (for density calculations)
        gt_map = _build_gt_map(frames)
        if not gt_map:
            yield self.create_json_message({"error": "Could not build ground truth map from frames."})
            return

        video_duration = max(gt_map.values()) if gt_map else 0.0

        raw_events  = vlm.get("events",  []) or []
        raw_views   = vlm.get("views",   []) or []
        raw_metrics = vlm.get("metrics", []) or []
        raw_squads  = vlm.get("squads",  []) or []

        # ── L1: Schema & basic cleaning ─────────────────────────────────
        drift_log: List[Dict] = []
        l1_events  = _l1_clean_events(raw_events, gt_map, drift_log)
        l1_views   = _l1_clean_section(raw_views,   gt_map, drift_log, "views")
        l1_metrics = _l1_clean_section(raw_metrics, gt_map, drift_log, "metrics")
        l1_squads  = _l1_clean_section(raw_squads,  gt_map, drift_log, "squads")

        # ── L1B: Event-specific evidence validation (P0 rules) ─────────
        # Applies per-type evidence requirements to the 7 highlight / meta
        # event types (chicken_dinner, team_elimination, blue_zone_death,
        # headshot_kill, airdrop_contest, zone_damage, loot_pickup).
        # Events missing required evidence are either dropped or downgraded
        # to a weaker type. Diagnostics are surfaced in validation_log.
        l1_events, l1b_diagnostics = _l1b_event_specific_validate(
            l1_events, l1_metrics, l1_squads
        )

        # ── L1.5: Simultaneous-event clustering ────────────────────────
        # Tag events that share (nearly) the same video_time so downstream
        # segmentation can collapse them into a single commentary slot
        # anchored at the real earliest video_time.
        l1_events = _assign_simultaneous_clusters(l1_events)

        # ── L2: E-sports logic validation ───────────────────────────────
        l2_result = _l2_esports_validate(l1_events, video_duration)
        l2_events = l2_result["events"]
        l2_diagnostics = l2_result["diagnostics"]

        # ── Short-video rhythm optimization ─────────────────────────────
        sv_result = _optimize_for_short_video(l2_events, video_duration)
        final_events_raw = sv_result["events"]

        # ── L3: Semantic enrichment (intent recognition only) ───────────
        # NOTE: player / team names are preserved verbatim from the VLM
        # output. The validator is an accuracy-and-timing gate, not a
        # commentary-styling step.
        intent_analysis  = _analyze_intents(final_events_raw)
        final_events     = final_events_raw
        final_squads     = l1_squads

        # ── Sanity checks (tts_validator style) ─────────────────────────
        sanity_checks = _build_sanity_checks(
            raw_events=raw_events,
            l1_events=l1_events,
            l2_events=l2_events,
            final_events=final_events,
            l2_diagnostics=l2_diagnostics,
            sv_diagnostics=sv_result,
        )

        # ── Validation log ──────────────────────────────────────────────
        intent_count = (
            len(intent_analysis.get("multi_kill", []))
            + len(intent_analysis.get("rescue_attempt", []))
            + len(intent_analysis.get("team_fight", []))
            + len(intent_analysis.get("team_wipe", []))
        )
        validation_log = {
            "timestamp":             datetime.now().isoformat(),
            "game_type":             game_type,
            "input_event_count":     len(raw_events),
            "l1_event_count":        len(l1_events),
            "l2_event_count":        len(l2_events),
            "final_event_count":     len(final_events),
            "view_count":            len(l1_views),
            "metric_count":          len(l1_metrics),
            "squad_count":           len(l1_squads),
            "intent_analysis_summary": {
                "multi_kill_count":     len(intent_analysis.get("multi_kill", [])),
                "rescue_attempt_count": len(intent_analysis.get("rescue_attempt", [])),
                "team_fight_count":     len(intent_analysis.get("team_fight", [])),
                "team_wipe_count":      len(intent_analysis.get("team_wipe", [])),
            },
        }

        yield self.create_json_message({
            "error":           None,
            "game_type":       game_type,
            "video_duration":  round(video_duration, 3),
            "events":          final_events,
            "views":           l1_views,
            "metrics":         l1_metrics,
            "squads":          final_squads,
            "drift_log":       drift_log,
            "intent_analysis": intent_analysis,
            "short_video_optimization": {
                "event_density":          sv_result["event_density"],
                "climax_points":          sv_result["climax_points"],
                "rhythm_score":           sv_result["rhythm_score"],
                "recommended_cut_points": sv_result["recommended_cut_points"],
                "thinned_count":          sv_result["thinned_count"],
            },
            "sanity_checks":   sanity_checks,
            "validation_log":  validation_log,
            "stats": {
                "input_events":      len(raw_events),
                "l1_events":         len(l1_events),
                "l2_events":         len(l2_events),
                "output_events":     len(final_events),
                "dropped_events":    len(raw_events) - len(final_events),
                "drift_corrections": len(drift_log),
                "intent_detections": intent_count,
            "state_violations":  l2_diagnostics.get("state_violations", 0),
            "causality_violations": l2_diagnostics.get("causality_violations", 0),
            "l1b_dropped":        l1b_diagnostics.get("dropped", 0),
            "l1b_downgraded":     l1b_diagnostics.get("downgraded", 0),
            "l1b_details":        l1b_diagnostics.get("details", []),
        },
        })


# ═════════════════════════════════════════════════════════════════════════════
# Team-tag derivation helpers
# ═════════════════════════════════════════════════════════════════════════════

import re as _re

# A team tag is a 2-4 uppercase / mixed-case leading token on the player name.
# Examples we want to match:
#   "GodLSmxkieOP"      -> "GodL"   (4-letter mixed-case prefix)
#   "FNC scOutOP"       -> "FNC"    (3-letter all-caps prefix + space)
#   "FNCxRonaK"         -> "FNC"    (3-letter all-caps prefix + 'x' separator)
#   "DRX SOEZ"          -> "DRX"
#   "APG DOK"           -> "APG"
#   "MAD LEMON"         -> "MAD"
# What we do NOT want to treat as a valid tag:
#   "7", "14", ""  (numeric in-game slot / empty)
#
# Strategy: pull the leading run of letters (length 2-4) from the player name,
# stopping at any non-letter character (space, digit, or a lowercase->uppercase
# camel break). For pure CamelCase like "GodLSmxkieOP" we stop at the uppercase
# boundary (position after "GodL") by taking the longest [A-Z][a-zA-Z]{1,3}
# prefix that ends right before the next uppercase letter.

_TEAM_TAG_SPLIT_RE = _re.compile(
    r"""^
    (?P<tag>
        [A-Z][A-Za-z]{1,3}   # 2-4 char leading tag, first letter uppercase
    )
    (?P<rest>
        [A-Z]                #   followed by an uppercase letter (camel break)
      | \s                   # or whitespace
      | [^A-Za-z0-9]         # or non-alphanumeric separator (e.g. 'x', '|', '.')
    )
    """,
    _re.VERBOSE,
)

# Also accept a looser "ALLCAPS + space" form for tags like "FNC scOutOP".
_TEAM_TAG_ALLCAPS_SPACE_RE = _re.compile(r"^(?P<tag>[A-Z]{2,4})\s+\S")

# Prefer the longest all-caps prefix (2-4 chars) before a non-uppercase char.
# Matches "FNCxscOutOP" -> "FNC", "DRXsoez" -> "DRX" (if such form appeared),
# but WON'T match "GodLSmxkieOP" (lowercase 'o' breaks the all-caps run after 'G').
_TEAM_TAG_ALLCAPS_PREFIX_RE = _re.compile(
    r"^(?P<tag>[A-Z]{2,4})(?=[^A-Z]|$)"
)


def _derive_team_tag_from_name(player_name: Optional[str]) -> Optional[str]:
    """Best-effort extraction of a 2-4 char team tag from a player name.

    Returns the extracted tag string, or None if the name has no clear
    tag prefix. This is a conservative heuristic — when in doubt, return
    None rather than guessing. Returning None lets the caller keep the
    original value (or use a different fallback).
    """
    if not isinstance(player_name, str):
        return None
    name = player_name.strip()
    if not name:
        return None

    # Case A: "FNC scOutOP" / "DRX SOEZ" — uppercase tag followed by space
    m = _TEAM_TAG_ALLCAPS_SPACE_RE.match(name)
    if m:
        return m.group("tag")

    # Case A2: "FNCxscOutOP" / "FNCxRonaK" — ALL-CAPS prefix (2-4 letters)
    # directly followed by a non-uppercase char (lowercase letter, digit,
    # symbol). This takes priority over the CamelCase path so that we
    # don't prematurely cut "FNC" down to "FN".
    m = _TEAM_TAG_ALLCAPS_PREFIX_RE.match(name)
    if m:
        return m.group("tag")

    # Case B: "GodLSmxkieOP" — camel/mixed prefix (starts with uppercase,
    # then 1-3 letters of either case, then an uppercase break).
    m = _TEAM_TAG_SPLIT_RE.match(name)
    if m:
        return m.group("tag")

    return None


def _looks_like_numeric_slot(val: Any) -> bool:
    """A value is a 'numeric team slot' if it's an int, or a pure-digit string
    like '7' or '14'. These are in-game roster slots, not team tags, and
    should be overridden when we can derive a real tag from the player name."""
    if isinstance(val, int):
        return True
    if isinstance(val, str) and val.strip().isdigit():
        return True
    return False


def _apply_team_tag_fallback(entry: Dict) -> Dict:
    """For an event or squad entry, if `team` / `target_team` is a numeric
    in-game slot (or empty) and we can derive a real tag from the
    `actor` / `target` / `player` name, overwrite it.

    The original numeric slot is preserved under `team_slot` /
    `target_team_slot` so nothing is lost.
    """
    # actor team (events) / player team (squads)
    actor_name = entry.get("actor") or entry.get("player")
    team_val   = entry.get("team")
    if _looks_like_numeric_slot(team_val) or team_val in (None, ""):
        derived = _derive_team_tag_from_name(actor_name)
        if derived:
            if _looks_like_numeric_slot(team_val):
                entry["team_slot"] = team_val
            entry["team"] = derived

    # target team (events only)
    if "target" in entry or "target_team" in entry:
        tgt_name = entry.get("target")
        tgt_team_val = entry.get("target_team")
        if _looks_like_numeric_slot(tgt_team_val) or tgt_team_val in (None, ""):
            derived = _derive_team_tag_from_name(tgt_name)
            if derived:
                if _looks_like_numeric_slot(tgt_team_val):
                    entry["target_team_slot"] = tgt_team_val
                entry["target_team"] = derived

    return entry


# ═════════════════════════════════════════════════════════════════════════════
# Ground truth helpers
# ═════════════════════════════════════════════════════════════════════════════

def _build_gt_map(frames: List[Dict]) -> Dict[int, float]:
    """Build a k → video_time ground truth lookup from the frames list.

    Accepts both ``video_time`` and ``timestamp_seconds`` as the time field
    (the extract-frames plugin uses ``timestamp_seconds``).
    """
    gt: Dict[int, float] = {}
    for f in frames:
        idx = f.get("frame_index")
        if idx is None:
            continue
        vt = f.get("video_time")
        if vt is None:
            vt = f.get("timestamp_seconds")
        if vt is not None:
            try:
                gt[int(idx)] = round(float(vt), 3)
            except (TypeError, ValueError):
                continue
    return gt


def _resolve_video_time(
    entry: Dict, gt_map: Dict[int, float], drift_log: List[Dict]
) -> Optional[float]:
    """Resolve authoritative video_time. Priority: gt_map[k] > entry.video_time."""
    k = entry.get("k")
    vlm_vt = entry.get("video_time")

    if k is not None and k in gt_map:
        gt_vt = gt_map[k]
        if vlm_vt is not None:
            try:
                drift = abs(float(vlm_vt) - gt_vt)
                if drift > _TIMESTAMP_DRIFT_THRESHOLD:
                    drift_log.append({
                        "k": k,
                        "vlm_video_time": vlm_vt,
                        "gt_video_time": gt_vt,
                        "drift_s": round(drift, 3),
                    })
            except (TypeError, ValueError):
                pass
        return gt_vt

    if vlm_vt is not None:
        try:
            return round(float(vlm_vt), 3)
        except (TypeError, ValueError):
            return None
    return None


# ═════════════════════════════════════════════════════════════════════════════
# L1: Schema & basic cleaning
# ═════════════════════════════════════════════════════════════════════════════

def _l1_clean_events(
    events: List[Dict],
    gt_map: Dict[int, float],
    drift_log: List[Dict],
) -> List[Dict]:
    """L1 cleaning for events:
      - Drop events whose k is not in gt_map (out of range / unknown frame)
      - Override video_time with ground truth
      - Drop events with unresolvable video_time
      - Drop low-confidence events (confidence < threshold)
      - Smart dedup by (type, actor, target) within _DEDUP_MIN_GAP
      - Assign priority from _EVENT_PRIORITY_MAP
      - Sort by video_time
    """
    if not isinstance(events, list):
        return []

    valid_ks = set(gt_map.keys())
    validated: List[Dict] = []
    # Fix: key on (type, actor, target) — NOT just type — so two different
    # players' knocks within 1s are NOT wrongly dedup'd into one.
    last_by_key: Dict[Tuple[str, Any, Any], float] = {}

    for ev in events:
        if not isinstance(ev, dict):
            continue

        k = ev.get("k")

        # 1. k-range: drop if k present but unknown in gt_map
        if k is not None and k not in valid_ks:
            logger.debug(f"Drop event k={k} (not in gt_map, valid keys={len(valid_ks)})")
            continue

        # 2. Resolve ground truth video_time
        resolved_vt = _resolve_video_time(ev, gt_map, drift_log)
        if resolved_vt is None:
            logger.debug(f"Drop event k={k} (unresolvable video_time)")
            continue

        # 3. Confidence filter
        confidence = ev.get("confidence", 1.0)
        try:
            conf_val = float(confidence) if confidence is not None else 1.0
        except (TypeError, ValueError):
            conf_val = 1.0
        if conf_val < _CONFIDENCE_THRESHOLD:
            logger.debug(f"Drop event k={k} type={ev.get('type')} conf={conf_val}")
            continue

        # 4. Smart deduplication
        ev_type = ev.get("type", "unknown")
        dedup_key = (ev_type, ev.get("actor"), ev.get("target"))
        last_vt = last_by_key.get(dedup_key)
        if last_vt is not None and abs(resolved_vt - last_vt) < _DEDUP_MIN_GAP:
            logger.debug(f"Dedup k={k} key={dedup_key} vt={resolved_vt}")
            continue

        # 5. Build validated entry (with team-tag fallback)
        validated_ev = {**ev, "video_time": resolved_vt}
        _apply_team_tag_fallback(validated_ev)
        validated_ev["priority"] = _EVENT_PRIORITY_MAP.get(ev_type, _DEFAULT_PRIORITY)
        # Tag confidence tier for downstream use
        if conf_val >= _CONFIDENCE_HIGH:
            validated_ev["confidence_tier"] = "high"
        else:
            validated_ev["confidence_tier"] = "medium"
        validated_ev["validated"] = True

        validated.append(validated_ev)
        last_by_key[dedup_key] = resolved_vt

    validated.sort(key=lambda e: e["video_time"])
    return validated


def _l1b_event_specific_validate(
    events: List[Dict],
    metrics: List[Dict],
    squads: List[Dict],
) -> Tuple[List[Dict], Dict[str, Any]]:
    """L1B — per-type evidence requirements for the 7 highlight / meta types.

    For each event type below, if the required visual evidence signature is
    missing we either DROP the event or DOWNGRADE it to a weaker type. This
    is the plugin-side defence against common VLM hallucinations that the
    validator cannot catch through structural / schema checks alone.

    Rules (evidence-required → otherwise action):
      - chicken_dinner    : banner keywords in text OR metrics.teams == 1 → drop
      - team_elimination  : "TEAM ELIMINATED" text OR ≥2 elims on same target_team
                            within _TEAM_ELIM_WINDOW → downgrade to player_elimination
      - blue_zone_death   : damage_type=="zone" OR weapon=="blue_zone" OR
                            zone keyword in text → downgrade to player_elimination
      - headshot_kill     : headshot keyword in text OR weapon mentions
                            headshot → downgrade to player_elimination
      - airdrop_contest   : position_tag=="airdrop" OR ≥2 distinct teams
                            active within _AIRDROP_CONTEST_WINDOW → downgrade
                            to teamfight_start
      - zone_damage       : damage_type=="zone" AND a squad entry for this
                            actor/target shows hp drop → drop
      - loot_pickup       : any squad entry with action=="looting" near this
                            event → drop

    Returns (validated_events, diagnostics).
    """
    if not isinstance(events, list):
        return [], {"dropped": 0, "downgraded": 0, "details": []}

    # Pre-index helpers so per-event checks are O(1) / O(N_small)
    teams_min = None
    for m in metrics or []:
        t = m.get("teams")
        if isinstance(t, int):
            teams_min = t if teams_min is None else min(teams_min, t)

    squad_has_looting = any(
        isinstance(s, dict) and (s.get("action") == "looting") for s in (squads or [])
    )

    # Pre-compute elims grouped by target_team for team_elimination check
    elim_by_target_team: Dict[str, List[float]] = {}
    for ev in events:
        if ev.get("type") in _KILL_TYPES and ev.get("type") != "team_elimination":
            tt = ev.get("target_team")
            if tt:
                elim_by_target_team.setdefault(str(tt), []).append(
                    float(ev.get("video_time", 0) or 0)
                )

    # Pre-compute distinct teams active (as actor or target) by time, for airdrop
    team_timeline: List[Tuple[float, str]] = []
    for ev in events:
        t = float(ev.get("video_time", 0) or 0)
        for key in ("team", "target_team"):
            tag = ev.get(key)
            if tag:
                team_timeline.append((t, str(tag)))

    def _distinct_teams_in_window(center_t: float, window: float) -> int:
        lo, hi = center_t - window / 2.0, center_t + window / 2.0
        tags = {tg for (tt, tg) in team_timeline if lo <= tt <= hi}
        return len(tags)

    def _text_has_any(text: Any, keywords: Tuple[str, ...]) -> bool:
        if not isinstance(text, str):
            return False
        return any(kw in text for kw in keywords)

    def _squad_hp_drop_near(actor: Any, target: Any, center_t: float) -> bool:
        """Is there a squad entry within 2s of center_t where the subject
        has hp_bucket != 76_100 / unknown and is_low_hp is true?"""
        if not squads:
            return False
        names = {n for n in (actor, target) if n}
        for s in squads:
            if not isinstance(s, dict):
                continue
            st = float(s.get("video_time", 0) or 0)
            if abs(st - center_t) > 2.0:
                continue
            if names and s.get("player") not in names:
                continue
            if s.get("is_low_hp") is True or s.get("hp_bucket") in ("0", "1_25", "26_50"):
                return True
        return False

    diag: Dict[str, Any] = {"dropped": 0, "downgraded": 0, "details": []}
    out: List[Dict] = []

    for ev in events:
        etype = ev.get("type")
        text  = ev.get("text")
        vt    = float(ev.get("video_time", 0) or 0)

        # ── chicken_dinner ─────────────────────────────────────────────
        if etype == "chicken_dinner":
            ok = _text_has_any(text, _ZONE_KEYWORDS) or (teams_min == 1)
            if not ok:
                diag["dropped"] += 1
                diag["details"].append({
                    "action": "drop", "type": etype, "video_time": vt,
                    "reason": "missing chicken_dinner banner and teams!=1",
                })
                continue

        # ── team_elimination ───────────────────────────────────────────
        elif etype == "team_elimination":
            has_banner = _text_has_any(text, _TEAM_ELIM_KEYWORDS)
            tt = ev.get("target_team")
            cluster_count = 0
            if tt:
                times = elim_by_target_team.get(str(tt), [])
                cluster_count = sum(
                    1 for t in times if abs(t - vt) <= _TEAM_ELIM_WINDOW
                )
            ok = has_banner or cluster_count >= 2
            if not ok:
                diag["downgraded"] += 1
                diag["details"].append({
                    "action": "downgrade", "type": etype,
                    "new_type": "player_elimination", "video_time": vt,
                    "reason": "no TEAM ELIMINATED banner and <2 same-target_team elims in window",
                })
                ev = {**ev, "type": "player_elimination",
                      "priority": _EVENT_PRIORITY_MAP.get("player_elimination", _DEFAULT_PRIORITY),
                      "downgraded_from": etype}

        # ── blue_zone_death ────────────────────────────────────────────
        elif etype == "blue_zone_death":
            has_evidence = (
                ev.get("damage_type") == "zone"
                or ev.get("weapon") == "blue_zone"
                or _text_has_any(text, _BLUE_ZONE_KEYWORDS)
            )
            if not has_evidence:
                diag["downgraded"] += 1
                diag["details"].append({
                    "action": "downgrade", "type": etype,
                    "new_type": "player_elimination", "video_time": vt,
                    "reason": "no zone damage_type / weapon / text evidence",
                })
                ev = {**ev, "type": "player_elimination",
                      "priority": _EVENT_PRIORITY_MAP.get("player_elimination", _DEFAULT_PRIORITY),
                      "downgraded_from": etype}

        # ── headshot_kill ──────────────────────────────────────────────
        elif etype == "headshot_kill":
            weapon = ev.get("weapon") or ""
            has_evidence = (
                _text_has_any(text, _HEADSHOT_KEYWORDS)
                or "headshot" in str(weapon).lower()
            )
            if not has_evidence:
                diag["downgraded"] += 1
                diag["details"].append({
                    "action": "downgrade", "type": etype,
                    "new_type": "player_elimination", "video_time": vt,
                    "reason": "no headshot keyword in text/weapon",
                })
                ev = {**ev, "type": "player_elimination",
                      "priority": _EVENT_PRIORITY_MAP.get("player_elimination", _DEFAULT_PRIORITY),
                      "downgraded_from": etype}

        # ── airdrop_contest ────────────────────────────────────────────
        elif etype == "airdrop_contest":
            is_airdrop_pos = ev.get("position_tag") == "airdrop"
            distinct_teams = _distinct_teams_in_window(vt, _AIRDROP_CONTEST_WINDOW)
            ok = is_airdrop_pos or distinct_teams >= 2
            if not ok:
                diag["downgraded"] += 1
                diag["details"].append({
                    "action": "downgrade", "type": etype,
                    "new_type": "teamfight_start", "video_time": vt,
                    "reason": "position_tag!=airdrop and <2 distinct teams in window",
                })
                ev = {**ev, "type": "teamfight_start",
                      "priority": _EVENT_PRIORITY_MAP.get("teamfight_start", _DEFAULT_PRIORITY),
                      "downgraded_from": etype}

        # ── zone_damage ────────────────────────────────────────────────
        elif etype == "zone_damage":
            ok = (
                ev.get("damage_type") == "zone"
                and _squad_hp_drop_near(ev.get("actor"), ev.get("target"), vt)
            )
            if not ok:
                diag["dropped"] += 1
                diag["details"].append({
                    "action": "drop", "type": etype, "video_time": vt,
                    "reason": "no zone damage_type or no hp-drop squad entry near event",
                })
                continue

        # ── loot_pickup ────────────────────────────────────────────────
        elif etype == "loot_pickup":
            if not squad_has_looting:
                diag["dropped"] += 1
                diag["details"].append({
                    "action": "drop", "type": etype, "video_time": vt,
                    "reason": "no squad entry with action=='looting'",
                })
                continue

        out.append(ev)

    return out, diag


def _assign_simultaneous_clusters(events: List[Dict]) -> List[Dict]:
    """Tag events that occur at (nearly) the same video_time with a shared
    cluster id so downstream segmentation can collapse them into a single
    commentary slot.

    Rules:
      - Two consecutive events (sorted by video_time) join the SAME cluster
        iff their video_time gap is < _SIMULTANEOUS_CLUSTER_THRESHOLD.
      - Cluster id is derived from the earliest video_time in the cluster
        (e.g. "cluster_016901" for t=16.901s).
      - Only clusters of size ≥ 2 receive tags; singletons are left untouched.
      - Inside a cluster, `cluster_priority_rank` = 0 for the highest-priority
        event (lowest priority number, e.g. team_elimination=1 beats
        player_elimination=1 only on tiebreak by earliest index). The slot
        generated downstream will adopt this event's `type` as the primary
        event_type while preserving all types in `merged_event_types`.
      - `original_video_time` is the earliest real video_time in the cluster
        and is the authoritative anchor for audio/subtitle placement. It is
        copied verbatim from ground-truth — never synthesized.

    This function NEVER modifies video_time, k, actor, target, or any other
    authoritative field. It only ADDS cluster-metadata fields.
    """
    if not events or len(events) < 2:
        return events

    # events are already sorted by video_time from L1
    clusters: List[List[int]] = []   # list of index lists
    current: List[int] = [0]

    for i in range(1, len(events)):
        prev_t = events[i - 1].get("video_time", 0) or 0
        curr_t = events[i].get("video_time", 0) or 0
        if abs(curr_t - prev_t) < _SIMULTANEOUS_CLUSTER_THRESHOLD:
            current.append(i)
        else:
            clusters.append(current)
            current = [i]
    clusters.append(current)

    for cluster_indices in clusters:
        if len(cluster_indices) < 2:
            continue   # singleton — no cluster tag needed

        cluster_events = [events[i] for i in cluster_indices]
        earliest_vt = min(float(e.get("video_time", 0) or 0) for e in cluster_events)
        # Stable, deterministic id: based on earliest video_time in ms
        cluster_id = f"cluster_{int(round(earliest_vt * 1000)):06d}"

        # Rank inside cluster: sort by (priority asc, original index asc)
        # so the highest-priority event (lowest number) gets rank 0.
        ranked = sorted(
            cluster_indices,
            key=lambda idx: (
                events[idx].get("priority", _DEFAULT_PRIORITY),
                idx,  # stable tiebreak
            ),
        )
        rank_map = {idx: rank for rank, idx in enumerate(ranked)}

        for idx in cluster_indices:
            ev = events[idx]
            ev["simultaneous_cluster_id"]  = cluster_id
            ev["cluster_size"]             = len(cluster_indices)
            ev["cluster_priority_rank"]    = rank_map[idx]
            ev["original_video_time"]      = round(earliest_vt, 3)

    return events


def _l1_clean_section(
    entries: List[Dict],
    gt_map: Dict[int, float],
    drift_log: List[Dict],
    section_name: str,
) -> List[Dict]:
    """Generic L1 cleaner for views / metrics / squads."""
    if not isinstance(entries, list):
        return []
    valid_ks = set(gt_map.keys())
    result: List[Dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        k = entry.get("k")
        if k is not None and k not in valid_ks:
            logger.debug(f"Drop {section_name} k={k} (not in gt_map)")
            continue
        resolved_vt = _resolve_video_time(entry, gt_map, drift_log)
        if resolved_vt is None:
            logger.debug(f"Drop {section_name} k={k} (unresolvable video_time)")
            continue
        cleaned = {**entry, "video_time": resolved_vt}
        if section_name == "squads":
            _apply_team_tag_fallback(cleaned)
        result.append(cleaned)
    result.sort(key=lambda e: e.get("video_time", 0))
    return result


# ═════════════════════════════════════════════════════════════════════════════
# L2: E-sports logic validation
# ═════════════════════════════════════════════════════════════════════════════

def _l2_esports_validate(
    events: List[Dict], video_duration: float
) -> Dict[str, Any]:
    """L2 validation:
      - Timestamp monotonicity check (already sorted in L1, but verify)
      - Video duration bound check
      - Kill-chain causality: elimination on target X requires prior knock on X
        (if knocks are present at all for that target)
      - State machine: alive → knocked → eliminated → alive* (revive)
      - Returns events unchanged (this layer reports, doesn't drop silently)
        but flags each event with `causality_ok` / `state_ok`.
    """
    diagnostics = {
        "monotonic_ok":          True,
        "duration_ok":           True,
        "causality_violations":  0,
        "state_violations":      0,
        "violation_details":     [],
    }

    if not events:
        return {"events": [], "diagnostics": diagnostics}

    # Monotonicity (events are sorted by L1, but verify)
    prev_t = -1.0
    for ev in events:
        t = ev.get("video_time", 0)
        if t < prev_t:
            diagnostics["monotonic_ok"] = False
            diagnostics["violation_details"].append({
                "type": "non_monotonic",
                "event_k": ev.get("k"),
                "video_time": t,
                "prev_time": prev_t,
            })
        prev_t = t

    # Duration bound (drop events beyond video_duration + small tolerance)
    if video_duration > 0:
        tol = 0.5
        valid_by_duration = []
        for ev in events:
            t = ev.get("video_time", 0)
            if t > video_duration + tol:
                diagnostics["duration_ok"] = False
                diagnostics["violation_details"].append({
                    "type": "beyond_duration",
                    "event_k": ev.get("k"),
                    "video_time": t,
                    "video_duration": video_duration,
                })
                continue
            valid_by_duration.append(ev)
        events = valid_by_duration

    # Build per-target knock index for causality check
    knock_times: Dict[Any, List[float]] = {}
    any_knocks_present = False
    for ev in events:
        if ev.get("type") in _KNOCK_TYPES:
            any_knocks_present = True
            tgt = ev.get("target")
            if tgt is not None:
                knock_times.setdefault(tgt, []).append(ev.get("video_time", 0))

    # State machine + causality
    # state: target -> current state among {alive, knocked, eliminated}
    state: Dict[Any, str] = {}
    for ev in events:
        etype = ev.get("type")
        tgt   = ev.get("target")

        if etype in _KNOCK_TYPES and tgt is not None:
            prev = state.get(tgt, "alive")
            if prev == "eliminated":
                ev["state_ok"] = False
                diagnostics["state_violations"] += 1
                diagnostics["violation_details"].append({
                    "type": "state_knock_after_elim",
                    "target": tgt, "video_time": ev.get("video_time"),
                })
            else:
                ev["state_ok"] = True
            state[tgt] = "knocked"

        elif etype in _KILL_TYPES and tgt is not None:
            # Causality: only enforce if at least one knock exists in the batch
            if any_knocks_present and tgt in knock_times:
                prior_knocks = [t for t in knock_times[tgt] if t <= ev.get("video_time", 0)]
                if not prior_knocks:
                    ev["causality_ok"] = False
                    diagnostics["causality_violations"] += 1
                    diagnostics["violation_details"].append({
                        "type": "elim_without_prior_knock",
                        "target": tgt, "video_time": ev.get("video_time"),
                    })
                else:
                    ev["causality_ok"] = True
            # State machine
            prev = state.get(tgt, "alive")
            if prev == "eliminated":
                ev["state_ok"] = False
                diagnostics["state_violations"] += 1
                diagnostics["violation_details"].append({
                    "type": "double_elimination",
                    "target": tgt, "video_time": ev.get("video_time"),
                })
            else:
                ev["state_ok"] = True
            state[tgt] = "eliminated"

        elif etype in _REVIVE_TYPES and tgt is not None:
            prev          = state.get(tgt)          # None = never seen in this clip
            seen_in_clip  = prev is not None
            # A revive should logically follow a knock. However, a clip
            # often starts with a teammate already downed — in that case
            # the knock happened before k=0 and we cannot observe it.
            # Only flag causality when we HAVE seen the target in this
            # clip and its last-seen state is not "knocked".
            if seen_in_clip and prev != "knocked":
                ev["causality_ok"] = False
                diagnostics["causality_violations"] += 1
                diagnostics["violation_details"].append({
                    "type": "revive_without_knock",
                    "target": tgt, "prev_state": prev,
                    "video_time": ev.get("video_time"),
                })
            else:
                # Either prev == knocked (normal) OR target never seen
                # (knock occurred before this clip — treat as valid).
                ev["causality_ok"] = True
                ev["knock_out_of_clip"] = not seen_in_clip
            # After revival completed, state back to alive
            if etype == "player_revival_completed":
                state[tgt] = "alive"

    return {"events": events, "diagnostics": diagnostics}


# ═════════════════════════════════════════════════════════════════════════════
# Short-video rhythm optimization
# ═════════════════════════════════════════════════════════════════════════════

def _optimize_for_short_video(
    events: List[Dict], video_duration: float
) -> Dict[str, Any]:
    """Optimize event list for short-video commentary:
      - Compute event density; if too high, thin out by keeping highest-priority
        events within each sliding window
      - Identify climax points (priority ≤ CLIMAX_PRIORITY_THRESHOLD)
      - Compute rhythm score (1.0 = ideal density, drops as it deviates)
      - Recommend cut points at climax boundaries
    """
    if not events or video_duration <= 0:
        return {
            "events": events,
            "event_density":          0.0,
            "climax_points":          [],
            "rhythm_score":           0.0,
            "recommended_cut_points": [],
            "thinned_count":          0,
        }

    initial_density = len(events) / max(video_duration, 1e-6)

    # Thin out if density too high
    thinned_events = events
    thinned_count  = 0
    if initial_density > _SHORT_VIDEO_MAX_DENSITY:
        thinned_events = _thin_by_priority(events, _SHORT_VIDEO_MAX_DENSITY, video_duration)
        thinned_count  = len(events) - len(thinned_events)

    final_density = len(thinned_events) / max(video_duration, 1e-6)

    # Climax points: high-priority events
    climax_points = [
        {
            "video_time": ev.get("video_time"),
            "type": ev.get("type"),
            "priority": ev.get("priority"),
            "k": ev.get("k"),
        }
        for ev in thinned_events
        if ev.get("priority", _DEFAULT_PRIORITY) <= _CLIMAX_PRIORITY_THRESHOLD
    ]

    # Rhythm score: 1.0 when density ~= target, decaying symmetrically
    # score = 1 - |density - target| / (2 * target), clamped to [0, 1]
    deviation = abs(final_density - _RHYTHM_TARGET_DENSITY)
    rhythm_score = max(0.0, min(1.0, 1.0 - deviation / (2.0 * _RHYTHM_TARGET_DENSITY)))

    # Recommended cut points: climax times, but deduped with min gap
    cut_points: List[float] = []
    for cp in climax_points:
        t = cp["video_time"]
        if t is None:
            continue
        if cut_points and abs(t - cut_points[-1]) < _SHORT_VIDEO_MIN_GAP:
            continue
        cut_points.append(round(float(t), 3))

    return {
        "events":                 thinned_events,
        "event_density":          round(final_density, 3),
        "climax_points":          climax_points,
        "rhythm_score":           round(rhythm_score, 3),
        "recommended_cut_points": cut_points,
        "thinned_count":          thinned_count,
    }


def _thin_by_priority(
    events: List[Dict], target_density: float, video_duration: float
) -> List[Dict]:
    """Keep at most `target_density` events per second, preferring lower
    priority number (higher importance). Uses 1-second sliding buckets."""
    if not events:
        return []
    # Group by 1-second bucket
    buckets: Dict[int, List[Dict]] = {}
    for ev in events:
        b = int(ev.get("video_time", 0))
        buckets.setdefault(b, []).append(ev)

    max_per_bucket = max(1, int(target_density))
    kept: List[Dict] = []
    for b in sorted(buckets.keys()):
        bucket_events = buckets[b]
        # Sort by priority ascending (1 = highest), then by video_time
        bucket_events.sort(key=lambda e: (
            e.get("priority", _DEFAULT_PRIORITY),
            e.get("video_time", 0),
        ))
        kept.extend(bucket_events[:max_per_bucket])
    kept.sort(key=lambda e: e.get("video_time", 0))
    return kept


# ═════════════════════════════════════════════════════════════════════════════
# L3: Intent recognition
# ═════════════════════════════════════════════════════════════════════════════

def _analyze_intents(events: List[Dict]) -> Dict[str, List[Dict]]:
    """Detect multi_kill, rescue_attempt, team_fight, team_wipe intents."""
    return {
        "multi_kill":     _detect_multi_kill(events),
        "rescue_attempt": _detect_rescue_attempt(events),
        "team_fight":     _detect_team_fight(events),
        "team_wipe":      _detect_team_wipe(events),
    }


def _detect_multi_kill(events: List[Dict]) -> List[Dict]:
    """Multi-kill: same actor gets ≥2 eliminations within _MULTI_KILL_TIME_WINDOW.

    Fix: iterate by event id to avoid double-counting; properly exclude
    the current event itself when computing the cluster size.
    """
    eliminations = [
        (i, e) for i, e in enumerate(events)
        if e.get("type") in _KILL_TYPES and e.get("actor")
    ]
    multi_kills: List[Dict] = []
    assigned_ids: set = set()

    for i, elim in eliminations:
        if i in assigned_ids:
            continue
        actor = elim.get("actor")
        elim_time = elim.get("video_time", 0)
        cluster = [
            (j, other) for j, other in eliminations
            if j not in assigned_ids
            and other.get("actor") == actor
            and abs(other.get("video_time", 0) - elim_time) <= _MULTI_KILL_TIME_WINDOW
        ]
        if len(cluster) >= 2:
            cluster_ids = [j for j, _ in cluster]
            cluster_events = [e for _, e in cluster]
            multi_kills.append({
                "intent_type": "multi_kill",
                "actor":       actor,
                "kill_count":  len(cluster),
                "time_window": _MULTI_KILL_TIME_WINDOW,
                "start_time":  min(e.get("video_time", 0) for e in cluster_events),
                "end_time":    max(e.get("video_time", 0) for e in cluster_events),
                "events":      cluster_events,
            })
            assigned_ids.update(cluster_ids)

    return multi_kills


def _detect_rescue_attempt(events: List[Dict]) -> List[Dict]:
    """Rescue: any revive* event where the reviver and the revived player
    belong to the same team.

    This is intentionally wider than the older "knock-within-N-seconds"
    definition: a teammate reviving another teammate IS a rescue
    regardless of whether the original knock is visible in the clip or
    how long ago it happened. If a preceding knock on the same target
    does exist in this clip, we attach it to the result as context
    (knock_event / time_gap), but its absence no longer blocks
    detection.
    """
    rescue_attempts: List[Dict] = []
    knocks   = [e for e in events if e.get("type") in _KNOCK_TYPES]
    revivals = [e for e in events if e.get("type") in _REVIVE_TYPES]

    for revive in revivals:
        actor       = revive.get("actor")
        target      = revive.get("target") or revive.get("rescued")
        actor_team  = revive.get("team")
        target_team = revive.get("target_team")
        revive_time = revive.get("video_time", 0)

        # Must have a teammate relationship visible on the revive event.
        # We accept either explicit team-tag equality OR (if team fields
        # are missing) a shared non-null team on both sides.
        if not actor_team or not target_team:
            continue
        if str(actor_team) != str(target_team):
            continue
        if target is None:
            # Without a target we can still count it as a teammate
            # rescue, but we won't be able to link a prior knock.
            pass

        # Best-effort: attach the most recent prior knock on the same
        # target (if any) for downstream commentary context. This is
        # informational only — it does NOT gate detection.
        knock_event = None
        time_gap    = None
        if target is not None:
            prior_knocks = [
                k for k in knocks
                if (k.get("target") == target)
                and k.get("video_time", 0) <= revive_time
            ]
            if prior_knocks:
                knock_event = max(prior_knocks, key=lambda k: k.get("video_time", 0))
                time_gap    = round(revive_time - knock_event.get("video_time", 0), 3)

        rescue_attempts.append({
            "intent_type":   "rescue_attempt",
            "actor":         actor,
            "target":        target,
            "team":          actor_team,
            "revival_event": revive,
            "knock_event":   knock_event,   # may be None
            "time_gap":      time_gap,      # may be None
            "start_time":    revive_time,
            "end_time":      revive_time,
        })
    return rescue_attempts


def _detect_team_fight(events: List[Dict]) -> List[Dict]:
    """Team fight: two teams exchange knock/elim within _TEAM_FIGHT_TIME_WINDOW."""
    combat_events = [
        e for e in events
        if e.get("type") in (_KILL_TYPES | _KNOCK_TYPES)
    ]
    team_fights: List[Dict] = []
    seen_pairs: set = set()

    for event in combat_events:
        event_time  = event.get("video_time", 0)
        actor_team  = event.get("team")
        target_team = event.get("target_team")
        if not actor_team or not target_team or actor_team == target_team:
            continue

        pair_key = tuple(sorted([str(actor_team), str(target_team)]))
        if pair_key in seen_pairs:
            continue

        related = [
            other for other in combat_events
            if abs(other.get("video_time", 0) - event_time) <= _TEAM_FIGHT_TIME_WINDOW
            and (
                (str(other.get("team")) == pair_key[0] and str(other.get("target_team")) == pair_key[1])
                or (str(other.get("team")) == pair_key[1] and str(other.get("target_team")) == pair_key[0])
            )
        ]

        if len(related) >= 2:
            team_fights.append({
                "intent_type": "team_fight",
                "teams":       list(pair_key),
                "event_count": len(related),
                "time_window": _TEAM_FIGHT_TIME_WINDOW,
                "start_time":  min(e.get("video_time", 0) for e in related),
                "end_time":    max(e.get("video_time", 0) for e in related),
                "events":      related,
            })
            seen_pairs.add(pair_key)

    return team_fights


def _detect_team_wipe(events: List[Dict]) -> List[Dict]:
    """Team wipe: ≥3 eliminations on the same target_team within window."""
    eliminations = [e for e in events if e.get("type") in _KILL_TYPES]
    team_wipes: List[Dict] = []
    seen_teams: set = set()

    for elim in eliminations:
        target_team = elim.get("target_team")
        if not target_team or target_team in seen_teams:
            continue
        elim_time = elim.get("video_time", 0)
        cluster = [
            other for other in eliminations
            if other.get("target_team") == target_team
            and abs(other.get("video_time", 0) - elim_time) <= _TEAM_WIPE_TIME_WINDOW
        ]
        if len(cluster) >= 3:
            team_wipes.append({
                "intent_type":   "team_wipe",
                "target_team":   target_team,
                "elim_count":    len(cluster),
                "time_window":   _TEAM_WIPE_TIME_WINDOW,
                "start_time":    min(e.get("video_time", 0) for e in cluster),
                "end_time":      max(e.get("video_time", 0) for e in cluster),
                "events":        cluster,
            })
            seen_teams.add(target_team)

    return team_wipes


# ═════════════════════════════════════════════════════════════════════════════
# (Player-name anonymization was removed — the validator now preserves raw
# VLM player / team names so downstream consumers get accurate, verbatim
# facts. Any commentary-specific stylization belongs in a separate stage.)
# ═════════════════════════════════════════════════════════════════════════════


# ═════════════════════════════════════════════════════════════════════════════
# Sanity checks (tts_validator style)
# ═════════════════════════════════════════════════════════════════════════════

def _build_sanity_checks(
    raw_events: List[Dict],
    l1_events:  List[Dict],
    l2_events:  List[Dict],
    final_events: List[Dict],
    l2_diagnostics: Dict,
    sv_diagnostics: Dict,
) -> Dict[str, Any]:
    """Structured per-run health report, parallel to tts_validator.sanity_checks."""
    input_n = len(raw_events)
    drop_rate = 0.0 if input_n == 0 else 1.0 - (len(final_events) / input_n)

    # Confidence distribution over l1 events
    high = sum(1 for e in l1_events if e.get("confidence_tier") == "high")
    med  = sum(1 for e in l1_events if e.get("confidence_tier") == "medium")
    total_l1 = max(1, len(l1_events))

    # Hallucination risk heuristic
    if drop_rate > 0.5 or l2_diagnostics.get("causality_violations", 0) > 3:
        hallucination_risk = "high"
    elif drop_rate > 0.25 or l2_diagnostics.get("causality_violations", 0) > 0:
        hallucination_risk = "medium"
    else:
        hallucination_risk = "low"

    return {
        "schema_complete":        input_n > 0,
        "timeline_monotonic":     l2_diagnostics.get("monotonic_ok", True),
        "duration_ok":            l2_diagnostics.get("duration_ok", True),
        "state_machine_valid":    l2_diagnostics.get("state_violations", 0) == 0,
        "causality_valid":        l2_diagnostics.get("causality_violations", 0) == 0,
        "hallucination_risk":     hallucination_risk,
        "drop_rate":              round(drop_rate, 3),
        "confidence_distribution": {
            "high":   round(high / total_l1, 3),
            "medium": round(med  / total_l1, 3),
        },
        "short_video_ready":      sv_diagnostics.get("rhythm_score", 0) >= 0.5,
        "rhythm_score":           sv_diagnostics.get("rhythm_score", 0),
    }
