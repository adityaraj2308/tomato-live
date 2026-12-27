FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY serve.py main.py store.py support.py routing.py stream.py demo.html index.html streets.js roads.json vault.py guard.py showcase.py ./
CMD ["python", "serve.py"]
