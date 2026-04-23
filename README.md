# VLM Validator Service

A standalone HTTP service that validates and processes VLM (Vision Language Model) output for PUBG Mobile gameplay analysis.

## Features

- **HTTP API**: RESTful endpoints for VLM validation
- **Health Monitoring**: Built-in health check and service info endpoints
- **Validation Logic**: Multi-layer validation pipeline (L1-L3)
- **Render.com Ready**: Pre-configured for easy deployment
- **CORS Enabled**: Cross-origin requests supported

## API Endpoints

### GET /health
Health check endpoint

**Response:**
```json
{
  "status": "healthy",
  "service": "vlm_validator",
  "version": "1.0.0"
}
```

### GET /info
Service information endpoint

**Response:**
```json
{
  "name": "VLM Validator Service",
  "description": "HTTP wrapper for VLM Validator Plugin",
  "endpoints": [...]
}
```

### POST /validate
Validate VLM output

**Request Body:**
```json
{
  "vlm_output": {
    "events": [...],
    "views": [...],
    "metrics": [...],
    "squads": [...]
  },
  "frame_timestamps": [...],
  "skills_file": "skills.md"
}
```

**Response:**
```json
{
  "success": true,
  "result": {
    "events": [...],
    "views": [...],
    "metrics": [...],
    "squads": [...],
    "intent_analysis": {...},
    "stats": {...}
  }
}
```

## Quick Start

### Local Development

1. Clone the repository
```bash
git clone <repository-url>
cd vlm_validator_repo
```

2. Install dependencies
```bash
pip install -r requirements.txt
```

3. Run the service
```bash
python vlm_validator_service.py
```

4. Test the service
```bash
curl http://localhost:5000/health
```

### Deployment to Render.com

1. Push this repository to GitHub
2. Connect your GitHub account to Render.com
3. Create a new Web Service
4. Select this repository
5. Render will automatically detect the `render.yaml` configuration
6. Deploy!

## Project Structure

```
vlm_validator_repo/
├── vlm_validator_service.py  # Main service file
├── requirements.txt           # Python dependencies
├── render.yaml                # Render.com deployment config
├── README.md                  # This file
└── tests/                     # Test files (optional)
```

## Validation Pipeline

The service implements a 3-layer validation pipeline:

### L1: Schema & Basic Cleaning
- Frame timestamp validation
- Confidence threshold filtering
- Basic deduplication

### L2: E-sports Logic Validation
- Kill-chain causality checks
- State machine validation
- Timestamp monotonicity

### L3: Semantic Enrichment
- Intent recognition (multi-kill, rescue attempts, etc.)
- Short-video rhythm optimization
- Event clustering for commentary slots

## Example Usage

```python
import requests
import json

# Prepare VLM output data
vlm_data = {
    "vlm_output": {
        "events": [
            {
                "type": "player_elimination",
                "actor": "Player1",
                "target": "Player2",
                "video_time": 15.5,
                "confidence": 0.8
            }
        ],
        "views": [...],
        "metrics": [...],
        "squads": [...]
    },
    "frame_timestamps": [0.0, 1.0, 2.0, ...],
    "skills_file": "skills.md"
}

# Send validation request
response = requests.post(
    "https://your-service.onrender.com/validate",
    json=vlm_data,
    headers={"Content-Type": "application/json"}
)

if response.status_code == 200:
    result = response.json()
    print("Validation successful:", result["success"])
    print("Processed events:", len(result["result"]["events"]))
else:
    print("Error:", response.text)
```

## Testing

Run the included test script:

```bash
python test_http_endpoint.py
```

## License

This project is licensed under the MIT License.