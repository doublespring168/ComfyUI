#!/bin/bash

cd /work/wp/ComfyUI

.venv/bin/python main.py \
  --enable-assets \
  --listen 0.0.0.0 \
  --port 7676 \
  --models-directory /data/ai_models/comfyui-video

