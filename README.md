# PFT-AST v10 — Local Setup Guide

Runs fully locally — no cloud dependency except ntfy (free) and optionally Anthropic API.

## Quick Start (Docker)

### 1. Prerequisites
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) installed
- ~4 GB disk space (AST model downloads on first run ~300 MB)

### 2. Set your ntfy topic
Edit `docker-compose.yml`:
```yaml
NTFY_TOPIC: "pftast-yourname-2024"   # any unique name you pick
```

### 3. Copy frontend files
```bash
cp -r ../frontend/public ./frontend_dist
```

### 4. Start
```bash
docker compose up --build
```
Open **http://localhost:3000**. Model loads in ~2 min on first run.

---

## Manual Setup (no Docker)

### Backend
```bash
cd backend
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
export NTFY_TOPIC="pftast-yourname-2024"
export DATA_DIR="./data"
python app.py
```

### Frontend
```bash
cd frontend/public
python3 -m http.server 3000
```
Open **http://localhost:3000** — config.js auto-detects localhost → no URL config needed.

---

## ntfy Phone Notifications

1. Install ntfy: Android (Play Store) or iOS (App Store)
2. Open app → tap + → subscribe to your topic name
3. Set `NTFY_TOPIC` env var OR enter topic in Alerts page UI
4. Click **"Send Test Notification"** — phone should vibrate within 3 seconds

### Debug ntfy
Visit `http://localhost:7860/api/ntfy-debug` — shows full config status and sends a test.

### Troubleshooting
| Problem | Fix |
|---------|-----|
| No notification | Topic name must match exactly in app and server |
| "Failed" in debug | Check internet — ntfy.sh is a free cloud relay |
| Works on unlock only | Enable battery optimization exempt for ntfy in Android Settings |
| Fully offline | Run self-hosted ntfy: `docker run -p 8080:80 binwiederhier/ntfy serve` then set `NTFY_SERVER=http://localhost:8080` |

---

## Run Fully Offline (Air-gapped)

```bash
# Pre-download model:
python3 -c "
from transformers import ASTForAudioClassification, ASTFeatureExtractor
ASTForAudioClassification.from_pretrained('MIT/ast-finetuned-audioset-10-10-0.4593').save_pretrained('./offline_model')
ASTFeatureExtractor.from_pretrained('MIT/ast-finetuned-audioset-10-10-0.4593').save_pretrained('./offline_model')
"

# Set in docker-compose.yml:
# FINETUNED_MODEL_DIR: /app/offline_model
```
Don't set `ANTHROPIC_API_KEY` — system uses built-in fallback explanations. Everything else works offline.

---

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `PORT` | `7860` | Backend port |
| `DATA_DIR` | `/data` | DB + config (mount as volume) |
| `NTFY_TOPIC` | _(empty)_ | Your ntfy topic name |
| `NTFY_SERVER` | `https://ntfy.sh` | ntfy server URL |
| `FRONTEND_URL` | `http://localhost:3000` | Shown in notification links |
| `ANTHROPIC_API_KEY` | _(empty)_ | AI explanations (optional) |
| `FINETUNED_MODEL_DIR` | `./pft_ast_finetuned` | Fine-tuned model path |

