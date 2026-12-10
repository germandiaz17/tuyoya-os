# Image of the `egress` service: alpine + openssh-client, so the Dropi proxy starts without internet.
FROM alpine:3.20
RUN apk add --no-cache openssh-client
