FROM python:3.14-slim-trixie AS dependencies
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TMPDIR=/app/build/tmp
COPY requirements.txt ./
RUN mkdir -p build/tmp && pip install --no-cache-dir -r requirements.txt
COPY LICENSE pyproject.toml ./
COPY gameroom_discord_bot ./gameroom_discord_bot
FROM dependencies AS check
COPY tests ./tests
RUN python -m compileall -q gameroom_discord_bot tests && python -m unittest discover -s tests -v
CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-v"]
FROM dependencies AS runtime
ENV PORT=8080
RUN useradd --system --uid 10001 --create-home gameroom
USER gameroom
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=2).status == 200"
CMD ["python", "-m", "gameroom_discord_bot"]
