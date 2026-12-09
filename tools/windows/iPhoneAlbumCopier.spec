import sys
from importlib.metadata import distribution, packages_distributions
from pathlib import Path

from PyInstaller.utils.hooks import copy_metadata

windows = Path(SPECPATH)
repo = windows.parent.parent
analysis = Analysis(
    [str(windows / "launcher.py")],
    pathex=[str(repo)],
    datas=copy_metadata("pymobiledevice3"),
    excludes=["IPython"],
)

# Include license notices from the packages PyInstaller collects.
providers = packages_distributions()
packages = {"pywin32", "cryptography", "PyInstaller"}
for module, _, _ in analysis.pure:
    packages.update(providers.get(module.split(".")[0], ()))
for package in sorted(packages):
    installed = distribution(package)
    for item in installed.files or ():
        if not item.parts[0].endswith(".dist-info"):
            continue
        if any(word in item.name.upper() for word in ("LICENSE", "COPYING", "NOTICE")):
            source = Path(installed.locate_file(item))
            if source.is_file():
                relative = "/".join(item.parts[1:])
                analysis.datas.append((f"licenses/{package}/{relative}", str(source), "DATA"))
analysis.datas.append(("licenses/Python/LICENSE.txt", str(Path(sys.base_prefix) / "LICENSE.txt"), "DATA"))

exe = EXE(
    PYZ(analysis.pure),
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    [],
    name="iPhoneAlbumCopier",
    console=False,
    upx=False,
    icon=str(windows / "copier.ico"),
    version=str(windows / "version.txt"),
)
