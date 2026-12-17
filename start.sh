#!/usr/bin/env bash

# VisionCount Launch Script
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

cleanup() {
    echo ""
    echo "Stopping VisionCount services..."
    kill $(jobs -p) 2>/dev/null || true
    exit 0
}

trap cleanup SIGINT SIGTERM EXIT

echo "======================================================="
echo "   Starting VisionCount (Backend on :8000, UI on :3000) "
echo "======================================================="

# Start FastAPI backend using backend/.venv
if [ -f "backend/.venv/bin/python" ]; then
    PYTHON_EXEC="backend/.venv/bin/python"
else
    PYTHON_EXEC="python3"
fi

$PYTHON_EXEC -m uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 &
BACKEND_PID=$!

# Wait for backend to be ready
echo "Waiting for API server on http://localhost:8000/health..."
for i in {1..20}; do
    if curl -s http://localhost:8000/health >/dev/null 2>&1; then
        echo "✓ Backend API is ready at http://localhost:8000 (Docs: http://localhost:8000/docs)"
        break
    fi
    sleep 1
done

# Ensure Next.js has a clean, up-to-date production build
NEEDS_BUILD=0
BUILD_ID_FILE="frontend/.next/BUILD_ID"
if [ ! -f "$BUILD_ID_FILE" ] || [ -d "frontend/.next/server/vendor-chunks" ] || grep -q "eval-source-map" "frontend/.next/server/webpack-runtime.js" 2>/dev/null; then
    NEEDS_BUILD=1
elif [ -n "$(find frontend/app frontend/components frontend/lib frontend/public frontend/next.config.js frontend/package.json -newer "$BUILD_ID_FILE" 2>/dev/null | head -n 1)" ]; then
    NEEDS_BUILD=1
fi

if [ "$NEEDS_BUILD" -eq 1 ]; then
    echo "Building Next.js frontend (missing, stale, or dev-contaminated .next)..."
    rm -rf frontend/.next
    if ! (cd frontend && npm run build); then
        echo "ERROR: Frontend production build failed."
        exit 1
    fi
fi

# Start Next.js frontend
cd frontend
npm run start &
FRONTEND_PID=$!
cd ..

echo "✓ Frontend Dashboard is running at http://localhost:3000"
echo ""
echo "Press Ctrl+C to stop all services."

# Wait indefinitely
wait
