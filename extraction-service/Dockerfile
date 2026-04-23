# Use a slim Python image (Bookworm is the current stable slim variant)
FROM python:3.11-slim-bookworm

# 1. Environment Variables for Performance & Logging
# Keeps Python from buffering stdout/stderr (crucial for Cloud Run logs)
ENV PYTHONUNBUFFERED=1 
# Prevents Python from writing pyc files to disc (we pre-compile them below)
ENV PYTHONDONTWRITEBYTECODE=1
ENV APP_HOME=/app

WORKDIR $APP_HOME

# 2. Install Python Dependencies
# We copy requirements first to leverage Docker layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 3. Copy Application Code
COPY . .

# 4. CRITICAL OPTIMIZATION: Pre-compile Bytecode
# This converts .py files to .pyc files at BUILD time, saving 
# valuable CPU cycles during the container's "Cold Start".
RUN python -m compileall .

# 5. Start the Application
CMD exec functions-framework --target=main --port=$PORT
