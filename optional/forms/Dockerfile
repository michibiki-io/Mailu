FROM --platform=$BUILDPLATFORM golang:1.27.5-trixie AS build
WORKDIR /src

COPY go.mod go.sum ./
RUN go mod download
COPY *.go default_mail_template.html ./
ARG TARGETARCH
ARG VERSION=local
RUN --mount=type=cache,target=/root/.cache/go-build CGO_ENABLED=0 GOARCH=$TARGETARCH go build -trimpath -ldflags="-s -w -X main.version=$VERSION" -o /forms .

FROM scratch
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
COPY --chown=65532:65532 LICENSE.mx-api-go NOTICE /run/forms/
COPY --from=build /forms /forms
USER 65532:65532
ENTRYPOINT ["/forms"]
