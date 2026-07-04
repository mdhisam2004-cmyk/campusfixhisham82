# Render Deployment Guide

## Start Command

```bash
uvicorn app.main:app --host 0.0.0.0 --port $PORT
```

## Setup Steps for Render

### 1. Create Render Account
- Go to [render.com](https://render.com)
- Sign up or log in

### 2. Connect Your Repository
- Click "New +" → "Web Service"
- Select "GitHub"
- Authorize Render to access your GitHub account
- Select the `campusfixhisham82` repository

### 3. Configure the Service
- **Name**: `campusfix` (or your preferred name)
- **Environment**: `Python 3.12`
- **Build Command**: `pip install -r requirements.txt`
- **Start Command**: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
- **Plan**: Free (or your preferred plan)

### 4. Set Environment Variables
In the Render dashboard under "Environment":

```
OPENROUTER_API_KEY=your-openrouter-api-key-here
```

Get your key from [openrouter.ai/keys](https://openrouter.ai/keys)

### 5. Optional: Set Model (default is `openai/gpt-oss-120b:free`)
```
OPENROUTER_MODEL=openai/gpt-oss-120b:free
```

### 6. Deploy
- Click "Create Web Service"
- Render will automatically deploy from your main branch

### 7. Access Your App
Once deployed, your app will be available at:
```
https://your-app-name.render.com/submit
https://your-app-name.render.com/docs
```

## Notes

- **Database**: SQLite database will be created in `/data/campusfix.db` on the Render instance. Note: Free tier instances are ephemeral, so data will not persist across redeploys. For production, consider using a persistent database service.
- **Auto-deploy**: Render will automatically redeploy when you push to the main branch.
- **Health Check**: Your app includes a health endpoint at `/health` which Render uses to verify the service is running.

## Local Testing Before Deployment

Test locally with:
```bash
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Then access: `http://localhost:8000/submit`
