FROM python:3.11-slim

# Dependências de sistema para PDF/OCR
RUN apt-get update && apt-get install -y \
    tesseract-ocr tesseract-ocr-por poppler-utils \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Bibliotecas Python
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Código da API
COPY main.py .

# Configuração de execução
ENV HOST=0.0.0.0 PORT=8000
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
