#!/bin/sh
# Installs Hutch, or updates it:
#
#   curl -fsSL https://hutch.abu.rocks | sh
#
# The program goes into ~/.hutch, with a Python of its own, and the commands hutch and hutch-mcp into
# ~/.local/bin. No administrator rights are needed. A new version is tried beside the current one before it
# takes over, so a failed update changes nothing. `hutch setup` runs at the end and asks before it touches
# anything else: Chrome, your PATH, your agents.
#
#   HUTCH_REF=v0.47.20    this version, or a branch such as master (default: the latest release)
#   HUTCH_YES=1           answer yes to every question
#   HUTCH_NO_CHROME=1     don't offer to install Chrome
#   HUTCH_HOME            folder for the program (default ~/.hutch)
#   HUTCH_BIN             folder for the commands (default ~/.local/bin)
#   HUTCH_EXTRAS          optional parts: all (default), none, or a list such as mcp,patchright
#   HUTCH_SRC             install this file or address instead of a release
#   HUTCH_RELEASES        fetch releases from here instead of GitHub
#   HUTCH_UNINSTALL=1     remove Hutch; your profiles stay
set -eu

main() {
    repo="https://github.com/AbuCTF/Hutch"
    releases="${HUTCH_RELEASES:-$repo/releases}"
    [ -n "${HOME:-}" ] || die "HOME is not set, so there is no place to install to"
    home="${HUTCH_HOME:-$HOME/.hutch}"
    bin="${HUTCH_BIN:-$HOME/.local/bin}"
    extras="${HUTCH_EXTRAS-all}"
    ref="${HUTCH_REF:-}"
    dir="" lock="" worker="" tmp=""

    if [ -t 1 ] && [ -z "${NO_COLOR:-}" ] && [ "${TERM:-dumb}" != dumb ]; then
        e="$(printf '\033')"; bold="$e[1m" dim="$e[2m" red="$e[31m" green="$e[32m" plain="$e[0m"
    else
        bold="" dim="" red="" green="" plain=""
    fi
    case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in *[Uu][Tt][Ff]*) ok="✓" no="✗" ;; *) ok="ok" no="x" ;; esac

    # `curl | sh` leaves the terminal free, but not standard input
    tty=0
    if [ -t 1 ] && (: </dev/tty) 2>/dev/null; then tty=1; fi

    if [ "${HUTCH_UNINSTALL:-0}" = 1 ] || [ "${1:-}" = uninstall ]; then
        uninstall
        return
    fi

    check_computer
    before=""
    trap 'stopped' INT TERM HUP
    trap 'tidy' EXIT
    find_version
    [ -x "$home/venv/bin/hutch" ] && before="$("$home/venv/bin/hutch" --version 2>/dev/null | awk '{print $2}')"
    if [ "${HUTCH_UPDATE:-0}" != 1 ]; then plan; fi

    start
    get_uv
    install_version
    take_over
}

say() { printf '%s\n' "$*"; }
done_line() { printf '  %s%s%s %s%s\n' "$green" "$ok" "$plain" "$1" "${2:+  $dim$2$plain}"; }
die() {
    printf '%shutch:%s %s\n' "${red:-}" "${plain:-}" "$1" >&2
    if [ -n "${2:-}" ]; then printf '       %s\n' "$2" >&2; fi
    exit 1
}
have() { command -v "$1" >/dev/null 2>&1; }
short() { case "$1" in "$HOME"/*) printf '~%s' "${1#"$HOME"}" ;; *) printf '%s' "$1" ;; esac; }

fetch() {  # fetch URL FILE
    if have curl; then curl -fsSL --retry 2 --connect-timeout 20 -o "$2" "$1"
    else wget -q -T 20 -O "$2" "$1"; fi
}

sha256() {
    if have sha256sum; then sha256sum "$1" | cut -d' ' -f1
    elif have shasum; then shasum -a 256 "$1" | cut -d' ' -f1
    else openssl dgst -sha256 "$1" | sed 's/.* //'; fi
}

check_computer() {
    os="$(uname -s)" arch="$(uname -m)"
    case "$os" in
        Linux | Darwin) ;;
        MINGW* | MSYS* | CYGWIN*) die "this is Windows" "run this in PowerShell instead: irm https://hutch.abu.rocks/ps1 | iex" ;;
        *) die "Hutch runs on Linux, macOS and Windows, not on $os" ;;
    esac
    case "$arch" in
        x86_64 | amd64) arch=x86_64 ;;
        aarch64 | arm64) arch=aarch64 ;;
        *) die "Hutch needs a 64-bit Intel, AMD or ARM processor, and this one is $arch" ;;
    esac
    if [ "$os" = Linux ] && ls /lib/ld-musl-* >/dev/null 2>&1 && ! ls /lib*/ld-linux-* >/dev/null 2>&1; then
        die "Hutch doesn't run on Alpine Linux" "Chrome and Playwright need a system with glibc, such as Debian, Ubuntu or Fedora"
    fi
    have curl || have wget || die "curl or wget is needed to download Hutch"
    if [ "$(id -u)" = 0 ] && [ "$(ls -ldn "$HOME" | awk '{print $3}')" != 0 ]; then
        die "run this without sudo" "Hutch installs for one person and needs no administrator rights"
    fi
}

