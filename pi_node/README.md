# Project Libra — Raspberry Pi 4 Voice Edge Node (Phase 2, Day 8)

## 1. Verify Mic & Speaker Levels on Pi 4
```bash
python -m pi_node.audio_check --list-devices
python -m pi_node.audio_check --mic-seconds 3.0 --play-tone
```
Adjust ALSA capture/playback levels with `alsamixer` until `audio_check` reports `Status=OPTIMAL`.

## 2. Train Speaker Voice Lock (`Hey_Libra_verifier.pkl`)
Record 6 positive clips of your voice saying *"Hey Libra"* and 6 negative clips (ambient / other speakers / TV), then train:
```bash
python scripts/train_voice_verifier.py --record-positive 6 --record-negative 6
```
Deploy `assets/wakewords/Hey_Libra_verifier.pkl` to both your **Main PC** and **Pi 4** (`assets/wakewords/Hey_Libra_verifier.pkl`). Both nodes load it automatically via `core/wakeword_loader.py`.

## 3. Configure Wake-on-LAN & PC Handoff (Tailscale)
Add your Main PC's 2.5GbE MAC, Tailscale URL, and access token in `config.local.json` (gitignored):
```json
{
  "pi_node": {
    "pc_mac": "AA:BB:CC:DD:EE:FF",
    "wol_broadcast": "255.255.255.255",
    "wol_port": 9,
    "pc_base_url": "http://100.x.y.z:8765",
    "pc_access_token": "YOUR_HOST_ACCESS_TOKEN"
  }
}
```
Test Wake-on-LAN and Main PC Tailscale health directly on Pi 4:
```bash
python -m pi_node.wakeword_service --test-wol
python -m pi_node.wakeword_service --check-pc
```

## 4. Install & Enable `systemd` Service on Pi 4
```bash
python -m pi_node.wakeword_service --self-test
sudo cp pi_node/libra-wakeword.service /etc/systemd/system/libra-wakeword.service
sudo systemctl daemon-reload
sudo systemctl enable --now libra-wakeword.service
sudo systemctl status libra-wakeword.service
```
