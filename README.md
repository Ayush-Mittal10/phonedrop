# phonedrop

[![PyPI](https://img.shields.io/pypi/v/phonedrop?logo=pypi&logoColor=white)](https://pypi.org/project/phonedrop/)
[![Downloads](https://static.pepy.tech/badge/phonedrop)](https://pepy.tech/project/phonedrop)
[![Python](https://img.shields.io/pypi/pyversions/phonedrop)](https://pypi.org/project/phonedrop/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

AirDrop-style file and clipboard sharing between a Mac and any phone on the same Wi-Fi.
One command, one QR code. Nothing to install on the phone, nothing goes through the cloud.

```
$ phonedrop
  █▀▀▀▀▀█ ▄▀▄▀ █▀▀▀▀▀█
  █ ███ █ ▀ ▄█ █ ███ █      Scan the QR (or open https://192.168.1.23:8765/x7Gq…/) on your phone — same Wi-Fi.
  █ ▀▀▀ █ ▄▀▄  █ ▀▀▀ █      Folder: /Users/you/PhoneDrop   (Ctrl+C to stop)
  ▀▀▀▀▀▀▀ ▀ ▀ ▀▀▀▀▀▀▀
```

Scan it and the phone opens a page where you can:

- **Phone → Mac:** upload photos, videos, files or whole folders. They land in `~/PhoneDrop` (or the folder you pass) and Finder opens it.
- **Mac → phone:** drop anything into that folder and it appears on the page for download. Folders download as a zip.
- **Clipboard both ways:** paste text on the phone and it lands on the Mac clipboard with a notification, or pull the Mac clipboard onto the phone.

Works with Android and iPhone. macOS only on the computer side.

## Install

```
brew install Ayush-Mittal10/tap/phonedrop   # Homebrew
uv tool install phonedrop                  # or: pipx install phonedrop
```

Zero dependencies beyond Python 3.9+ and the `openssl` that ships with macOS. The QR code is rendered by a small encoder built into the script.

## First run

```
phonedrop --setup
```

Scan the QR once and follow the two steps on the phone to install the PhoneDrop certificate. After that every run opens with a proper lock icon and no browser warnings. You can skip this and tap "proceed anyway" instead.

## Usage

```
phonedrop                 # share ~/PhoneDrop
phonedrop ~/Desktop/trip  # share another folder
phonedrop --help
```

## Security

- Traffic is HTTPS on your LAN. Each run issues a fresh certificate for the Mac's current Wi-Fi IP, signed by a private CA created once in `~/.config/phonedrop`.
- The CA carries **name constraints** restricting it to private IP ranges (`10/8`, `172.16/12`, `192.168/16`). Even if its key leaked, it could not be used to impersonate a real website on your phone.
- A random token in the URL keeps other devices on the network out. Hidden files, symlinks and `..` paths are refused.
- Nothing listens on the internet and nothing is uploaded anywhere.

## How it compares

[qrcp](https://github.com/claudiodangelis/qrcp), [qr-filetransfer](https://github.com/sdushantha/qr-filetransfer) and similar tools do one-shot transfers over plain HTTP. phonedrop keeps a folder shared in both directions, syncs the clipboard, and does HTTPS without warnings thanks to the constrained local CA.

## License

MIT
