FROM python:3.13-slim
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app
WORKDIR /srv
COPY app/adjudicator.py app/store.py app/hec.py ./
COPY app/data ./data
USER 10001
EXPOSE 8080
HEALTHCHECK NONE
ENTRYPOINT ["python", "/srv/adjudicator.py"]
