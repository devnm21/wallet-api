# Sourced by scripts that run from the repository root.
wallet_offer_install() {
    printf '%s\n' "$1" >&2
    if [ "${WALLET_INSTALL_PREREQS:-0}" = 1 ]; then
        return 0
    fi
    if [ -t 0 ]; then
        printf 'Run this install step? [y/N] ' >&2
        read -r wallet_answer || return 1
        case "$wallet_answer" in y|Y|yes|YES) return 0 ;; esac
    else
        printf '%s\n' 'Run this script in a terminal or set WALLET_INSTALL_PREREQS=1 to opt in.' >&2
    fi
    return 1
}

wallet_require_curl() {
    if command -v curl >/dev/null 2>&1; then
        return 0
    fi
    if command -v brew >/dev/null 2>&1; then
        wallet_offer_install 'curl is missing. Run: brew install curl' || return 1
        brew install curl
        PATH="$(brew --prefix curl)/bin:$PATH"
        export PATH
        return
    fi
    if command -v apt-get >/dev/null 2>&1; then
        set -- apt-get install -y curl
    elif command -v dnf >/dev/null 2>&1; then
        set -- dnf install -y curl
    else
        printf '%s\n' 'Install curl with your system package manager, then rerun this script.' >&2
        return 1
    fi
    if [ "$(id -u)" -ne 0 ]; then
        if ! command -v sudo >/dev/null 2>&1; then
            printf 'Run as an administrator: %s\n' "$*" >&2
            return 1
        fi
        set -- sudo "$@"
    fi
    wallet_offer_install "curl is missing. Run: $*" || return 1
    "$@"
}

wallet_require_node() {
    if command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1 &&
        command -v npx >/dev/null 2>&1 && node -e '
            const [major, minor] = process.versions.node.split(".").map(Number);
            process.exit(major > 22 || (major === 22 && minor >= 12) ? 0 : 1);
        '; then
        return 0
    fi

    wallet_node_version=22.23.5
    case "$(uname -s):$(uname -m)" in
        Darwin:arm64)
            wallet_node_platform=darwin-arm64
            wallet_node_sha=e7131995759b61a0170b646010d2ad35a5d37b4cb0d471f3e8317eac6f742f3d ;;
        Darwin:x86_64)
            wallet_node_platform=darwin-x64
            wallet_node_sha=c53383238206b9ae4db23c5d8a63645e2e753bec8ab51a49cc81939aa64e9422 ;;
        Linux:aarch64|Linux:arm64)
            wallet_node_platform=linux-arm64
            wallet_node_sha=8bd3dc69eee8f3f226315a80d7d1d4faccf217a4c8fae500168ac2e38f3bdba3 ;;
        Linux:x86_64)
            wallet_node_platform=linux-x64
            wallet_node_sha=c54118104acc524633b5abe106bbf44a53126ec8b4e5fa105cb92b5d7de8a1a1 ;;
        *)
            printf '%s\n' 'Install Node.js 22.12 or later with npm from https://nodejs.org, then rerun this script.' >&2
            return 1 ;;
    esac
    wallet_node_package="node-v$wallet_node_version-$wallet_node_platform"
    wallet_node_dir="$PWD/.wallet-tools/$wallet_node_package"
    if [ ! -x "$wallet_node_dir/bin/node" ] || [ ! -x "$wallet_node_dir/bin/npm" ]; then
        wallet_node_url="https://nodejs.org/dist/v$wallet_node_version/$wallet_node_package.tar.gz"
        wallet_offer_install "Node.js 22.12+ with npm is required. Download with curl from $wallet_node_url, verify SHA-256, and unpack into .wallet-tools/." || return 1
        wallet_require_curl
        mkdir -p .wallet-tools
        (
            wallet_node_tmp=$(mktemp -d "$PWD/.wallet-tools/node-download.XXXXXX")
            trap 'rm -r -- "$wallet_node_tmp"' 0
            curl --fail --silent --show-error --location --proto '=https' \
                "$wallet_node_url" -o "$wallet_node_tmp/node.tar.gz"
            cd "$wallet_node_tmp"
            if command -v sha256sum >/dev/null 2>&1; then
                printf '%s  node.tar.gz\n' "$wallet_node_sha" | sha256sum -c -
            else
                printf '%s  node.tar.gz\n' "$wallet_node_sha" | shasum -a 256 -c -
            fi
            tar -xzf node.tar.gz
            if [ ! -x "$wallet_node_dir/bin/node" ]; then
                mv "$wallet_node_package" "$wallet_node_dir"
            fi
        )
    fi
    export PATH="$wallet_node_dir/bin:$PATH"
}

wallet_require_node
if command -v uv >/dev/null 2>&1 && uv --version | awk '
    $1 == "uv" {
        split($2, version, ".")
        compatible = (version[1] > 0 || version[2] > 13 ||
                      (version[2] == 13 && version[3] >= 4))
    }
    END { exit !compatible }
'; then
    return 0
fi

wallet_uv_version=0.13.12
wallet_uv_dir="$PWD/.wallet-tools/uv/$wallet_uv_version"
if [ ! -x "$wallet_uv_dir/uv" ]; then
    wallet_require_curl
    printf 'Installing uv %s from https://astral.sh/uv/%s/install.sh into .wallet-tools/.\n' \
        "$wallet_uv_version" "$wallet_uv_version"
    (
        wallet_uv_installer=$(mktemp)
        trap 'unlink "$wallet_uv_installer"' 0
        curl --fail --silent --show-error --location --proto '=https' \
            "https://astral.sh/uv/$wallet_uv_version/install.sh" -o "$wallet_uv_installer"
        UV_UNMANAGED_INSTALL="$wallet_uv_dir" sh "$wallet_uv_installer"
    )
fi

export PATH="$wallet_uv_dir:$PATH"