find_version() {
    tmp="$(mktemp -d)"
    part="$extras"
    case "$extras" in none | "") part="" ;; esac
    package="hutch${part:+[$part]}"
    if [ -n "${HUTCH_SRC:-}" ]; then
        version="" name="${ref:-local}" source="$HUTCH_SRC"
        if [ -e "$source" ]; then
            source="$(cd "$(dirname "$source")" && pwd)/$(basename "$source")"
            source="file://$(printf '%s' "${source%/.}" | sed 's/ /%20/g')"
        fi
        return
    fi
    case "$ref" in
        "" | latest) sums="$releases/latest/download/SHA256SUMS" ;;
        v[0-9]*) sums="$releases/download/$ref/SHA256SUMS" ;;
        [0-9]*.[0-9]*) ref="v$ref"; sums="$releases/download/$ref/SHA256SUMS" ;;
        *) sums="" ;;
    esac
    version="" wheel=""
    if [ -n "$sums" ] && fetch "$sums" "$tmp/sums" 2>"$tmp/why"; then
        wheel="$(awk '
            /\.whl/ {
                count++
                if (NF == 2 && length($1) == 64 && $1 ~ /^[0-9a-f]+$/ &&
                    $2 ~ /^hutch-[0-9]+[.][0-9]+[.][0-9]+-py3-none-any[.]whl$/) name = $2
            }
            END { if (count == 1) print name }
        ' "$tmp/sums")"
    fi
    if [ -n "$wheel" ]; then
        version="$(printf '%s' "$wheel" | cut -d- -f2)"
        case "$ref" in
            "" | latest | "v$version") ;;
            *) die "release metadata does not match $ref" "check the version and release source" ;;
        esac
        name="$version"
        source="$releases/download/v$version/$wheel"
    elif [ -z "$ref" ] || [ "$ref" = latest ]; then
        die "the latest version can't be fetched: $(tail -n 1 "$tmp/why" 2>/dev/null)" "check that this computer reaches github.com, then try again"
    elif [ -n "$sums" ]; then
        die "release metadata for $ref is missing or invalid" "check the version and connection, then try again"
    else
        name="$(printf '%s' "${ref#v}" | tr -c 'A-Za-z0-9._-' '-')"
        source="$repo/archive/$ref.tar.gz"
    fi
}

plan() {
    what="Hutch${version:+ $version}"
    [ -n "$version" ] || what="Hutch from ${HUTCH_SRC:-$ref}"
    say ""
    if [ -n "$before" ]; then
        say "${bold}$what${plain} will replace Hutch $before in $(short "$home")."
        say "Your profiles and sign-ins stay."
    else
        say "${bold}$what${plain} goes into $(short "$home"), about 700 MB."
        say "Its commands, hutch and hutch-mcp, go into $(short "$bin")."
        say "It needs no administrator rights. Setup asks before it changes anything else."
    fi
    say ""
    if [ "$tty" = 1 ] && [ "${HUTCH_YES:-0}" != 1 ]; then
        printf 'Go on? %s[Y/n]%s ' "$dim" "$plain" >/dev/tty
        read -r answer </dev/tty || answer=n
        case "$answer" in [Nn]*) say "Nothing changed."; exit 0 ;; esac
        say ""
    fi
}

