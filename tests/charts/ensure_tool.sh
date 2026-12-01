#!/usr/bin/env bash
# ensure_tool.sh - print the path of a pinned binary tool (helm, kubeconform,
# kube-linter, lychee, jq, sops, age, age-keygen).
# Owner: test-engineer. Called by tests/charts/chart_check.sh and mk/lint.mk;
# the versions and SHA-256 digests are pinned in mk/helm.mk (chart tools) and
# mk/lint.mk (lychee, jq; and the sops/age digests, whose versions come from
# infra/minikube/versions.mk) (ADR-0003, ADR-0005).
#
# Usage: ensure_tool.sh <helm|kubeconform|kube-linter|lychee|jq|sops|age|age-keygen>
#
# Resolution order:
#   1. $TOOLS_DIR/<tool>, if it reports exactly the pinned version;
#   2. <tool> on PATH, if it reports exactly the pinned version;
#   3. otherwise download the pinned release into $TOOLS_DIR (repo-local,
#      gitignored), verify it against the pinned SHA-256 and re-check the version.
#      Set TOOLS_DOWNLOAD=0 to disable this step and fail instead.
#
# Any failure exits non-zero with an "ERROR:" line naming the tool, the version
# found and the version required, and leaves no new binary in $TOOLS_DIR.
# Progress goes to stderr; stdout is the path.
#
# Each binary is copied to a temporary file in $TOOLS_DIR and renamed into
# place with mv, so concurrent first-time fetches of one tool cannot race (#82).
#
# age and age-keygen ship in one release tarball, so fetching either installs
# both (after the one checksum check) and the other resolves without a download.
set -euo pipefail

tool="${1:?usage: ensure_tool.sh <helm|kubeconform|kube-linter|lychee|jq|sops|age|age-keygen>}"
: "${TOOLS_DIR:?TOOLS_DIR is not set (run through make)}"
: "${TOOLS_OS:?TOOLS_OS is not set (run through make)}"
: "${TOOLS_ARCH:?TOOLS_ARCH is not set (run through make)}"

die() { echo "ERROR: $*" >&2; exit 1; }

# Per-tool settings; reset so nothing is inherited from the environment.
companions=""

