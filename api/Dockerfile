FROM python:3.13-alpine
RUN apk add --no-cache openssl libjpeg-turbo zlib libwebp tiff ffmpeg \
    && pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir "pillow>=11,<15"
WORKDIR /app
COPY past_photos.py /app/past_photos.py
# Cache dir is a mounted volume; ensure the path exists and is writable by nobody.
RUN mkdir -p /var/cache/howdyboot-photos && chown nobody:nobody /var/cache/howdyboot-photos
USER nobody
EXPOSE 8081
CMD ["python", "-u", "/app/past_photos.py"]