start() {
    [ -d "$home" ] || (umask 077 && mkdir -p "$home") || die "can't write to $home"  # sign-ins will live here
    mkdir -p "$home/versions" "$home/logs" || die "can't write to $home"
    if ! mkdir "$home/.installing" 2>/dev/null; then
        other="$(cat "$home/.installing/pid" 2>/dev/null || true)"
        if [ -n "$other" ] && kill -0 "$other" 2>/dev/null; then
            die "another installation is running, as process $other" "wait for it to finish"
        fi
    fi
    lock="$home/.installing"
    echo $$ >"$lock/pid"
    log="$home/logs/install.log"
    : >"$log"
    cd "$home"  # uv would read a pyproject.toml in the folder the person happens to be in
}

tidy() {
    [ -z "$tmp" ] || rm -rf "$tmp"
    [ -z "$lock" ] || rm -rf "$lock"
    [ -z "$dir" ] || rm -rf "$dir"
}

stopped() {
    trap - INT TERM HUP
    [ -z "$worker" ] || kill "$worker" 2>/dev/null || true
    [ "$tty" = 0 ] || printf '\r\033[2K\033[?25h'
    say "Stopped. ${before:+Hutch $before is still installed.}"
    exit 130
}

# work LABEL COMMAND...: run it with its output in the log, and show that something happens
work() {
    label="$1"; shift
    printf '\n== %s\n' "$label" >>"$log"
    if [ "$tty" = 0 ]; then
        ("$@") >>"$log" 2>&1 || return 1
        return 0
    fi
    began="$(date +%s)"
    "$@" >>"$log" 2>&1 </dev/null &
    worker=$!
    printf '\033[?25l'
    while kill -0 "$worker" 2>/dev/null; do
        for frame in ⠋ ⠙ ⠹ ⠸ ⠼ ⠴ ⠦ ⠧ ⠇ ⠏; do
            [ "$ok" = "✓" ] || frame="-"
            took=$(($(date +%s) - began))
            printf '\r\033[2K  %s%s%s %s' "$dim" "$frame" "$plain" "$label"
            [ "$took" -lt 3 ] || printf ' %s%s s%s' "$dim" "$took" "$plain"
            sleep 0.1 2>/dev/null || sleep 1
            kill -0 "$worker" 2>/dev/null || break
        done
    done
    printf '\r\033[2K\033[?25h'
    code=0
    wait "$worker" || code=$?
    worker=""
    return "$code"
}

failed() {  # failed WHAT: say what is known about it, and that nothing changed
    printf '  %s%s%s %s\n\n' "$red" "$no" "$plain" "$1" >&2
    if grep -qi 'no space left' "$log"; then
        reason="the disk is full" hint="Hutch needs about 1.5 GB while it installs"
    elif grep -qiE 'dns error|could not resolve|error sending request|connection (refused|reset)|timed out|tcp connect' "$log"; then
        reason="a download didn't get through" hint="check that this computer reaches github.com and pypi.org, then try again"
    elif [ -z "$version" ] && grep -q '404 Not Found' "$log"; then
        reason="there is no version or branch called $ref" hint="$repo/releases lists the versions"
    elif grep -qi 'hash mismatch' "$log"; then
        reason="the download doesn't match its checksum, so it was thrown away" hint="try again; if it repeats, report it at $repo/issues"
    else
        reason="$1" hint="the whole log is in $(short "$log")"
        grep -v '^ *$' "$log" | tail -n 6 | cut -c1-300 | sed 's/^/    /' >&2
        printf '\n' >&2
    fi
    [ -z "$before" ] || hint="$hint. Hutch $before stays as it was"
    die "$reason" "$hint"
}

get_uv() {
    UV_SYSTEM_CERTS=1 UV_NO_PROGRESS=1 UV_PYTHON_INSTALL_DIR="$home/python"
    export UV_SYSTEM_CERTS UV_NO_PROGRESS UV_PYTHON_INSTALL_DIR
    if have uv && uv --version >/dev/null 2>&1; then
        uv="$(command -v uv)"
        return
    fi
    uv="$home/uv/uv"
    UV_CACHE_DIR="$home/uv/cache"
    export UV_CACHE_DIR
    if "$uv" --version >/dev/null 2>&1; then return; fi
    case "$os" in Darwin) triple="$arch-apple-darwin" ;; *) triple="$arch-unknown-linux-gnu" ;; esac
    work "Getting uv, which installs Python packages" download_uv || failed "uv, which installs Python packages, can't be downloaded"
    done_line "Got uv, which installs Python packages"
}

