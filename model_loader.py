"""
PFT-AST Model Loader — v4.5
============================
Paper: "Context-Aware Acoustic Threat Detection Using a Partially
        Fine-Tuned Audio Spectrogram Transformer"

Architecture (Section 3.3):
  - Base: MIT/ast-finetuned-audioset-10-10-0.4593  (527-class AudioSet)
  - Layers 1–6  (indices 0–5):  FROZEN  → preserved general representations
  - Layers 7–12 (indices 6–11): TRAINABLE → threat-adapted (fine-tuned)
  - Loss: Binary Cross-Entropy (sigmoid, multi-label)
  - Threshold τ = 0.75

Model selection order:
  1. If FINETUNED_MODEL_DIR env var set → load fine-tuned PFT-AST (paper-compliant)
  2. If ./pft_ast_finetuned/ exists locally → load fine-tuned model
  3. Fallback → base AudioSet checkpoint with calibrated τ_base=0.40
     (shows warning: results approximate, not paper-validated)

To produce fine-tuned weights, run:
  python fine_tune.py --output_dir ./pft_ast_finetuned
"""

import os
import torch
from transformers import ASTForAudioClassification, ASTFeatureExtractor

# ── Fine-tuned model path (set after running fine_tune.py) ───────────────────
# Override with env var:  FINETUNED_MODEL_DIR=/path/to/pft_ast_finetuned
FINETUNED_MODEL_DIR = os.environ.get(
    "FINETUNED_MODEL_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "pft_ast_finetuned")
)
BASE_CHECKPOINT = "MIT/ast-finetuned-audioset-10-10-0.4593"

_model     = None
_extractor = None
_device    = None
_is_finetuned = False   # True = paper-compliant; False = base approximation


def is_finetuned() -> bool:
    return _is_finetuned


def get_model():
    global _model, _extractor, _device, _is_finetuned

    if _model is not None:
        return _model, _extractor, _device

    _device = "cuda" if torch.cuda.is_available() else "cpu"

    # ── Decide which checkpoint to load ──────────────────────────────────────
    finetuned_exists = os.path.isdir(FINETUNED_MODEL_DIR) and \
                       os.path.exists(os.path.join(FINETUNED_MODEL_DIR, "config.json"))

    if finetuned_exists:
        checkpoint = FINETUNED_MODEL_DIR
        _is_finetuned = True
        print(f"[PFT-AST] ✓ Loading FINE-TUNED model: {checkpoint}")
        print(f"[PFT-AST] Paper-compliant: τ=0.75, Score_t = max_{{c∈C_t}} σ(z^c)")
    else:
        checkpoint = BASE_CHECKPOINT
        _is_finetuned = False
        print(f"[PFT-AST] Loading BASE checkpoint: {checkpoint}")
        print(f"[PFT-AST] ⚠ Fine-tuned weights not found.")
        print(f"[PFT-AST]   Run: python fine_tune.py --output_dir {FINETUNED_MODEL_DIR}")
        print(f"[PFT-AST]   Using calibrated τ_base=0.40 (approximate)")

    # ── Load model + extractor ────────────────────────────────────────────────
    _model = ASTForAudioClassification.from_pretrained(checkpoint)
    _extractor = ASTFeatureExtractor.from_pretrained(
        checkpoint if finetuned_exists else BASE_CHECKPOINT
    )

    # ── Apply partial fine-tuning architecture (Section 3.3) ─────────────────
    # Even for the base model we apply the freeze pattern to mirror the
    # training architecture described in the paper. This matters for:
    #   - Correct gradient flow if running fine_tune.py on this loaded model
    #   - Architecturally identical inference to the fine-tuned variant

    frozen_n    = 0
    trainable_n = 0

    # Freeze input stage (patch + position embeddings)
    for p in _model.audio_spectrogram_transformer.embeddings.parameters():
        p.requires_grad = False
        frozen_n += p.numel()

    # Layer-by-layer freeze
    encoder_layers = _model.audio_spectrogram_transformer.encoder.layer
    n_layers = len(encoder_layers)   # 12

    for i, layer in enumerate(encoder_layers):
        if i < 6:                    # Layers 1-6 → FROZEN
            for p in layer.parameters():
                p.requires_grad = False
                frozen_n += p.numel()
        else:                        # Layers 7-12 → TRAINABLE
            for p in layer.parameters():
                p.requires_grad = True
                trainable_n += p.numel()

    # Classifier head → always trainable
    for p in _model.classifier.parameters():
        p.requires_grad = True
        trainable_n += p.numel()

    _model.to(_device)
    _model.eval()

    total = frozen_n + trainable_n
    print(f"[PFT-AST] {n_layers} transformer layers  |  Device: {_device}")
    print(f"[PFT-AST] Frozen (layers 1-6):   {frozen_n/1e6:.1f}M params")
    print(f"[PFT-AST] Trainable (layers 7-12): {trainable_n/1e6:.1f}M params")
    print(f"[PFT-AST] Fine-tuned: {_is_finetuned}  |  Model ready ✓")

    return _model, _extractor, _device
