#!/bin/bash

cd /work/wp/ComfyUI || exit 1

for proc in /proc/[0-9]*; do
  [[ "$proc/cwd" -ef . ]] || continue
  mapfile -d '' -t args < "$proc/cmdline" || continue
  [[ ${args[0]} == .venv/bin/python && ${args[1]} == main.py && " ${args[*]} " == *" --port 7676 "* ]] || continue

  pid=${proc##*/}
  for signal in INT TERM; do
    kill -s "$signal" "$pid" || exit 1
    for ((i = 0; i < 50; i++)); do
      if [[ ! -e "$proc/cwd" ]]; then
        echo "ComfyUI 已停止 (PID $pid)"
        exit 0
      fi
      sleep 0.1
    done
  done

  echo "ComfyUI 未能停止 (PID $pid)" >&2
  exit 1
done

echo "ComfyUI 未在端口 7676 运行"
