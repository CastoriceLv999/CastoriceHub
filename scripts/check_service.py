"""Opt-in Windows acceptance for a locally signed release, with isolated data and loopback port."""
import argparse
import os
from pathlib import Path
import socket
import subprocess
import tempfile

from package_hub import BUILD, VERSION, ROOT
from sign_release import release_channel


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--go', default='go')
    parser.add_argument('--ollama', action='store_true', help='Also use the local Ollama capabilities route and a synthetic browser handler.')
    parser.add_argument('--release', type=Path, help='Signed package directory for this source version.')
    args = parser.parse_args()
    release_dir = (args.release or BUILD / 'releases' / VERSION).resolve()
    if os.name != 'nt':
        raise RuntimeError('The packaged acceptance test needs Windows')
    with tempfile.TemporaryDirectory() as folder:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        env = dict(os.environ, CASTORICE_DATA_DIR=folder, CASTORICE_HUB_PORT=str(port),
                   CASTORICE_TEST_OLLAMA='1' if args.ollama else '0',
                   CASTORICE_TEST_RELEASE=str(release_dir), CASTORICE_TEST_CHANNEL=release_channel(VERSION),
                   CASTORICE_TEST_VERSION=VERSION,
                   DASHSCOPE_API_KEY='', GOTOOLCHAIN='local', GOPROXY='off', CGO_ENABLED='0')
        subprocess.run([args.go, 'test', '-count=1', '-v', '-timeout=8m', './...'],
                       cwd=ROOT / 'sdk/go', env=env, check=True, timeout=500)


if __name__ == '__main__':
    main()
