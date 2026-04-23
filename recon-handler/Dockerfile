# Use a slim Python image (Bookworm is the current stable slim variant)
FROM python:3.11-slim-bookworm

# 1. Environment Variables for Performance & Logging
ENV PYTHONUNBUFFERED=1 
ENV PYTHONDONTWRITEBYTECODE=1
ENV APP_HOME=/app

WORKDIR $APP_HOME

# 2. Install Python Dependencies
# Leverages Docker layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 3. Copy Application Code
COPY . .

# 4. CRITICAL OPTIMIZATION: Pre-compile Bytecode
# Saves CPU cycles during "Cold Start"
RUN python -m compileall .

# 5. Start the Application
CMD exec functions-framework --target=main --port=$PORT
