FROM python:3.11-slim

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY app.py .
COPY config.py .
COPY models.py .
COPY auth.py .
COPY account_data.py .
COPY activity.py .
COPY admin.py .
COPY aggregate.py .
COPY recorder.py .
COPY point_cache.py .
COPY track.py .
COPY track_cache.py .
COPY imports.py .
COPY google_timeline.py .
COPY google_photos.py .
COPY places.py .
COPY regions.py .
COPY wrapped.py .
COPY geodata/ geodata/

# Create directory for database
RUN mkdir -p /opt/usermanagement/database

# Expose port
EXPOSE 5002

# Run with waitress
CMD ["python", "app.py"]
