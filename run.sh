#!/usr/bin/env bash
# ./run.sh start | stop | status   (PAPER mode only)
cd "$(dirname "$0")"
case "$1" in
  start) nohup ./venv/bin/python main.py >> stdout.log 2>&1 & echo "started pid $!";;
  stop)  if [ -f kai-desk.pid ]; then P=$(cat kai-desk.pid); kill "$P"; while kill -0 "$P" 2>/dev/null; do sleep 0.5; done; echo stopped; else echo "not running"; fi;;
  *)     ./venv/bin/python status.py;;
esac
