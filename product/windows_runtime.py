"""Load the desktop window DLLs from the current user's local application data."""

import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def load_window_components(bundle):
    import pythonnet
    from clr_loader.netfx import NetFx
    from webview import util

    # The .NET host can reject assemblies loaded from the EXE's extraction drive.
    # Keep the extracted app and SQLite on that drive and stage only the window DLLs.
    python_dll = Path(pythonnet.__file__).parent / 'runtime' / 'Python.Runtime.dll'
    webview_lib = Path(util.__file__).parent / 'lib'
    components = {path: path.read_bytes() for path in (python_dll, *sorted(webview_lib.rglob('*.dll')))}
    version = hashlib.sha256()
    for source, content in components.items():
        version.update(source.relative_to(bundle).as_posix().encode('utf-8'))
        version.update(hashlib.sha256(content).digest())
    cache = Path(os.environ['LOCALAPPDATA']) / 'Lexizx' / 'Runtime' / version.hexdigest()
    for source, content in components.items():
        target = cache / source.relative_to(bundle)
        if target.exists() and target.read_bytes() == content:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=target.parent, delete=False) as pending:
            pending.write(content)
        try:
            os.replace(pending.name, target)
        except PermissionError:
            # Another instance can load the same DLL just after publishing it.
            if not target.exists() or target.read_bytes() != content:
                raise
        finally:
            Path(pending.name).unlink(missing_ok=True)

    class DesktopNetFx(NetFx):
        def get_assembly(self, assembly_path):
            if Path(assembly_path) == python_dll:
                assembly_path = cache / python_dll.relative_to(bundle)
            return super().get_assembly(assembly_path)

    pythonnet.load(DesktopNetFx())
    original_interop_path = util.interop_dll_path

    def cached_interop_path(name):
        original = Path(original_interop_path(name))
        return str(cache / original.relative_to(bundle))

    util.interop_dll_path = cached_interop_path
