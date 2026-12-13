FROM python:3.12-slim
WORKDIR /app
COPY algo_modbot.py .
COPY promo.py .
ENV STATE_FILE=/data/modbot_state.json
CMD ["python", "-u", "promo.py"]
