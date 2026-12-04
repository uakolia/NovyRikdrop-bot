FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN python install_solution.py && python -m unittest test_price_solution.py test_ttn_description_names.py test_lana_registry.py test_wallet.py test_wallet_checkout.py && python -m compileall -q .
CMD ["python", "main.py"]
