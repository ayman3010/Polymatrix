#!/bin/bash
set -e

echo "Building frontend..."
npm run build

echo "Installing Python dependencies..."
uv sync

echo "Build complete."
