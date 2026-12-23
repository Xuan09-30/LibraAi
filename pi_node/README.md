# Project Libra — Raspberry Pi 4 Voice Edge Node (Phase 2, Days 8–11)

## 1. Install Dependencies on Pi 4
```bash
sudo apt-get update && sudo apt-get install -y portaudio19-dev espeak-ng
python3 -m venv venv
./venv/bin/pip install -r pi_node/requirements-pi.txt
```

## 2. Verify Mic & Speaker Levels (Day 8)
```bash
./venv/bin/python -m pi_node.audio_check --list-devices
./venv/bin/python -m pi_node.audio_check --mic-seconds 3.0 --play-tone
```
Adjust ALSA capture/playback levels with `alsamixer` until `audio_check` reports `Status=OPTIMAL`.

## 3. Train & Deploy Speaker Voice Lock (Day 8)
Record 6 positive clips of your voice saying *"Hey Libra"* and 6 negative clips (ambient / other speakers / TV), then train:
```bash
python scripts/train_voice_verifier.py --record-positive 6 --record-negative 6
```
Copy `assets/wakewords/Hey_Libra_verifier.pkl` to both your **Main PC** and **Pi 4** (`assets/wakewords/Hey_Libra_verifier.pkl`). Both nodes load it automatically via `core/wakeword_loader.py`.

## 4. Configure WoL, PC Handoff & Offline Fallback (Days 9–11)
Create/update gitignored `config.local.json` on the Pi 4:
```json
{
  "pi_node": {
    "pc_mac": "AA:BB:CC:DD:EE:FF",
    "wol_broadcast": "255.255.255.255",
    "wol_port": 9,
    "pc_base_url": "http://100.x.y.z:8765",
    "pc_access_token": "YOUR_HOST_ACCESS_TOKEN",
    "offline_fallback_enabled": true,
    "offline_fallback_model": "gemini-3.8-flash",
    "default_city": "Kuala Lumpur"
  },
  "cloud_coach": {
    "backend": "vertexai",
    "project": "libra-515116",
    "location": "global",
    "credentials_path": "assets/vertex_sa.json"
  }
}
```
Verify each Pi 4 stage before enabling systemd:
```bash
./venv/bin/python -m pi_node.wakeword_service --self-test
./venv/bin/python -m pi_node.wakeword_service --test-wol
./venv/bin/python -m pi_node.wakeword_service --check-pc
./venv/bin/python -m pi_node.wakeword_service --test-offline "What is the capital of Malaysia?"
```

## 5. Install & Enable `systemd` Service on Pi 4
```bash
sudo cp pi_node/libra-wakeword.service /etc/systemd/system/libra-wakeword.service
sudo systemctl daemon-reload
sudo systemctl enable --now libra-wakeword.service
sudo systemctl status libra-wakeword.service
```
