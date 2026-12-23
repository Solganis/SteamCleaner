import hashlib
import http.client
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

REPO = "Solganis/SteamCleaner"
API = "https://www.virustotal.com/api/v3"
NETWORK_ERRORS = (TimeoutError, ConnectionError, http.client.IncompleteRead)
DOWNLOADS = {
    "Windows": {"SteamCleaner-windows.zip": "Portable ZIP"},
    "Linux": {"SteamCleaner-linux.AppImage": "AppImage", "SteamCleaner-linux.tar.xz": "Portable TAR.XZ"},
    "macOS": {"SteamCleaner-macos.tar.xz": "Portable TAR.XZ"},
}
INSTRUCTIONS = {
    "Windows": "Extract the ZIP and run `steamcleaner.exe`",
    "Linux": "Make the AppImage executable and run it, or extract the archive and run `steamcleaner`",
    "macOS": "Extract the archive and open SteamCleaner",
}


def release(tag: str) -> dict:
    metadata = json.loads(subprocess.check_output(["gh", "api", f"repos/{REPO}/releases/tags/{tag}"]))
    if metadata["draft"] or metadata["tag_name"] != tag:
        raise ValueError("Expected a published release for the requested tag")
    return metadata


def digests(metadata: dict) -> dict[str, str]:
    assets = {asset["name"]: asset for asset in metadata["assets"]}
    result = {}
    for platform in DOWNLOADS.values():
        for name in platform:
            asset = assets[name]
            if asset["state"] != "uploaded" or not re.fullmatch(r"sha256:[a-f0-9]{64}", asset["digest"] or ""):
                raise ValueError(f"Missing SHA-256 for {name}")
            result[name] = asset["digest"].removeprefix("sha256:")
    return result


def score(stats: dict[str, int]) -> str:
    """Exclude timeouts, failures and unsupported formats from the denominator."""
    counts = [stats[key] for key in ("malicious", "suspicious", "harmless", "undetected")]
    if any(type(value) is not int or value < 0 for value in counts) or not sum(counts):
        raise ValueError("No usable VirusTotal verdicts")
    return f"{counts[0]}/{sum(counts)}"


