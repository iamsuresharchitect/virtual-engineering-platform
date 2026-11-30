FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY vep ./vep
RUN pip install --no-cache-dir .
RUN useradd -m vep && mkdir -p /app/data /app/config && chown -R vep /app
USER vep
EXPOSE 8000
CMD ["vep", "serve", "--host", "0.0.0.0", "--port", "8000"]
