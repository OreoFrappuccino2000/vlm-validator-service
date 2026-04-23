# VLM Validator Service Deployment Guide

This guide walks you through deploying the VLM Validator Service to Render.com via GitHub.

## Prerequisites

- GitHub account (username: `OreoFrappuccino2000`)
- Render.com account (free tier available)
- Git installed on your local machine

## Step 1: Create a New GitHub Repository

1. Go to [GitHub.com](https://github.com) and log in
2. Click the "+" icon in the top right and select "New repository"
3. Fill in repository details:
   - **Repository name**: `vlm-validator-service` (or your preferred name)
   - **Description**: "HTTP service for validating VLM output in PUBG Mobile gameplay analysis"
   - **Visibility**: Public (recommended for free Render.com deployment)
   - **Initialize with README**: Uncheck (we already have files)
4. Click "Create repository"

## Step 2: Connect Local Repository to GitHub

Run these commands in your local repository:

```bash
# Add the remote repository
git remote add origin https://github.com/OreoFrappuccino2000/vlm-validator-service.git

# Push to GitHub
git branch -M main
git push -u origin main
```

## Step 3: Deploy to Render.com

1. Go to [Render.com](https://render.com) and sign up/log in
2. Click "New +" → "Web Service"
3. Connect your GitHub account if not already connected
4. Select the `vlm-validator-service` repository
5. Configure the service:
   - **Name**: `vlm-validator-service`
   - **Region**: Oregon (recommended for better performance)
   - **Branch**: `main`
   - **Root Directory**: (leave empty)
   - **Runtime**: Python
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `python vlm_validator_service.py`
6. Click "Create Web Service"

## Step 4: Verify Deployment

Once deployment completes:

1. Test the health check endpoint:
   ```bash
   curl https://vlm-validator-service.onrender.com/health
   ```

2. Run the full test suite:
   ```bash
   python test_http_endpoint.py https://vlm-validator-service.onrender.com
   ```

## Step 5: Integrate with Your Workflow

Update your workflow to use the deployed service:

```python
import requests

# Use the deployed service URL
VLM_VALIDATOR_URL = "https://vlm-validator-service.onrender.com"

def validate_vlm_output(vlm_data):
    response = requests.post(
        f"{VLM_VALIDATOR_URL}/validate",
        json=vlm_data,
        headers={"Content-Type": "application/json"}
    )
    return response.json()
```

## Environment Variables

The service uses these environment variables:

- `PORT`: Port number (default: 5000)
- `PYTHON_VERSION`: Python version (default: 3.11.0)

## Troubleshooting

### Common Issues

1. **Build fails on Render.com**
   - Check that `requirements.txt` contains all necessary dependencies
   - Verify Python version compatibility

2. **Service fails to start**
   - Check the logs in Render.com dashboard
   - Verify the start command is correct

3. **CORS errors**
   - The service already has CORS enabled
   - Check your client's request headers

### Testing Locally

Before deploying, always test locally:

```bash
# Install dependencies
pip install -r requirements.txt

# Start service
python vlm_validator_service.py

# Run tests
python test_http_endpoint.py
```

## Monitoring

- **Render.com Dashboard**: Monitor service health and logs
- **Health Check**: Use `/health` endpoint for automated monitoring
- **Service Info**: Use `/info` endpoint for service metadata

## Cost Considerations

- **Free Tier**: Render.com offers free tier with limitations
- **Upgrade**: Consider upgrading if you need more resources
- **Auto-scaling**: Configure auto-scaling for production workloads

## Security Notes

- The service is designed for internal use within your workflow
- Consider adding authentication for public-facing deployments
- Monitor usage to prevent abuse

## Support

If you encounter issues:

1. Check the service logs in Render.com dashboard
2. Verify all endpoints are responding correctly
3. Test with the provided test script
4. Check GitHub repository for latest updates

## Repository Structure

```
vlm-validator-service/
├── vlm_validator_service.py  # Main service
├── requirements.txt           # Dependencies
├── render.yaml               # Render.com config
├── test_http_endpoint.py     # Test script
├── README.md                 # Documentation
├── DEPLOYMENT_GUIDE.md      # This file
└── .gitignore               # Git ignore rules
```

Your VLM Validator Service is now ready for production use!