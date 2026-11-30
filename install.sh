#!/bin/sh
# curl -fsSL hutch.abu.rocks | sh
#
# Installs hutch into its own virtualenv, finds or offers Google Chrome, runs
# doctor, and offers to wire hutch's MCP server into the agent clients it finds.
# Safe to re-run: it upgrades in place. No root unless you ask it to install Chrome.
#
# env:
#   HUTCH_REF     branch/tag to install (default master; a release tag once they exist)
#   HUTCH_EXTRAS  pip extras (default all = mcp + patchright, the stealth default driver)
#   HUTCH_HOME    install root (default ~/.hutch)
#   HUTCH_BIN     where the hutch/hutch-mcp links go (default ~/.local/bin)
#   HUTCH_SRC     package source (default the github tarball for HUTCH_REF)
#   HUTCH_YES=1   answer yes to every prompt (Chrome install, MCP wiring)
#   HUTCH_NO_CHROME=1   never install Chrome, just report
set -eu

main() {
    ref="${HUTCH_REF:-master}"
    extras="${HUTCH_EXTRAS:-all}"
    home="${HUTCH_HOME:-$HOME/.hutch}"
    bin="${HUTCH_BIN:-$HOME/.local/bin}"
    src="${HUTCH_SRC:-https://github.com/AbuCTF/Hutch/archive/$ref.tar.gz}"
    venv="$home/venv"

    bold() { printf '\033[1m%s\033[0m\n' "$*"; }
    step() { printf '\n\033[1m==>\033[0m \033[1m%s\033[0m\n' "$*"; }
    note() { printf '    %s\n' "$*"; }
    warn() { printf '    \033[33m!\033[0m %s\n' "$*"; }
    die()  { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
    have() { command -v "$1" >/dev/null 2>&1; }

    # a terminal to prompt on, even under `curl | sh` (stdin is the script there)
    tty=0
    [ -r /dev/tty ] && [ -t 1 ] && tty=1
    [ "${HUTCH_YES:-0}" = "1" ] && tty=2   # 2 = assume-yes, never block
    ask() {  # ask "question" -> 0 for yes
        [ "$tty" = "2" ] && return 0
        [ "$tty" = "0" ] && return 1
        printf '    %s [Y/n] ' "$1" > /dev/tty
        read ans < /dev/tty || return 1
        case "$ans" in n*|N*) return 1 ;; *) return 0 ;; esac
    }

    # uninstall:  curl -fsSL hutch.abu.rocks | HUTCH_UNINSTALL=1 sh   (or: install.sh uninstall)
    if [ "${HUTCH_UNINSTALL:-0}" = "1" ] || [ "${1:-}" = "uninstall" ]; then
        step "uninstall"
        rm -f "$bin/hutch" "$bin/hutch-mcp"
        rm -rf "$home"
        note "removed $home and the hutch/hutch-mcp links in $bin"
        note "MCP client entries, if you added any, remain — remove the 'hutch' entry from:"
        note "  Claude Code:  claude mcp remove --scope user hutch"
        note "  Codex ~/.codex/config.toml · Cursor ~/.cursor/mcp.json · VS Code / Claude Desktop configs"
        return 0
    fi

    step "machine"
    os="$(uname -s)"
    arch="$(uname -m)"
    wsl=""
    if [ -r /proc/version ] && grep -qi microsoft /proc/version 2>/dev/null; then wsl=" WSL"; fi
    distro=""
    if [ -r /etc/os-release ]; then distro="$(. /etc/os-release 2>/dev/null; echo "${ID:-}")"; fi
    note "$os $arch${distro:+ ($distro)}$wsl"

    step "python"
    if have uv; then
        note "uv $(uv --version 2>/dev/null | awk '{print $2}')"
        [ -x "$venv/bin/python" ] || uv venv "$venv" >/dev/null
        pyexe="$venv/bin/python"
        bold "installing hutch[$extras] ($ref) with uv"
        uv pip install --python "$pyexe" --upgrade "hutch[$extras] @ $src"
    else
        have python3 || die "python3 not found (install python 3.10+, or install uv: https://astral.sh/uv)"
        python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' \
            || die "python 3.10+ required (found $(python3 -V 2>&1))"
        python3 -c 'import venv, ensurepip' 2>/dev/null \
            || die "python venv/ensurepip missing (install python3-venv), or install uv"
        [ -x "$venv/bin/python" ] || python3 -m venv "$venv"
        pyexe="$venv/bin/python"
        bold "installing hutch[$extras] ($ref) with pip"
        "$pyexe" -m pip install -q --upgrade pip
        "$pyexe" -m pip install -q --upgrade "hutch[$extras] @ $src"
    fi

    mkdir -p "$bin"
    ln -sf "$venv/bin/hutch" "$bin/hutch"
    ln -sf "$venv/bin/hutch-mcp" "$bin/hutch-mcp"
    note "linked hutch, hutch-mcp -> $bin"

    step "chrome"
    chrome="$("$pyexe" -c 'from hutch import browser
