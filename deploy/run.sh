#!/bin/bash
# main의 최신 코드로 공지 동기화를 한 번 실행한다. sogang-notices.service가 부른다.
set -Eeuo pipefail

readonly BASE_DIR="${STATE_DIRECTORY:?systemd 서비스로 실행해야 합니다}"
readonly REPO_DIR="${BASE_DIR}/repo.git"
readonly RELEASES_DIR="${BASE_DIR}/releases"
readonly CURRENT_LINK="${BASE_DIR}/current"
UV="$(dirname "$(readlink -f "$0")")/uv"
readonly UV

export UV_CACHE_DIR="${BASE_DIR}/cache"
export UV_PYTHON_INSTALL_DIR="${BASE_DIR}/python"
export UV_PYTHON_PREFERENCE=only-managed
export UV_NO_PROGRESS=1

# 새 코드는 따로 준비해 실행되는지 확인한 뒤에만 바꾼다.
update_code() {
  local revision release staging python_version
  install -d -m 700 "${RELEASES_DIR}" "${BASE_DIR}/state"
  if [[ ! -d "${REPO_DIR}" ]]; then
    git init --quiet --bare "${REPO_DIR}"
  fi
  git --git-dir="${REPO_DIR}" fetch --quiet --depth 1 "${REPOSITORY_URL:?}" main
  revision="$(git --git-dir="${REPO_DIR}" rev-parse --verify 'FETCH_HEAD^{commit}')"
  release="${RELEASES_DIR}/${revision}"
  if [[ "$(readlink "${CURRENT_LINK}" || true)" == "${release}" ]]; then
    return
  fi

  find "${RELEASES_DIR}" -mindepth 1 -maxdepth 1 -name '.new.*' -exec rm -rf {} +
  if [[ ! -d "${release}" ]]; then
    staging="$(mktemp -d "${RELEASES_DIR}/.new.XXXXXX")"
    git --git-dir="${REPO_DIR}" archive --format=tar "${revision}" | tar -x -C "${staging}"
    python_version="$(<"${staging}/.python-version")"
    "${UV}" python install --quiet "${python_version}"
    "${UV}" venv --quiet --relocatable --python "${python_version}" "${staging}/.venv"
    "${UV}" pip sync --quiet --require-hashes --only-binary :all: \
      --python "${staging}/.venv/bin/python" "${staging}/requirements.lock"
    "${staging}/.venv/bin/python" "${staging}/main.py" --help >/dev/null
    mv -T "${staging}" "${release}"
  fi
  ln -sfn "${release}" "${CURRENT_LINK}.new"
  mv -T "${CURRENT_LINK}.new" "${CURRENT_LINK}"
  find "${RELEASES_DIR}" -mindepth 1 -maxdepth 1 ! -path "${release}" -exec rm -rf {} +
  echo "코드를 ${revision:0:7}로 바꿨습니다."
}

if [[ "${1:-}" == "update" ]]; then
  update_code
  exit
fi

if ! timeout 900 "$0" update; then
  if [[ ! -e "${CURRENT_LINK}" ]]; then
    echo "<3>코드를 준비하지 못했고 앞서 준비한 코드도 없습니다."
    exit 1
  fi
  echo "<4>최신 코드를 준비하지 못해 앞서 준비한 코드로 실행합니다."
fi

for ca_bundle in /etc/pki/tls/certs/ca-bundle.crt /etc/ssl/certs/ca-certificates.crt; do
  if [[ -r "${ca_bundle}" ]]; then
    export SSL_CERT_FILE="${ca_bundle}"
    break
  fi
done

exec "${CURRENT_LINK}/.venv/bin/python" "${CURRENT_LINK}/main.py"
