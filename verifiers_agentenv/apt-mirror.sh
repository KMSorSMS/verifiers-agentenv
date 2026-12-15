# Apply the configured mirror root to existing OS package manager repositories
# (Debian/Ubuntu APT, Alpine APK, AlmaLinux/RockyLinux DNF/YUM).
set -eu
root=${APT_MIRROR_ROOT:-}
[ -n "$root" ] && [ "$(id -u)" = 0 ] || exit 0
root=${root%/}
case "$root" in
    *[!a-zA-Z0-9_./:%~-]*) echo "Invalid APT_MIRROR_ROOT: expected an HTTP(S) mirror root" >&2; exit 1 ;;
    http://[a-zA-Z0-9]*|https://[a-zA-Z0-9]*) ;;
    *) echo "Invalid APT_MIRROR_ROOT: expected an HTTP(S) mirror root" >&2; exit 1 ;;
esac

[ -d /etc/apt ] || [ -f /etc/apk/repositories ] || [ -d /etc/yum.repos.d ] || exit 0
command -v awk >/dev/null 2>&1 && command -v mktemp >/dev/null 2>&1 || exit 0

_write_if_changed() {
    if ! command -v cmp >/dev/null 2>&1 || ! cmp -s "$1" "$2"; then
        cat "$2" > "$1"
    fi
}

tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT

# Debian / Ubuntu APT
if [ -d /etc/apt ]; then
    for file in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do
        [ -f "$file" ] || continue
        awk -v root="$root" '
            function mirror(uri, key) {
                key = uri
                if (!sub(/^https?:\/\//, "", key)) return uri
                sub(/\/$/, "", key)
                if (key ~ /^[a-zA-Z0-9._-]+(:[0-9]+)?\/(ubuntu|ubuntu-ports|debian|debian-security)$/)
                    return root substr(key, index(key, "/")) (uri ~ /\/$/ ? "/" : "")
                return uri
            }
            /^[[:blank:]]*#/ { print; next }
            !/^[[:blank:]]/ { uris = ($1 == "URIs:") }
            uris || $1 == "deb" || $1 == "deb-src" {
                rest = $0
                line = ""
                while (match(rest, /[^[:blank:]]+/)) {
                    token = substr(rest, RSTART, RLENGTH)
                    if (token ~ /^#/) break
                    nextpos = RSTART + RLENGTH
                    line = line substr(rest, 1, RSTART - 1) mirror(token)
                    rest = substr(rest, nextpos)
                }
                $0 = line rest
            }
            { print }
        ' "$file" > "$tmp"
        _write_if_changed "$file" "$tmp"
    done
fi

# Alpine APK
if [ -f /etc/apk/repositories ]; then
    awk -v root="$root" '
        /^[[:blank:]]*#/ { print; next }
        {
            if (match($0, /https?:\/\/dl-cdn\.alpinelinux\.org\/alpine(\/|[[:blank:]]|$)/)) {
                pre = substr($0, 1, RSTART - 1)
                tail = substr($0, RSTART)
                sub(/^https?:\/\/dl-cdn\.alpinelinux\.org\/alpine/, "", tail)
                $0 = pre root "/alpine" tail
            }
            print
        }
    ' /etc/apk/repositories > "$tmp"
    _write_if_changed /etc/apk/repositories "$tmp"
fi

# AlmaLinux / RockyLinux DNF/YUM
if [ -d /etc/yum.repos.d ]; then
    for file in /etc/yum.repos.d/almalinux*.repo /etc/yum.repos.d/[Rr]ocky*.repo; do
        [ -f "$file" ] || continue
        awk -v root="$root" '
            /^[[:blank:]]*mirrorlist[[:blank:]]*=[[:blank:]]*https?:\/\/mirrors\.(almalinux|rockylinux)\.org\// {
                print "#" $0
                next
            }
            /^[[:blank:]]*#?[[:blank:]]*baseurl[[:blank:]]*=[[:blank:]]*https?:\/\/repo\.almalinux\.org\/almalinux(\/|$)/ {
                sub(/^[[:blank:]]*#?[[:blank:]]*baseurl[[:blank:]]*=[[:blank:]]*https?:\/\/repo\.almalinux\.org\/almalinux/, "")
                print "baseurl=" root "/almalinux" $0
                next
            }
            /^[[:blank:]]*#?[[:blank:]]*baseurl[[:blank:]]*=[[:blank:]]*https?:\/\/dl\.rockylinux\.org\/(\$contentdir|pub\/rocky)(\/|$)/ {
                sub(/^[[:blank:]]*#?[[:blank:]]*baseurl[[:blank:]]*=[[:blank:]]*https?:\/\/dl\.rockylinux\.org\/(\$contentdir|pub\/rocky)/, "")
                print "baseurl=" root "/rockylinux" $0
                next
            }
            { print }
        ' "$file" > "$tmp"
        _write_if_changed "$file" "$tmp"
    done
fi