try: print(browser.find_executable("chrome"))
except Exception: pass' 2>/dev/null || true)"
    if [ -n "$chrome" ]; then
        note "found Google Chrome: $chrome"
    elif [ "${HUTCH_NO_CHROME:-0}" = "1" ]; then
        warn "Google Chrome not found (install it for the real-browser default; --browser chromium otherwise)"
    else
        armlinux=0
        case "$os:$arch" in Linux:aarch64|Linux:arm64|Linux:armv*) armlinux=1 ;; esac
        installed=""
        if [ "$armlinux" = "1" ]; then
            warn "Google Chrome has no Linux build for $arch; hutch will use the bundled Chromium (--browser chromium)"
        else
            warn "Google Chrome not found — hutch drives real Chrome by default"
            if have apt-get; then
                if ask "install google-chrome-stable now (needs sudo)?"; then
                    "$pyexe" -m playwright install chrome && installed=1 || warn "chrome install failed"
                fi
            elif [ "$os" = "Darwin" ] && have brew; then
                if ask "install Google Chrome with Homebrew now?"; then
                    brew install --cask google-chrome && installed=1 || warn "brew install failed"
                fi
            else
                note "install Google Chrome from https://www.google.com/chrome/ (or your package manager)"
            fi
        fi
        if [ -z "$installed" ]; then
            note "fetching the bundled Chromium so hutch works now (use --browser chromium)"
            "$pyexe" -m playwright install chromium --no-shell >/dev/null 2>&1 || true
        fi
    fi

    # system libraries for the browser (linux)
    if [ "$os" = "Linux" ]; then
        exe="$chrome"
        [ -n "$exe" ] || exe="$("$pyexe" -c 'from hutch import browser
try: print(browser.find_executable("chromium"))
except Exception: pass' 2>/dev/null || true)"
        if [ -n "$exe" ] && ldd "$exe" 2>/dev/null | grep -q "not found"; then
            warn "the browser is missing system libraries"
            if have apt-get && ask "install them with playwright (needs sudo)?"; then
                if [ "$(id -u)" -eq 0 ]; then "$venv/bin/playwright" install-deps chromium
                else sudo "$venv/bin/playwright" install-deps chromium; fi
            else
                note "run: sudo $venv/bin/playwright install-deps chromium   ('hutch doctor' lists them)"
            fi
        fi
        have Xvfb || note "optional: install Xvfb to run a headed browser on a server (hutch --display virtual)"
    fi

    step "doctor"
    "$venv/bin/hutch" doctor || true

    step "agent clients"
    if "$venv/bin/hutch" mcp install --help >/dev/null 2>&1; then
        detected="$("$venv/bin/hutch" mcp install --list 2>/dev/null || true)"
        if [ -z "$detected" ]; then
            note "no agent clients detected (Claude Code, Codex, Cursor, VS Code, Claude Desktop)"
            note "later: hutch mcp install --client claude   (or --all)"
        else
            note "found: $(echo "$detected" | tr '\n' ' ')"
            for client in $detected; do
                if ask "wire hutch into $client?"; then
                    "$venv/bin/hutch" mcp install --client "$client" 2>&1 | sed 's/^/    /' || warn "could not wire $client"
                else
                    note "skip $client (later: hutch mcp install --client $client)"
                fi
            done
        fi
    else
        note "this hutch has no 'mcp install' yet — add the server by hand:"
        note "  Claude Code:  claude mcp add --scope user hutch -- $bin/hutch-mcp"
        note "  Codex:        add [mcp_servers.hutch] command=\"$bin/hutch-mcp\" to ~/.codex/config.toml"
    fi

    step "done"
    case ":$PATH:" in
        *":$bin:"*) ;;
        *) warn "add $bin to PATH:"
           note "echo 'export PATH=\"$bin:\$PATH\"' >> ~/.bashrc && exec bash" ;;
    esac
    note "try it:  hutch create hello --url https://example.com"
    note "then:    hutch screenshot hello shot.png"
}

main "$@"
