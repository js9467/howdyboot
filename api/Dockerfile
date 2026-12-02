FROM python:3.13-alpine
RUN apk add --no-cache openssl
WORKDIR /app
COPY past_photos.py /app/past_photos.py
USER nobody
EXPOSE 8081
CMD ["python", "-u", "/app/past_photos.py"]
