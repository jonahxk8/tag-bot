FROM alpine:3.20

RUN apk add --no-cache bash curl

WORKDIR /app
COPY tag_rotator.sh guilds.txt ./
RUN chmod +x tag_rotator.sh

CMD ["bash", "tag_rotator.sh"]