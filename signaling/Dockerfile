# Signaling server + static browser client.
# Build context must be the REPO ROOT (the image also contains ./browser):
#   docker build -f signaling/Dockerfile -t teleop-signaling .

# ---- build ----
FROM golang:1.25-alpine AS build
WORKDIR /src/signaling
COPY signaling/go.mod signaling/go.sum ./
RUN go mod download
COPY signaling/ ./
# Static binary so it runs on a minimal base image.
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/signaling .

# ---- run ----
FROM alpine:3.20
RUN adduser -D -u 10001 app
WORKDIR /app
COPY --from=build /out/signaling /app/signaling
COPY browser/ /app/browser/
USER app

# 8080 matches the sender's default --signaling ws://host:8080
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
  CMD wget -qO- http://127.0.0.1:8080/health >/dev/null || exit 1

ENTRYPOINT ["/app/signaling"]
CMD ["--port", "8080", "--browser", "/app/browser"]
