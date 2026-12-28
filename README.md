# DOCX OCR Worker

This service extracts text from DOCX files and uses Google Cloud Vision OCR for embedded images.

## Files
- `app.py` — Flask API
- `requirements.txt` — Python dependencies
- `Dockerfile` — Render deployment configuration

## Required environment variables
- `WORKER_SHARED_SECRET` — long private token used by Make
- `GOOGLE_CLOUD_VISION_API_KEY` — Google Cloud Vision API key

Never commit real API keys or secrets to GitHub.

## Endpoints
- `GET /health`
- `POST /extract-docx`

`POST /extract-docx` expects:
- Header: `X-Worker-Token: <WORKER_SHARED_SECRET>`
- Multipart file field: `file`
- Optional form fields: `file_id`, `file_name`

## Deploy
Create a Render Web Service from this GitHub repository and select Docker as the runtime. Add the two environment variables in Render before deploying.

This is a starter implementation. Validate output against representative DOCX files before production use.
