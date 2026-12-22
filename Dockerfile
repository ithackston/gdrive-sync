# rclone binary from the official image, run by a small stdlib-only Python status page.
FROM rclone/rclone:1 AS rclone

FROM python:3.13-alpine
RUN apk add --no-cache ca-certificates tzdata
COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone
COPY app.py /app/app.py
USER 1001:1001
EXPOSE 8080
CMD ["python", "-u", "/app/app.py"]
