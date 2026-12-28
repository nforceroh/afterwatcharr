FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/app \
    SQLITE_PATH=/data/db.sqlite3

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential pkg-config default-libmysqlclient-dev \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml ./
COPY app ./app

RUN pip install --no-cache-dir '.[mariadb,postgres]' \
    && python app/manage.py collectstatic --noinput \
    && groupadd --system --gid 10001 afterwatcharr \
    && useradd --system --uid 10001 --gid afterwatcharr --home-dir /app afterwatcharr \
    && mkdir /data \
    && chown -R afterwatcharr:afterwatcharr /app /data

VOLUME /data

USER afterwatcharr

EXPOSE 8000

CMD ["sh", "-c", "python app/manage.py migrate --noinput && python app/manage.py bootstrap_admin && gunicorn --config python:afterwatcharr.gunicorn afterwatcharr.wsgi:application --bind 0.0.0.0:8000 --workers 2 --timeout 30"]