case "$tool" in
  helm)
    want="${HELM_VERSION:?HELM_VERSION is not set}"
    url="https://get.helm.sh/helm-${want}-${TOOLS_OS}-${TOOLS_ARCH}.tar.gz"
    member="${TOOLS_OS}-${TOOLS_ARCH}/helm"
    sha_var="HELM_SHA256_${TOOLS_OS}_${TOOLS_ARCH}"
    ;;
  kubeconform)
    want="${KUBECONFORM_VERSION:?KUBECONFORM_VERSION is not set}"
    url="https://github.com/yannh/kubeconform/releases/download/${want}/kubeconform-${TOOLS_OS}-${TOOLS_ARCH}.tar.gz"
    member="kubeconform"
    sha_var="KUBECONFORM_SHA256_${TOOLS_OS}_${TOOLS_ARCH}"
    ;;
  kube-linter)
    want="${KUBE_LINTER_VERSION:?KUBE_LINTER_VERSION is not set}"
    # Release assets are named kube-linter-<os> (amd64) and kube-linter-<os>_arm64.
    suffix="$TOOLS_OS"
    [ "$TOOLS_ARCH" = amd64 ] || suffix="${TOOLS_OS}_${TOOLS_ARCH}"
    url="https://github.com/stackrox/kube-linter/releases/download/${want}/kube-linter-${suffix}.tar.gz"
    member="kube-linter"
    sha_var="KUBE_LINTER_SHA256_${TOOLS_OS}_${TOOLS_ARCH}"
    ;;
  lychee)
    want="${LYCHEE_VERSION:?LYCHEE_VERSION is not set}"
    # Release assets are named by Rust target triple.
    case "${TOOLS_OS}_${TOOLS_ARCH}" in
      linux_amd64)  target=x86_64-unknown-linux-gnu ;;
      linux_arm64)  target=aarch64-unknown-linux-gnu ;;
      darwin_amd64) target=x86_64-apple-darwin ;;
      darwin_arm64) target=aarch64-apple-darwin ;;
      *) target=unsupported ;;
    esac
    url="https://github.com/lycheeverse/lychee/releases/download/lychee-v${want}/lychee-${target}.tar.gz"
    member="lychee-${target}/lychee"
    sha_var="LYCHEE_SHA256_${TOOLS_OS}_${TOOLS_ARCH}"
    ;;
  jq)
    want="${JQ_VERSION:?JQ_VERSION is not set}"
    # A bare binary, not an archive; macOS assets say "macos".
    os="$TOOLS_OS"; [ "$os" != darwin ] || os=macos
    url="https://github.com/jqlang/jq/releases/download/jq-${want}/jq-${os}-${TOOLS_ARCH}"
    member=""
    sha_var="JQ_SHA256_${TOOLS_OS}_${TOOLS_ARCH}"
    ;;
  sops)
    # SOPS_VERSION is the bare version (3.13.3); the tag and assets add "v".
    # A bare binary, not an archive: sops-v<version>.<os>.<arch>.
    want="${SOPS_VERSION:?SOPS_VERSION is not set}"
    url="https://github.com/getsops/sops/releases/download/v${want}/sops-v${want}.${TOOLS_OS}.${TOOLS_ARCH}"
    member=""
    sha_var="SOPS_SHA256_${TOOLS_OS}_${TOOLS_ARCH}"
    ;;
  age|age-keygen)
    # AGE_VERSION carries the "v" (v1.3.2). One tarball holds age/age and
    # age/age-keygen; both are installed from it.
    want="${AGE_VERSION:?AGE_VERSION is not set}"
    url="https://github.com/FiloSottile/age/releases/download/${want}/age-${want}-${TOOLS_OS}-${TOOLS_ARCH}.tar.gz"
    member="age/$tool"
    companions="age/age age/age-keygen"
    sha_var="AGE_SHA256_${TOOLS_OS}_${TOOLS_ARCH}"
    ;;
  *) die "unknown tool '$tool' (expected helm, kubeconform, kube-linter, lychee, jq, sops, age or age-keygen)" ;;
esac
# Archive members to install (default: only the requested one).
companions="${companions:-$member}"

# Prints the version a binary reports, or nothing if it can't run.
version_of() {
  case "$tool" in
    helm) "$1" version --template '{{.Version}}' 2>/dev/null || true ;;
    kubeconform) "$1" -v 2>/dev/null | head -n1 || true ;;
    # kube-linter prints the version without the leading "v" of its tag.
    kube-linter) v="$("$1" version 2>/dev/null | head -n1 || true)"; [ -z "$v" ] || echo "v$v" ;;
    # "lychee 0.24.2" and "jq-1.8.2"; the pins carry the bare version.
    lychee) "$1" --version 2>/dev/null | head -n1 | sed -n 's/^lychee //p' || true ;;
    jq) "$1" --version 2>/dev/null | head -n1 | sed -n 's/^jq-//p' || true ;;
    # "sops 3.13.3". Without SOPS_DISABLE_VERSION_CHECK, sops --version also
    # queries GitHub for the latest release and appends "(latest)".
    sops) SOPS_DISABLE_VERSION_CHECK=1 "$1" --version 2>/dev/null | head -n1 | sed -n 's/^sops \([^ ]*\).*/\1/p' || true ;;
    # Both print the tag, e.g. "v1.3.2".
    age|age-keygen) "$1" --version 2>/dev/null | head -n1 || true ;;
  esac
}

local_bin="$TOOLS_DIR/$tool"
if [ -x "$local_bin" ] && [ "$(version_of "$local_bin")" = "$want" ]; then
  echo "$local_bin"; exit 0
fi

