"""Run the unchanged project tests with private temp files and no outside network."""
import os
import sys
import ipaddress
import tempfile
from pathlib import Path

root=Path(__file__).resolve().parents[1]
def guard(event,args):
    if event in {"socket.connect","socket.getaddrinfo","socket.sendto"}:
        addr=args[0] if event=="socket.getaddrinfo" else args[1][0]
        if addr!="localhost" and not ipaddress.ip_address(addr).is_loopback:
            raise OSError("Non-loopback networking disabled")

if __name__=="__main__":
    os.environ["PYTHON_DOTENV_DISABLED"]="1"
    tempfile.tempdir=str(root/".stage")
    sys.addaudithook(guard)
    import pytest
    raise SystemExit(pytest.main(["-q","--tb=short","tests/test_premium_plans.py","tests/test_economy.py"]))
