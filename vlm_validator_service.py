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
        "version": "2.0.0",
        "full_pipeline": _FULL_AVAILABLE,
    })


@app.route("/info", methods=["GET"])
def service_info():
    """Service information endpoint."""
    return jsonify({
        "name": "VLM Validator Service",
        "description": (
            "Full L1 / L1B / L1.5 / L2 / short-video / L3 intent pipeline "
            "wrapped as an HTTP service."
        ),
        "version": "2.0.0",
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


def _run_full_pipeline(vlm, frames, game_type):
    """Run the complete validate_vlm pipeline. Mirrors ValidateVlmTool._invoke
    but returns a plain dict instead of yielding ToolInvokeMessages."""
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

    # L1 ----------------------------------------------------------------------
    drift_log = []
    l1_events  = _vv._l1_clean_events(raw_events, gt_map, drift_log)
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
            "input_events":      len(raw_events),
            "l1_events":         len(l1_events),
            "l2_events":         len(l2_events),
            "output_events":     len(final_events),
            "dropped_events":    len(raw_events) - len(final_events),
            "drift_corrections": len(drift_log),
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
        result = _run_full_pipeline(vlm_output, frames, game_type)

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