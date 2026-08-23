#!/bin/bash

set -e

echo "🚀 CloudLaunch Studio - Development Environment"
echo ""

# Check if .env exists
if [ ! -f .env ]; then
  echo "⚠️  .env file not found. Creating from .env.example..."
  cp .env.example .env
  echo "✅ .env created. Please review and update if needed."
fi

# Start database if not running
echo "📦 Checking database..."
if ! docker-compose -f docker-compose.db.yml ps | grep -q "Up"; then
  echo "Starting PostgreSQL..."
  docker-compose -f docker-compose.db.yml up -d
  sleep 3
fi

echo ""
echo "Starting development servers..."
echo ""

# Start backend in background
echo "🔧 Backend: http://localhost:8000"
cd backend
python -m uvicorn app.main:app --reload --host 0.0.0.0 --port 8000 &
BACKEND_PID=$!
cd ..

# Start frontend in background
echo "⚛️  Frontend: http://localhost:5173"
cd frontend
npm run dev &
FRONTEND_PID=$!
cd ..

echo ""
echo "✅ Development environment ready!"
echo "Press Ctrl+C to stop all services."
echo ""

# Handle cleanup
trap "kill $BACKEND_PID $FRONTEND_PID 2>/dev/null; echo 'Stopped.'; exit 0" SIGINT

wait
