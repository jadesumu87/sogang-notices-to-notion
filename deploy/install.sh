#!/bin/bash
# 이 저장소를 받은 리눅스 서버에서 root로 실행한다. 다시 실행해도 설정한 값은 그대로 둔다.
set -Eeuo pipefail

readonly UV_VERSION=0.14.0
readonly UV_SHA256=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9
readonly UV_ARCHIVE=uv-x86_64-unknown-linux-gnu.tar.gz
readonly SERVICE_USER=sogang-notices
readonly PROGRAM_DIR=/usr/local/libexec/sogang-notices
readonly CONFIG_DIR=/etc/sogang-notices
readonly NOTION_ENV="${CONFIG_DIR}/notion.env"

if [[ "${EUID}" -ne 0 ]]; then
  echo "root로 실행해야 합니다." >&2
  exit 1
fi
if [[ "$(uname -sm)" != "Linux x86_64" ]]; then
  echo "x86_64 리눅스 서버에서만 설치할 수 있습니다." >&2
  exit 1
fi
for name in curl git sha256sum systemctl tar; do
  if ! command -v "${name}" >/dev/null; then
    echo "${name} 명령이 필요합니다." >&2
    exit 1
  fi
done

source_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
work_dir="$(mktemp -d)"
trap 'rm -rf "${work_dir}"' EXIT

curl -fsSL --retry 5 --retry-connrefused -o "${work_dir}/${UV_ARCHIVE}" \
  "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/${UV_ARCHIVE}"
echo "${UV_SHA256}  ${work_dir}/${UV_ARCHIVE}" | sha256sum --check --quiet -
tar -xzf "${work_dir}/${UV_ARCHIVE}" -C "${work_dir}" --strip-components=1

if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
  useradd --system --home-dir /var/lib/sogang-notices --no-create-home \
    --shell /sbin/nologin "${SERVICE_USER}"
fi
install -d -m 755 "${PROGRAM_DIR}" "${CONFIG_DIR}"
install -m 755 "${work_dir}/uv" "${PROGRAM_DIR}/uv"
install -m 755 "${source_dir}/run.sh" "${PROGRAM_DIR}/run.sh"
install -m 644 "${source_dir}/sogang-notices.service" "${source_dir}/sogang-notices.timer" \
  /etc/systemd/system/

# 이 서버에서만 Notion에 쓸 수 있게 서버 ID를 적는다.
install -m 644 /etc/machine-id "${CONFIG_DIR}/writer-host"
if [[ ! -e "${NOTION_ENV}" ]]; then
  install -m 600 /dev/null "${NOTION_ENV}"
  printf 'NOTION_TOKEN=\nNOTION_DB_ID=\nNOTION_DATA_SOURCE_ID=\nSUCCESS_PING_URL=\n' \
    >"${NOTION_ENV}"
fi

systemctl daemon-reload
echo "설치했습니다. ${NOTION_ENV}에 값을 넣은 뒤 sogang-notices.timer를 켜 주세요."
