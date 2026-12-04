#!/usr/bin/env bash
# Finds Python and starts a tool. Works on Linux, macOS and Git Bash on Windows.
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

py=""
for name in python3 python; do
    # actually run it: on Windows "python3" can be a placeholder that only opens the Store
    if "$name" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
        py="$name"
        break
    fi
done
if [ -z "$py" ]; then
    echo "Python 3.10 or newer is needed, and was not found on PATH." >&2
    exit 1
fi

launcher="$here/launch.py"
case "$(uname -s)" in
    MINGW* | MSYS* | CYGWIN*)
        launcher="$(cygpath -w "$launcher")"
        # the agent runs its commands in this same bash instead of cmd.exe
        POC_SHELL="$(cygpath -w "$BASH")"
        export POC_SHELL="${POC_SHELL%.exe}.exe"
        # The default Git Bash window (mintty) is not a Windows console, so typing, colours and
        # Ctrl+C would misbehave in Python. winpty, which ships with Git, bridges the two.
        if [ -t 0 ] && [ -t 1 ] && command -v winpty >/dev/null &&
            ! "$py" -c 'import sys; sys.exit(not sys.stdin.isatty())'; then
            exec winpty "$py" "$launcher" "$@"
        fi
        ;;
esac
exec "$py" "$launcher" "$@"
