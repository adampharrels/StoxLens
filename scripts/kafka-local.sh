#!/usr/bin/env bash
# Run a single-node Kafka on this machine without Docker, for local development.
#
#   scripts/kafka-local.sh           download (first run only), set up and start Kafka on localhost:9092
#   scripts/kafka-local.sh install   download and set up only
#
# Kafka is installed outside the repo, in $KAFKA_DIR (default ~/kafka), and keeps its messages in
# $KAFKA_DIR/data. Delete that folder to start with no topics. Needs Java 17 or newer. Ctrl-C stops it.
set -euo pipefail

KAFKA_VERSION="${KAFKA_VERSION:-4.4.0}"
SCALA_VERSION="2.13"
KAFKA_DIR="${KAFKA_DIR:-$HOME/kafka}"
NAME="kafka_${SCALA_VERSION}-${KAFKA_VERSION}"
INSTALL_DIR="$KAFKA_DIR/$NAME"
DATA_DIR="$KAFKA_DIR/data"
CONFIG="$INSTALL_DIR/config/stoxlens.properties"
# Apache keeps only current releases on downloads.apache.org; older ones move to the archive.
MIRRORS=("https://downloads.apache.org/kafka" "https://archive.apache.org/dist/kafka")
TMP_DIR=""

die() {
  echo "kafka-local: $*" >&2
  exit 1
}

cleanup() {
  if [[ -n "$TMP_DIR" ]]; then
    rm -rf "$TMP_DIR"
  fi
}
trap cleanup EXIT

require_java() {
  command -v java >/dev/null 2>&1 || die "Java 17 or newer is required (java not found)."
  local major
  major="$(java -version 2>&1 | awk -F'"' '/version/ {split($2, v, "."); print v[1]; exit}')"
  [[ "$major" =~ ^[0-9]+$ && "$major" -ge 17 ]] || die "Java 17 or newer is required (found ${major:-unknown})."
}

sha512_of() {
  if command -v sha512sum >/dev/null 2>&1; then
    sha512sum "$1" | cut -d' ' -f1
  else
    shasum -a 512 "$1" | cut -d' ' -f1
  fi
}

download() {
  TMP_DIR="$(mktemp -d)"
  local archive="$TMP_DIR/$NAME.tgz" mirror url
  for mirror in "${MIRRORS[@]}"; do
    url="$mirror/$KAFKA_VERSION/$NAME.tgz"
    echo "Downloading $url"
    if curl -fL --progress-bar -o "$archive" "$url" && curl -fsSL -o "$archive.sha512" "$url.sha512"; then
      break
    fi
    rm -f "$archive" "$archive.sha512"
  done
  [[ -s "$archive" ]] || die "Could not download Kafka $KAFKA_VERSION."

  # The checksum file reads "kafka_....tgz: F5CEBA8A 265AB6BB ..." over several lines.
  local expected actual
  expected="$(cut -d: -f2- "$archive.sha512" | tr -d ' \t\r\n' | tr 'A-F' 'a-f')"
  actual="$(sha512_of "$archive")"
  [[ -n "$expected" && "$expected" == "$actual" ]] || die "Checksum mismatch for $NAME.tgz; nothing installed."

  mkdir -p "$INSTALL_DIR"
  tar -xzf "$archive" -C "$INSTALL_DIR" --strip-components=1
  rm -rf "$TMP_DIR"
  TMP_DIR=""
}

configure() {
  # Kafka's sample config already runs one node as both broker and controller (KRaft, no ZooKeeper) on
  # localhost:9092. Keep messages in $DATA_DIR rather than /tmp, and let only the app create topics, so a
  # typo can't create a topic with the wrong partitions (the Docker Compose service does the same).
  sed "s#^log.dirs=.*#log.dirs=$DATA_DIR#" "$INSTALL_DIR/config/server.properties" >"$CONFIG"
  printf '\n# StoxLens\nauto.create.topics.enable=false\n' >>"$CONFIG"
}

format_storage() {
  if [[ -f "$DATA_DIR/meta.properties" ]]; then
    return 0
  fi
  local cluster_id
  cluster_id="$("$INSTALL_DIR/bin/kafka-storage.sh" random-uuid)"
  "$INSTALL_DIR/bin/kafka-storage.sh" format --standalone -t "$cluster_id" -c "$CONFIG"
}

install_kafka() {
  require_java
  if [[ ! -x "$INSTALL_DIR/bin/kafka-server-start.sh" ]]; then
    download
  fi
  configure
  format_storage
  echo "Kafka $KAFKA_VERSION is ready in $INSTALL_DIR (messages in $DATA_DIR)."
}

start_kafka() {
  install_kafka
  if command -v lsof >/dev/null 2>&1 && lsof -nP -iTCP:9092 -sTCP:LISTEN >/dev/null 2>&1; then
    die "Port 9092 is already in use. Is Kafka already running?"
  fi
  echo "Starting Kafka on localhost:9092. Press Ctrl-C to stop."
  exec "$INSTALL_DIR/bin/kafka-server-start.sh" "$CONFIG"
}

case "${1:-start}" in
  start) start_kafka ;;
  install) install_kafka ;;
  *)
    echo "Usage: $0 [start|install]" >&2
    exit 2
    ;;
esac
