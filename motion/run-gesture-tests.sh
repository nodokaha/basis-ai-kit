#!/bin/sh
set -eu
cd "$(dirname "$0")"
BODY="../body/Basis Server/BasisNetworkClientConsole/BasisNetworkClientConsole/Avatar/GestureController.cs"
OUT="$(mktemp -d)/gesture-tests.exe"
mcs -out:"$OUT" "$BODY" GestureControllerTests.cs
mono "$OUT"
