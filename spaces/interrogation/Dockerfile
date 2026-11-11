FROM python:3.12-slim

RUN useradd --create-home --uid 1000 user
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=1000:1000 voice_agent/ ./voice_agent/
COPY --chown=1000:1000 room/ ./room/
ENV HOME=/home/user PYTHONPATH=/app PORT=7860 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER user
EXPOSE 7860
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '7860') + '/api/case', timeout=3).read()"
CMD ["python", "-m", "voice_agent.interrogation", "--static", "/app/room"]
