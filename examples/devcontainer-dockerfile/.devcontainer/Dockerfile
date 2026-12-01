ARG BASE_RELEASE=3.22
FROM alpine:${BASE_RELEASE} AS dev
RUN addgroup -g 1000 dev && adduser -D -u 1000 -G dev dev \
    && install -d -o dev -g dev -m 0755 /workspace
COPY --chown=1000:1000 hello.txt /workspace/hello.txt
WORKDIR /workspace
USER dev
CMD ["/bin/sleep", "3600"]
