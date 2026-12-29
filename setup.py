
from pathlib import Path
from shutil import copy2

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildWithModels(build_py):
    def run(self):
        """Copy required model and configuration assets after building Python modules, failing immediately if any runtime file is missing."""
        super().run()
        project = Path(__file__).resolve().parent
        package = Path(self.build_lib) / "moduscv"
        for relative in map(Path, (
            "config.yaml",
            "models/cee/explanation-engine.js",
            "models/cee/explanation-engine.wasm",
            "models/cee/main.js",
            "models/cee/uci-bridge.js",
            "models/maia3/LICENSE-AGPL-3.0.txt",
            "models/maia3/maia3-5m.onnx",
            "models/maia3/manifest.json",
            "models/maia3/move-vocabulary-v1.txt",
        )):
            if not (project / relative).is_file():
                raise FileNotFoundError(f"runtime asset missing: {project / relative}")
            destination = package / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            copy2(project / relative, destination)


setup(cmdclass={"build_py": BuildWithModels})
