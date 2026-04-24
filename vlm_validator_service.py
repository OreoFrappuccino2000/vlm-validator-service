import os
import sys
import json
import types
import logging
import importlib.util
from flask import Flask, request, jsonify
from flask_cors import CORS

# ─────────────────────────────────────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("vlm_validator_service")

# ─────────────────────────────────────────────────────────────────────────────
# Load the full-blown validate_vlm.py module from the vlm_validator plugin
# directory. We stub out `dify_plugin` first so the file can be imported on a
# plain Python runtime (Render) without the real Dify SDK installed.
# ─────────────────────────────────────────────────────────────────────────────
def _load_validate_vlm_module():
    """Import vlm_validator/tools/validate_vlm.py as a normal module.

    We only need the pure helper functions (_build_gt_map, _l1_clean_events,
    _l1b_event_specific_validate, _assign_simultaneous_clusters,
    _l1_clean_section, _l2_esports_validate, _optimize_for_short_video,
    _analyze_intents, _build_sanity_checks). The ValidateVlmTool class that
    inherits from dify_plugin.Tool is never instantiated here.
    """
    # 1. Stub the `dify_plugin` package so the `from dify_plugin import Tool`
    #    line at the top of validate_vlm.py succeeds.
    if "dify_plugin" not in sys.modules:
        fake_pkg = types.ModuleType("dify_plugin")

        class _StubTool:  # noqa: D401 – minimal stand-in
            """Stub replacement for dify_plugin.Tool (never instantiated)."""

            def create_json_message(self, payload):
                return payload

        fake_pkg.Tool = _StubTool

        fake_entities = types.ModuleType("dify_plugin.entities")
        fake_tool_entities = types.ModuleType("dify_plugin.entities.tool")
        fake_tool_entities.ToolInvokeMessage = dict

        sys.modules["dify_plugin"] = fake_pkg
        sys.modules["dify_plugin.entities"] = fake_entities
        sys.modules["dify_plugin.entities.tool"] = fake_tool_entities

    # 2. Load validate_vlm.py by file path.
    here = os.path.dirname(os.path.abspath(__file__))
    validate_vlm_path = os.path.join(
        here, "vlm_validator", "tools", "validate_vlm.py"
    )
    if not os.path.isfile(validate_vlm_path):
        raise FileNotFoundError(
            f"Cannot find validate_vlm.py at {validate_vlm_path}. "
            "Make sure the `vlm_validator/` directory is deployed alongside "
            "this service."
        )

    spec = importlib.util.spec_from_file_location(
        "validate_vlm_full", validate_vlm_path
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


try:
    _vv = _load_validate_vlm_module()
    logger.info("Loaded full validate_vlm module successfully.")
    _FULL_AVAILABLE = True
except Exception as e:  # pragma: no cover – surfaced via /health
    logger.error(f"Failed to load validate_vlm module: {e}")
    _vv = None
    _FULL_AVAILABLE = False


# ─────────────────────────────────────────────────────────────────────────────
# Derived / soft-event detector
# =============================================================================
# The VLM raw output carries a lot of valuable, per-frame signals in the
# `squads`, `views`, and `metrics` sections that the original validator
# discards for segmentation purposes (they are treated as static snapshots).
#
# This layer inspects those sections, detects meaningful *transitions* across
# consecutive snapshots, and promotes them into synthetic events with
# `synthetic: true` so downstream segmentation can cut additional slots.
#
# Supported transitions (all priority 3 or 4 — below kill/knock so they never
# steal climax slots):
#   - low_hp_alert    : a squad member becomes is_low_hp=True (or their
#                       hp_bucket drops into a lower tier)
#   - firing_started  : action transitions to "firing"
#   - sprint_started  : action transitions to "sprinting"
#   - pov_locked      : views flip from observer_mode=true to pov_confirmed=true
#   - phase_change    : metrics.phase value changes
#
# Safety:
#   1. Each synthetic event is flagged `synthetic: true, source_section: ...`
#      for traceability.
#   2. We register the new types into the validator's _EVENT_PRIORITY_MAP so
#      the existing _l1_clean_events priority lookup finds them (it would
#      otherwise overwrite with _DEFAULT_PRIORITY=4 for firing_started, etc.).
#   3. De-duped inline by (type, actor) — re-triggering only when the
#      underlying signal genuinely changes state.
#   4. Controlled by request field `enable_derived_events` (default true).
# =============================================================================

_DERIVED_EVENT_PRIORITIES = {
    "low_hp_alert":     3,   # tension beat, but lower than knock/kill
    "firing_started":   3,   # combat trigger
    "sprint_started":   4,   # movement beat
    "pov_locked":       4,   # director cue
    "phase_change":     4,   # zone / macro beat
}

# HP bucket ordering (higher index = healthier). Used to detect "getting
# hurt" transitions (healthier → lower bucket) vs "healed/revived".
_HP_BUCKET_ORDER = {
    "0":       0,
    "1_25":    1,
    "26_50":   2,
    "51_75":   3,
    "76_100":  4,
}


def _register_derived_priorities():
    """Patch the validator's priority map so synthetic events are recognised
    (idempotent — safe to call multiple times)."""
    if not _FULL_AVAILABLE or _vv is None:
        return
    prio_map = getattr(_vv, "_EVENT_PRIORITY_MAP", None)
    if not isinstance(prio_map, dict):
        return
    for ev_type, prio in _DERIVED_EVENT_PRIORITIES.items():
        prio_map.setdefault(ev_type, prio)


_register_derived_priorities()


def _derive_soft_events(vlm_output):
    """Return a list of synthetic events derived from squads/views/metrics
    transitions. Each event follows the standard VLM event schema so the
    existing validator pipeline (L1/L1B/L2/SV/L3) can consume it verbatim.
    """
    squads  = vlm_output.get("squads")  or []
    views   = vlm_output.get("views")   or []
    metrics = vlm_output.get("metrics") or []

    soft = []

    # ── squads transitions (firing / sprint / low-hp) ───────────────────
    # Group snapshots per (player, team) and walk them in time order.
    if isinstance(squads, list):
        per_player = {}
        for s in squads:
            if not isinstance(s, dict):
                continue
            player = s.get("player") or s.get("actor")
            team   = s.get("team")
            if not player:
                continue
            per_player.setdefault((player, team), []).append(s)

        for (player, team), snaps in per_player.items():
            try:
                snaps_sorted = sorted(
                    snaps,
                    key=lambda x: float(x.get("video_time") or 0)
                )
            except Exception:
                snaps_sorted = snaps

            prev_action   = None
            prev_is_low   = False
            prev_bucket   = None
            for s in snaps_sorted:
                vt      = s.get("video_time")
                k       = s.get("k")
                conf    = s.get("confidence", 0.8)
                action  = s.get("action")
                is_low  = bool(s.get("is_low_hp", False))
                bucket  = s.get("hp_bucket")
                loc     = s.get("location_tag")

                # --- firing_started ---------------------------------------
                if action == "firing" and prev_action != "firing":
                    soft.append({
                        "k":             k,
                        "video_time":    vt,
                        "type":          "firing_started",
                        "actor":         player,
                        "team":          team,
                        "target":        None,
                        "target_team":   None,
                        "weapon":        None,
                        "damage_type":   None,
                        "evidence_mode": "squad_snapshot",
                        "evidence_k":    [k] if k is not None else [],
                        "position_tag":  loc,
                        "confidence":    conf,
                        "synthetic":     True,
                        "source_section": "squads",
                    })

                # --- sprint_started ---------------------------------------
                if action == "sprinting" and prev_action != "sprinting":
                    soft.append({
                        "k":             k,
                        "video_time":    vt,
                        "type":          "sprint_started",
                        "actor":         player,
                        "team":          team,
                        "target":        None,
                        "target_team":   None,
                        "evidence_mode": "squad_snapshot",
                        "evidence_k":    [k] if k is not None else [],
                        "position_tag":  loc,
                        "confidence":    conf,
                        "synthetic":     True,
                        "source_section": "squads",
                    })

                # --- low_hp_alert ----------------------------------------
                # Fire on transition into low-hp, OR on a hp_bucket drop
                # (healthier → lower). Don't fire every frame while stuck
                # in the same low bucket.
                bucket_dropped = (
                    prev_bucket is not None and bucket is not None and
                    _HP_BUCKET_ORDER.get(bucket, 99)
                        < _HP_BUCKET_ORDER.get(prev_bucket, -1)
                )
                if (is_low and not prev_is_low) or bucket_dropped:
                    soft.append({
                        "k":             k,
                        "video_time":    vt,
                        "type":          "low_hp_alert",
                        "actor":         player,
                        "team":          team,
                        "target":        None,
                        "target_team":   None,
                        "evidence_mode": "squad_snapshot",
                        "evidence_k":    [k] if k is not None else [],
                        "position_tag":  loc,
                        "confidence":    conf,
                        "hp_bucket":     bucket,
                        "synthetic":     True,
                        "source_section": "squads",
                    })

                prev_action  = action
                prev_is_low  = is_low
                prev_bucket  = bucket

    # ── views transitions (pov_locked) ──────────────────────────────────
    if isinstance(views, list):
        try:
            views_sorted = sorted(
                [v for v in views if isinstance(v, dict)],
                key=lambda x: float(x.get("video_time") or 0),
            )
        except Exception:
            views_sorted = [v for v in views if isinstance(v, dict)]

        prev_observer_mode = None
        prev_pov_confirmed = None
        for v in views_sorted:
            vt             = v.get("video_time")
            k              = v.get("k")
            observer_mode  = bool(v.get("observer_mode", False))
            pov_confirmed  = bool(v.get("pov_confirmed", False))
            camera         = v.get("camera_mode")

            locked_now = (
                pov_confirmed and
                prev_pov_confirmed is False and
                # Either transitioning out of observer mode, OR confirming
                # lock even within observer view.
                (prev_observer_mode in (True, None) or not observer_mode)
            )
            if locked_now:
                soft.append({
                    "k":             k,
                    "video_time":    vt,
                    "type":          "pov_locked",
                    "actor":         None,
                    "team":          None,
                    "target":        None,
                    "target_team":   None,
                    "evidence_mode": "view_snapshot",
                    "evidence_k":    [k] if k is not None else [],
                    "camera_mode":   camera,
                    "confidence":    0.85,
                    "synthetic":     True,
                    "source_section": "views",
                })

            prev_observer_mode = observer_mode
            prev_pov_confirmed = pov_confirmed

    # ── metrics transitions (phase_change) ──────────────────────────────
    if isinstance(metrics, list):
        try:
            metrics_sorted = sorted(
                [m for m in metrics if isinstance(m, dict)],
                key=lambda x: float(x.get("video_time") or 0),
            )
        except Exception:
            metrics_sorted = [m for m in metrics if isinstance(m, dict)]

        prev_phase = None
        for m in metrics_sorted:
            vt    = m.get("video_time")
            k     = m.get("k")
            phase = m.get("phase")
            if phase is None:
                continue
            if prev_phase is not None and phase != prev_phase:
                soft.append({
                    "k":             k,
                    "video_time":    vt,
                    "type":          "phase_change",
                    "actor":         None,
                    "team":          None,
                    "target":        None,
                    "target_team":   None,
                    "evidence_mode": "metric_snapshot",
                    "evidence_k":    [k] if k is not None else [],
                    "phase_from":    prev_phase,
                    "phase_to":      phase,
                    "confidence":    0.90,
                    "synthetic":     True,
                    "source_section": "metrics",
                })
            prev_phase = phase

    return soft


def _summarise_events_by_type(events):
    """Return a {type: count} dict for a list of events.
    Used by validation_log to show the derived-event breakdown."""
    counts = {}
    for ev in events or []:
        t = ev.get("type") if isinstance(ev, dict) else None
        if not t:
            continue
        counts[t] = counts.get(t, 0) + 1
    return counts


# ─────────────────────────────────────────────────────────────────────────────
# Flask app
# ─────────────────────────────────────────────────────────────────────────────
app = Flask(__name__)
CORS(app)


@app.route("/health", methods=["GET"])
def health_check():
    """Health check endpoint."""
    return jsonify({
        "status": "healthy" if _FULL_AVAILABLE else "degraded",
        "service": "vlm_validator",
        "version": "2.1.0",
        "full_pipeline": _FULL_AVAILABLE,
        "derived_event_types": sorted(_DERIVED_EVENT_PRIORITIES.keys()),
    })


@app.route("/info", methods=["GET"])
def service_info():
    """Service information endpoint."""
    return jsonify({
        "name": "VLM Validator Service",
        "description": (
            "Full L1 / L1B / L1.5 / L2 / short-video / L3 intent pipeline "
            "wrapped as an HTTP service, with a squads/views/metrics "
            "state-transition detector that promotes low_hp_alert, "
            "firing_started, sprint_started, pov_locked, and phase_change "
            "into first-class events for richer segmentation."
        ),
        "version": "2.1.0",
        "derived_event_types": sorted(_DERIVED_EVENT_PRIORITIES.keys()),
        "endpoints": [
            {"path": "/health",   "method": "GET",  "description": "Health check"},
            {"path": "/info",     "method": "GET",  "description": "Service information"},
            {"path": "/validate", "method": "POST", "description": "Validate VLM output (full pipeline)"},
        ],
    })


def _coerce_to_json(value, field_name):
    """Accept either a JSON string or an already-parsed dict/list."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        try:
            return json.loads(value)
        except json.JSONDecodeError as e:
            raise ValueError(
                f"Field `{field_name}` is a string but is not valid JSON: {e}"
            )
    raise ValueError(
        f"Field `{field_name}` must be a JSON string, dict, or list; "
        f"got {type(value).__name__}"
    )


def _run_full_pipeline(vlm, frames, game_type, enable_derived_events=True):
    """Run the complete validate_vlm pipeline. Mirrors ValidateVlmTool._invoke
    but returns a plain dict instead of yielding ToolInvokeMessages.

    When `enable_derived_events` is true (default), we promote meaningful
    transitions in squads/views/metrics into synthetic events (low_hp_alert,
    firing_started, sprint_started, pov_locked, phase_change) so downstream
    segmentation gets richer slot density.
    """
    from datetime import datetime

    # Ground-truth frame map ---------------------------------------------------
    gt_map = _vv._build_gt_map(frames)
    if not gt_map:
        return {"error": "Could not build ground truth map from frames."}

    video_duration = max(gt_map.values()) if gt_map else 0.0

    raw_events  = vlm.get("events",  []) or []
    raw_views   = vlm.get("views",   []) or []
    raw_metrics = vlm.get("metrics", []) or []
    raw_squads  = vlm.get("squads",  []) or []

    # ── Derived (synthetic) events from squads / views / metrics ───────
    # We append them to raw_events BEFORE L1 cleaning so they go through
    # the same gt-map resolution, confidence filter, dedup, priority
    # assignment, simultaneous clustering, L2 causality, and short-video
    # thinning as native VLM events. No downstream code has to special-case
    # them — they are indistinguishable except for the `synthetic: true`
    # trace flag.
    derived_events = []
    if enable_derived_events:
        try:
            derived_events = _derive_soft_events(vlm)
        except Exception as derr:  # pragma: no cover – defensive
            logger.exception(f"Soft-event derivation failed: {derr}")
            derived_events = []

    combined_raw_events = list(raw_events) + list(derived_events)

    # L1 ----------------------------------------------------------------------
    drift_log = []
    l1_events  = _vv._l1_clean_events(combined_raw_events, gt_map, drift_log)
    l1_views   = _vv._l1_clean_section(raw_views,   gt_map, drift_log, "views")
    l1_metrics = _vv._l1_clean_section(raw_metrics, gt_map, drift_log, "metrics")
    l1_squads  = _vv._l1_clean_section(raw_squads,  gt_map, drift_log, "squads")

    # L1B ---------------------------------------------------------------------
    l1_events, _l1b_diag = _vv._l1b_event_specific_validate(
        l1_events, l1_metrics, l1_squads
    )

    # L1.5 --------------------------------------------------------------------
    l1_events = _vv._assign_simultaneous_clusters(l1_events)

    # L2 ----------------------------------------------------------------------
    l2_result = _vv._l2_esports_validate(l1_events, video_duration)
    l2_events = l2_result["events"]
    l2_diagnostics = l2_result["diagnostics"]

    # Short-video rhythm ------------------------------------------------------
    sv_result = _vv._optimize_for_short_video(l2_events, video_duration)
    final_events = sv_result["events"]

    # L3 intent ---------------------------------------------------------------
    intent_analysis = _vv._analyze_intents(final_events)

    # Sanity checks -----------------------------------------------------------
    sanity_checks = _vv._build_sanity_checks(
        raw_events=raw_events,
        l1_events=l1_events,
        l2_events=l2_events,
        final_events=final_events,
        l2_diagnostics=l2_diagnostics,
        sv_diagnostics=sv_result,
    )

    validation_log = {
        "timestamp":             datetime.now().isoformat(),
        "game_type":             game_type,
        "input_event_count":     len(raw_events),
        "derived_event_count":   len(derived_events),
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
        "derived_breakdown":     _summarise_events_by_type(derived_events),
        "synthetic_in_final":    sum(1 for e in final_events if e.get("synthetic")),
    }

    return {
        "error":           None,
        "game_type":       game_type,
        "video_duration":  round(video_duration, 3),
        "events":          final_events,
        "views":           l1_views,
        "metrics":         l1_metrics,
        "squads":          l1_squads,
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
            "input_events":       len(raw_events),
            "derived_events":     len(derived_events),
            "combined_raw":       len(combined_raw_events),
            "l1_events":          len(l1_events),
            "l2_events":          len(l2_events),
            "output_events":      len(final_events),
            "dropped_events":     len(combined_raw_events) - len(final_events),
            "synthetic_in_final": sum(1 for e in final_events if e.get("synthetic")),
            "drift_corrections":  len(drift_log),
        },
    }


@app.route("/validate", methods=["POST"])
def validate_vlm():
    """Validate VLM output using the full vlm_validator pipeline.

    Request JSON payload (all fields accept either a JSON string or a parsed
    object – whichever your Dify HTTP node emits):

    {
        "vlm_output_json": "<JSON string OR object with events/views/metrics/squads>",
        "frames_json":     "<JSON string OR list of frame timestamps>",
        "game_type":       "pubg_mobile"   // optional, defaults to pubg_mobile
    }

    Legacy field names are also accepted:
      - `vlm_output`       -> alias for `vlm_output_json`
      - `frame_timestamps` -> alias for `frames_json`
    """
    try:
        data = request.get_json(force=True, silent=True)
        if not data:
            return jsonify({
                "success": False,
                "error": "No JSON data provided",
            }), 400

        # Accept both the new and legacy field names -------------------------
        vlm_raw = (
            data.get("vlm_output_json")
            or data.get("vlm_output")
        )
        frames_raw = (
            data.get("frames_json")
            or data.get("frame_timestamps")
        )
        game_type = (data.get("game_type") or "pubg_mobile").strip().lower()

        # Soft-event switch: default ON, allow disabling per-request if the
        # caller wants strictly-literal VLM events (e.g. for debugging).
        _enable_raw = data.get("enable_derived_events", True)
        if isinstance(_enable_raw, str):
            enable_derived_events = _enable_raw.strip().lower() not in (
                "0", "false", "no", "off", ""
            )
        else:
            enable_derived_events = bool(_enable_raw)

        if vlm_raw is None:
            return jsonify({
                "success": False,
                "error": "Missing required field: vlm_output_json (alias: vlm_output)",
            }), 400
        if frames_raw is None:
            return jsonify({
                "success": False,
                "error": "Missing required field: frames_json (alias: frame_timestamps)",
            }), 400

        # Coerce strings into parsed JSON if necessary -----------------------
        try:
            vlm_output = _coerce_to_json(vlm_raw, "vlm_output_json")
            frames = _coerce_to_json(frames_raw, "frames_json")
        except ValueError as ve:
            return jsonify({"success": False, "error": str(ve)}), 400

        if not isinstance(vlm_output, dict):
            return jsonify({
                "success": False,
                "error": "vlm_output_json must resolve to a JSON object "
                         "(got a list or scalar).",
            }), 400
        if not isinstance(frames, list) or not frames:
            return jsonify({
                "success": False,
                "error": "frames_json must resolve to a non-empty JSON array.",
            }), 400

        if not _FULL_AVAILABLE:
            return jsonify({
                "success": False,
                "error": "Full validation pipeline is not available on the "
                         "server. Check server logs for import errors in "
                         "validate_vlm.py.",
            }), 503

        # Run the full pipeline ----------------------------------------------
        result = _run_full_pipeline(
            vlm_output, frames, game_type,
            enable_derived_events=enable_derived_events,
        )

        if result.get("error"):
            return jsonify({"success": False, "error": result["error"]}), 400

        return jsonify({"success": True, "result": result})

    except Exception as e:  # pragma: no cover – catch-all safety net
        logger.exception("Validation error")
        return jsonify({
            "success": False,
            "error": f"Internal server error: {e}",
        }), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)