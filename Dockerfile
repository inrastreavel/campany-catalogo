FROM python:3.12-slim
WORKDIR /app
COPY ROBLOX-STORE/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ROBLOX-STORE/src ./src
COPY backup-railway-2026-12-05/roblox_store.db /opt/backup/roblox_store.db
COPY iniciar-catalogo.sh /app/iniciar-catalogo.sh
CMD ["sh", "/app/iniciar-catalogo.sh"]
