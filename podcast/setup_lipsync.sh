#!/usr/bin/env bash
# =============================================================================
# One-command SadTalker Lip-Sync Installer for Linux GPU Server (Nvidia L4 24GB)
# Enables audio-driven moving lips, blinking, head motion & expressions in podcast/
#
# Usage:
#   chmod +x podcast/setup_lipsync.sh
#   ./podcast/setup_lipsync.sh              # installs to ~/SadTalker
#   ./podcast/setup_lipsync.sh /opt/SadTalker
# =============================================================================
set -euo pipefail

TARGET_DIR="${1:-$HOME/SadTalker}"
echo "[*] Installing SadTalker lip-sync engine into: $TARGET_DIR"

if [ ! -d "$TARGET_DIR" ]; then
    git clone https://github.com/OpenTalker/SadTalker.git "$TARGET_DIR"
else
    echo "[i] Directory already exists; reusing $TARGET_DIR"
fi

cd "$TARGET_DIR"

if [ ! -d "venv" ]; then
    python3 -m venv venv
fi
# shellcheck disable=SC1091
source venv/bin/activate

pip install --upgrade pip
# Install CUDA-compatible PyTorch first if not present
python -c "import torch; print('torch:', torch.__version__, 'cuda:', torch.cuda.is_available())" 2>/dev/null \
    || pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu121

pip install -r requirements.txt
pip install "numpy<2" || true

# Download pretrained checkpoints (faces, lip-sync, head pose, eye blink)
if [ ! -f "checkpoints/SadTalker_V0.0.2_512.safetensors" ]; then
    echo "[*] Downloading SadTalker checkpoints (~2 GB)..."
    bash scripts/download_models.sh
else
    echo "[i] Checkpoints already present."
fi

echo ""
echo "[+] SadTalker setup complete!"
echo "    podcast/talking_head.py will auto-detect: $TARGET_DIR"
echo "    Optional env override: export PODCAST_SADTALKER_DIR=$TARGET_DIR"
echo "    Optional GFPGAN enhancer: export PODCAST_LIPSYNC_ENHANCE=true"
