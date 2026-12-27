#!/usr/bin/env bash
set -euo pipefail

# Resolve path to this script, so optional configuration is loaded from tools/
# even if cwd differs.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$SCRIPT_DIR/.env"

if [ -f "$ENV_FILE" ]; then
  # Load optional overrides (need not be exported in .env).
  set -a
  source "$ENV_FILE"
  set +a
fi

# The optional target (canary, early or device IDs) makes it a staged
# rollout; see deploy_ota.sh, which also promotes it without re-uploading.
immutable=false
if [[ "${1:-}" == --immutable ]]; then
  immutable=true
  shift
fi

if [ "$#" -lt 3 ] || [ "$#" -gt 4 ]; then
  echo "Usage: $0 [--immutable] <firmware.bin> <model> <semantic-version> [canary|early|<device-id>[,<device-id>...]]" >&2
  exit 2
fi

server_alias="${OTA_SERVER_ALIAS:-csm-server}"
ssh_options=(-o ConnectTimeout=8)
if [[ "${OTA_SSH_DIRECT:-}" == 1 ]]; then
  ssh_options+=(-o BatchMode=yes -o ControlPath=none)
fi
ota_bin_path="$(realpath "$1")"
model_num="$2"
version="$3"
parent_path="IotCloud2/ota/data/$model_num"
bin_path="$parent_path/$version"

if [[ ! "$model_num" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$ ]]; then
  echo "Error: model must contain only letters, numbers, '.', '_' or '-'" >&2
  exit 2
fi

semver_regex='^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-([0-9A-Za-z-]+)(\.[0-9A-Za-z-]+)*)?(\+[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$'
if [[ ! "$version" =~ $semver_regex ]]; then
  echo "Error: version must be semantic (for example, v1.0.10)" >&2
  exit 2
fi

if [ ! -f "$ota_bin_path" ]; then
  echo "Error: firmware binary not found: $ota_bin_path" >&2
  exit 2
fi

if "$immutable"; then
  checksum="$(shasum -a 256 < "$ota_bin_path")"
  checksum="${checksum%% *}"
  if [[ ! "$checksum" =~ ^[a-f0-9]{64}$ ]]; then
    echo "Error: could not hash $ota_bin_path" >&2
    exit 1
  fi
  echo "Staging '$bin_path' without replacing an existing release..."
  ssh "${ssh_options[@]}" "$server_alias" "
    set -eu
    mkdir -p '$parent_path'
    staged=\$(mktemp '$parent_path/.upload.XXXXXXXX')
    trap 'rm -f -- \"\$staged\"' EXIT
    cat > \"\$staged\"
    received=\$(sha256sum < \"\$staged\")
    if [ \"\${received%% *}\" != '$checksum' ]; then
      echo 'Upload checksum mismatch for $bin_path' >&2
      exit 1
    fi
    chmod 755 \"\$staged\"
    if [ -e '$bin_path' ] || [ -L '$bin_path' ] || ! ln -T -- \"\$staged\" '$bin_path'; then
      if [ -L '$bin_path' ] || [ ! -f '$bin_path' ] || ! cmp -s -- \"\$staged\" '$bin_path'; then
        echo 'Refusing to replace a different image at $bin_path' >&2
        exit 1
      fi
    fi
  " < "$ota_bin_path"
else
  echo "Creating directory '$parent_path' on the server..."
  ssh "${ssh_options[@]}" "$server_alias" "mkdir -p '$parent_path'"

  echo "Copying '$ota_bin_path' to the server..."
  scp "${ssh_options[@]}" "$ota_bin_path" "$server_alias:$bin_path"

  echo "Changing permissions of the binary file..."
  ssh "${ssh_options[@]}" "$server_alias" "chmod 755 '$bin_path'"
fi

# Arguments after the binary are passed on as given: model, version, target.
bash "$SCRIPT_DIR/deploy_ota.sh" "${@:2}" || {
  echo "The firmware is uploaded; rerun tools/deploy_ota.sh ${*:2} to deploy it." >&2
  exit 1
}
