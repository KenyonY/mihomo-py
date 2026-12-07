"""Build self-contained Linux/macOS/Windows distributions. Never download during a build."""

import hashlib
import json
import os
import platform
import sys
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class BundleHook(BuildHookInterface):
    def initialize(self, version, build_data):
        root = Path(self.root) / "src/mihomo_py/_vendor"
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        arch = os.environ.get("MIHOMO_BUILD_ARCH", platform.machine()).lower()
        system = os.environ.get("MIHOMO_BUILD_PLATFORM", sys.platform)
        targets = {
            ("linux", "x86_64"): ("x86_64/mihomo", "manylinux_2_17_x86_64.musllinux_1_2_x86_64"),
            ("linux", "aarch64"): (
                "aarch64/mihomo",
                "manylinux_2_17_aarch64.musllinux_1_2_aarch64",
            ),
            ("darwin", "arm64"): ("darwin-arm64/mihomo", "macosx_12_0_arm64"),
            ("win32", "amd64"): ("windows-amd64/mihomo.exe", "win_amd64"),
            ("win32", "x86_64"): ("windows-amd64/mihomo.exe", "win_amd64"),
        }
        if self.target_name == "wheel":
            if (system, arch) not in targets:
                raise ValueError(
                    "Supported targets: Linux x86_64/aarch64, macOS arm64, Windows amd64"
                )
            target_core, tag = targets[system, arch]
        for asset in manifest["assets"]:
            name = asset["path"]
            is_core = name.endswith(("/mihomo", "/mihomo.exe"))
            if self.target_name == "wheel" and is_core:
                if name != target_core:
                    continue
            path = root / name
            if (
                not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != asset["sha256"]
            ):
                raise ValueError(f"Missing or corrupt bundled asset: {name}; restore vendor files")
            if name.endswith("/mihomo") and not os.access(path, os.X_OK):
                raise ValueError(f"Bundled core must be executable: {name}")
            if self.target_name == "wheel":
                build_data["force_include"][str(path)] = f"mihomo_py/_vendor/{name}"
        if self.target_name == "wheel":
            for name in ("manifest.json", "NOTICE.txt"):
                build_data["force_include"][str(root / name)] = f"mihomo_py/_vendor/{name}"
            # The bundled executable does not depend on the Python ABI.
            build_data["pure_python"] = False
            build_data["tag"] = f"py3-none-{tag}"
