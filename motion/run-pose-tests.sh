#!/bin/sh
set -eu
cd "$(dirname "$0")"
BODY="../body/Basis Server/BasisNetworkClientConsole/BasisNetworkClientConsole/Avatar/PoseController.cs"
OUT="$(mktemp -d)/pose-tests.exe"
mcs -langversion:7.2 -out:"$OUT" "$BODY" PoseControllerTests.cs
mono "$OUT"
