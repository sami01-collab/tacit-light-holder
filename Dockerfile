FROM python:3.12-slim
WORKDIR /app
COPY holder.py .
# stdlib only — no dependencies to install, no pip step
CMD ["python", "-u", "holder.py"]
