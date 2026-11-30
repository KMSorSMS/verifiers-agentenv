# Apply the mirror only to existing Debian or Ubuntu archive entries.
set -eu
root=${APT_MIRROR_ROOT:-}
[ -n "$root" ] && [ -d /etc/apt ] && [ "$(id -u)" = 0 ] || exit 0
root=${root%/}
case "$root" in
    *[!a-zA-Z0-9_./:%~-]*) echo "Invalid APT_MIRROR_ROOT: expected an HTTP(S) mirror root" >&2; exit 1 ;;
    http://[a-zA-Z0-9]*|https://[a-zA-Z0-9]*) ;;
    *) echo "Invalid APT_MIRROR_ROOT: expected an HTTP(S) mirror root" >&2; exit 1 ;;
esac

tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
for file in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do
    [ -f "$file" ] || continue
    awk -v root="$root" '
        function mirror(uri, key) {
            key = uri
            if (!sub(/^https?:\/\//, "", key)) return uri
            sub(/\/$/, "", key)
            if (key ~ /^(([a-z][a-z]\.)?archive|security)\.ubuntu\.com\/ubuntu$/ ||
                key == "ports.ubuntu.com/ubuntu-ports" ||
                key ~ /^(deb|ftp([.][a-z][a-z])?)\.debian\.org\/debian$/ ||
                key ~ /^(deb|security)\.debian\.org\/debian-security$/)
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
    if ! cmp -s "$file" "$tmp"; then
        cat "$tmp" > "$file"
    fi
done
