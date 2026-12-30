#!/bin/bash
# Inftune Studio server entrypoint
# Server runs from /mnt/storage/app (writable PVC) if present, else /app (image).
# No git fetch on restart — image is the source of truth; --sync delivers code
# via tarball + rollout restart to avoid fleet skew.

set -e

APP_DIR="/mnt/storage/app"
REPO="https://github.com/openshift-psap/serveit-studio.git"
BRANCH="${GIT_BRANCH:-main}"
COMMIT="${GIT_COMMIT:-}"

if [ -n "$COMMIT" ] && ! [[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
    echo "GIT_COMMIT must be a full lowercase Git SHA" >&2
    exit 1
fi

echo "--- Starting ServeIt Studio ---"

export HOME="${HOME:-/mnt/storage}"
git config --global --add safe.directory "$APP_DIR" 2>/dev/null || true

# Populate PVC on first boot. Prefer image-bundled code (deterministic, no
# network) over git clone. Git path kept as fallback for fresh clusters without
# prebuilt images.
if [ ! -d "$APP_DIR/.git" ] && [ ! -f "$APP_DIR/web/server.py" ]; then
    if [ -d "/app/web" ]; then
        echo "Populating PVC from image /app (no git)..."
        mkdir -p "$APP_DIR"
        cp -a /app/. "$APP_DIR/" 2>/dev/null || true
    elif [ -n "$COMMIT" ]; then
        echo "Cloning pinned commit $COMMIT..."
        if [ ! -d "$APP_DIR/.git" ]; then
            git clone --no-checkout "$REPO" "$APP_DIR" 2>/dev/null || true
        fi
        cd "$APP_DIR"
        if ! git cat-file -e "$COMMIT^{commit}" 2>/dev/null; then
            git fetch origin "$COMMIT" 2>/dev/null || true
        fi
        git reset --hard "$COMMIT" 2>/dev/null || true
        [ "$(git rev-parse HEAD 2>/dev/null)" = "$COMMIT" ] || echo "Warn: could not pin $COMMIT"
    elif [ -d "$APP_DIR/.git" ]; then
        echo "Code found on PVC — using existing checkout (no pull)"
    else
        echo "Cloning repo to PVC (fallback)..."
        rm -rf "$APP_DIR" 2>/dev/null || true
        git clone --depth 1 -b "$BRANCH" "$REPO" "$APP_DIR" 2>&1 || {
            echo "Git clone failed — check network"
            if [ -d "/app/web" ]; then
                echo "Falling back to image-bundled code at /app"
                APP_DIR="/app"
            else
                echo "No code available — exiting"
                exit 1
            fi
        }
    fi
fi

if [ ! -d "$APP_DIR/web" ] && [ -d "/app/web" ]; then
    echo "PVC app missing web — using /app"
    APP_DIR="/app"
fi

echo "Running from: $APP_DIR"
echo "Commit: $(cd "$APP_DIR" && git log --oneline -1 2>/dev/null || echo 'image-bundled')"

# Server auto-restart loop — no git fetch/reset (tarball + rollout is the deploy path)
while true; do
    cd "$APP_DIR"
    find "$APP_DIR" -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
    export PYTHONDONTWRITEBYTECODE=1
    echo "Commit: $(git log --oneline -1 2>/dev/null || echo 'image-bundled')"
    cd "$APP_DIR/web"
    python3.11 server.py || true
    echo "Server exited, restarting in 3s..."
    sleep 3
done
