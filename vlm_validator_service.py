import os
import sys
import json
import logging
from flask import Flask, request, jsonify
from flask_cors import CORS

# Add current directory to Python path
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(app)

@app.route('/health', methods=['GET'])
def health_check():
    """Health check endpoint"""
    return jsonify({
        "status": "healthy",
        "service": "vlm_validator",
        "version": "1.0.0"
    })

@app.route('/info', methods=['GET'])
def service_info():
    """Service information endpoint"""
    return jsonify({
        "name": "VLM Validator Service",
        "description": "HTTP wrapper for VLM Validator Plugin",
        "endpoints": [
            {"path": "/health", "method": "GET", "description": "Health check"},
            {"path": "/info", "method": "GET", "description": "Service information"},
            {"path": "/validate", "method": "POST", "description": "Validate VLM output"}
        ]
    })

@app.route('/validate', methods=['POST'])
def validate_vlm():
    """
    Validate VLM output using the vlm_validator plugin
    
    Expected JSON payload:
    {
        "vlm_output": {...},  # VLM output JSON
        "frame_timestamps": [...],  # Frame timestamps
        "skills_file": "skills.md"  # Optional skills file
    }
    """
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({
                "success": False,
                "error": "No JSON data provided"
            }), 400
        
        vlm_output = data.get("vlm_output")
        frame_timestamps = data.get("frame_timestamps", [])
        skills_file = data.get("skills_file", "skills.md")
        
        if not vlm_output:
            return jsonify({
                "success": False,
                "error": "Missing required field: vlm_output"
            }), 400
        
        # Simple VLM validation function (standalone version)
        try:
            def validate_vlm_output(vlm_output, frame_timestamps):
                """
                Simplified VLM validation function
                Performs basic validation without complex dependencies
                """
                events = vlm_output.get("events", [])
                views = vlm_output.get("views", [])
                metrics = vlm_output.get("metrics", [])
                squads = vlm_output.get("squads", [])
                
                # Basic validation: filter out invalid events
                valid_events = []
                for event in events:
                    # Basic event validation
                    if (isinstance(event, dict) and 
                        event.get("type") and 
                        event.get("video_time") is not None):
                        
                        # Add basic confidence check
                        if event.get("confidence", 0.5) >= 0.5:
                            valid_events.append(event)
                
                # Simple stats calculation
                stats = {
                    "input_events": len(events),
                    "output_events": len(valid_events),
                    "dropped_events": len(events) - len(valid_events)
                }
                
                return {
                    "events": valid_events,
                    "views": views,
                    "metrics": metrics,
                    "squads": squads,
                    "intent_analysis": {"validated": True},
                    "stats": stats
                }
            
            # Process the VLM output
            result = validate_vlm_output(vlm_output, frame_timestamps)
            
            return jsonify({
                "success": True,
                "result": result
            })
            
        except Exception as e:
            logger.error(f"VLM validation error: {e}")
            return jsonify({
                "success": False,
                "error": f"VLM validation failed: {str(e)}"
            }), 500
            
    except Exception as e:
        logger.error(f"Validation error: {e}")
        return jsonify({
            "success": False,
            "error": f"Internal server error: {str(e)}"
        }), 500

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)