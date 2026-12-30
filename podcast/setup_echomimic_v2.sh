#!/usr/bin/env bash
# =============================================================================
# One-command EchoMimicV2 (Half-Body Upper-Body + Hand Gestures + Lip-Sync)
# Installer for Linux GPU Server (Nvidia L4 24 GB VRAM)
#
# Animates:
#   - Lips synced to audio
#   - Eye blinks & eyebrow expressions
#   - Head turns & nods
#   - Shoulders, torso posture & natural hand gestures (half-body!)
#
# Usage:
#   chmod +x podcast/setup_echomimic_v2.sh
#   ./podcast/setup_echomimic_v2.sh              # installs to ~/EchoMimicV2
#   ./podcast/setup_echomimic_v2.sh /opt/EchoMimicV2
# =============================================================================
set -euo pipefail

TARGET_DIR="${1:-$HOME/EchoMimicV2}"
echo "[*] Installing EchoMimicV2 (half-body gesture + lip-sync) into: $TARGET_DIR"

if [ ! -d "$TARGET_DIR" ]; then
    git clone https://github.com/antgroup/echomimic_v2.git "$TARGET_DIR"
else
    echo "[i] Directory already exists; reusing $TARGET_DIR"
fi

cd "$TARGET_DIR"

# Always use an isolated venv for EchoMimicV2 because it pins numpy==1.26.4,
# which conflicts with modern numpy>=2 stacks in shared ~/ai_env.
if [ ! -d "venv" ]; then
    python3 -m venv venv
fi
# shellcheck disable=SC1091
source venv/bin/activate

pip install --upgrade pip "setuptools<81" wheel
python -c "import torch; print('torch:', torch.__version__, 'cuda:', torch.cuda.is_available())" 2>/dev/null \
    || pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu121

# xformers strongly recommended for L4 24 GB VRAM headroom
pip install xformers || echo "[!] xformers optional install skipped"

# Fix invalid pinned version in upstream EchoMimicV2 requirements.txt (1.20.1 -> 1.20.2)
if [ -f "requirements.txt" ]; then
    sed -i 's/onnxruntime-gpu==1\.20\.1/onnxruntime-gpu==1.20.2/g' requirements.txt
fi

# Python 3.12 fix: OpenAI CLIP setup.py imports pkg_resources, which fails under
# pip's isolated build env (setuptools>=82). Pre-install CLIP with --no-build-isolation.
pip install --no-build-isolation "clip @ https://github.com/openai/CLIP/archive/d50d76daa670286dd6cacf3bcd80b5e4823fc8e1.zip" || true
pip install --no-build-isolation -r requirements.txt || true
pip install "numpy<2" || true

# Download pretrained weights via git-lfs or huggingface-cli
mkdir -p pretrained_weights
if [ ! -d "pretrained_weights/denoising_unet.pth" ] && [ ! -f "pretrained_weights/denoising_unet.pth" ]; then
    echo "[*] Downloading BadToBest/EchoMimicV2 checkpoints..."
    if command -v git-lfs >/dev/null 2>&1; then
        git lfs install
        git clone https://huggingface.co/BadToBest/EchoMimicV2 pretrained_weights_tmp
        cp -rn pretrained_weights_tmp/* pretrained_weights/ || true
        rm -rf pretrained_weights_tmp
    else
        pip install huggingface_hub
        python -c "from huggingface_hub import snapshot_download; snapshot_download('BadToBest/EchoMimicV2', local_dir='pretrained_weights')"
    fi
else
    echo "[i] Pretrained weights already present."
fi

echo ""
echo "[+] EchoMimicV2 setup complete!"
echo "    podcast/talking_head.py auto-detects: $TARGET_DIR"
echo "    Optional env override: export PODCAST_ECHOMIMIC_DIR=$TARGET_DIR"
echo "    Verify accelerated script: ls -la $TARGET_DIR/infer_acc.py $TARGET_DIR/configs/prompts/infer_acc.yaml"
