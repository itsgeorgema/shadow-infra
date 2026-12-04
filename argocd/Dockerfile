FROM golang:1.24 AS builder
ARG KOMPOSE_VERSION=v1.39.0
RUN go install github.com/kubernetes/kompose@${KOMPOSE_VERSION}
FROM python:3.12-slim
RUN pip install --no-cache-dir PyYAML==6.0.2
COPY --from=builder /go/bin/kompose /usr/local/bin/kompose
COPY render.py /opt/compose/render.py
COPY plugin.yaml /home/argocd/cmp-server/config/plugin.yaml
USER 999
