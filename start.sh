#!/bin/bash

# Start the FastAPI app in the foreground.
# Bind to the Render-provided PORT, default to 8000.
echo "Starting FastAPI server on port ${PORT:-8000}..."
exec uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}"
