"""
Local offline test runner for vlm_validator.

Runs `ValidateVlmTool._invoke` end-to-end against a hand-crafted
VLM output + frames pair, WITHOUT needing the real `dify_plugin` SDK
installed. We stub `dify_plugin` with a minimal fake so the import
at the top of `validate_vlm.py` still succeeds.

Usage:
    python test_local.py
    python test_local.py --pretty          # pretty-print output
    python test_local.py --section events  # only print one section
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import types
from pathlib import Path

# Force UTF-8 stdout on Windows so unicode symbols (→, ≤, •) don't crash cp1252
try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")


# ─────────────────────────────────────────────────────────────────────────────
# 1. Stub `dify_plugin` so `from dify_plugin import Tool` works offline
# ─────────────────────────────────────────────────────────────────────────────
def _install_dify_stub() -> None:
    if "dify_plugin" in sys.modules:
        return

    dify_plugin = types.ModuleType("dify_plugin")

    class _FakeTool:
        """Minimal stand-in for dify_plugin.Tool.

        The real Tool provides `self.create_json_message(payload)` which wraps
        a dict into a ToolInvokeMessage. For local testing we only need the
        payload, so we store it on the instance and return a lightweight
        object that holds the raw dict.
        """

        class _Msg:
            def __init__(self, payload):
                self.message = payload

            def __repr__(self):
                return f"ToolInvokeMessage({self.message!r})"

        def create_json_message(self, payload):
            return self._Msg(payload)

    dify_plugin.Tool = _FakeTool
    sys.modules["dify_plugin"] = dify_plugin

    entities = types.ModuleType("dify_plugin.entities")
    tool_mod = types.ModuleType("dify_plugin.entities.tool")

    class _ToolInvokeMessage:
        pass

    tool_mod.ToolInvokeMessage = _ToolInvokeMessage
    entities.tool = tool_mod
    sys.modules["dify_plugin.entities"] = entities
    sys.modules["dify_plugin.entities.tool"] = tool_mod


_install_dify_stub()

# Make sure `tools/validate_vlm.py` can be imported
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "tools"))

from validate_vlm import ValidateVlmTool  # noqa: E402  (import after stub)


# ─────────────────────────────────────────────────────────────────────────────
# 2. Test inputs  (the two strings you supplied)
# ─────────────────────────────────────────────────────────────────────────────
VLM_OUTPUT_JSON = (
    '{"events": ['
    '{"k": 1, "video_time": 0.0, "type": "player_elimination", "actor": "MAD LEMON", "team": "MAD", "target": null, "target_team": null, "weapon": "frag_grenade", "damage_type": "frag", "text": "GRENADE ELIMINATION MAD LEMON", "position_tag": "roof", "confidence": 0.95, "evidence_k": [1, 2]}, '
    '{"k": 15, "video_time": 14.003, "type": "player_knock", "actor": "DRX SOEZ", "team": "DRX", "target": "APG DOK", "target_team": "APG", "weapon": "gun", "damage_type": "bullet", "text": "DRX SOEZ APG DOK", "position_tag": "roof", "confidence": 0.92, "evidence_k": [14, 15]}'
    '], '
    '"views": ['
    '{"k": 1, "video_time": 0.0, "camera_mode": "observer", "pov_confirmed": false, "observer_mode": true}, '
    '{"k": 6, "video_time": 5.001, "camera_mode": "fpp", "pov_confirmed": true, "observer_mode": false}'
    '], '
    '"metrics": ['
    '{"k": 1, "video_time": 0.0, "alive": 62, "teams": 16, "phase": 1, "zone_timer_s": null}'
    '], '
    '"squads": ['
    '{"k": 6, "video_time": 5.001, "player": "DRX CYXAE", "team": "DRX", "state": "alive", "posture": "standing", "hp_bucket": "26_50", "is_low_hp": true, "is_lowest_hp_on_team_est": null, "action": "firing", "location_tag": "outside_building", "confidence": 0.88}, '
    '{"k": 7, "video_time": 6.001, "player": "DRX SOEZ", "team": "DRX", "state": "alive", "posture": "standing", "hp_bucket": "76_100", "is_low_hp": false, "is_lowest_hp_on_team_est": null, "action": "sprinting", "location_tag": "roof", "confidence": 0.92}, '
    '{"k": 15, "video_time": 14.003, "player": "APG DOK", "team": "APG", "state": "knocked", "posture": "knocked_pose", "hp_bucket": "1_25", "is_low_hp": true, "is_lowest_hp_on_team_est": true, "action": null, "location_tag": "roof", "confidence": 0.95}'
    ']}'
)

FRAMES_JSON = (
    '['
    '{"frame_index": 1, "timestamp_seconds": 0.0, "video_time": 0.0, "timestamp_formatted": "00:00:00.000"}, '
    '{"frame_index": 2, "timestamp_seconds": 1.0, "video_time": 1.0, "timestamp_formatted": "00:00:01.000"}, '
    '{"frame_index": 3, "timestamp_seconds": 2.0, "video_time": 2.0, "timestamp_formatted": "00:00:02.000"}, '
    '{"frame_index": 4, "timestamp_seconds": 3.001, "video_time": 3.001, "timestamp_formatted": "00:00:03.001"}, '
    '{"frame_index": 5, "timestamp_seconds": 4.001, "video_time": 4.001, "timestamp_formatted": "00:00:04.001"}, '
    '{"frame_index": 6, "timestamp_seconds": 5.001, "video_time": 5.001, "timestamp_formatted": "00:00:05.001"}, '
    '{"frame_index": 7, "timestamp_seconds": 6.001, "video_time": 6.001, "timestamp_formatted": "00:00:06.001"}, '
    '{"frame_index": 8, "timestamp_seconds": 7.001, "video_time": 7.001, "timestamp_formatted": "00:00:07.001"}, '
    '{"frame_index": 9, "timestamp_seconds": 8.002, "video_time": 8.002, "timestamp_formatted": "00:00:08.002"}, '
    '{"frame_index": 10, "timestamp_seconds": 9.002, "video_time": 9.002, "timestamp_formatted": "00:00:09.002"}, '
    '{"frame_index": 11, "timestamp_seconds": 10.002, "video_time": 10.002, "timestamp_formatted": "00:00:10.002"}, '
    '{"frame_index": 12, "timestamp_seconds": 11.002, "video_time": 11.002, "timestamp_formatted": "00:00:11.002"}, '
    '{"frame_index": 13, "timestamp_seconds": 12.002, "video_time": 12.002, "timestamp_formatted": "00:00:12.002"}, '
    '{"frame_index": 14, "timestamp_seconds": 13.003, "video_time": 13.003, "timestamp_formatted": "00:00:13.003"}, '
    '{"frame_index": 15, "timestamp_seconds": 14.003, "video_time": 14.003, "timestamp_formatted": "00:00:14.003"}'
    ']'
)


# ─────────────────────────────────────────────────────────────────────────────
# 3. Run it
# ─────────────────────────────────────────────────────────────────────────────
def run(
    pretty: bool = True,
    section: str | None = None,
    debug: bool = False,
) -> dict:
    if debug:
        os.environ["DEBUG"] = "1"

    tool = ValidateVlmTool()
    params = {
        "vlm_output_json": VLM_OUTPUT_JSON,
        "frames_json":     FRAMES_JSON,
        "game_type":       "pubg_mobile",
    }

    messages = list(tool._invoke(params))
    assert messages, "No messages produced by _invoke"
    payload = messages[-1].message  # final JSON message

    # ── Pretty summary ─────────────────────────────────────────────────
    print("=" * 70)
    print("VLM VALIDATOR — LOCAL TEST RUN")
    print("=" * 70)
    print(f"game_type       : {payload.get('game_type')}")
    print(f"video_duration  : {payload.get('video_duration')} s")
    print(f"error           : {payload.get('error')}")
    print()
    stats = payload.get("stats", {})
    print("STATS")
    for k, v in stats.items():
        print(f"  {k:<22} {v}")
    print()
    sc = payload.get("sanity_checks", {})
    print("SANITY CHECKS")
    for k, v in sc.items():
        print(f"  {k:<26} {v}")
    print()
    ia = payload.get("intent_analysis", {})
    print("INTENT ANALYSIS")
    for k, v in ia.items():
        print(f"  {k:<20} -> {len(v) if isinstance(v, list) else v} hit(s)")
        if isinstance(v, list):
            for item in v:
                print(f"     • {item}")
    print()
    sv = payload.get("short_video_optimization", {})
    print("SHORT-VIDEO OPTIMIZATION")
    for k, v in sv.items():
        print(f"  {k:<24} {v}")
    print()

    # ── Final events table ────────────────────────────────────────────
    final_events = payload.get("events", [])
    print(f"FINAL EVENTS  (n={len(final_events)})")
    print("-" * 70)
    print(f"{'k':>3} {'t(s)':>7} {'pri':>3} {'type':<24} {'actor':<14} -> {'target':<14}")
    for e in final_events:
        print(
            f"{e.get('k'):>3} "
            f"{(e.get('video_time') or 0):>7.3f} "
            f"{e.get('priority', '-'):>3} "
            f"{str(e.get('type'))[:24]:<24} "
            f"{str(e.get('actor') or '-')[:14]:<14} -> "
            f"{str(e.get('target') or '-')[:14]:<14}"
        )
    print()

    # ── Drift log ─────────────────────────────────────────────────────
    drift_log = payload.get("drift_log", [])
    print(f"DRIFT LOG  (n={len(drift_log)})")
    for entry in drift_log:
        print(f"  {entry}")
    print()

    # ── Optional raw dump ─────────────────────────────────────────────
    if section:
        print(f"RAW DUMP of section: {section}")
        print(json.dumps(payload.get(section), indent=2, ensure_ascii=False))
    elif pretty:
        out_path = HERE / "test_output.json"
        out_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        print(f"[✓] Full payload written to: {out_path}")

    return payload


# ─────────────────────────────────────────────────────────────────────────────
# 4. CLI
# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Local runner for vlm_validator")
    ap.add_argument("--pretty", action="store_true", default=True,
                    help="Write full payload to test_output.json (default on)")
    ap.add_argument("--section", default=None,
                    help="Only dump one top-level section "
                         "(events / views / metrics / squads / sanity_checks / "
                         "intent_analysis / short_video_optimization / "
                         "validation_log / stats / drift_log)")
    ap.add_argument("--debug", action="store_true",
                    help="Enable DEBUG logging in the validator")
    args = ap.parse_args()

    run(pretty=args.pretty, section=args.section, debug=args.debug)