download_uv() {
    from="https://github.com/astral-sh/uv/releases/latest/download/uv-$triple.tar.gz"
    fetch "$from" "$tmp/uv.tar.gz" && fetch "$from.sha256" "$tmp/uv.sha256" || return 1
    if [ "$(sha256 "$tmp/uv.tar.gz")" != "$(cut -d' ' -f1 "$tmp/uv.sha256")" ]; then
        echo "hash mismatch: $from"
        return 1
    fi
    mkdir -p "$home/uv" && tar -xzf "$tmp/uv.tar.gz" -C "$home/uv" --strip-components 1
}

# Hutch gets a Python of its own, so an update of the system's Python can't break it
make_venv() {
    UV_PYTHON_PREFERENCE=only-managed "$uv" venv --python 3.13 "$dir" || "$uv" venv --python '>=3.10,<3.15' "$dir"
}

install_version() {
    dir="$home/versions/$name" n=2
    while [ -e "$dir" ]; do dir="$home/versions/$name-$n"; n=$((n + 1)); done
    work "Preparing Python" make_venv || failed "Python can't be prepared"
    began="$(date +%s)"
    work "Downloading Hutch${version:+ $version}" install_package || failed "Hutch can't be installed"
    now="$("$dir/bin/hutch" --version 2>>"$log" | awk '{print $2}')"
    [ -n "$now" ] || failed "the new version doesn't start"
    done_line "Downloaded Hutch $now" "$(($(date +%s) - began)) s"
}

install_package() {
    from="$source"
    if [ -n "$version" ]; then
        fetch "$source" "$tmp/$wheel" || return 1
        if [ "$(sha256 "$tmp/$wheel")" != "$(awk -v f="$wheel" '$2 == f {print $1}' "$tmp/sums")" ]; then
            echo "hash mismatch: $source"
            return 1
        fi
        from="file://$(printf '%s' "$tmp" | sed 's/ /%20/g')/$wheel"
    fi
    "$uv" pip install --python "$dir/bin/python" "$package @ $from"
}

take_over() {
    new="$dir"
    if ! "$new/bin/python" -I -c 'import hutch.install' 2>/dev/null; then
        take_over_old
        return
    fi
    HUTCH_HOME="$home" HUTCH_BIN="$bin"
    export HUTCH_HOME HUTCH_BIN
    # from here on Hutch does the work: it tries the new version, switches to it and removes it when it fails
    set -- "$new/bin/python" -I -m hutch.install finish --ref "$ref" --source "$source" --extras "$extras"
    dir=""
    if [ "$tty" = 1 ]; then "$@" </dev/tty; else "$@" </dev/null; fi || exit $?
}

# A version from before `hutch setup` existed: put it in place and leave the rest to the person
take_over_old() {
    if [ -d "$home/venv" ] && [ ! -L "$home/venv" ]; then
        rm -rf "$home/versions/before"
        mv "$home/venv" "$home/versions/before"
    fi
    ln -sfn "versions/${new##*/}" "$home/venv"
    mkdir -p "$bin"
    ln -sf "$home/venv/bin/hutch" "$bin/hutch"
    ln -sf "$home/venv/bin/hutch-mcp" "$bin/hutch-mcp"
    dir=""
    done_line "Hutch $now is installed"
    say ""
    say "This version has no hutch setup and no hutch update."
    say "To connect it to an agent: hutch mcp install --help"
    say "To return to the newest version: curl -fsSL https://hutch.abu.rocks | sh"
}

uninstall() {
    if [ -x "$home/venv/bin/python" ] && "$home/venv/bin/python" -I -c 'import hutch.install' 2>/dev/null; then
        HUTCH_HOME="$home" HUTCH_BIN="$bin"
        export HUTCH_HOME HUTCH_BIN
        set -- "$home/venv/bin/hutch" uninstall
        [ "${HUTCH_YES:-0}" != 1 ] || set -- "$@" --yes
        if [ "$tty" = 1 ]; then "$@" </dev/tty; else "$@" </dev/null; fi
        return
    fi
    for link in "$bin/hutch" "$bin/hutch-mcp"; do
        case "$(readlink "$link" 2>/dev/null || true)" in "$home"/*) rm -f "$link" ;; esac
    done
    rm -rf "$home/venv" "$home/versions" "$home/uv" "$home/python" "$home/logs"
    rmdir "$home" 2>/dev/null || true
    say "Hutch is removed."
    if [ -d "$home" ]; then say "Your profiles, secrets and settings are still in $(short "$home")."; fi
    say "If an agent uses it, take the hutch entry out of the agent's settings, for example:"
    say "  claude mcp remove --scope user hutch"
}

main "$@"
