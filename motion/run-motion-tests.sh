#!/bin/sh
set -eu
cd "$(dirname "$0")"
BODY="../body/Basis Server/BasisNetworkClientConsole/BasisNetworkClientConsole/Client/MotionController.cs"
OUT="$(mktemp -d)/motion-tests.exe"
mcs -out:"$OUT" "$BODY" MotionControllerTests.cs
mono "$OUT"
