FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shop_mcp ./shop_mcp
RUN useradd --create-home app
USER app
CMD ["python", "-m", "shop_mcp.server"]
