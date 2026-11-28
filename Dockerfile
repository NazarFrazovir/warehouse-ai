FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY warehouse ./warehouse
RUN pip install --no-cache-dir ".[heic,postgres]"
ENV UPLOAD_DIR=/data/uploads DATABASE_URL=sqlite:////data/warehouse.db
VOLUME /data
EXPOSE 8000
CMD ["warehouse", "serve", "--host", "0.0.0.0", "--port", "8000"]
