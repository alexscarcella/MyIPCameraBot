# MyIPCameraBot

A small Telegram bot for a home CCTV system. Your IP cameras save a JPEG in a
local folder when they detect motion; the bot sends it to you and your family
on Telegram. You can also ask for a live snapshot, switch motion detection or
night mode, and pause the alerts.

**Nothing is exposed to the Internet**: no port forwarding, no cloud account.
The bot only makes outbound HTTPS requests to Telegram.

Full story (Italian and English): <https://www.ccworld.it/2016/08/videosorveglianza-casalinga-via-telegram/>

![MyIPCameraBot](resources/cover.jpg)

![architecture](resources/MyIPCameraBot.png)

## Commands

| Command | What it does |
|---|---|
| `/jpg` | a snapshot from every camera, now |
| `/motion` | motion detection on/off on every camera |
| `/night` | infrared: auto, on, off |
| `/pause`, `/resume` | stop or restart your alerts |
| `/status` | uptime, cameras, your alert setting |
| `/rep` | how many pictures are stored, and clear them |
| `/help` | the list |

Only the chat IDs listed in the configuration get an answer.

## What you need

- IP cameras that, on motion, **upload a JPEG to an FTP/SMB folder**, and that
  offer an HTTP snapshot URL (almost all ONVIF cameras do).
- An always-on Linux box with the FTP server: a Raspberry Pi, a NAS, a mini PC.
- Python 3.11 or newer (Raspberry Pi OS Bookworm or later).

## Install

```bash
git clone https://github.com/alexscarcella/MyIPCameraBot.git
cd MyIPCameraBot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.toml config.toml
nano config.toml
.venv/bin/python MyIPCameraBot.py --debug
```

1. Create the bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and copy the token.
2. Send any message to your bot, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` to read your `chat_id`.
3. Fill in `config.toml`: token, users, cameras, the folder where the cameras
   upload. Keep the file readable only by you: `chmod 600 config.toml`.
   The token can also go in the `MYIPCAMERABOT_TOKEN` environment variable.

Every camera brand has its own URLs: look for the snapshot and motion
detection URLs in its HTTP/CGI API documentation, or read them from your
browser's developer tools while you use the camera's web page. The example
file has D-Link, Hikvision-style (ISAPI, digest auth) and Reolink samples.

## Run as a service

```bash
sudo cp myipcamerabot.service /etc/systemd/system/
sudo nano /etc/systemd/system/myipcamerabot.service   # fix user and paths
sudo systemctl daemon-reload
sudo systemctl enable --now myipcamerabot
journalctl -u myipcamerabot -f
```

## Test

`python tests/test_bot.py` runs the bot against a fake Telegram API and a fake
camera (needs Pillow).

## What changed in 5.0 (2026)

- Python 3.11+, no more `telepot` (archived in 2019): plain HTTPS calls to the
  Bot API with `requests`, so there is no framework to go out of date.
- TOML configuration with full camera URLs; basic, digest or no authentication.
- Fixed: camera commands failed on Python 3 (`b64encode` of a string),
  `/night` sent the motion detection URL, the minimum time between alerts was
  never updated, the motion notice showed the wrong user name.
- Pictures are sent only once complete (FTP uploads are written in pieces),
  also from subfolders and with `.JPG`/`.jpeg` extensions, and renamed uploads.
- Timeouts on every network call, Telegram flood-control handling, commands
  menu in the Telegram app, `/pause` and `/resume`, optional auto-cleanup.
- systemd unit with virtualenv, network-online and automatic restart.

## License

Public domain (The Unlicense), see LICENSE.
