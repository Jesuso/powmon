FROM python:3.13-slim
WORKDIR /app
# Unbuffered stdout/stderr: print() flushes immediately so `docker compose logs
# collector` shows samples live. Without this, CPython block-buffers stdout when
# it isn't a TTY and the logs look dead even while the daemon polls fine.
ENV PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# powmr_config_set.py is not run by the container; it ships so a setpoint can be
# changed in place with `docker compose exec collector python powmr_config_set.py ...`,
# where its refresh request reaches this stack's broker.
COPY powmr_poll.py powmr_daemon.py powmon_collector.py powmr_config_poll.py powmr_config_set.py ./
# Liveness = a fresh poll. The daemon touches a heartbeat file after each
# successful publish; mark unhealthy if it's older than 3 poll intervals.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os,time,sys; p=os.environ.get('HEARTBEAT_PATH','/tmp/powmr_daemon.heartbeat'); thr=max(30,int(os.environ.get('POLL_INTERVAL','10'))*3); sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p)<thr else 1)"]
# powmon_collector.py samples every SAMPLE_INTERVAL and publishes window means every
# POLL_INTERVAL; powmr_daemon.py (one instantaneous poll per interval) still ships.
CMD ["python", "powmon_collector.py"]
