FROM golang:1.27.5-bookworm AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY *.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /picker .

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /picker /picker
USER 65532
EXPOSE 9002 8081
ENTRYPOINT ["/picker"]
