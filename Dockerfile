# Uses the official Microsoft Playwright image — includes Chromium and all system deps.
# This keeps the Dockerfile simple and avoids missing-library issues on Railway/Render.
FROM mcr.microsoft.com/playwright/python:v1.47.0-jammy

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source
COPY . .

# /tmp is always writable; cookies are stored there by default
ENV COOKIES_PATH=/tmp/linkedin_cookies.json

EXPOSE 8000

# Railway injects $PORT; fall back to 8000 locally
CMD sh -c "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"
