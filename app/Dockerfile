FROM python:3.11-slim

WORKDIR /srv

# psycopg 3 (binary build keeps the image free of local build toolchains);
# docker SDK is used to start/stop the independent library containers.
RUN pip install --no-cache-dir "psycopg[binary]==3.2.3" docker==7.1.0

COPY app /srv/app

EXPOSE 8000
ENV STORAGE_DRIVER=postgres \
    APP_PORT=8000 \
    OLD_DB_DSN=postgresql://seal:seal@db-old:5432/sealtest \
    NEW_DB_DSN=postgresql://seal:seal@db-new:5432/sealtest \
    DB_OLD_CONTAINER=sealtest-db-old \
    DB_NEW_CONTAINER=sealtest-db-new \
    INSTRUMENT_URLS='["http://instrument-a:8080","http://instrument-b:8080"]'

# Wait for the old database, then serve the switchover console.
CMD ["sh", "-c", "python -m app.server"]
