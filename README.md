<h1 align="center">Steam Cleaner</h1>

<p align="center">
  <b>Reclaim disk space from Steam, Epic Games, EA App, GOG Galaxy, and Ubisoft Connect</b><br>
  Spiritual successor to <a href="https://github.com/Codeusa/SteamCleaner">Codeusa/SteamCleaner</a>
</p>

<p align="center">
  <img src="assets/screenshot.png" alt="SteamCleaner in the dark and light themes" width="720">
</p>

<p align="center">
  <a href="https://github.com/Solganis/SteamCleaner/releases"><img src="https://img.shields.io/github/v/release/Solganis/SteamCleaner" alt="Version"></a>
  <a href="https://github.com/Solganis/SteamCleaner/actions/workflows/ci.yml"><img src="https://github.com/Solganis/SteamCleaner/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://codecov.io/github/Solganis/SteamCleaner"><img src="https://codecov.io/github/Solganis/SteamCleaner/graph/badge.svg?token=HFL1FA47T3" alt="codecov"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.14-blue.svg" alt="Python 3.14"></a>
  <a href="https://docs.astral.sh/ruff/"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff"></a>
  <a href="https://github.com/astral-sh/uv"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json" alt="uv"></a>
  <a href="https://github.com/astral-sh/ty"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ty/main/assets/badge/v0.json" alt="ty"></a>
  <br>
  <a href="https://scorecard.dev/viewer/?uri=github.com/Solganis/SteamCleaner"><img src="https://img.shields.io/ossf-scorecard/github.com/Solganis/SteamCleaner?label=OpenSSF%20Scorecard&style=flat" alt="OpenSSF Scorecard"></a>
  <img src="https://img.shields.io/badge/i18n-EN%20%7C%20RU%20%7C%20ZH%20%7C%20ES%20%7C%20PT--BR-blue.svg" alt="i18n: EN | RU | ZH | ES | PT-BR">
</p>

<h2 align="center">Quick start</h2>

<p align="center">
  Download the latest build from <a href="https://github.com/Solganis/SteamCleaner/releases">Releases</a>, run it, and press <b>Scan</b><br>
  Or run from source
</p>

<p align="center">
  <code>uv sync</code> &nbsp;then&nbsp; <code>uv run steamcleaner</code>
</p>

<h2 align="center">What it finds</h2>

<div align="center">
<table>
<tr><th>Category</th><th>Examples</th></tr>
<tr><td>Installers</td><td>Identified DirectX, Visual C++, and .NET redistributables. Steam installers require a completion record</td></tr>
<tr><td>Caches</td><td>Shader caches and launcher web caches</td></tr>
<tr><td>Crash dumps and logs</td><td><code>.dmp</code> and <code>.mdmp</code> files, plus logs of at least 1 MiB</td></tr>
<tr><td>Steam leftovers</td><td>Folders left by uninstalled games. On Windows and Linux, the row menu can back up saves for restoration after reinstalling</td></tr>
</table>
</div>

<p align="center">
  Cleanup uses the system trash by default<br>
  On Linux, scans also cover Wine, Proton, Bottles, and Lutris installations
</p>

<h3 align="center">Keyboard shortcuts</h3>

<div align="center">
<table>
<tr><td><kbd>F5</kbd></td><td>Start / stop scan (<kbd>⌘R</kbd> on macOS)</td></tr>
<tr><td><kbd>Ctrl+A</kbd></td><td>Select / deselect all</td></tr>
<tr><td><kbd>Delete</kbd></td><td>Clean selected items (<kbd>⌘⌫</kbd> on macOS)</td></tr>
<tr><td><kbd>Esc</kbd></td><td>Cancel scan, deselect, or clear search</td></tr>
<tr><td><kbd>Ctrl+T</kbd></td><td>Toggle theme</td></tr>
<tr><td><kbd>Ctrl+Q</kbd></td><td>Quit application</td></tr>
</table>
</div>

<p align="center">
  <sub>On macOS, use <kbd>⌘</kbd> in place of <kbd>Ctrl</kbd>.</sub>
</p>

---
