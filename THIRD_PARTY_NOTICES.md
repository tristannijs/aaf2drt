# Third-party software

The macOS app bundles the following software. Each keeps its own license.

| Component | Use | License |
|---|---|---|
| [Python](https://www.python.org) | runtime | PSF License |
| [pyaaf2](https://github.com/markreidvfx/pyaaf2) | reading AAF files | MIT |
| [NumPy](https://numpy.org) | audio sample handling | BSD-3-Clause |
| [zstandard](https://github.com/indygreg/python-zstandard) | compression inside .drt files | BSD-3-Clause |
| [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg) | ships the ffmpeg binary | BSD-2-Clause |
| [FFmpeg](https://ffmpeg.org) | decoding MXF audio, reading media info | GPL / LGPL (the build shipped by imageio-ffmpeg); source at https://ffmpeg.org/download.html |
| [PyInstaller](https://pyinstaller.org) bootloader | packaging | GPL with bootloader exception |

`engine/ptxmodel.py` (reading Pro Tools sessions) is licensed **LGPL-2.1-or-later**, unlike the MIT-licensed rest
of aaf2drt. Its block parsing and decryption are ported from [ptformat](https://github.com/zamaudio/ptformat)
(Damien Zammit, Robin Gareus; LGPL-2.1-or-later); the clip gain and clip mute layout follows the format notes of
[pt_api](https://github.com/sebedard-creator/pt_api) (LGPL-2.1-or-later).

DaVinci Resolve, Fairlight and Avid Media Composer are trademarks of their owners. This project is not affiliated
with Blackmagic Design or Avid. The .drt structure was worked out from timelines that Resolve itself exported, for
interoperability.
