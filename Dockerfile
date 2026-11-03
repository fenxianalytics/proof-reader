FROM python:3.12-slim

# fallback faces for text a PDF names but doesn't embed, in scripts the bundled proofer/fonts don't cover (Chinese,
# Japanese, Korean, Arabic, Cyrillic, ...): the PDF renderer takes them from the system fonts. Both packages are
# free to redistribute (Droid Sans Fallback: Apache-2.0; DejaVu: Bitstream Vera licence).
RUN apt-get update && apt-get install -y --no-install-recommends fonts-droid-fallback fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# Hugging Face Spaces runs the container as user 1000 and expects the app on port 7860
RUN useradd -m -u 1000 user
WORKDIR /home/user/app

COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=user . .
RUN mkdir -p results/jobs results/batches && chown -R user:user /home/user/app
USER user

# shared-copy defaults (see README, "Sharing a copy with other people"); set APP_PASSWORD as a secret on the host
ENV HOST=0.0.0.0 PORT=7860 PYTHONUNBUFFERED=1 PROOFER_WORKERS=1 MAX_UPLOAD_MB=30 JOB_TTL_HOURS=24 ISOLATE_SESSIONS=1
EXPOSE 7860
CMD ["python", "app.py"]
