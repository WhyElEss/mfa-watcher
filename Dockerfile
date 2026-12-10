FROM python:3.12-slim

RUN pip install --no-cache-dir curl_cffi==0.17.0 "python-telegram-bot[job-queue]==22.8" \
 && date -u +%s > /BUILT_AT
# /BUILT_AT is the age of the base image and the packages: this layer is rebuilt only when the
# base or the pins change (docker compose build --pull), never by a bot.py edit. The weekly
# report shows it and nags past 60 days, because nothing else rebuilds this image.

# Not root. data/ on the host must belong to this uid (chown -R 10001:10001 data).
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app
COPY bot.py ./

USER 10001
CMD ["python", "-u", "bot.py"]
