#!/bin/bash
cd /work/wp/ComfyUI

.venv/bin/python main.py \
  --listen 0.0.0.0 \
  --port 7676 \
  --force-output-rerun \
  --enable-assets \
  --max-concurrent-workflows 4 \
  --models-directory /data/ai_models/comfyui-video