found="not installed"
if path_bin="$(command -v "$tool" 2>/dev/null)"; then
  have="$(version_of "$path_bin")"
  if [ "$have" = "$want" ]; then
    echo "$path_bin"; exit 0
  fi
  found="${have:-unknown version} at $path_bin"
fi

if [ "${TOOLS_DOWNLOAD:-1}" = "0" ]; then
  die "$tool $want is required, found: $found. Install $tool $want, or run without TOOLS_DOWNLOAD=0 to fetch the pinned release into $TOOLS_DIR."
fi

sha="${!sha_var:-}"
[ -n "$sha" ] || die "$tool $want is required, found: $found. No pinned SHA-256 for ${TOOLS_OS}/${TOOLS_ARCH} in mk/helm.mk or mk/lint.mk ($sha_var); install $tool $want manually."

echo "==> $tool $want required, found: $found. Fetching the pinned release into $TOOLS_DIR" >&2
command -v curl >/dev/null 2>&1 || die "curl not found; it is needed to fetch $tool $want."

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
curl -fsSL --retry 3 -o "$tmp/download" "$url" || die "download of $tool $want failed: $url"

if command -v sha256sum >/dev/null 2>&1; then
  got="$(sha256sum "$tmp/download" | cut -d' ' -f1)"
else
  got="$(shasum -a 256 "$tmp/download" | cut -d' ' -f1)"
fi
[ "$got" = "$sha" ] || die "$tool $want is required, found: $found. Checksum mismatch for $url: expected $sha, got $got. Nothing was installed."

# place <src> <dest>: copy src to a temporary file in $TOOLS_DIR, then rename
# it onto dest with mv (atomic within one file system). Parallel runs that
# fetch the same tool (make -j lint test, #82) never see a partly written
# binary: dest is either the old file or a complete new one. Fails, leaving
# nothing behind, if dest is a directory (mv would move the file into it).
staged=""
place() {
  [ ! -d "$2" ] || return 1
  staged="$(mktemp "$TOOLS_DIR/.${2##*/}.XXXXXX")" || return 1
  if cp "$1" "$staged" && chmod 0755 "$staged" && mv -f "$staged" "$2"; then
    staged=""
    return 0
  fi
  rm -f "$staged"
  staged=""
  return 1
}
trap 'rm -rf "$tmp"; [ -z "$staged" ] || rm -f "$staged"' EXIT

# Check the version of everything to be installed before installing any of
# it, so a bad release leaves nothing behind in $TOOLS_DIR.
mkdir -p "$TOOLS_DIR"
if [ -n "$member" ]; then
  # shellcheck disable=SC2086 # companions is a space-separated member list
  tar -xzf "$tmp/download" -C "$tmp" $companions || die "could not extract $companions from $url"
  for m in $companions; do
    have="$(version_of "$tmp/$m")"
    [ "$have" = "$want" ] || die "$tool $want is required, found: $found. ${m##*/} in $url reports '${have:-unknown version}', expected $want. Nothing was installed."
  done
  # Install all members or none: if one fails, remove those already installed.
  moved=()
  for m in $companions; do
    dest="$TOOLS_DIR/${m##*/}"
    if ! place "$tmp/$m" "$dest"; then
      for d in ${moved[@]+"${moved[@]}"}; do rm -f "$d"; done
      die "$tool $want is required, found: $found. Could not install ${m##*/} into $TOOLS_DIR. Nothing was installed."
    fi
    moved+=("$dest")
  done
else
  # Bare binary: the download itself is the tool.
  chmod 0755 "$tmp/download"
  have="$(version_of "$tmp/download")"
  [ "$have" = "$want" ] || die "$tool $want is required, found: $found. $url reports '${have:-unknown version}', expected $want. Nothing was installed."
  place "$tmp/download" "$local_bin" || die "$tool $want is required, found: $found. Could not install $tool into $TOOLS_DIR. Nothing was installed."
fi

echo "==> $tool $want installed at $local_bin (sha256 verified)" >&2
echo "$local_bin"