class VirusTotal:
    def __init__(self, key: str) -> None:
        if not key:
            raise ValueError("Set the VT_API_KEY Actions secret")
        self.key = key
        self.next_request = 0.0
        self.deadline = time.monotonic() + 1200

    def request(self, endpoint: str, file: Path | None = None) -> dict:
        for attempt in range(3):
            # A large upload needs a fresh single-use ticket on each retry.
            address = f"{API}/{endpoint}"
            if file and file.stat().st_size > 32_000_000:
                address = self.request("files/upload_url")["data"]
            time.sleep(max(0, self.next_request - time.monotonic()))
            if time.monotonic() >= self.deadline:
                raise TimeoutError("VirusTotal analysis timed out")
            self.next_request = time.monotonic() + 16
            try:
                status, payload = self.exchange(address, file)
            except NETWORK_ERRORS:
                if attempt == 2:
                    raise
                continue
            if status == 200:
                return json.loads(payload)
            if status == 404 and file is None and endpoint.startswith("files/") and endpoint != "files/upload_url":
                return {}
            if status not in {408, 429, 500, 502, 503, 504} or attempt == 2:
                raise RuntimeError(f"VirusTotal returned HTTP {status}")
            if status == 429:
                self.next_request = time.monotonic() + 60
        raise RuntimeError("VirusTotal retries exhausted")

    def exchange(self, address: str, file: Path | None) -> tuple[int, bytes]:
        target = urlsplit(address)
        if target.netloc not in {"www.virustotal.com", "virustotal.com", "bigfiles.virustotal.com"}:
            raise ValueError("Unexpected VirusTotal host")
        # VirusTotal can return an HTTP ticket. Always use HTTPS and never follow redirects.
        connection = http.client.HTTPSConnection(target.netloc, timeout=90)
        path = target.path + ("?" + target.query if target.query else "")
        headers = {"x-apikey": self.key}
        try:
            if file is None:
                connection.request("GET", path, headers=headers)
            else:
                boundary = secrets.token_hex(24)
                headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
                start = (
                    f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{file.name}"\r\n'
                    "Content-Type: application/octet-stream\r\n\r\n"
                ).encode()
                end = f"\r\n--{boundary}--\r\n".encode()
                headers["Content-Length"] = str(len(start) + file.stat().st_size + len(end))
                with file.open("rb") as stream:
                    connection.request("POST", path, body=start, headers=headers)
                    connection.send(stream)
                    connection.send(end)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def scan(self, directory: Path, hashes: dict[str, str]) -> dict[str, str]:
        for name, digest in hashes.items():
            with (directory / name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError(f"SHA-256 mismatch for {name}")
        scores = {}
        analyses: dict[str, str] = {}
        pending = dict(hashes)
        while pending:
            for name, digest in list(pending.items()):
                if name in analyses:
                    analysis = self.request(f"analyses/{analyses[name]}")
                    if analysis["data"]["attributes"]["status"] != "completed":
                        continue
                    if analysis.get("meta", {}).get("file_info", {}).get("sha256", digest) != digest:
                        raise ValueError("Unexpected analysis digest")
                report = self.request(f"files/{digest}")
                if not report:
                    if name not in analyses:
                        analyses[name] = self.request("files", directory / name)["data"]["id"]
                    continue
                attributes = report["data"]["attributes"]
                if attributes["sha256"] != digest:
                    raise ValueError("Unexpected VirusTotal report digest")
                if attributes.get("last_analysis_stats") and any(attributes["last_analysis_stats"].values()):
                    scores[digest] = score(attributes["last_analysis_stats"])
                    del pending[name]
        return scores


def install(tag: str, hashes: dict[str, str], scores: dict[str, str]) -> str:
    lines = ["## Install", ""]
    for platform, downloads in DOWNLOADS.items():
        lines.extend([f"### {platform}", "", "| Download | VirusTotal |", "| --- | :---: |"])
        for name, label in downloads.items():
            digest = hashes[name]
            verdict = scores[digest]
            color = "brightgreen" if verdict.startswith("0/") else "orange"
            badge = f"https://img.shields.io/badge/-{verdict.replace('/', '%2F')}-{color}"
            image = f"![VirusTotal {verdict}]({badge}?style=flat-square&logo=virustotal&logoColor=white)"
            link = f"https://github.com/{REPO}/releases/download/{tag}/{name}"
            report = f"https://www.virustotal.com/gui/file/{digest}/detection"
            lines.append(f"| [**{label}**]({link}) | [{image}]({report}) |")
        lines.extend(["", INSTRUCTIONS[platform], ""])
    return "\n".join(lines) + "\n"


def update_body(body: str, section: str) -> str:
    """Keep hand-written notes intact and prepend Install to GitHub-generated notes."""
    newline = "\r\n" if "\r\n" in body else "\n"
    section = section.replace("\n", newline)
    matches = list(re.finditer(r"^## Install[ \t]*\r?$", body, re.MULTILINE))
    if not matches:
        return section + body
    if len(matches) != 1:
        raise ValueError("Ambiguous Install section")
    start = matches[0].start()
    following = re.compile(r"^#{1,2} |^\**Full Changelog", re.MULTILINE).search(body, matches[0].end())
    return body[:start] + section + (body[following.start() :] if following else "")


def main() -> None:
    tag = os.environ["RELEASE_TAG"]
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise ValueError("Expected a version tag such as v2.0.0")
    directory = Path(os.environ["RUNNER_TEMP"]) / "release-reports"
    snapshot = directory / "release.json"
    results = directory / "scores.json"
    command = sys.argv[1]
    if command == "fetch":
        metadata = release(tag)
        directory.mkdir()
        hashes = digests(metadata)
        for name in hashes:
            subprocess.run(["gh", "release", "download", tag, "-R", REPO, "-p", name, "-D", str(directory)], check=True)
        snapshot.write_text(json.dumps({"id": metadata["id"], "hashes": hashes}))
        return
    original = json.loads(snapshot.read_text())
    hashes = original["hashes"]
    if command == "scan":
        scores = VirusTotal(os.environ["VT_API_KEY"]).scan(directory, hashes)
        results.write_text(json.dumps(scores))
    elif command == "publish":
        metadata = release(tag)
        if metadata["id"] != original["id"] or digests(metadata) != hashes:
            raise ValueError("Published downloads changed during analysis")
        body = metadata["body"] or ""
        updated = update_body(body, install(tag, hashes, json.loads(results.read_text())))
        if updated != body:
            endpoint = f"repos/{REPO}/releases/{metadata['id']}"
            subprocess.run(
                ["gh", "api", "--method", "PATCH", endpoint, "--input", "-", "--silent"],
                input=json.dumps({"body": updated}).encode(),
                check=True,
            )
            if release(tag)["body"] != updated:
                raise RuntimeError("Published release notes differ from the requested body")
    else:
        raise ValueError("Unknown action")


if __name__ == "__main__":
    main()
