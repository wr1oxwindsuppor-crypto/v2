FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py automation.py store.py ./
ENV PYTHONUNBUFFERED=1 DB_PATH=/data/gram.sqlite3
CMD ["python", "bot.py"]
