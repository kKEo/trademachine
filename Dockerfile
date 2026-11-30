# syntax=docker/dockerfile:1

# ---- build: wheel for the app and wheels for all its dependencies ----
FROM python:3.12-slim AS build
WORKDIR /src
RUN pip install --no-cache-dir build
COPY pyproject.toml README.md LICENSE ./
COPY tradesignals ./tradesignals
RUN python -m build --wheel --outdir /wheels \
 && pip wheel --no-cache-dir --wheel-dir /wheels "$(ls /wheels/*.whl)[alpaca,console,tui]"

# ---- runtime: installs only from the prebuilt wheels ----
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1
RUN useradd --system --create-home --uid 10001 app \
 && mkdir /data && chown app /data
COPY --from=build /wheels /wheels
RUN pip install --no-index --find-links=/wheels "$(ls /wheels/tradesignals-*.whl)[alpaca,console,tui]" \
 && rm -rf /wheels
USER app
WORKDIR /data
# Secrets come from the environment (--env-file .env); never bake them into the image.
ENV TRADESIGNALS_DB=/data/tradesignals.db
VOLUME /data
ENTRYPOINT ["tradesignals"]
CMD ["--data", "alpaca", "--symbols", "AAPL", "--strategy", "sma_cross"]
