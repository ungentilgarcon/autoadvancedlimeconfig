#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tempfile
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("deploy_libremesh", ROOT / "deploy-libremesh.py")
assert SPEC and SPEC.loader
DEPLOY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DEPLOY)


class RepositoryHandler(BaseHTTPRequestHandler):
    inventory: dict[str, bytes] = {}

    def do_GET(self) -> None:
        name = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path.lstrip("/"))
        data = self.inventory.get(name)
        if data is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        return


def control(package: str, version: str, filename: str, depends: str = "", architecture: str = "all", sha: str = "") -> str:
    fields = [
        f"Package: {package}",
        f"Version: {version}",
        f"Architecture: {architecture}",
        f"Filename: {filename}",
    ]
    if depends:
        fields.append(f"Depends: {depends}")
    if sha:
        fields.append(f"SHA256: {sha}")
    return "\n".join(fields) + "\n"


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        packages = {
            "libc.ipk": b"demo libc package",
            "watchping.ipk": b"demo watchping package",
            "babeld.ipk": b"demo babeld package",
            "wrong-arch.ipk": b"wrong architecture package",
        }
        packages["libc.ipk"] = b"demo libc package"
        index_records = (
            control(
                "libc",
                "1",
                "libc.ipk",
                architecture="all",
                sha=hashlib.sha256(packages["libc.ipk"]).hexdigest(),
            )
            + "\n"
            + control(
                "watchping",
                "2",
                "watchping.ipk",
                depends="libc",
                architecture="arm_cortex-a15",
                sha=hashlib.sha256(packages["watchping.ipk"]).hexdigest(),
            )
            + "\n"
            + control(
                "babeld-auto-gw-mode",
                "3",
                "babeld.ipk",
                depends="watchping",
                architecture="arm_cortex-a15",
                sha=hashlib.sha256(packages["babeld.ipk"]).hexdigest(),
            )
            + "\n"
            + control(
                "wrong-arch",
                "9",
                "wrong-arch.ipk",
                architecture="mips",
                sha=hashlib.sha256(packages["wrong-arch.ipk"]).hexdigest(),
            )
            + "\n"
        ).encode()

        RepositoryHandler.inventory = {
            "Packages": index_records,
            "libc.ipk": packages["libc.ipk"],
            "watchping.ipk": packages["watchping.ipk"],
            "babeld.ipk": packages["babeld.ipk"],
            "wrong-arch.ipk": packages["wrong-arch.ipk"],
        }
        server = ThreadingHTTPServer(("127.0.0.1", 0), RepositoryHandler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"

        inventory = root / "aruba.json"
        inventory.write_text(json.dumps({
            "board": "aruba,ap-303",
            "device": {"board": "aruba,ap-303"},
            "architectures": ["arm_cortex-a15", "arm_cortex-a15_neon-vfpv4", "all"],
            "installed": {"libc": "1"},
            "repositories": [{"name": "base", "url": base}],
        }), encoding="utf-8")

        output = root / "bundle"
        args = type("Args", (), {
            "inventory": inventory,
            "package": ["watchping", "babeld-auto-gw-mode", "wrong-arch"],
            "output": output,
            "timeout": 5,
        })()
        try:
            DEPLOY.download_package_bundle(args)
        except DEPLOY.DeployError as error:
            assert "not found" in str(error) or "compatible" in str(error)
        else:
            raise AssertionError("wrong-architecture-only package should fail")

        args.package = ["watchping", "babeld-auto-gw-mode"]
        DEPLOY.download_package_bundle(args)
        manifest = json.loads((output / "package-bundle.json").read_text())
        assert manifest["board"] == "aruba,ap-303"
        assert set(manifest["packages"]) == {"watchping", "babeld-auto-gw-mode"}
        assert "libc.ipk" not in manifest["package_files"]
        assert {Path(name).name for name in manifest["package_files"]} == {
            "watchping.ipk",
            "babeld.ipk",
        }

        server.shutdown()
        server.server_close()
        thread.join()

        mismatch_args = type("Args", (), {
            "manifest": output / "package-bundle.json",
            "package": [],
            "package_dir": [],
        })()
        manifest = json.loads(mismatch_args.manifest.read_text())
        manifest["board"] = "xiaomi,redmi-router-ax6000-ubootmod"
        mismatch_args.manifest.write_text(json.dumps(manifest))
        original_check = DEPLOY.check_remote_board
        DEPLOY.check_remote_board = lambda host, device: "aruba,ap-303"
        try:
            DEPLOY.push_local_packages(type("PushArgs", (), {
                "host": "root@192.0.2.1",
                "device": "aruba-ap-303",
                "manifest": mismatch_args.manifest,
                "package": [],
                "package_dir": [],
            })())
        except DEPLOY.DeployError as error:
            assert "does not match remote" in str(error)
        else:
            raise AssertionError("model mismatch manifest should be rejected")
        finally:
            DEPLOY.check_remote_board = original_check
        print("offline package dependency simulation passed")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
