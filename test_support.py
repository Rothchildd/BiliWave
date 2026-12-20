"""Load a fresh server with all writable paths inside the test's temporary directory."""
import importlib.util
import shutil
import tempfile
from pathlib import Path


def isolated_server(test):
    temporary = tempfile.TemporaryDirectory(prefix="biliwave-test-")
    test.addCleanup(temporary.cleanup)
    root = Path(__file__).resolve().parent
    path = Path(temporary.name) / "server.py"
    shutil.copyfile(root / "server.py", path)
    spec = importlib.util.spec_from_file_location("isolated_server", path)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    server.WEB_DIR = root / "web"
    return server
