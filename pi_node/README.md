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

## 3. Install & Enable `systemd` Service on Pi 4
```bash
python -m pi_node.wakeword_service --self-test
sudo cp pi_node/libra-wakeword.service /etc/systemd/system/libra-wakeword.service
sudo systemctl daemon-reload
sudo systemctl enable --now libra-wakeword.service
sudo systemctl status libra-wakeword.service
```
